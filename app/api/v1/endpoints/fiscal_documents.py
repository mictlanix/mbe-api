"""Fiscal documents: list, detail, the stored XML and the PDF (#230, spec 020), the invoice
editor up to a sealed CFDI (#47, spec 027), and stamping through the PAC (spec 039)."""

from decimal import Decimal

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app import rendering
from app.core.deps import CurrentUser, forbidden, has_any_privilege, require_privilege
from app.core.error_codes import ErrorCode
from app.core.errors import DomainError, not_found
from app.db.session import get_db
from app.enums import AccessRight, SystemObject
from app.models.fiscal import FiscalDocument
from app.schemas import ListResponse, LocalDateTime
from app.schemas.fiscal import (
    CreditNoteCreate,
    FiscalDocumentCancelRequest,
    FiscalDocumentResponse,
    FiscalDocumentSummary,
    FiscalEmailRequest,
    FiscalEmailResponse,
    InvoiceCreate,
    InvoiceLineAdd,
    InvoiceLineCopy,
    InvoiceLineUpdate,
    InvoiceRelationAdd,
    InvoiceSalesOrderAdd,
    InvoiceUpdate,
    PaidInvoiceAdd,
    PaidInvoiceUpdate,
    PaymentReceiptCreate,
)
from app.services import (
    fiscal_document_service,
    fiscal_email,
    fiscal_stamping,
    invoice_service,
    mail,
    print_contexts,
)
from app.services.cfdi import CfdiError
from app.services.fiscal_document_service import DocumentStatus
from app.services.pac import get_pac_provider, require_provider
from app.services.pac.provider import PacProvider

router = APIRouter()

_READ = require_privilege(SystemObject.FISCAL_DOCUMENTS, AccessRight.READ)
_CREATE = require_privilege(SystemObject.FISCAL_DOCUMENTS, AccessRight.CREATE)
_UPDATE = require_privilege(SystemObject.FISCAL_DOCUMENTS, AccessRight.UPDATE)
# A line typed by hand, not drawn from a sales order: legacy's own privilege (FR-007).
_STANDALONE = require_privilege(SystemObject.STANDALONE_FISCAL_DOCUMENTS, AccessRight.CREATE)
_CFDI_40 = Decimal('4.0')
# Declared so the generated client keeps the bytes, as for the PDFs (FR-020).
_XML_RESPONSE = {
    200: {'content': {'application/xml': {'schema': {'type': 'string', 'format': 'binary'}}}}
}


async def _document_or_404(db: AsyncSession, fiscal_document_id: int) -> FiscalDocument:
    document = await fiscal_document_service.get_document(db, fiscal_document_id)
    if document is None:
        raise not_found(FiscalDocument, fiscal_document_id)
    return document


def _file_name(document: FiscalDocument, extension: str) -> str:
    """Legacy's `{RFC}-{Batch}{Serial:D6}` (`Resources.resx:1316`)."""
    return f'{document.issuer}-{document.batch or ""}{document.serial or 0:06d}.{extension}'


@router.get('', response_model=ListResponse[FiscalDocumentSummary])
async def list_fiscal_documents(
    search: str | None = Query(None),
    issuer: str | None = Query(None),
    type: int | None = Query(None),  # noqa: A002 — the contract's parameter name
    document_status: DocumentStatus | None = Query(None, alias='status'),
    date_from: LocalDateTime | None = Query(None),
    date_to: LocalDateTime | None = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    _: CurrentUser = Depends(_READ),
    db: AsyncSession = Depends(get_db),
) -> ListResponse[FiscalDocumentSummary]:
    """Newest first. `search` takes a series and folio (`GR4776`), a folio, a UUID, or part of the
    recipient's RFC or name. `total` is the stamped XML's."""
    items, total = await fiscal_document_service.list_documents(
        db,
        search=search,
        issuer=issuer,
        type=type,
        status=document_status,
        date_from=date_from,
        date_to=date_to,
        skip=skip,
        limit=limit,
    )
    return ListResponse(items=[FiscalDocumentSummary.model_validate(d) for d in items], total=total)


@router.get('/{fiscal_document_id}', response_model=FiscalDocumentResponse)
async def get_fiscal_document(
    fiscal_document_id: int,
    _: CurrentUser = Depends(_READ),
    db: AsyncSession = Depends(get_db),
) -> FiscalDocumentResponse:
    return await _response(db, fiscal_document_id)


@router.get('/{fiscal_document_id}/xml', response_class=Response, responses=_XML_RESPONSE)
async def download_fiscal_document_xml(
    fiscal_document_id: int,
    _: CurrentUser = Depends(_READ),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """The XML exactly as stored, for any version. It is the legally binding document; the PDF
    only represents it (FR-021)."""
    document = await _document_or_404(db, fiscal_document_id)
    if not document.completed:
        raise DomainError(
            ErrorCode.FISCAL_DOCUMENT_NOT_ISSUED, 'Fiscal document has not been issued'
        )
    xml = await fiscal_document_service.get_xml(db, fiscal_document_id)
    if xml is None:
        raise DomainError(
            ErrorCode.FISCAL_DOCUMENT_XML_UNAVAILABLE, 'Stamped XML is missing or unreadable'
        )
    return Response(
        xml.encode('utf-8'),
        media_type='application/xml',
        headers={'Content-Disposition': f'attachment; filename="{_file_name(document, "xml")}"'},
    )


@router.get('/{fiscal_document_id}/pdf', response_class=Response, responses=rendering.PDF_RESPONSE)
async def print_fiscal_document(
    fiscal_document_id: int,
    _: CurrentUser = Depends(_READ),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """The letter-size printed representation of a stamped CFDI 4.0, with its SAT QR code."""
    document = await _document_or_404(db, fiscal_document_id)
    if not document.completed:
        raise DomainError(
            ErrorCode.FISCAL_DOCUMENT_NOT_ISSUED, 'Fiscal document has not been issued'
        )
    if document.version != _CFDI_40:
        raise DomainError(
            ErrorCode.FISCAL_DOCUMENT_VERSION_NOT_PRINTABLE,
            'Only CFDI 4.0 documents can be printed',
            {'version': str(document.version)},
        )
    if not document.stamp_uuid:
        raise DomainError(ErrorCode.FISCAL_DOCUMENT_NOT_STAMPED, 'Fiscal document is not stamped')
    xml = await fiscal_document_service.get_xml(db, fiscal_document_id)
    if xml is None:
        raise DomainError(
            ErrorCode.FISCAL_DOCUMENT_XML_UNAVAILABLE, 'Stamped XML is missing or unreadable'
        )
    try:
        template, context = await print_contexts.fiscal_document_context(db, document, xml)
    except CfdiError:
        raise DomainError(
            ErrorCode.FISCAL_DOCUMENT_XML_UNAVAILABLE, 'Stamped XML is missing or unreadable'
        ) from None
    pdf = await rendering.render_pdf(template, context)
    return rendering.pdf_response(pdf, _file_name(document, 'pdf'))


# ── Invoice editor (#47, spec 027) ────────────────────────────────────────────


async def _response(db: AsyncSession, fiscal_document_id: int) -> FiscalDocumentResponse:
    """The document with the names beside its ids (#370)."""
    document = await _document_or_404(db, fiscal_document_id)
    await fiscal_document_service.attach_names(db, document)
    return FiscalDocumentResponse.model_validate(document)


@router.post('', response_model=FiscalDocumentResponse, status_code=status.HTTP_201_CREATED)
async def create_invoice(
    data: InvoiceCreate,
    current: CurrentUser = Depends(_CREATE),
    db: AsyncSession = Depends(get_db),
) -> FiscalDocumentResponse:
    """An invoice draft for the caller's store, with the current system's defaults."""
    fiscal_document_id = await invoice_service.create_invoice(db, current, data)
    return await _response(db, fiscal_document_id)


@router.post('/{fiscal_document_id}/sales-orders', response_model=FiscalDocumentResponse)
async def add_sales_order(
    fiscal_document_id: int,
    data: InvoiceSalesOrderAdd,
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> FiscalDocumentResponse:
    """The order's invoiceable lines at their remaining quantity; lines already here are kept."""
    document = await _document_or_404(db, fiscal_document_id)
    await invoice_service.add_sales_order(db, current, document, data.sales_order)
    return await _response(db, fiscal_document_id)


@router.post('/{fiscal_document_id}/lines', response_model=FiscalDocumentResponse)
async def add_invoice_line(
    fiscal_document_id: int,
    data: InvoiceLineAdd,
    current: CurrentUser = Depends(_STANDALONE),
    db: AsyncSession = Depends(get_db),
) -> FiscalDocumentResponse:
    """A product by hand at quantity 1 and the customer's price-list price."""
    document = await _document_or_404(db, fiscal_document_id)
    await invoice_service.add_manual_line(db, current, document, data.product)
    return await _response(db, fiscal_document_id)


@router.put('/{fiscal_document_id}/lines/{line_id}', response_model=FiscalDocumentResponse)
async def update_invoice_line(
    fiscal_document_id: int,
    line_id: int,
    data: InvoiceLineUpdate,
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> FiscalDocumentResponse:
    document = await _document_or_404(db, fiscal_document_id)
    await invoice_service.update_line(db, current, document, line_id, data)
    return await _response(db, fiscal_document_id)


@router.delete('/{fiscal_document_id}/lines/{line_id}', response_model=FiscalDocumentResponse)
async def remove_invoice_line(
    fiscal_document_id: int,
    line_id: int,
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> FiscalDocumentResponse:
    document = await _document_or_404(db, fiscal_document_id)
    await invoice_service.remove_line(db, current, document, line_id)
    return await _response(db, fiscal_document_id)


@router.post('/{fiscal_document_id}/confirm', response_model=FiscalDocumentResponse)
async def confirm_invoice(
    fiscal_document_id: int,
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> FiscalDocumentResponse:
    """Assign the serial, build and seal the CFDI 4.0 with the issuer's CSD. The invoice is left
    sealed, ready to stamp; no PAC is contacted."""
    document = await _document_or_404(db, fiscal_document_id)
    await invoice_service.confirm(db, current, document)
    return await _response(db, fiscal_document_id)


@router.put('/{fiscal_document_id}', response_model=FiscalDocumentResponse)
async def update_invoice(
    fiscal_document_id: int,
    data: InvoiceUpdate,
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> FiscalDocumentResponse:
    """The draft's header; only the fields sent change. Moving it to another store also needs
    Update on IssuedLocationId (103), legacy's separate privilege for it."""
    if 'facility' in data.model_fields_set and not current.administrator:
        grant = ((SystemObject.ISSUED_LOCATION_ID, AccessRight.UPDATE),)
        if not await has_any_privilege(db, current.user_id, grant):
            raise forbidden(grant)
    document = await _document_or_404(db, fiscal_document_id)
    await invoice_service.update_header(db, current, document, data)
    return await _response(db, fiscal_document_id)


@router.post('/{fiscal_document_id}/relations', response_model=FiscalDocumentResponse)
async def add_invoice_relation(
    fiscal_document_id: int,
    data: InvoiceRelationAdd,
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> FiscalDocumentResponse:
    """Relate a stamped document of the same issuer and recipient: 04 substitutes a cancelled
    invoice, 07 applies an advance."""
    document = await _document_or_404(db, fiscal_document_id)
    await invoice_service.add_relation(db, current, document, data)
    return await _response(db, fiscal_document_id)


@router.delete(
    '/{fiscal_document_id}/relations/{relation_id}', response_model=FiscalDocumentResponse
)
async def remove_invoice_relation(
    fiscal_document_id: int,
    relation_id: int,
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> FiscalDocumentResponse:
    document = await _document_or_404(db, fiscal_document_id)
    await invoice_service.remove_relation(db, current, document, relation_id)
    return await _response(db, fiscal_document_id)


@router.post('/{fiscal_document_id}/reopen', response_model=FiscalDocumentResponse)
async def reopen_invoice(
    fiscal_document_id: int,
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> FiscalDocumentResponse:
    """A sealed, unstamped invoice back to draft. It keeps its serial; the sealed XML is
    discarded and the next confirm seals it again."""
    document = await _document_or_404(db, fiscal_document_id)
    await invoice_service.reopen(db, current, document)
    return await _response(db, fiscal_document_id)


# ── Stamping (spec 039) ───────────────────────────────────────────────────────


@router.post('/{fiscal_document_id}/stamp', response_model=FiscalDocumentResponse)
async def stamp_fiscal_document(
    fiscal_document_id: int,
    current: CurrentUser = Depends(_UPDATE),
    provider: PacProvider | None = Depends(get_pac_provider),
    db: AsyncSession = Depends(get_db),
) -> FiscalDocumentResponse:
    """Send a sealed CFDI to the PAC and store its stamp: the document is issued. A stamped one
    is returned unchanged; after a timeout it stays stamping until a refresh resolves it."""
    provider = require_provider(provider)
    await _document_or_404(db, fiscal_document_id)
    await fiscal_stamping.stamp(db, fiscal_document_id, provider, current.employee_id)
    return await _response(db, fiscal_document_id)


@router.post('/{fiscal_document_id}/cancel', response_model=FiscalDocumentResponse)
async def cancel_fiscal_document(
    fiscal_document_id: int,
    data: FiscalDocumentCancelRequest,
    current: CurrentUser = Depends(_UPDATE),
    provider: PacProvider | None = Depends(get_pac_provider),
    db: AsyncSession = Depends(get_db),
) -> FiscalDocumentResponse:
    """Ask SAT, through the PAC, to cancel an issued CFDI: it is cancelled at once, or left
    cancellation pending while the receiver answers. After a timeout a refresh resolves it."""
    provider = require_provider(provider)
    await _document_or_404(db, fiscal_document_id)
    await fiscal_stamping.cancel(
        db, fiscal_document_id, data.reason, data.substitution, provider, current.employee_id
    )
    return await _response(db, fiscal_document_id)


@router.post('/{fiscal_document_id}/refresh', response_model=FiscalDocumentResponse)
async def refresh_fiscal_document(
    fiscal_document_id: int,
    current: CurrentUser = Depends(_UPDATE),
    provider: PacProvider | None = Depends(get_pac_provider),
    db: AsyncSession = Depends(get_db),
) -> FiscalDocumentResponse:
    """Ask the PAC what became of a stamp or a cancellation in process, and apply its answer:
    the document is returned resolved, or unchanged while it is still in process."""
    provider = require_provider(provider)
    await _document_or_404(db, fiscal_document_id)
    await fiscal_stamping.refresh(db, fiscal_document_id, provider, current.employee_id)
    return await _response(db, fiscal_document_id)


# ── Payment receipts (#53, spec 028) ──────────────────────────────────────────


@router.post(
    '/payment-receipts', response_model=FiscalDocumentResponse, status_code=status.HTTP_201_CREATED
)
async def create_payment_receipt(
    data: PaymentReceiptCreate,
    current: CurrentUser = Depends(_CREATE),
    db: AsyncSession = Depends(get_db),
) -> FiscalDocumentResponse:
    """A payment receipt (Pagos 2.0) draft. From a customer payment it copies the payment and
    proposes the PPD invoices that payment settled."""
    fiscal_document_id = await invoice_service.create_payment_receipt(db, current, data)
    return await _response(db, fiscal_document_id)


@router.post('/{fiscal_document_id}/paid-invoices', response_model=FiscalDocumentResponse)
async def add_paid_invoice(
    fiscal_document_id: int,
    data: PaidInvoiceAdd,
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> FiscalDocumentResponse:
    """A stamped PPD invoice this receipt pays. Its installment and balance are computed."""
    document = await _document_or_404(db, fiscal_document_id)
    await invoice_service.add_paid_invoice(db, current, document, data)
    return await _response(db, fiscal_document_id)


@router.put(
    '/{fiscal_document_id}/paid-invoices/{relation_id}', response_model=FiscalDocumentResponse
)
async def update_paid_invoice(
    fiscal_document_id: int,
    relation_id: int,
    data: PaidInvoiceUpdate,
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> FiscalDocumentResponse:
    document = await _document_or_404(db, fiscal_document_id)
    await invoice_service.update_paid_invoice(db, current, document, relation_id, data)
    return await _response(db, fiscal_document_id)


@router.delete(
    '/{fiscal_document_id}/paid-invoices/{relation_id}', response_model=FiscalDocumentResponse
)
async def remove_paid_invoice(
    fiscal_document_id: int,
    relation_id: int,
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> FiscalDocumentResponse:
    document = await _document_or_404(db, fiscal_document_id)
    await invoice_service.remove_paid_invoice(db, current, document, relation_id)
    return await _response(db, fiscal_document_id)


# ── Credit notes (#55, spec 028) ──────────────────────────────────────────────


@router.post(
    '/credit-notes', response_model=FiscalDocumentResponse, status_code=status.HTTP_201_CREATED
)
async def create_credit_note(
    data: CreditNoteCreate,
    current: CurrentUser = Depends(_CREATE),
    db: AsyncSession = Depends(get_db),
) -> FiscalDocumentResponse:
    """A credit note (egreso) draft for one stamped invoice, related with type 01."""
    fiscal_document_id = await invoice_service.create_credit_note(db, current, data)
    return await _response(db, fiscal_document_id)


@router.post('/{fiscal_document_id}/invoice-lines', response_model=FiscalDocumentResponse)
async def copy_invoice_line(
    fiscal_document_id: int,
    data: InvoiceLineCopy,
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> FiscalDocumentResponse:
    """A line of the credit note's invoice, at its quantity or a smaller one."""
    document = await _document_or_404(db, fiscal_document_id)
    await invoice_service.add_invoice_line(db, current, document, data)
    return await _response(db, fiscal_document_id)


# ── Email (#50, spec 028) ─────────────────────────────────────────────────────


@router.post('/{fiscal_document_id}/email', response_model=FiscalEmailResponse)
async def email_fiscal_document(
    fiscal_document_id: int,
    data: FiscalEmailRequest,
    current: CurrentUser = Depends(_READ),
    mailer: mail.Mailer | None = Depends(mail.get_mailer),
    db: AsyncSession = Depends(get_db),
) -> FiscalEmailResponse:
    """Send a stamped CFDI 4.0's PDF and XML to 1–10 addresses, and record the send."""
    if mailer is None:
        raise DomainError(ErrorCode.EMAIL_NOT_CONFIGURED, 'Email is not configured')
    document = await _document_or_404(db, fiscal_document_id)
    sent_at = await fiscal_email.email_document(
        db, document, data.to, mailer=mailer, current=current
    )
    return FiscalEmailResponse(recipients=data.to, sent_at=sent_at)
