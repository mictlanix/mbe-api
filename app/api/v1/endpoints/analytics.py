"""Business analytics (spec 037): one catalog, one query, answered the same on every route.

Each family is gated on the existing report privileges it replaces (FR-060): the sales reports for
sales measures, received payments for payment measures, and the gross-profit reports for cost and
margin. Every figure is scoped to the caller's facility unless they are an administrator or hold
SearchCreditsFromAllStores (101), as in specs 033–035.
"""

from datetime import date

import anyio
from fastapi import APIRouter, Depends, Header, Query, Response
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import local_now
from app.core.deps import (
    CurrentUser,
    forbidden,
    get_current_user,
    has_any_privilege,
    require_any_privilege,
)
from app.core.error_codes import ErrorCode
from app.core.errors import DomainError
from app.db.session import get_db
from app.enums import AccessRight
from app.schemas import ListResponse
from app.schemas.analytics import (
    KARDEX_MAX_LIMIT,
    AnalyticsCatalogResponse,
    AnalyticsCustomerRequest,
    AnalyticsCustomerResponse,
    AnalyticsDashboardRequest,
    AnalyticsDashboardResponse,
    AnalyticsDetailRequest,
    AnalyticsDetailResponse,
    AnalyticsDimension,
    AnalyticsExportRequest,
    AnalyticsExportResponse,
    AnalyticsKardexRequest,
    AnalyticsKardexResponse,
    AnalyticsMeasure,
    AnalyticsQueryRequest,
    AnalyticsQueryResponse,
    Comparison,
    DimensionKey,
    ExportFormat,
)
from app.services import commission_service
from app.services.analytics import (
    cache,
    catalog,
    customer,
    dashboard,
    detail,
    engine,
    exports,
    kardex,
)
from app.services.analytics.catalog import DIMENSIONS, FAMILY_PRIVILEGES, Family

router = APIRouter()

_FAMILY_GRANTS = tuple(
    (system_object, AccessRight.READ)
    for family in catalog.MEASURE_FAMILIES
    for system_object in FAMILY_PRIVILEGES[family]
)


async def _any_family(
    current: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CurrentUser:
    """Any privilege of a measure family (sales, payments, and spec 038's) opens the analytics
    routes, and so does being a commission agent, who reads their own commissions (spec 038, R11).
    Each measure then checks its own family."""
    if (
        current.administrator
        or await has_any_privilege(db, current.user_id, _FAMILY_GRANTS)
        or await commission_service.is_agent(db, current.employee_id)
    ):
        return current
    raise forbidden(_FAMILY_GRANTS)


@router.get('/catalog', response_model=AnalyticsCatalogResponse)
async def read_catalog(
    current: CurrentUser = Depends(_any_family),
    db: AsyncSession = Depends(get_db),
) -> AnalyticsCatalogResponse:
    """The measures and dimensions this caller may use (FR-001). Sensitive measures are listed only
    for holders of the cost privilege (FR-005)."""
    measures = catalog.visible_measures(await engine.families(db, current))
    return AnalyticsCatalogResponse(
        as_of=local_now(),
        measures=[
            AnalyticsMeasure(
                key=m.key,
                label=m.label,
                unit=m.unit,
                family=m.family.value,
                kind=m.kind.value,
                sensitive=m.sensitive,
                vat=m.vat,
                additive=m.additive,
                dimensions=[d for d in DimensionKey if catalog.applicable(m.key, d)],
                definition=m.definition,
            )
            for m in measures
        ],
        dimensions=[
            AnalyticsDimension(key=d.key, label=d.label, grains=list(d.grains))
            for d in DIMENSIONS.values()
        ],
    )


@router.post('/query', response_model=AnalyticsQueryResponse)
async def query(
    definition: AnalyticsQueryRequest,
    if_none_match: str | None = Header(default=None),
    current: CurrentUser = Depends(_any_family),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Rows, totals, others and comparisons for any measures and up to three dimensions
    (FR-010–FR-015). Unknown keys fail request validation; the catalog's own refusals use the
    `analytics.*` codes. Identical requests within a minute come from the cache (FR-021)."""
    prepared = await engine.prepare(db, definition, current)
    name = cache.key(
        'query',
        prepared.definition.model_dump_json(),
        prepared.facility,
        [str(family) for family in prepared.families],
        {str(family): scope for family, scope in prepared.scopes.items()},
    )
    body = cache.responses.get(name)
    if body is None:
        body = (await engine.execute(db, prepared)).model_dump_json().encode()
        cache.responses.put(name, body)
    return cached_response(body, if_none_match)


@router.get('/dashboard', response_model=AnalyticsDashboardResponse)
async def read_dashboard(
    start: date,
    end: date,
    facility: int | None = None,
    comparison: Comparison = Query(default=Comparison.PREVIOUS_PERIOD),
    families: list[Family] | None = Query(default=None),
    if_none_match: str | None = Header(default=None),
    current: CurrentUser = Depends(_any_family),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Every tile the caller may see for a period and scope, in one call (FR-031–FR-033). Tiles
    and alerts of a family the caller lacks are absent, not zero. With `families`, only those
    families' tiles, so the UI can load tile groups in parallel (spec 038, R18)."""
    request = AnalyticsDashboardRequest(
        start=start, end=end, facility=facility, comparison=comparison, families=families
    )
    scope = await engine.resolve_scope(db, current, facility)
    held = await engine.families(db, current)
    name = cache.key(
        'dashboard',
        request.model_copy(update={'facility': scope}).model_dump_json(),
        scope,
        [str(family) for family in held],
    )
    body = cache.responses.get(name)
    if body is None:
        body = (await dashboard.build(db, request, current)).model_dump_json().encode()
        cache.responses.put(name, body)
    return cached_response(body, if_none_match)


@router.post('/detail', response_model=AnalyticsDetailResponse)
async def read_detail(
    request: AnalyticsDetailRequest,
    current: CurrentUser = Depends(_any_family),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """The documents behind an aggregate, paged and sorted, with sums over every page that equal
    it (FR-040–FR-042). Needs the family and read on the document kind. Without the cost privilege,
    `cost` and `margin` are absent from every item and from `sums`."""
    request, facility, cost = await detail.check(db, request, current)
    result = await detail.execute(db, request, facility, everything=False)
    return JSONResponse(detail.serialize_items(result, cost))


#: The inventory family's privileges: the kardex is inventory only (spec 038, R17).
_INVENTORY = require_any_privilege(
    *((system_object, AccessRight.READ) for system_object in FAMILY_PRIVILEGES[Family.INVENTORY])
)


@router.get('/kardex', response_model=AnalyticsKardexResponse)
async def read_kardex(
    product: int,
    warehouse: int,
    start: date,
    end: date,
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=KARDEX_MAX_LIMIT),
    current: CurrentUser = Depends(_INVENTORY),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """One product's ledger in one warehouse with its running balance, over any range from the
    stock history start (2025-02-07), paged (FR-104). Each page continues the balance from the
    entries before it. The warehouse's facility must be in the caller's scope. `unit_cost` and
    each row's `value` (balance × today's cost) are present only with the cost privilege."""
    request = AnalyticsKardexRequest(
        product=product, warehouse=warehouse, start=start, end=end, skip=skip, limit=limit
    )
    _, cost = await kardex.check(db, request, current)
    return JSONResponse(kardex.serialize(await kardex.read(db, request, cost=cost), cost))


#: Customer 360 opens with the sales or the receivables family; each section needs its own.
_CUSTOMER_FAMILIES = require_any_privilege(
    *(
        (system_object, AccessRight.READ)
        for family in (Family.SALES, Family.RECEIVABLES)
        for system_object in FAMILY_PRIVILEGES[family]
    )
)


@router.get('/customers/{customer_id}', response_model=AnalyticsCustomerResponse)
async def read_customer(
    customer_id: int,
    start: date,
    end: date,
    facility: int | None = None,
    current: CurrentUser = Depends(_CUSTOMER_FAMILIES),
    db: AsyncSession = Depends(get_db),
) -> AnalyticsCustomerResponse:
    """One customer and period (FR-125): sales, receivable and top products, each the query
    route's answer for the definition it echoes with the customer's filter forced; last purchase
    and orders per month over the 12 months up to `end`; spec 033's credit limit and utilization.
    A section of a family the caller lacks is null. Payments (`collected`) need the payments
    family and margin the cost privilege; without them those measures are absent."""
    request = AnalyticsCustomerRequest(
        customer=customer_id, start=start, end=end, facility=facility
    )
    return await customer.build(db, request, current)


@router.post('/exports', response_model=AnalyticsExportResponse, status_code=202)
async def create_export(
    request: AnalyticsExportRequest,
    current: CurrentUser = Depends(_any_family),
    db: AsyncSession = Depends(get_db),
) -> AnalyticsExportResponse:
    """Export a query, the dashboard, a detail, a kardex or a customer 360 as XLSX, PDF or CSV
    (FR-050–FR-055), from the same definition the screen ran. Always 202 with the export (#364):
    up to 10,000 rows it is written at once and comes back `ready`; above, an XLSX or CSV runs in
    the background, to poll on `GET /exports/{id}`. Either way its owner downloads the file from
    `GET /exports/{id}/file` for 24 hours. Bulk detail downloads (FR-055) need Download CSV files
    (113)."""
    checked = await exports.check(db, request, current)
    rows, answer = await exports.build_table(db, checked, count_only=True)
    mode = exports.export_mode(checked.format, rows)
    if mode == 'refused':
        raise DomainError(
            ErrorCode.ANALYTICS_PDF_TOO_LARGE,
            'Too many rows for a PDF; export to XLSX or CSV',
            {'rows': rows, 'max_rows': exports.PDF_ROWS},
        )
    if mode == 'background':
        row = await exports.start_background(db, checked)
        return exports.response_of(row, local_now())
    if answer is None:
        _, answer = await exports.build_table(db, checked)
    if checked.format is ExportFormat.PDF:
        content = await exports.render_pdf(db, checked, answer)
    else:
        content = await anyio.to_thread.run_sync(exports.file_bytes, answer, checked.format)
    row = await exports.store(db, checked, rows, content)
    return exports.response_of(row, local_now())


@router.get('/exports', response_model=ListResponse[AnalyticsExportResponse])
async def list_exports(
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    current: CurrentUser = Depends(_any_family),
    db: AsyncSession = Depends(get_db),
) -> ListResponse[AnalyticsExportResponse]:
    """The caller's own exports, newest first (#394), so a background one survives a reload. Gated
    as `GET /exports/{id}`: never another user's, administrators included. Expired exports, and
    unfinished ones older than 24 hours, are left out."""
    return await exports.list_exports(db, current, skip, limit)


@router.get('/exports/{analytics_export_id}', response_model=AnalyticsExportResponse)
async def read_export(
    analytics_export_id: int,
    current: CurrentUser = Depends(_any_family),
    db: AsyncSession = Depends(get_db),
) -> AnalyticsExportResponse:
    """A background export's status. Only its owner sees it; after 24 hours it is gone (410)."""
    row = await exports.read_export(db, analytics_export_id, current)
    return exports.response_of(row, local_now())


@router.get(
    '/exports/{analytics_export_id}/file',
    response_class=Response,
    responses={
        200: {'content': {media: exports.FILE_SCHEMA for media in exports.MEDIA_TYPES.values()}}
    },
)
async def download_export(
    analytics_export_id: int,
    current: CurrentUser = Depends(_any_family),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Download a ready export, until its expiry (FR-054), named for what it holds and its
    period, as `pagos_2026-11-01_2026-11-30.csv` (#394)."""
    row = await exports.read_export(db, analytics_export_id, current)
    content = await exports.read_file(row)
    format_ = exports.response_of(row, local_now()).format
    return Response(
        content,
        media_type=exports.MEDIA_TYPES[format_],
        headers={'Content-Disposition': f'attachment; filename="{exports.download_name(row)}"'},
    )


def cached_response(body: bytes, if_none_match: str | None) -> Response:
    """The body with its ETag, or 304 when the client already holds it (research R13)."""
    tag = cache.etag(body)
    headers = {'ETag': tag, 'Cache-Control': f'private, max-age={int(cache.TTL_SECONDS)}'}
    if if_none_match is not None and tag in [t.strip() for t in if_none_match.split(',')]:
        return Response(status_code=304, headers=headers)
    return Response(content=body, media_type='application/json', headers=headers)
