"""Accounts receivable and accounts payable: one design seen from two sides (spec 033).

A customer's credit orders and a supplier's purchase orders are the same thing to these views: open
documents with a balance and a due date. The aging, the party's figures and the statement are
written once here, and each side supplies its own documents, credit and party data.
"""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.clock import local_now
from app.core.errors import not_found
from app.enums import CurrencyCode, FiscalDocumentType, SourceType
from app.models.core import Employee, Facility
from app.models.customer import Customer
from app.models.fiscal import FiscalDocument, FiscalDocumentDetail
from app.models.sales import CustomerPayment, SalesOrder, SalesOrderDetail, SalesOrderPayment
from app.models.supplier import Supplier, SupplierPayment
from app.services import (
    customer_payment_service,
    fiscal_document_service,
    fk_expansion,
    sales_order_service,
    supplier_payment_service,
    totals,
)

BUCKETS = ('current', '1-30', '31-60', '61-90', '90+')
_RATIO = Decimal('0.0001')


@dataclass(frozen=True)
class Document:
    """An open document on either side, in the shape the drill-down shows (data-model.md)."""

    id: int
    party: int
    serial: int | None
    date: datetime
    due_date: datetime | None
    facility: int | None
    facility_code: str | None
    salesperson: int | None
    #: `{'id': …, 'label': …}` for each invoice or receipt.
    linked: tuple[dict[str, Any], ...]
    currency: CurrencyCode
    exchange_rate: Decimal
    total: Decimal
    deductions: Decimal
    applied: Decimal
    balance: Decimal


# ── Aging and figures (pure) ──────────────────────────────────────────────────


def days_past_due(due: datetime | None, today: date) -> int:
    """Local days since the due date; 0 with no due date or one of today or later."""
    if due is None:
        return 0
    return max((today - due.date()).days, 0)


def bucket(days: int) -> str:
    if days <= 0:
        return 'current'
    if days <= 30:
        return '1-30'
    if days <= 60:
        return '31-60'
    if days <= 90:
        return '61-90'
    return '90+'


def po_due_date(first_receipt: datetime | None, credit_days: int | None) -> datetime | None:
    """A PO is due its first confirmed receipt plus the supplier's credit days; with no receipt
    it isn't due yet (FR-006, research R6)."""
    if first_receipt is None:
        return None
    return first_receipt + timedelta(days=credit_days or 0)


def summarize(
    documents: Sequence[Document],
    *,
    today: date,
    credit: Decimal,
    credit_limit: Decimal | None,
    owed_company: Decimal,
) -> dict[str, Any]:
    """A party's figures from its open documents in scope (FR-014, FR-015).

    Owed is in base currency at each document's rate, as the credit check sums it. Each document
    lands in exactly one bucket, so the buckets add up to owed. Utilization and available credit
    read `owed_company`, what the party owes across every facility, so a user scoped to one
    facility sees the same limit picture as everyone else; with no limit they stay blank.
    """
    buckets = dict.fromkeys(BUCKETS, Decimal(0))
    for document in documents:
        base = document.balance * document.exchange_rate
        buckets[bucket(days_past_due(document.due_date, today))] += base
    buckets = {name: value.quantize(totals.CENTS) for name, value in buckets.items()}
    owed = sum(buckets.values(), Decimal(0))
    limited = credit_limit is not None and credit_limit > 0
    return {
        'owed': owed,
        'overdue': owed - buckets['current'],
        'buckets': buckets,
        'oldest': min((document.date for document in documents), default=None),
        'credit': credit,
        'net': owed - credit,
        'owed_company': owed_company,
        'utilization': (owed_company / credit_limit).quantize(_RATIO) if limited else None,
        'available_credit': credit_limit - owed_company if limited else None,
    }


# ── Sides ─────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Party:
    id: int
    name: str
    credit_limit: Decimal | None
    credit_days: int | None
    sales_agent: int | None = None
    sales_agent_name: str | None = None


@dataclass(frozen=True)
class Side:
    """What one side supplies to the shared views: its open documents in a facility scope (None for
    all), its parties' credit, and its parties. Documents and credit take an `as_of` month-end,
    which only the customer side reads (#388)."""

    party_label: str
    source: SourceType
    documents: Callable[..., Awaitable[list[Document]]]
    credit: Callable[..., Awaitable[dict[int, Decimal]]]
    parties: Callable[[AsyncSession, Sequence[int]], Awaitable[dict[int, Party]]]
    #: The party's payments received since a date, for the statement (FR-023).
    recent_payments: Callable[[AsyncSession, int, datetime], Awaitable[list[dict[str, Any]]]]
    #: The statement's wording: "Cliente" or "Proveedor", "Facturas" or "Recepciones".
    statement_party: str
    statement_linked: str


async def _facility_codes(db: AsyncSession, ids: set[int]) -> dict[int, str]:
    if not ids:
        return {}
    rows = await db.execute(
        select(Facility.facility_id, Facility.code).where(Facility.facility_id.in_(ids))
    )
    return dict(rows.all())


async def _invoices_by_order(db: AsyncSession, order_ids: Sequence[int]) -> dict[int, list[dict]]:
    """The live invoices carrying each order's lines, as batch and serial (FR-017)."""
    if not order_ids:
        return {}
    invoice = aliased(FiscalDocument)
    rows = await db.execute(
        select(
            SalesOrderDetail.sales_order, invoice.fiscal_document_id, invoice.batch, invoice.serial
        )
        .join(
            FiscalDocumentDetail,
            FiscalDocumentDetail.order_detail == SalesOrderDetail.sales_order_detail_id,
        )
        .join(invoice, invoice.fiscal_document_id == FiscalDocumentDetail.document)
        .where(
            SalesOrderDetail.sales_order.in_(order_ids),
            invoice.type == FiscalDocumentType.INVOICE,
            fiscal_document_service.live(invoice),
        )
        .distinct()
        .order_by(invoice.fiscal_document_id)
    )
    linked: dict[int, list[dict]] = {}
    for order_id, invoice_id, batch, serial in rows.all():
        label = f'{batch or ""}{serial if serial is not None else ""}'
        linked.setdefault(order_id, []).append({'id': invoice_id, 'label': label})
    return linked


async def _customer_documents(
    db: AsyncSession, *, facility: int | None, party: int | None = None, as_of: date | None = None
) -> list[Document]:
    """Open credit orders (FR-007), from the one selector the credit check also reads; at a past
    month-end, those its snapshot stores."""
    if as_of is not None:
        return await _customer_documents_at(db, as_of, facility=facility, party=party)
    orders = await sales_order_service.open_credit_orders(db, customer=party, facility=facility)
    linked = await _invoices_by_order(db, [order.sales_order_id for order, _ in orders])
    codes = await _facility_codes(db, {order.facility for order, _ in orders})
    return [
        Document(
            id=order.sales_order_id,
            party=order.customer,
            serial=order.serial,
            date=order.date,
            due_date=order.due_date,
            facility=order.facility,
            facility_code=codes.get(order.facility),
            salesperson=order.salesperson,
            linked=tuple(linked.get(order.sales_order_id, [])),
            currency=CurrencyCode(order.currency),
            exchange_rate=order.exchange_rate,
            total=balance.total,
            deductions=balance.refunded + balance.credited,
            applied=balance.applied,
            balance=balance.balance,
        )
        for order, balance in orders
    ]


async def _customer_documents_at(
    db: AsyncSession, day: date, *, facility: int | None, party: int | None
) -> list[Document]:
    """The open credit orders stored for month-end `day`, read as the analytics receivable reads
    them (spec 038, research R8), so the balances equal `POST /analytics/query`'s (#388).

    A month-end stores each order's balance, not how it got there: `total` is the balance, and
    `deductions` and `applied` are 0. The summary reads only the balance, dates and due date.
    """
    from app.services.analytics import balances  # it imports this module

    found = (await balances.receivables_at(db, [day], facility))[day]
    if party is not None:
        found = [order for order in found if order.party == party]
    ids = [order.id for order in found]
    orders: dict[int, Any] = {}
    if ids:
        rows = await db.execute(
            select(
                SalesOrder.sales_order_id, SalesOrder.serial, SalesOrder.date, SalesOrder.currency
            ).where(SalesOrder.sales_order_id.in_(ids))
        )
        orders = {row.sales_order_id: row for row in rows.all()}
    codes = await _facility_codes(db, {order.facility for order in found if order.facility})
    zero = Decimal('0.00')
    return [
        Document(
            id=order.id,
            party=order.party,
            serial=orders[order.id].serial,
            date=orders[order.id].date,
            due_date=order.due_date,
            facility=order.facility,
            facility_code=codes.get(order.facility),
            salesperson=order.salesperson,
            linked=(),
            currency=CurrencyCode(orders[order.id].currency),
            exchange_rate=order.exchange_rate,
            total=order.balance,
            deductions=zero,
            applied=zero,
            balance=order.balance,
        )
        for order in found
    ]


async def _customer_credit(
    db: AsyncSession, customer_ids: Sequence[int], as_of: date | None = None
) -> dict[int, Decimal]:
    """Each customer's payments' amounts left to apply, change counted as used (FR-005a); at the
    end of `as_of` when given (#388)."""
    credit: dict[int, Decimal] = {}
    at = None if as_of is None else datetime.combine(as_of, time(23, 59, 59))
    payments = await customer_payment_service.payments_with_credit(
        db, customers=customer_ids, as_of=at
    )
    for payment in payments:
        credit[payment.customer] = credit.get(payment.customer, Decimal(0)) + payment.unapplied
    return {customer: amount.quantize(totals.CENTS) for customer, amount in credit.items()}


async def _customer_parties(db: AsyncSession, customer_ids: Sequence[int]) -> dict[int, Party]:
    if not customer_ids:
        return {}
    rows = await db.execute(
        select(Customer, Employee.first_name, Employee.last_name)
        .outerjoin(Employee, Employee.employee_id == Customer.salesperson)
        .where(Customer.customer_id.in_(list(customer_ids)))
    )
    return {
        customer.customer_id: Party(
            id=customer.customer_id,
            name=customer.name,
            credit_limit=customer.credit_limit,
            credit_days=customer.credit_days,
            sales_agent=customer.salesperson,
            sales_agent_name=f'{first} {last}'.strip() if first is not None else None,
        )
        for customer, first, last in rows.all()
    }


async def _customer_recent_payments(
    db: AsyncSession, customer_id: int, since: datetime
) -> list[dict[str, Any]]:
    payments = list(
        (
            await db.execute(
                select(CustomerPayment)
                .where(CustomerPayment.customer == customer_id, CustomerPayment.date >= since)
                .order_by(CustomerPayment.date, CustomerPayment.customer_payment_id)
            )
        )
        .scalars()
        .all()
    )
    await customer_payment_service.attach_summary_unapplied(db, payments)
    ids = [payment.customer_payment_id for payment in payments]
    applied = dict(
        (
            await db.execute(
                select(SalesOrderPayment.customer_payment, func.sum(SalesOrderPayment.amount))
                .where(
                    SalesOrderPayment.customer_payment.in_(ids),
                    SalesOrderPayment.cancelled.is_(False),
                )
                .group_by(SalesOrderPayment.customer_payment)
            )
        ).all()
    )
    # Applied is what went to orders; change handed back is neither applied nor left to apply.
    return [
        {
            'id': payment.customer_payment_id,
            'serial': payment.serial,
            'date': payment.date,
            'method': payment.method,
            'amount': payment.amount,
            'applied': applied.get(payment.customer_payment_id, Decimal(0)),
            'unapplied': payment.unapplied,
        }
        for payment in payments
    ]


CUSTOMERS = Side(
    party_label='Customer',
    source=SourceType.CUSTOMER,
    documents=_customer_documents,
    credit=_customer_credit,
    parties=_customer_parties,
    recent_payments=_customer_recent_payments,
    statement_party='Cliente',
    statement_linked='Facturas',
)


async def _supplier_documents(
    db: AsyncSession, *, facility: int | None, party: int | None = None, as_of: None = None
) -> list[Document]:
    """Open POs (FR-008). POs have no facility, so the supplier side is company-wide (FR-019).
    Payables exist only now: no `as_of`."""
    rows = await supplier_payment_service.open_purchase_orders(db, supplier=party)
    suppliers = {row['order'].supplier for row in rows}
    credit_days: dict[int, int] = {}
    if suppliers:
        query = select(Supplier.supplier_id, Supplier.credit_days).where(
            Supplier.supplier_id.in_(suppliers)
        )
        credit_days = dict((await db.execute(query)).all())
    return [
        Document(
            id=row['order'].purchase_order_id,
            party=row['order'].supplier,
            serial=None,
            date=row['order'].modification_time,
            due_date=po_due_date(row['first_receipt'], credit_days.get(row['order'].supplier)),
            facility=None,
            facility_code=None,
            salesperson=None,
            linked=tuple({'id': r['id'], 'label': r['label']} for r in row['receipts']),
            currency=CurrencyCode.MXN,
            exchange_rate=Decimal(1),
            total=row['total'],
            # Supplier returns aren't modelled; they'd come off here, as refunds do on orders.
            deductions=Decimal('0.00'),
            applied=row['applied'],
            balance=row['balance'],
        )
        for row in rows
    ]


async def _supplier_credit(
    db: AsyncSession, supplier_ids: Sequence[int], as_of: None = None
) -> dict[int, Decimal]:
    credit = await supplier_payment_service.credit_by_supplier(db, supplier_ids)
    return {supplier: amount.quantize(totals.CENTS) for supplier, amount in credit.items()}


async def _supplier_parties(db: AsyncSession, supplier_ids: Sequence[int]) -> dict[int, Party]:
    if not supplier_ids:
        return {}
    rows = await db.execute(select(Supplier).where(Supplier.supplier_id.in_(list(supplier_ids))))
    return {
        supplier.supplier_id: Party(
            id=supplier.supplier_id,
            name=supplier.name,
            credit_limit=supplier.credit_limit,
            credit_days=supplier.credit_days,
        )
        for supplier in rows.scalars()
    }


async def _supplier_recent_payments(
    db: AsyncSession, supplier_id: int, since: datetime
) -> list[dict[str, Any]]:
    payments = list(
        (
            await db.execute(
                select(SupplierPayment)
                .where(
                    SupplierPayment.supplier == supplier_id,
                    SupplierPayment.cancelled.is_(False),
                    SupplierPayment.date >= since,
                )
                .order_by(SupplierPayment.date, SupplierPayment.supplier_payment_id)
            )
        )
        .scalars()
        .all()
    )
    applied = await supplier_payment_service.payment_applied(
        db, [payment.supplier_payment_id for payment in payments]
    )
    rows = []
    for payment in payments:
        used = applied.get(payment.supplier_payment_id, Decimal(0))
        rows.append(
            {
                'id': payment.supplier_payment_id,
                'serial': payment.serial,
                'date': payment.date,
                'method': payment.method,
                'amount': payment.amount,
                'applied': used,
                'unapplied': supplier_payment_service.payment_credit(payment, used),
            }
        )
    return rows


SUPPLIERS = Side(
    party_label='Supplier',
    source=SourceType.SUPPLIER,
    documents=_supplier_documents,
    credit=_supplier_credit,
    parties=_supplier_parties,
    recent_payments=_supplier_recent_payments,
    statement_party='Proveedor',
    statement_linked='Recepciones',
)


# ── Views ─────────────────────────────────────────────────────────────────────


def _owed_by_party(documents: Sequence[Document]) -> dict[int, Decimal]:
    owed: dict[int, Decimal] = {}
    for document in documents:
        owed[document.party] = owed.get(document.party, Decimal(0)) + (
            document.balance * document.exchange_rate
        )
    return {party: amount.quantize(totals.CENTS) for party, amount in owed.items()}


def _party_row(party: Party, figures: dict[str, Any]) -> dict[str, Any]:
    return {
        'party': party.id,
        'name': party.name,
        'sales_agent': party.sales_agent,
        'sales_agent_name': party.sales_agent_name,
        'credit_limit': party.credit_limit,
        'credit_days': party.credit_days,
        **figures,
    }


async def _rows(
    db: AsyncSession,
    side: Side,
    documents: Sequence[Document],
    *,
    scoped: bool,
    parties: Sequence[int] = (),
    as_of: date | None = None,
) -> dict[int, dict[str, Any]]:
    """Each party's summary row from its documents in scope; `parties` get a row even with none.
    With `as_of`, the documents are that month-end's, aged and credited at its end (#388).

    Utilization reads what the party owes across every facility (FR-015), so a scoped view loads the
    parties' documents once more without the facility filter.
    """
    by_party: dict[int, list[Document]] = {party: [] for party in parties}
    for document in documents:
        by_party.setdefault(document.party, []).append(document)
    ids = list(by_party)
    owed_company = _owed_by_party(documents)
    if scoped and ids:
        everywhere = await side.documents(
            db, facility=None, party=ids[0] if len(ids) == 1 else None, as_of=as_of
        )
        owed_company = _owed_by_party(everywhere)
    found = await side.parties(db, ids)
    credit = await side.credit(db, ids, as_of)
    today = as_of or local_now().date()
    return {
        party_id: _party_row(
            found[party_id],
            summarize(
                party_documents,
                today=today,
                credit=credit.get(party_id, Decimal(0)),
                credit_limit=found[party_id].credit_limit,
                owed_company=owed_company.get(party_id, Decimal(0)),
            ),
        )
        for party_id, party_documents in by_party.items()
        if party_id in found
    }


_SORTS: dict[str, tuple[Callable[[dict], Any], bool]] = {
    'owed': (lambda row: row['owed'], True),
    'overdue': (lambda row: row['overdue'], True),
    'oldest': (lambda row: row['oldest'] or datetime.max, False),
}


async def summary(
    db: AsyncSession,
    side: Side,
    *,
    facility: int | None,
    party: int | None = None,
    overdue: bool = False,
    sales_agent: int | None = None,
    sort: str = 'owed',
    skip: int = 0,
    limit: int = 50,
    as_of: date | None = None,
) -> dict[str, Any]:
    """One row per party with an open document in scope (FR-014, FR-016), and the column totals.
    `as_of` is a stored month-end to read instead of now (#388)."""
    documents = await side.documents(db, facility=facility, party=party, as_of=as_of)
    rows = list(
        (await _rows(db, side, documents, scoped=facility is not None, as_of=as_of)).values()
    )
    if overdue:
        rows = [row for row in rows if row['overdue'] > 0]
    if sales_agent is not None:
        rows = [row for row in rows if row['sales_agent'] == sales_agent]
    key, descending = _SORTS[sort]
    rows.sort(key=lambda row: row['party'])
    rows.sort(key=key, reverse=descending)
    buckets = dict.fromkeys(BUCKETS, Decimal(0))
    for row in rows:
        for name, value in row['buckets'].items():
            buckets[name] += value
    return {
        'items': rows[skip : skip + limit],
        'total': len(rows),
        'totals': {
            'owed': sum((row['owed'] for row in rows), Decimal(0)),
            'overdue': sum((row['overdue'] for row in rows), Decimal(0)),
            'buckets': buckets,
        },
    }


def _document_row(
    document: Document, today: date, salesperson_name: str | None = None
) -> dict[str, Any]:
    days = days_past_due(document.due_date, today)
    return {
        'id': document.id,
        'serial': document.serial,
        'date': document.date,
        'due_date': document.due_date,
        'days_past_due': days,
        'bucket': bucket(days),
        'facility': document.facility,
        'facility_code': document.facility_code,
        'salesperson': document.salesperson,
        'salesperson_name': salesperson_name,
        'linked': list(document.linked),
        'currency': document.currency,
        'exchange_rate': document.exchange_rate,
        'total': document.total,
        'deductions': document.deductions,
        'applied': document.applied,
        'balance': document.balance,
    }


async def detail(
    db: AsyncSession, side: Side, party_id: int, *, facility: int | None, as_of: date | None = None
) -> dict[str, Any]:
    """A party's summary and open documents in scope, oldest due first, those without a due date
    last (FR-017). 404 when the party doesn't exist; a zero summary when nothing is open. `as_of`
    is a stored month-end to read instead of now (#388)."""
    documents = await side.documents(db, facility=facility, party=party_id, as_of=as_of)
    rows = await _rows(
        db, side, documents, scoped=facility is not None, parties=[party_id], as_of=as_of
    )
    if party_id not in rows:
        raise not_found(side.party_label.lower(), party_id)
    today = as_of or local_now().date()
    documents = sorted(
        documents, key=lambda d: (d.due_date is None, d.due_date or datetime.min, d.id)
    )
    return {
        'summary': rows[party_id],
        'documents': await _document_rows(db, documents, today),
    }


async def _document_rows(
    db: AsyncSession, documents: Sequence[Document], today: date
) -> list[dict[str, Any]]:
    """The drill-down's rows, each salesperson named as `sales_agent_name` names the customer's
    agent, in one query (#363). No query when no document has a salesperson, as on a supplier."""
    salespeople = await fk_expansion.batch_fetch(
        db, Employee, Employee.employee_id, (document.salesperson for document in documents)
    )
    return [
        _document_row(
            document, today, fk_expansion.employee_name(salespeople.get(document.salesperson))
        )
        for document in documents
    ]
