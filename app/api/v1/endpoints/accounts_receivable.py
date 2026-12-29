"""Accounts receivable (spec 033, US2): what customers owe, aged, against their credit limits.

Read on AccountsReceivable (18). The view is scoped to the caller's facility unless they're an
administrator or hold SearchCreditsFromAllStores (101), which the current system defines but never
checks: its AR screen shows every facility to everyone.
"""

from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app import rendering
from app.core.clock import local_now
from app.core.deps import CurrentUser, can_see_every_facility, require_privilege
from app.core.error_codes import ErrorCode
from app.core.errors import DomainError
from app.db.session import get_db
from app.enums import AccessRight, SystemObject
from app.schemas.accounts import (
    AccountPayment,
    AccountScope,
    AccountsSummaryResponse,
    AccountTotals,
    PartyDetail,
    StatementEmailRequest,
    StatementEmailResponse,
)
from app.services import (
    account_email,
    accounts_service,
    customer_payment_service,
    mail,
    print_contexts,
    totals,
)
from app.services.analytics import balances, engine

router = APIRouter()

_READ = require_privilege(SystemObject.ACCOUNTS_RECEIVABLE, AccessRight.READ)


async def _sees_every_facility(db: AsyncSession, current: CurrentUser) -> bool:
    return await can_see_every_facility(db, current, SystemObject.SEARCH_CREDITS_FROM_ALL_STORES)


async def _scope(db: AsyncSession, current: CurrentUser, facility: int | None) -> int | None:
    """The facility the view covers, None for all (FR-018). A scoped caller may name only their
    own facility."""
    if await _sees_every_facility(db, current):
        return facility
    if facility is not None and facility != current.facility_id:
        raise DomainError(
            ErrorCode.FACILITY_OTHER_FACILITY,
            "Seeing another facility's credits needs SearchCreditsFromAllStores",
            {
                'resource': 'receivable',
                'required': [
                    {
                        'system_object': SystemObject.SEARCH_CREDITS_FROM_ALL_STORES,
                        'right': AccessRight.READ,
                    }
                ],
            },
        )
    return current.facility_id


@router.get('', response_model=AccountsSummaryResponse)
async def list_accounts_receivable(
    party: int | None = Query(None, description='One customer'),
    overdue: bool = Query(False, description='Only customers with something overdue'),
    facility: int | None = Query(None, description='Needs SearchCreditsFromAllStores (101)'),
    sales_agent: int | None = Query(None),
    sort: Literal['owed', 'overdue', 'oldest'] = Query('owed'),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    as_of: date | None = Query(
        None,
        description='The balances at the end of this day, as `POST /analytics/query` reads a '
        'receivable: today (or a later day) is live; an earlier day reads the stored month-end on '
        "or before it, which the response's `as_of` names. A month-end before 2025-01-31 is "
        '`analytics.before_history`.',
    ),
    current: CurrentUser = Depends(_READ),
    db: AsyncSession = Depends(get_db),
) -> AccountsSummaryResponse:
    scope = await _scope(db, current, facility)
    today = local_now().date()
    moment = today if as_of is None else engine.receivable_moment(as_of, today)
    result = await accounts_service.summary(
        db,
        accounts_service.CUSTOMERS,
        facility=scope,
        party=party,
        overdue=overdue,
        sales_agent=sales_agent,
        sort=sort,
        skip=skip,
        limit=limit,
        as_of=None if moment == today else moment,
    )
    unwritten = await balances.unwritten(db, [moment])
    if unwritten:  # a month-end never written has nothing to total, which is no zero (#435)
        result['totals'] = AccountTotals(owed=None, overdue=None, buckets=None)
    return AccountsSummaryResponse(
        **result, scope=AccountScope(facility=scope, all_facilities=scope is None), as_of=moment,
        warnings=[engine.history_missing(unwritten)] if unwritten else [],
    )  # fmt: skip


@router.get('/{customer_id}', response_model=PartyDetail)
async def get_account_receivable(
    customer_id: int,
    current: CurrentUser = Depends(_READ),
    db: AsyncSession = Depends(get_db),
) -> PartyDetail:
    """The customer's open orders in scope, and the payments that can be applied to them.

    Another facility's payments are PaymentsEditor (100) territory, as on `GET /customer-payments`
    (#271), whether or not the caller holds SearchCreditsFromAllStores.
    """
    scope = await _scope(db, current, None)
    result = await accounts_service.detail(
        db, accounts_service.CUSTOMERS, customer_id, facility=scope
    )
    every_payment = await can_see_every_facility(db, current, SystemObject.PAYMENTS_EDITOR)
    payments = await customer_payment_service.payments_with_credit(
        db, customers=[customer_id], facility=None if every_payment else current.facility_id
    )
    return PartyDetail(
        **result,
        payments=[
            AccountPayment(
                id=payment.customer_payment_id,
                serial=payment.serial,
                date=payment.date,
                method=payment.method,
                currency=payment.currency,
                amount=payment.amount.quantize(totals.CENTS),
                unapplied=payment.unapplied.quantize(totals.CENTS),
            )
            for payment in payments
        ],
    )


@router.get('/{customer_id}/statement', response_class=Response, responses=rendering.PDF_RESPONSE)
async def print_statement(
    customer_id: int,
    current: CurrentUser = Depends(_READ),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """The customer's account statement as a PDF, covering every facility (FR-023, FR-025)."""
    template, context = await print_contexts.account_statement_context(
        db, accounts_service.CUSTOMERS, customer_id, facility=current.facility_id
    )
    pdf = await rendering.render_pdf(template, context)
    return rendering.pdf_response(pdf, f'estado-de-cuenta-{customer_id}.pdf')


@router.post('/{customer_id}/statement/email', response_model=StatementEmailResponse)
async def email_statement(
    customer_id: int,
    data: StatementEmailRequest,
    current: CurrentUser = Depends(_READ),
    mailer: mail.Mailer | None = Depends(mail.get_mailer),
    db: AsyncSession = Depends(get_db),
) -> StatementEmailResponse:
    """Email the statement to the customer's contacts and typed addresses, and record the send on
    the customer (FR-024)."""
    if mailer is None:
        raise DomainError(ErrorCode.EMAIL_NOT_CONFIGURED, 'Email is not configured')
    sent_at, to = await account_email.email_statement(
        db,
        accounts_service.CUSTOMERS,
        customer_id,
        contact_ids=data.contacts,
        to=data.to,
        mailer=mailer,
        current=current,
    )
    return StatementEmailResponse(sent_at=sent_at, to=to)
