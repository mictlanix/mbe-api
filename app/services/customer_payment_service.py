"""Customer payments and their application to orders.

A payment exists independently of any order: it is money received, and applying it is a separate,
reversible act. Applications are never deleted — reversing one flips `cancelled` and writes an
incidence entry naming who, when and why (FR-045, FR-045a), which is what SC-009 checks.

The paid flag is derived state kept in sync here: set when non-cancelled applications cover the
order's total, cleared when they no longer do (FR-044). Nothing else in the codebase writes it.
"""

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.clock import local_now
from app.core.config import settings
from app.core.constants import SYSTEM_EMPLOYEE_ID
from app.core.deps import CurrentUser
from app.core.error_codes import ErrorCode
from app.core.errors import DomainError, not_found
from app.enums import CurrencyCode, FiscalDocumentType, SourceType
from app.models.core import CashSession, Employee, Facility
from app.models.customer import Customer
from app.models.fiscal import FiscalDocument, FiscalDocumentDetail, FiscalDocumentRelation
from app.models.incidence import Incidence
from app.models.sales import (
    CustomerPayment,
    CustomerRefund,
    SalesOrder,
    SalesOrderDetail,
    SalesOrderPayment,
)
from app.schemas.customer_payment import ApplicationCreate, CustomerPaymentCreate
from app.services import (
    cash_session_service,
    documents,
    fiscal_document_service,
    fk_expansion,
    incidences,
    sales_order_service,
    totals,
)
from app.services import inventory_documents as inv

#: The first year whose orders the stale-flag correction gives a zero time (spec 033, FR-012).
STALE_ZERO_TIME_FROM = 2026
STALE_FLAG_REASON = 'Paid flag corrected: balance is settled (spec 033)'
#: How a rejection's incidence begins. A reversed application keys to the same payment, so this is
#: what tells the two apart when rejections are read back (#310).
REJECTION_PREFIX = 'Rejected payment '

# ── Decision rules (pure) ─────────────────────────────────────────────────────


def assert_order_payable(order: object) -> None:
    """Only a completed, uncancelled order can be paid (FR-042).

    This is what makes `paid` imply "completed and uncancelled" everywhere else, and why the
    refund path needs no cancellation check of its own.
    """
    if getattr(order, 'cancelled', False):
        raise DomainError(ErrorCode.PAYMENT_ORDER_CANCELLED, 'A cancelled order cannot be paid')
    if not getattr(order, 'completed', False):
        raise DomainError(
            ErrorCode.PAYMENT_ORDER_NOT_COMPLETED,
            'Only a completed order can be paid; confirm it first',
        )


def assert_same_currency(payment_currency: CurrencyCode, order_currency: CurrencyCode) -> None:
    """FR-043 — refuse rather than silently convert."""
    if payment_currency != order_currency:
        raise DomainError(
            ErrorCode.PAYMENT_CURRENCY_MISMATCH,
            'Payment currency does not match the order currency',
            {'payment_currency': payment_currency, 'order_currency': order_currency},
        )


def assert_within_unapplied(amount: Decimal, unapplied: Decimal) -> None:
    if amount > unapplied:
        raise DomainError(
            ErrorCode.PAYMENT_EXCEEDS_UNAPPLIED,
            f'Amount {amount} exceeds the unapplied balance of {unapplied}',
            {'amount': amount, 'unapplied': unapplied},
        )


def assert_same_customer(payment_customer: int, order_customer: int) -> None:
    if payment_customer != order_customer:
        raise DomainError(
            ErrorCode.PAYMENT_CUSTOMER_MISMATCH,
            'Payment belongs to a different customer than the order',
            {'payment_customer_id': payment_customer, 'order_customer_id': order_customer},
        )


def assert_within_balance(amount: Decimal, balance: Decimal) -> None:
    """An application can't take an order below zero (spec 033, FR-021). Change handed back
    isn't money the order receives, so only the amount counts here."""
    if amount > balance:
        raise DomainError(
            ErrorCode.PAYMENT_EXCEEDS_ORDER_BALANCE,
            f'Amount {amount} exceeds the order balance of {balance}',
            {'amount': amount, 'balance': balance},
        )


def assert_not_settled(order: object, balance: Decimal) -> None:
    """Nothing is owed on an order flagged paid, whatever it computes, nor on one with 0.01 or
    less left (spec 033, FR-021): a legacy paid order isn't reopened by an application."""
    if order.paid or balance <= totals.SETTLED:
        raise DomainError(ErrorCode.PAYMENT_ORDER_SETTLED, 'Sales order is already settled')


def settle(order: object, balance: Decimal) -> None:
    """Flag an unpaid order paid once its balance is 0.01 or less (spec 033, FR-011).

    Called after anything that lowers a balance: an application, a refund's completion, a credit
    note's confirmation. It never clears `paid`, and it leaves an order already flagged paid alone:
    a refund on a legacy paid order settles nothing new (FR-065a), so it mustn't gain a zero time.

    The moment the balance reached zero dates the order's commission month (spec 025 FR-008a), as
    the current system's `PaymentsController` stamps it in every payment path. Never cleared: a
    reversal does not move the month an order was first settled in. `0001-01-01` is a legacy
    sentinel for "unset".
    """
    if order.paid or balance > totals.SETTLED:
        return
    order.paid = True
    if order.balance_zeroed_time is None or order.balance_zeroed_time.year < 1900:
        order.balance_zeroed_time = local_now()


def reopen(order: object, before: Decimal, after: Decimal) -> None:
    """Clear `paid` when an event takes the balance from 0.01 or less to above it (spec 033, FR-011,
    clarification Q2).

    Called after anything that raises a balance: an application's reversal, a credit note going back
    to draft. A paid order that already owed before the event stays paid, so a legacy paid order
    never reopens. The zero time stays: it dates the first settlement.
    """
    if before <= totals.SETTLED < after:
        order.paid = False


def stale_zero_time(order_date: datetime, events: Sequence[datetime]) -> datetime | None:
    """The zero time the stale-flag correction gives an order: when its balance reached zero, its
    latest application, refund or credit note (spec 033, FR-012).

    Only from 2026 on: the zero time dates an order's commission month (spec 025), and the audit's
    decision 4 keeps earlier orders out of commissions.
    """
    if order_date.year < STALE_ZERO_TIME_FROM or not events:
        return None
    return max(events)


def is_barcode_or_id(term: str) -> bool:
    return term.isdigit()


# ── Payments ──────────────────────────────────────────────────────────────────


async def unapplied_amount(db: AsyncSession, customer_payment_id: int) -> Decimal:
    """The payment's amount less every non-cancelled application and the change it handed back.
    Never stored.

    Change is money the payment returned to the customer, so it can't be applied again. The
    payment's ticket and the current system's `Balance` subtract it too, and so does the customer's
    credit (spec 033, FR-005a): payment 300789 in mbe_dev is 600, 530 applied, 70 handed back, 0.
    """
    payment = await db.get(CustomerPayment, customer_payment_id)
    if payment is None:
        return Decimal(0)
    applied = (
        await db.execute(
            select(func.sum(SalesOrderPayment.amount + SalesOrderPayment.amount_change)).where(
                SalesOrderPayment.customer_payment == customer_payment_id,
                SalesOrderPayment.cancelled.is_(False),
            )
        )
    ).scalar_one_or_none() or Decimal(0)
    return payment.amount - applied


async def attach_unapplied(db: AsyncSession, payment: CustomerPayment) -> CustomerPayment:
    payment.__dict__['unapplied'] = await unapplied_amount(db, payment.customer_payment_id)
    return payment


async def attach_summary_unapplied(db: AsyncSession, payments: Sequence[CustomerPayment]) -> None:
    """Unapplied amounts for a whole page in one query.

    `attach_unapplied` re-reads the payment and aggregates per call, which is an N+1 when looped
    over a page. This aggregates every payment on the page at once.
    """
    ids = [p.customer_payment_id for p in payments]
    if not ids:
        return

    rows = (
        await db.execute(
            select(
                SalesOrderPayment.customer_payment,
                func.sum(SalesOrderPayment.amount + SalesOrderPayment.amount_change),
            )
            .where(
                SalesOrderPayment.customer_payment.in_(ids),
                SalesOrderPayment.cancelled.is_(False),
            )
            .group_by(SalesOrderPayment.customer_payment)
        )
    ).all()
    applied = {pid: amount or Decimal(0) for pid, amount in rows}

    for payment in payments:
        payment.__dict__['unapplied'] = payment.amount - applied.get(
            payment.customer_payment_id, Decimal(0)
        )


async def attach_customer_names(db: AsyncSession, payments: Sequence[CustomerPayment]) -> None:
    """The customers' own names for a page of payments, in one query (#270)."""
    names = await _customer_names(db, payments)
    for payment in payments:
        # `__dict__`, as in `attach_summary_unapplied`: there is no such column on the model.
        payment.__dict__['customer_display_name'] = names.get(payment.customer)


async def attach_names(db: AsyncSession, payments: Sequence[CustomerPayment]) -> None:
    """The facilities' names (#370) and the salespeople (#394) for a page of payments.

    The salesperson is the cash session's cashier, as the analytics `salesperson` dimension reads
    it for payments (spec 037); null, with its name, for a payment taken outside a session.
    """
    sessions = await fk_expansion.batch_fetch(
        db, CashSession, CashSession.cash_session_id, (p.cash_session for p in payments)
    )
    for payment in payments:
        session = sessions.get(payment.cash_session)
        payment.__dict__['salesperson'] = None if session is None else session.cashier
    await fk_expansion.attach_names(
        db,
        payments,
        {
            'facility_name': ('facility', Facility.facility_id, fk_expansion.row_name),
            'salesperson_name': (
                'salesperson',
                Employee.employee_id,
                fk_expansion.employee_name,
            ),
        },
    )


def _is_rejection():  # noqa: ANN202
    return and_(
        Incidence.source == int(SourceType.CUSTOMER_PAYMENT),
        Incidence.content.startswith(REJECTION_PREFIX),
    )


async def attach_last_rejections(db: AsyncSession, payments: Sequence[CustomerPayment]) -> None:
    """Each payment's latest rejection, or None, for a page of payments in one query (#310)."""
    ids = [p.customer_payment_id for p in payments]
    latest: dict[int, Incidence] = {}
    if ids:
        rows = await db.execute(
            select(Incidence)
            .where(_is_rejection(), Incidence.instance_id.in_(ids))
            .order_by(Incidence.modification_time, Incidence.incidence_id)
        )
        for entry in rows.scalars().all():
            latest[entry.instance_id] = entry
    for payment in payments:
        entry = latest.get(payment.customer_payment_id)
        payment.__dict__['last_rejection'] = (
            None
            if entry is None
            else {
                'reason': entry.comment,
                'rejected_by': entry.updater,
                'rejected_at': entry.modification_time,
            }
        )


async def create_payment(
    db: AsyncSession, data: CustomerPaymentCreate, *, current: CurrentUser
) -> CustomerPayment:
    """Record a payment numbered in its facility's payment sequence (spec 035, research R6).

    The current system numbers every payment per store and prints and searches by that folio;
    this continues its sequence. Spec 035's numbering rule: pre-read, commit away the snapshot,
    lock the cashier's session (the insert's foreign key takes a share lock on it, so it goes
    first, as cash supplier payments do) and the facility, and only then read `MAX(serial)`.
    """
    employee = current.employee_id

    if await db.get(Customer, data.customer) is None:
        raise not_found(Customer, data.customer)

    now = data.date or local_now()
    session_id = await _open_session_id(db, employee)

    await db.commit()
    async with inv.busy_as_conflict(
        db, detail='The facility is busy, retry', resource='facility'
    ):
        if session_id is not None:
            # A close that got the session first has set `end`: 409 "The cash session is
            # closed", rather than a payment recorded into a drawer already counted.
            await cash_session_service.lock_open_session(db, session_id)
        serial = await documents.assign_folio(db, CustomerPayment, facility=current.facility_id)
        payment = CustomerPayment(
            customer=data.customer,
            amount=data.amount,
            method=int(data.method),
            commission=None,
            payment_charge=data.payment_charge,
            date=now,
            cash_session=session_id,
            reference=data.reference,
            facility=current.facility_id,
            serial=serial,
            creator=employee,
            updater=employee,
            verifier=None,
            creation_time=now,
            modification_time=now,
            currency=data.currency if data.currency is not None else settings.default_currency,
            payment_type=int(data.payment_type),
        )
        db.add(payment)
        await db.commit()
    await db.refresh(payment)
    return await attach_unapplied(db, payment)


async def _open_session_id(db: AsyncSession, employee: int) -> int | None:
    """The cashier's open session, when there is one. A payment does not require one.

    Ordered and limited rather than asserting uniqueness: legacy data leaves some cashiers with
    several sessions open, and `scalar_one_or_none` raised on those, turning a payment into a 500.
    """
    from app.models.core import CashSession

    return (
        await db.execute(
            select(CashSession.cash_session_id)
            .where(CashSession.cashier == employee, CashSession.end.is_(None))
            .order_by(CashSession.start.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def get_payment(db: AsyncSession, customer_payment_id: int) -> CustomerPayment | None:
    return await db.get(CustomerPayment, customer_payment_id)


async def list_payments(
    db: AsyncSession,
    *,
    current: CurrentUser,
    customer: int | None = None,
    cash_session: int | None = None,
    facility: int | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    method: int | None = None,
    verified: bool | None = None,
    unverified_only: bool = False,
    rejected: bool | None = None,
    amount_min: Decimal | None = None,
    amount_max: Decimal | None = None,
    reference: str | None = None,
    search: str | None = None,
    salesperson: int | None = None,
    cross_facility: bool = False,
    skip: int = 0,
    limit: int = 20,
) -> tuple[Sequence[CustomerPayment], int]:
    """Explicit filters only — no implicit scoping to the caller's cash session (FR-009a)."""
    base = select(CustomerPayment)
    count_q = select(func.count()).select_from(CustomerPayment)

    def both(clause):  # noqa: ANN001, ANN202
        nonlocal base, count_q
        base = base.where(clause)
        count_q = count_q.where(clause)

    if not cross_facility:
        both(CustomerPayment.facility == (facility or current.facility_id))
    elif facility is not None:
        both(CustomerPayment.facility == facility)

    if customer is not None:
        both(CustomerPayment.customer == customer)
    if cash_session is not None:
        both(CustomerPayment.cash_session == cash_session)
    if date_from is not None:
        both(CustomerPayment.date >= date_from)
    if date_to is not None:
        both(CustomerPayment.date <= date_to)
    if method is not None:
        both(CustomerPayment.method == method)
    if salesperson is not None:
        # The cash session's cashier, as analytics reads the payments' salesperson (#394).
        cashiers = select(CashSession.cash_session_id).where(CashSession.cashier == salesperson)
        both(CustomerPayment.cash_session.in_(cashiers))
    if amount_min is not None:
        both(CustomerPayment.amount >= amount_min)
    if amount_max is not None:
        both(CustomerPayment.amount <= amount_max)
    if reference:
        both(CustomerPayment.reference.ilike(f'%{reference}%'))
    if search and is_barcode_or_id(search):
        # A folio from a ticket, or the id: the current system's `Id == n || Serial == n`, within
        # this list's facility scope (spec 035, FR-014).
        number = int(search)
        both(or_(CustomerPayment.customer_payment_id == number, CustomerPayment.serial == number))
    elif search:
        named = select(Customer.customer_id).where(Customer.name.ilike(f'%{search}%'))
        both(CustomerPayment.customer.in_(named))
    if unverified_only or verified is False:
        both(CustomerPayment.verifier.is_(None))
    elif verified is True:
        both(CustomerPayment.verifier.is_not(None))
    if rejected is not None:
        was_rejected = exists().where(
            _is_rejection(), Incidence.instance_id == CustomerPayment.customer_payment_id
        )
        both(was_rejected if rejected else ~was_rejected)

    total: int = (await db.execute(count_q)).scalar_one()
    page = base.order_by(CustomerPayment.customer_payment_id.desc()).offset(skip).limit(limit)
    items = (await db.execute(page)).scalars().all()
    await attach_summary_unapplied(db, items)
    await attach_customer_names(db, items)
    await attach_last_rejections(db, items)
    await attach_names(db, items)
    return items, total


# ── Applications ──────────────────────────────────────────────────────────────


async def list_applications(
    db: AsyncSession, customer_payment_id: int
) -> Sequence[SalesOrderPayment]:
    """Every application, cancelled ones included — the payments editor depends on it (FR-073)."""
    return (
        (
            await db.execute(
                select(SalesOrderPayment)
                .where(SalesOrderPayment.customer_payment == customer_payment_id)
                .order_by(SalesOrderPayment.sales_order_payment_id)
            )
        )
        .scalars()
        .all()
    )


async def list_order_applications(db: AsyncSession, sales_order_id: int) -> list[dict]:
    """The payments standing against one order — the reverse of `list_applications` (#134).

    Cancelled applications are included for the same reason they are there in the other
    direction: a reversal stays visible. Each row carries its payment's own fields so a caller
    rendering the list does not need one follow-up request per application.
    """
    rows = (
        await db.execute(
            select(SalesOrderPayment, CustomerPayment)
            .join(
                CustomerPayment,
                CustomerPayment.customer_payment_id == SalesOrderPayment.customer_payment,
            )
            .where(SalesOrderPayment.sales_order == sales_order_id)
            .order_by(SalesOrderPayment.sales_order_payment_id)
        )
    ).all()
    return [
        {
            'sales_order_payment_id': application.sales_order_payment_id,
            'sales_order': application.sales_order,
            'customer_payment': application.customer_payment,
            'amount': application.amount,
            'amount_change': application.amount_change,
            'applier': application.applier,
            'date': application.date,
            'cancelled': application.cancelled,
            'method': payment.method,
            'currency': payment.currency,
            'reference': payment.reference,
            'payment_date': payment.date,
            'payment_type': payment.payment_type,
            'verifier': payment.verifier,
        }
        for application, payment in rows
    ]


async def apply_payment(
    db: AsyncSession,
    payment: CustomerPayment,
    data: ApplicationCreate,
    *,
    current: CurrentUser,
) -> SalesOrderPayment:
    """Apply part of a payment to an order, under locks (spec 033, FR-021, FR-022; research R4).

    The payment, then the order, are locked before anything is read, so two applications can't
    together take either below zero. The request's earlier reads are committed away first, as spec
    032 does: under REPEATABLE READ they would pin a snapshot older than the locks, and the balance
    read after them would miss what the previous lock holder applied. A credit note's confirmation
    locks invoices, then orders, and never a payment, so the two can't deadlock each other.
    """
    employee = current.employee_id

    async with inv.busy_as_conflict(db, 'The order is busy, retry', 'sales_order'):
        await db.commit()
        payment = await _lock_payment(db, payment.customer_payment_id)
        order = await _lock_order(db, data.sales_order)
        if order is None:
            raise not_found('sales_order', data.sales_order)
        balance = await _balance(db, order)

        assert_order_payable(order)
        await _assert_not_applied(db, payment.customer_payment_id, order.sales_order_id)
        assert_same_customer(payment.customer, order.customer)
        assert_same_currency(CurrencyCode(payment.currency), CurrencyCode(order.currency))
        assert_not_settled(order, balance)
        assert_within_unapplied(
            data.amount + data.amount_change,
            await unapplied_amount(db, payment.customer_payment_id),
        )
        assert_within_balance(data.amount, balance)

        application = SalesOrderPayment(
            sales_order=order.sales_order_id,
            customer_payment=payment.customer_payment_id,
            amount=data.amount,
            amount_change=data.amount_change,
            applier=employee,
            date=local_now(),
            confirmed=True,
            cancelled=False,
        )
        db.add(application)
        await db.flush()
        settle(order, await _balance(db, order))
        await db.commit()
    await db.refresh(application)
    return application


async def _assert_not_applied(
    db: AsyncSession, customer_payment_id: int, sales_order_id: int
) -> None:
    """One live application per payment and order (#309). A reversed one doesn't count: reversing
    a wrong amount and applying the right one is the usual correction. Migration 033 enforces the
    same in the database; this names the refusal instead of a generic conflict."""
    existing = (
        await db.execute(
            select(SalesOrderPayment.sales_order_payment_id).where(
                SalesOrderPayment.customer_payment == customer_payment_id,
                SalesOrderPayment.sales_order == sales_order_id,
                SalesOrderPayment.cancelled.is_(False),
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise DomainError(
            ErrorCode.PAYMENT_ALREADY_APPLIED,
            f'Payment {customer_payment_id} is already applied to sales order {sales_order_id}; '
            f'reverse application {existing} first',
            {
                'customer_payment_id': customer_payment_id,
                'sales_order_id': sales_order_id,
                'sales_order_payment_id': existing,
            },
        )


async def reverse_application(
    db: AsyncSession,
    payment: CustomerPayment,
    application: SalesOrderPayment,
    *,
    reason: str,
    current: CurrentUser,
) -> SalesOrderPayment:
    """Undo an application without destroying it (FR-045, FR-045a), under the same locks as
    `apply_payment`, in the same order."""
    employee = current.employee_id

    async with inv.busy_as_conflict(db, 'The order is busy, retry', 'sales_order'):
        await db.commit()
        await _lock_payment(db, payment.customer_payment_id)
        await db.refresh(application)
        if application.cancelled:
            raise DomainError(
                ErrorCode.PAYMENT_APPLICATION_REVERSED, 'Application is already reversed'
            )
        order = await _lock_order(db, application.sales_order)

        # Raises 422 on a blank reason before anything is mutated
        incidences.record(
            db,
            source=SourceType.CUSTOMER_PAYMENT,
            instance_id=payment.customer_payment_id,
            updater=employee,
            reason=reason,
            context=(
                f'Reversed application {application.sales_order_payment_id} of '
                f'{application.amount} against sales order {application.sales_order}'
            ),
        )

        before = await _balance(db, order) if order is not None else None
        application.cancelled = True
        if order is not None:
            await db.flush()
            reopen(order, before, await _balance(db, order))

        await db.commit()
    await db.refresh(application)
    return application


async def _lock_payment(db: AsyncSession, customer_payment_id: int) -> CustomerPayment:
    return (
        await db.execute(
            select(CustomerPayment)
            .where(CustomerPayment.customer_payment_id == customer_payment_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def _lock_order(db: AsyncSession, sales_order_id: int) -> SalesOrder | None:
    return (
        await db.execute(
            select(SalesOrder)
            .where(SalesOrder.sales_order_id == sales_order_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _balance(db: AsyncSession, order: SalesOrder) -> Decimal:
    """The order's balance by the one rule (spec 033, FR-001)."""
    return (await sales_order_service.order_balances(db, [order]))[order.sales_order_id].balance


async def get_application(
    db: AsyncSession, payment: CustomerPayment, application_id: int
) -> SalesOrderPayment | None:
    application = await db.get(SalesOrderPayment, application_id)
    if application is None or application.customer_payment != payment.customer_payment_id:
        return None
    return application


# ── Verification ──────────────────────────────────────────────────────────────


async def verify_payment(
    db: AsyncSession, payment: CustomerPayment, *, current: CurrentUser
) -> CustomerPayment:
    employee = current.employee_id
    if payment.verifier is not None:
        raise DomainError(ErrorCode.PAYMENT_ALREADY_VERIFIED, 'Payment is already verified')
    payment.verifier = employee
    payment.updater = employee
    payment.modification_time = local_now()
    await db.commit()
    await db.refresh(payment)
    return await attach_unapplied(db, payment)


async def reject_payment(
    db: AsyncSession, payment: CustomerPayment, *, reason: str, current: CurrentUser
) -> CustomerPayment:
    """Flag a payment for investigation, leaving the reason on the record (FR-072)."""
    employee = current.employee_id
    incidences.record(
        db,
        source=SourceType.CUSTOMER_PAYMENT,
        instance_id=payment.customer_payment_id,
        updater=employee,
        reason=reason,
        context=f'{REJECTION_PREFIX}{payment.customer_payment_id} of {payment.amount}',
    )
    await db.commit()
    await db.refresh(payment)
    return await attach_unapplied(db, payment)


# ── Outstanding orders ────────────────────────────────────────────────────────


async def _customer_names(
    db: AsyncSession, orders: Sequence[SalesOrder | CustomerPayment]
) -> dict[int, str]:
    """The customers' own names for a page of orders, in one query keyed on the distinct ids (#174).

    One query, and deliberately so: resolving the name per row would turn a page of twenty into
    twenty round trips. A page of walk-in sales is one customer repeated and fetches a single row.

    Mirrors `sales_order_service.attach_customer_names`, which does the same job for
    `SalesOrderSummary`; it returns a mapping rather than writing onto the instances because these
    rows are built as dicts, not projected from the model.
    """
    ids = {order.customer for order in orders}
    if not ids:
        return {}
    return dict(
        (
            await db.execute(
                select(Customer.customer_id, Customer.name).where(Customer.customer_id.in_(ids))
            )
        ).all()
    )


async def search_outstanding(
    db: AsyncSession,
    *,
    current: CurrentUser,
    facility: int | None = None,
    search: str | None = None,
    customer: int | None = None,
    skip: int = 0,
    limit: int = 20,
) -> tuple[list[dict], int]:
    """Confirmed orders that still owe, with their balances (FR-046; spec 033, FR-010).

    A numeric term matches the order id or its folio; anything else matches the customer's name,
    either salesperson's nickname, or the order's customer-name override.

    Owing is the one balance rule's figure above 0.01, which no column holds, so the page is cut
    after the balances are computed: every unpaid order of the facility that matches, at most about
    a thousand in mbe_dev. Every payment term stays, since cash sales are paid through this list.
    """
    query = select(SalesOrder).where(
        SalesOrder.completed.is_(True),
        SalesOrder.cancelled.is_(False),
        SalesOrder.paid.is_(False),
        SalesOrder.facility == (facility or current.facility_id),
    )

    if customer is not None:
        query = query.where(SalesOrder.customer == customer)

    if search:
        if is_barcode_or_id(search):
            clause = or_(SalesOrder.sales_order_id == int(search), SalesOrder.serial == int(search))
        else:
            like = f'%{search}%'
            customer_ids = select(Customer.customer_id).where(Customer.name.ilike(like))
            employee_ids = select(Employee.employee_id).where(Employee.nickname.ilike(like))
            clause = or_(
                SalesOrder.customer.in_(customer_ids),
                SalesOrder.salesperson.in_(employee_ids),
                SalesOrder.customer_name.ilike(like),
            )
        query = query.where(clause)

    candidates = list(
        (await db.execute(query.order_by(SalesOrder.sales_order_id.desc()))).scalars().all()
    )
    balances = await sales_order_service.order_balances(db, candidates)
    owing = [
        order for order in candidates if balances[order.sales_order_id].balance > totals.SETTLED
    ]
    page = owing[skip : skip + limit]
    display_names = await _customer_names(db, page)

    rows: list[dict] = []
    for order in page:
        balance = balances[order.sales_order_id]
        rows.append(
            {
                'sales_order_id': order.sales_order_id,
                'serial': order.serial,
                'customer': order.customer,
                'customer_name': order.customer_name,
                'customer_display_name': display_names.get(order.customer),
                'date': order.date,
                'due_date': order.due_date,
                'currency': order.currency,
                'total': balance.total,
                'balance': balance.balance,
            }
        )
    return rows, len(owing)


async def payments_with_credit(
    db: AsyncSession,
    *,
    customers: Sequence[int],
    facility: int | None = None,
    as_of: datetime | None = None,
) -> list[CustomerPayment]:
    """The customers' payments with more than 0.01 left to apply, oldest first, each carrying
    `unapplied` (spec 033, FR-005a, FR-020).

    Unapplied is computed in the query, the same arithmetic as `unapplied_amount`, so the walk-in
    customer's tens of thousands of fully used cash payments never leave the database.

    `as_of` gives them at a past moment (#388): the payments dated by then, less the applications
    that count by then under the order balance's rule (spec 038, research R7).
    """
    if not customers:
        return []
    used = func.coalesce(func.sum(SalesOrderPayment.amount + SalesOrderPayment.amount_change), 0)
    unapplied = CustomerPayment.amount - used
    applied = and_(
        SalesOrderPayment.customer_payment == CustomerPayment.customer_payment_id,
        SalesOrderPayment.cancelled.is_(False),
    )
    if as_of is not None:
        applied = and_(applied, sales_order_service.application_date() <= as_of)
    query = (
        select(CustomerPayment, unapplied)
        .outerjoin(SalesOrderPayment, applied)
        .where(CustomerPayment.customer.in_(list(customers)))
        .group_by(CustomerPayment.customer_payment_id)
        .having(unapplied > totals.SETTLED)
        .order_by(CustomerPayment.date, CustomerPayment.customer_payment_id)
    )
    if facility is not None:
        query = query.where(CustomerPayment.facility == facility)
    if as_of is not None:
        query = query.where(CustomerPayment.date <= as_of)
    payments = []
    for payment, left in (await db.execute(query)).all():
        payment.__dict__['unapplied'] = Decimal(left)
        payments.append(payment)
    return payments


# ── One-time correction (spec 033, FR-012) ────────────────────────────────────


async def _settled_at(db: AsyncSession, order_ids: Sequence[int]) -> dict[int, list[datetime]]:
    """Per order, the dates of what brought its balance down: live applications, completed
    refunds, and live credit notes against its invoices."""
    events: dict[int, list[datetime]] = {oid: [] for oid in order_ids}
    if not order_ids:
        return events
    applied = select(SalesOrderPayment.sales_order, func.max(SalesOrderPayment.date)).where(
        SalesOrderPayment.sales_order.in_(order_ids), SalesOrderPayment.cancelled.is_(False)
    )
    refunded = select(CustomerRefund.sales_order, func.max(CustomerRefund.date)).where(
        CustomerRefund.sales_order.in_(order_ids),
        CustomerRefund.completed.is_(True),
        CustomerRefund.cancelled.is_(False),
    )
    invoice, note = aliased(FiscalDocument), aliased(FiscalDocument)
    credited = (
        select(SalesOrderDetail.sales_order, func.max(note.issued))
        .join(
            FiscalDocumentDetail,
            FiscalDocumentDetail.order_detail == SalesOrderDetail.sales_order_detail_id,
        )
        .join(invoice, invoice.fiscal_document_id == FiscalDocumentDetail.document)
        .join(FiscalDocumentRelation, FiscalDocumentRelation.relation == invoice.fiscal_document_id)
        .join(note, note.fiscal_document_id == FiscalDocumentRelation.document)
        .where(
            SalesOrderDetail.sales_order.in_(order_ids),
            invoice.type == FiscalDocumentType.INVOICE,
            fiscal_document_service.live(invoice),
            note.type == FiscalDocumentType.CREDIT_NOTE,
            fiscal_document_service.live(note),
        )
    )
    for query, column in (
        (applied, SalesOrderPayment.sales_order),
        (refunded, CustomerRefund.sales_order),
        (credited, SalesOrderDetail.sales_order),
    ):
        for order_id, when in (await db.execute(query.group_by(column))).all():
            if when is not None:
                events[order_id].append(when)
    return events


async def settle_stale_flags(db: AsyncSession, *, apply: bool) -> list[dict]:
    """Flag paid the credit orders that owe nothing but are still flagged unpaid (spec 033, FR-012;
    257 on mbe_dev), one incidence each, by the system employee. Without `apply`, only report.

    Rerunnable: an order it flags is no longer a candidate, so a second run finds nothing. A zero
    time already on an order is kept, as `settle` keeps it.
    """
    candidates = await sales_order_service._credit_candidates(db)
    stale = [(order, b) for order, b in candidates if b.balance <= totals.SETTLED]
    events = await _settled_at(db, [order.sales_order_id for order, _ in stale])
    report = []
    for order, balance in stale:
        zero_time = stale_zero_time(order.date, events[order.sales_order_id])
        report.append(
            {
                'sales_order_id': order.sales_order_id,
                'date': order.date,
                'balance': balance.balance,
                'zero_time': zero_time,
            }
        )
        if not apply:
            continue
        order.paid = True
        unset = order.balance_zeroed_time is None or order.balance_zeroed_time.year < 1900
        if zero_time is not None and unset:
            order.balance_zeroed_time = zero_time
        incidences.record(
            db,
            source=SourceType.SALES_ORDER,
            instance_id=order.sales_order_id,
            updater=SYSTEM_EMPLOYEE_ID,
            reason=STALE_FLAG_REASON,
            context=f'Balance {balance.balance}; zero time {zero_time or "left unset"}',
        )
    if apply:
        await db.commit()
    return report
