"""The draft purchase order's quotation request (#356): its print context, its PDF and its email,
rendered and sent for real against a recording mailer."""

import io

import pytest
from pypdf import PdfReader
from sqlalchemy import insert, select

from app.enums import EntityStatus, SourceType
from app.main import app as fastapi_app
from app.models.core import Address
from app.models.incidence import Incidence
from app.models.supplier import supplier_address
from app.services import mail, print_contexts
from app.services import purchase_order_service as service
from tests.integration import inventory_seed as seed
from tests.problem import assert_problem

URL = '/api/v1/purchase-orders'


class RecordingMailer:
    """Keeps messages instead of sending them."""

    def __init__(self) -> None:
        self.sent: list = []

    async def send(self, message) -> None:  # noqa: ANN001
        self.sent.append(message)


async def _draft(db) -> int:  # noqa: ANN001
    """A draft PO from a supplier with an address, a line to facility 2's warehouse first, then
    facility 1's."""
    setup = await seed.setup_inventory(db)
    vendor = await seed.supplier(db, code='PRV', name='Proveedora del Centro')
    address = Address(
        type=1,
        street='Av. Hidalgo',
        exterior_number='300',
        postal_code='68000',
        neighborhood='Centro',
        borough='Oaxaca de Juárez',
        state='Oaxaca',
        country='México',
        status=EntityStatus.ACTIVE,
    )
    db.add(address)
    await db.flush()
    await db.execute(insert(supplier_address).values(supplier=vendor, address=address.address_id))
    await db.commit()
    order, _ = await seed.purchase_order(
        db,
        lines=[(setup.non_stockable, '2', setup.b.warehouse), (1, '3', 1)],
        completed=False,
        supplier=vendor,
        price='123.45',
    )
    return order


def _text(content: bytes) -> str:
    pages = PdfReader(io.BytesIO(content)).pages
    for page in pages:
        assert float(page.mediabox.width) == pytest.approx(612, abs=1)  # Letter
    return ' '.join(' '.join(page.extract_text() for page in pages).split())


async def _incidences(db, order: int) -> list[Incidence]:
    query = select(Incidence).where(
        Incidence.source == int(SourceType.PURCHASE_ORDER), Incidence.instance_id == order
    )
    return list((await db.execute(query)).scalars())


@pytest.mark.usefixtures('seeded')
async def test_the_context_has_the_supplier_address_and_no_prices(db) -> None:
    order_id = await _draft(db)
    order = await service.attach(db, await service.get_order(db, order_id))

    template, context = await print_contexts.purchase_quotation_context(db, order)

    assert template == 'purchase_quotation.html'
    assert context['header']['title'] == f'Solicitud de cotización - {order_id:08d}'
    assert context['header']['name'] == 'Sucursal'
    assert (context['supplier'], context['supplier_code']) == ('Proveedora del Centro', 'PRV')
    assert context['supplier_address'] == [
        'Av. Hidalgo 300',
        'Centro, Oaxaca de Juárez',
        'Oaxaca, México, 68000',
    ]
    assert [line['code'] for line in context['lines']] == ['SRV', 'P1']
    assert [line['warehouse'] for line in context['lines']] == ['W2', 'W1']
    assert set(context['lines'][0]) == {'code', 'name', 'warehouse', 'quantity'}
    assert not {'subtotal', 'taxes', 'total', 'amount_in_words'} & set(context)


@pytest.mark.usefixtures('seeded')
async def test_the_pdf_is_titled_and_shows_no_prices(client, db) -> None:
    order = await _draft(db)
    response = await client.get(f'{URL}/{order}/quotation')
    assert response.status_code == 200, response.text
    assert response.headers['content-type'] == 'application/pdf'
    assert response.headers['content-disposition'] == (
        f'inline; filename="solicitud-cotizacion-{order:08d}.pdf"'
    )
    text = _text(response.content)

    assert 'SOLICITUD DE COTIZACIÓN' in text.upper()
    assert 'SUCURSAL' in text.upper()
    assert f'{order:08d}' in text
    for expected in (
        'Proveedora del Centro',
        'PRV',
        'Av. Hidalgo 300',
        'SRV',
        'Producto SRV',
        'W2',
        'P1',
        'W1',
    ):
        assert expected in text, expected
    assert '123.45' not in text
    assert 'Total' not in text


@pytest.mark.usefixtures('seeded')
async def test_a_confirmed_or_cancelled_po_has_no_quotation(client, db) -> None:
    vendor = await seed.supplier(db)
    confirmed, _ = await seed.purchase_order(db, lines=[(1, '1', 1)], supplier=vendor)
    gone, _ = await seed.purchase_order(
        db, lines=[(1, '1', 1)], completed=False, cancelled=True, supplier=vendor
    )
    mailer = RecordingMailer()
    fastapi_app.dependency_overrides[mail.get_mailer] = lambda: mailer
    for order in (confirmed, gone):
        response = await client.get(f'{URL}/{order}/quotation')
        body = assert_problem(response, 409, 'purchase_order.not_draft')
        assert body['params'] == {'purchase_order_id': order}
        response = await client.post(f'{URL}/{order}/quotation/email', json={'to': ['a@b.mx']})
        assert_problem(response, 409, 'purchase_order.not_draft')
    assert mailer.sent == []


@pytest.mark.usefixtures('seeded')
async def test_a_draft_without_supplier_or_lines_has_no_quotation(client, db) -> None:
    vendor = await seed.supplier(db)
    no_supplier, _ = await seed.purchase_order(db, lines=[(1, '1', 1)], completed=False)
    no_lines, _ = await seed.purchase_order(db, lines=[], completed=False, supplier=vendor)

    response = await client.get(f'{URL}/{no_supplier}/quotation')
    assert_problem(response, 409, 'purchase_order.no_supplier')
    response = await client.get(f'{URL}/{no_lines}/quotation')
    assert_problem(response, 409, 'purchase_order.no_lines')


@pytest.mark.usefixtures('seeded')
async def test_email_sends_the_quotation_and_records_the_send(client, db) -> None:
    order = await _draft(db)
    mailer = RecordingMailer()
    fastapi_app.dependency_overrides[mail.get_mailer] = lambda: mailer

    response = await client.post(
        f'{URL}/{order}/quotation/email',
        json={'to': ['compras@proveedor.mx', 'COMPRAS@proveedor.mx'], 'message': 'Urgente'},
    )
    assert response.status_code == 200, response.text
    assert response.json()['recipients'] == ['compras@proveedor.mx']
    (message,) = mailer.sent
    assert message.subject == f'Sucursal Solicitud de cotización {order}'
    assert message.body.startswith(f'Le enviamos la solicitud de cotización {order}.\nUrgente\n')
    (attachment,) = message.attachments
    assert attachment.filename == f'solicitud-cotizacion-{order:08d}.pdf'
    assert attachment.data.startswith(b'%PDF')

    (incidence,) = await _incidences(db, order)
    assert (incidence.comment, incidence.content, incidence.updater) == (
        'Purchase order quotation request emailed',
        'To: compras@proveedor.mx',
        1,
    )
