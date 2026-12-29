# API contract: Business analytics (spec 037)

All routes are under `/api/v1/analytics`. All require authentication. Errors are spec 036 Problems.

Conventions:
- Money values are decimal strings with two decimals, quantities with up to four, ratios with four as fractions (`"0.2530"` = 25.3%).
- Dates are ISO `YYYY-MM-DD`; datetimes are naive business time (`LocalDateTime`).
- Every response carries `as_of`, the moment its data was read.

The pseudo-schemas below are checked against `/openapi.json` by `tests/unit/test_contract_docs.py`.

## Routes

| Method | Path | Gate (any one of) | Purpose |
|---|---|---|---|
| GET | `/analytics/catalog` | sales or payments family | The measures and dimensions this caller may use (FR-001) |
| POST | `/analytics/query` | the family of every requested measure | Rows, totals, comparison, top N (FR-010–FR-015) |
| GET | `/analytics/dashboard` | sales or payments family | Every tile the caller may see (FR-031–FR-033) |
| POST | `/analytics/detail` | family + read on the document kind (orders and lines 7, payments 8, refunds 22, credit notes 23) | The documents behind an aggregate (FR-040–FR-042) |
| POST | `/analytics/exports` | as the source's route | Export a query, dashboard or detail. 202 with the job, ready at once when small (FR-050–FR-055; amended by #364) |
| GET | `/analytics/exports` | owner | The caller's own live exports, newest first, paged by `skip`/`limit` (#394) |
| GET | `/analytics/exports/{analytics_export_id}` | owner | Job status |
| GET | `/analytics/exports/{analytics_export_id}/file` | owner | Download a ready export |

**The families** (FR-060), checked as `require_any_privilege(..., READ)`:
- **Sales**: 34, 35, 36, 40, 41, 47, 51, 52, 53, 55, 61, 62, 63.
- **Cost** (sensitive measures): 37, 38, 39.
- **Payments**: 33, 109.
- **Bulk detail export** (detail kinds `lines` and `payments` over more than one day without other filters): 113.

**Cost visibility:**
- Callers without the cost privilege never see the sensitive measures. The catalog leaves them out, and a query naming one is refused with `auth.forbidden` (its `required` lists 37, 38, 39).
- The dashboard, detail and exports leave out `cost`, `margin` and every sensitive measure.

**Facility scope** (FR-061):
- Callers who are administrators, or who hold 101, may pass `facility` (one facility) or omit it (every facility).
- Everyone else always gets their own facility. Passing another one is refused with `facility.other_facility` (`required` lists 101).

## Catalog

```
AnalyticsCatalogResponse:
  as_of: datetime
  measures: [AnalyticsMeasure, ...]
  dimensions: [AnalyticsDimension, ...]

AnalyticsMeasure:
  key: MeasureKey          # e.g. net_sales
  label: str
  unit: str                # money | quantity | count | ratio | days
  family: str              # spec 038: the measure's family
  kind: str                # spec 038: flow | balance
  sensitive: bool
  vat: bool                # true when vat=included changes it
  additive: bool           # false for ratios
  dimensions: [DimensionKey, ...]  # the dimensions it can be grouped or filtered by
  definition: str          # spec 038: the written definition

AnalyticsDimension:
  key: DimensionKey        # e.g. product
  label: str
  grains: [Grain, ...]     # date only: day, week, month, quarter, year
```

## Query

```
AnalyticsQueryRequest:
  measures: [MeasureKey, ...]      # 1-12
  dimensions: [DimensionKey, ...]  # 0-3
  grain: Grain             # day (default) | week | month | quarter | year; used when date is a dimension
  start: date
  end: date                # inclusive; end - start < 5 years
  facility: int | None
  filters: [AnalyticsFilter, ...]
  comparison: Comparison | None    # previous_period | same_period_last_year; "none" (#394) is the same as omitting it, echoed as null
  vat: VatTreatment        # excluded (default) | included
  sort: str | None         # a requested measure or dimension key; "-" prefix = descending
  top: int | None          # 1-100; the rest folds into others
  stock_options: StockOptions | None  # spec 038: inventory windows and targets
  fill_dates: bool         # false (default); true with a date dimension: a row for every bucket of the period (#402)

AnalyticsFilter:
  dimension: DimensionKey
  values: [str, ...]       # ids for entity dimensions, the value for brand/model/customer_type/payment_terms/weekday/hour, ISO date for date; "" selects "none"

AnalyticsQueryResponse:
  as_of: datetime
  definition: AnalyticsQueryRequest   # normalized: defaults filled, facility resolved
  rows: [AnalyticsRow, ...]
  others: AnalyticsRow | None
  totals: AnalyticsRow
  comparison_start: date | None       # the comparison period read; null without a comparison (#401)
  comparison_end: date | None
  overlapping: bool                   # true when grouped by label: a product with two labels counts in both rows
  warnings: [WarningPart, ...]        # #414: analytics.history_missing, a receivable read at a month-end never written (spec 038)

AnalyticsRow:
  keys: [AnalyticsKey, ...]           # one per requested dimension, in order; empty on totals
  values: dict                        # measure key -> decimal string or null
  share: dict                         # additive measure key -> ratio of the totals
  comparison: dict | None             # measure key -> value over the comparison period
  change: dict | None                 # measure key -> value - comparison
  change_pct: dict | None             # measure key -> change / comparison; null when comparison is 0
  drill: [AnalyticsFilter, ...]       # filters that reproduce this row (period and facility are the request's)

AnalyticsKey:
  dimension: DimensionKey
  value: str | None                   # id or value; null = "none"
  label: str                          # display text: "PT-001 Cemento gris 50 kg", "Monterrey", "2026-10"
```

**Rules:**
- Rows add up to `totals` for every additive measure, `others` included (FR-012).
- **"None":** a row without a value for a dimension (an order without salesperson, a customer without sales agent) has `value` null and label `(none)`; its `drill` names that dimension with `[""]`, the filter value that selects "none", so following it gives the row (#388).
- **Brand and model labels** (#410): a `brand` or `model` key is the trimmed, lowercase text; its label is the spelling most products of the whole catalog use for it, trimmed, a tie broken by byte order ("GERDAU" before "Gerdau"). It does not depend on the period, facility, filters or which spelling sold, so identical requests label alike. The drill value is the key and matches every spelling.
- **Aging buckets:** sorting by `aging_bucket` (the default when it is the first dimension) follows the buckets' order, `current`, `1-30`, `31-60`, `61-90`, `90+`, not the text's. Grouped by `aging_bucket` alone, every bucket the filters keep is a row, an empty one with 0 (#388).
- Ratios on every row and on the totals are computed from their parts.
- Without `sort`, rows are ordered by the first dimension; a date dimension sorts ascending.
- **Ties (#412):** rows that tie on the sort, a measure's or the first dimension's, are ordered by each dimension in turn, by its real order: numbers (`hour`, `weekday`, ids) numerically, `aging_bucket` and `due_bucket` (`overdue`, `1-7`, `8-30`, `31-60`, `60+`) in bucket order, dates by date and text as text; "none" last. Grouped by `weekday` and `hour`, each day's hours run 7, 8, 9, 10, … Sorting by `due_bucket` follows its bucket order too.
- **Groups only the comparison has (#411):** with a comparison, every group with a value in the period or in the comparison is a row. One with nothing in the period has 0 for additive measures and null for ratios (`margin_pct`, `average_ticket`), as #402's empty buckets, with its comparison, `change` and `change_pct`. It sorts by those values like any row, and with `top` takes part in the cut, falling into `others` when it misses it; its key's label resolves as any key's. So the rows' comparison, `others` included, adds up to `totals.comparison` for every additive measure, whatever the dimensions, except for a date dimension's comparison buckets with no bucket of the period to align with (below). The dashboard's series and the query exports read the same rows.
- With `top`, the sort defaults to the first measure descending.
- With a date dimension and a comparison, rows align by position: bucket n of the period (day, week or month at the grain) against bucket n of the comparison. When the comparison has fewer buckets (March against February), the period's extra buckets have a null comparison, and so null `change` and `change_pct`; when it has more (February against January), its extra buckets are left out of the rows, so the rows' comparison adds up to `totals.comparison` only for periods with as many buckets (#402).
- **Every bucket (#402):** with `fill_dates` and a date dimension, every bucket of the period is a row, one with no activity with 0 for additive measures and null for ratios (`margin_pct`, `average_ticket`), each with its comparison. With other dimensions, every bucket is filled for each combination of their values found in the period or the comparison. A `date` filter keeps only its buckets. Without `fill_dates`, only buckets with a value in the period or in their comparison bucket are rows (#411).
- **Comparison period (#401):** `comparison_start` and `comparison_end` give the dates read.
  - `previous_period`, for a period starting on the 1st of a month: shifted back by the number of calendar months it spans. Whole months (ending on a month's last day) compare with as many whole months just before: 2026-11 → 2026-10, 2025-03 → 2025-02-01..2025-02-28, 2028-03 → 2028-02-01..2028-02-29, a quarter → the quarter before, 2026 → 2025, 2026-01-01..2026-02-28 → 2025-11-01..2025-12-31. Month or year to date compares with the same days of those months, its end clamped to the month's last day: 2026-12-01..2026-12-24 → 2026-11-01..2026-11-24, 2026-03-01..2026-03-30 → 2026-02-01..2026-02-28, and year to date 2026-01-01..2026-12-24 (12 months) → 2025-01-01..2025-12-24, the same as `same_period_last_year`.
  - `previous_period`, any other period: the same number of days just before it (2026-11-10..2026-11-20 → 2026-10-30..2026-11-09). A single day is always compared with the day before, the 1st of a month included (2026-12-01 → 2026-11-30), so the dashboard's `collected_today` is against yesterday every day.
  - `same_period_last_year`: the same dates a year earlier, February 29 → 28; whole months end on that month's last day (2029-02 → 2028-02-01..2028-02-29).

## Dashboard

`GET /analytics/dashboard?start=&end=&facility=&comparison=&families=` (comparison defaults to `previous_period`; `families` repeats, as in `families=sales&families=payments`).

```
AnalyticsDashboardRequest:
  start: date
  end: date
  facility: int | None
  comparison: Comparison | None   # previous_period (default) | same_period_last_year
  families: [Family, ...] | None  # spec 038: only these families' tiles; null (default) for all

AnalyticsDashboardResponse:
  as_of: datetime
  definition: AnalyticsDashboardRequest
  comparison_start: date
  comparison_end: date
  kpis: [AnalyticsKpi, ...]
  series: [AnalyticsSeries, ...]
  alerts: [AnalyticsAlert, ...]
  warnings: [WarningPart, ...]   # #414: analytics.history_missing for every receivable tile's unwritten month-end (spec 038)

AnalyticsKpi:
  key: str                 # net_sales | margin_pct | orders | average_ticket | collected_today | collected | refunds | cost_coverage
  value: Decimal | None
  comparison: Decimal | None
  change: Decimal | None
  change_pct: Decimal | None
  sparkline: [AnalyticsPoint, ...]
  drill: AnalyticsQueryRequest

AnalyticsPoint:
  date: date
  value: Decimal | None

AnalyticsSeries:
  key: str                 # sales_over_time | sales_by_facility | sales_by_label | sales_by_brand | top_products | top_customers | payment_mix | heatmap
  chart: str               # line | bar | donut | heatmap
  query: AnalyticsQueryResponse

AnalyticsAlert:
  key: str                 # overdue_credit_orders | lines_below_cost | lines_without_cost | refund_rate
  facility: int | None     # refund_rate only: one alert per facility where it fires
  count: int
  amount: Decimal | None
  detail: AnalyticsDetailRequest | None  # null only for spec 038's payables_overdue
```

**Tiles:**
- Sparklines use day grain up to 62 days, week up to 1 year, then month.
- **VAT**: the dashboard has no `vat` parameter. Every tile and alert is without VAT (`vat=excluded`, FR-003), except average ticket, which is with VAT (FR-004). Each `drill` and each alert's `detail` sets `vat` explicitly to its tile's treatment, so following it gives the same number.
- `sales_over_time` charts net sales and gross margin with the comparison line. It has every bucket of the period at the sparklines' grain (`fill_dates`, #402), so with periods of equal length its rows' comparison adds up to `totals.comparison`.
- `comparison_start` and `comparison_end` are the comparison period read, by the query's rule (#401).
- `heatmap` is `orders` by weekday × hour.
- Each alert's `amount` equals `sums.amount` of its `detail`: the sum of balances for `overdue_credit_orders`, the sum of the lines' sales amounts without VAT for `lines_below_cost` and `lines_without_cost`, and the sum of refunds for `refund_rate`.
- `refund_rate` appears once per facility where it fires. Its `count` and `amount` are that facility's refunds in the period, and its `detail` is `kind=refunds` filtered by that facility.
- Tiles and alerts the caller may not see are absent (FR-033):
  - margin and cost coverage need the cost privilege;
  - payment tiles need the payments family;
  - sales tiles need the sales family.

## Detail

```
AnalyticsDetailRequest:
  kind: DetailKind         # orders | lines | refunds | credit_notes | payments
  start: date
  end: date
  facility: int | None
  filters: [AnalyticsFilter, ...]
  flag: DetailFlag | None  # overdue (orders) | below_cost, without_cost (lines, cost privilege) | collected, paid_out, store_credit (payments)
  vat: VatTreatment
  sort: str | None         # date | amount | document; "-" = descending (default -date); spec 038 adds stock's own
  skip: int
  limit: int               # 1-100, default 20
  search: str | None       # spec 038, #387: stock only
  price_change_pct: int | None  # spec 038: whole percent, default 10; purchases' price_change flag

AnalyticsDetailResponse:
  as_of: datetime
  items: [AnalyticsDetailItem, ...]
  total: int
  sums: dict               # amount, quantity, discount, cost and margin (the last two when visible) over every page: they equal the aggregate; orders, lines and refunds add amount_with_cost and cost_coverage when visible (#413); receivables' amount is null with analytics.history_missing (#435)
  start: date              # #400: the period run, the request's or the one a saved view resolved to
  end: date
  warnings: [WarningPart, ...]  # #414: receivables only, analytics.history_missing when the month-end was never written

AnalyticsDetailItem:
  kind: DetailKind
  id: int                  # sales_order_id | sales_order_detail_id | customer_refund_id | fiscal_document_id | customer_payment_id
  document_id: int | None  # spec 038: null for stock pairs; the document to open: the order for a line, the refund, the fiscal document, the payment
  folio: str | None
  date: datetime | None    # spec 038: null for stock pairs
  facility: int | None    # spec 038: null only where a kind has none
  customer: int | None
  customer_name: str | None
  salesperson: int | None
  salesperson_name: str | None  # #394: the salesperson's name on every kind with one; #395 fills commission_lines'
  product: int | None
  product_code: str | None
  product_name: str | None
  quantity: Decimal | None
  amount: Decimal | None   # spec 038: null where a kind has no amount; positive: a line's or order's sales amount, a refund's, a credit note's, or a payment's amount in its class (collected net of change, paid out, store credit); the balance with `flag=overdue`; with the request's VAT treatment
  cost: Decimal | None     # cost privilege only; null for uncosted lines
  margin: Decimal | None   # cost privilege only
  payment_method: int | None
  warehouse: int | None    # spec 038
  figures: AnalyticsDetailFigures | None  # spec 038: the kind's own columns; #394: payments and lines too
```

**Flags** select the documents of an alert whose condition isn't a dimension, so `total` equals the alert's `count`:
- `overdue` on `orders`: open credit orders past their due date as of today (spec 033's balance rule). The period is ignored, and `amount` is the balance.
- `below_cost` and `without_cost` on `lines`: lines whose net price is below their cost, or that have no cost. They need the cost privilege.
- `collected`, `paid_out` and `store_credit` on `payments`: the payments of one R6 class. Without a flag, `payments` lists every class.
- A flag on another kind fails request validation (422).

**Which detail figure equals which measure** (same filters, period, scope and VAT):

| Measure | Kind | Detail figure |
|---|---|---|
| gross sales | `lines` | `sums.amount` |
| discounts | `lines` | `sums.discount` |
| units sold | `lines` | `sums.quantity` |
| orders | `orders` | `total` |
| refunds | `refunds` | `sums.amount` |
| units refunded | `refunds` | `sums.quantity` |
| credit notes | `credit_notes` | `sums.amount` |
| collected | `payments`, `flag=collected` | `sums.amount` |
| payments | `payments`, `flag=collected` | `total` |
| refunds paid out | `payments`, `flag=paid_out` | `sums.amount` |
| store credit issued | `payments`, `flag=store_credit` | `sums.amount` |

Derived measures reconcile as their parts: net sales = `lines` − `refunds` − `credit_notes` on `sums.amount`; units = `lines` − `refunds` on `sums.quantity`; cost of sales = `lines` − `refunds` on `sums.cost`; gross margin = `lines` − `refunds` on `sums.margin`. Costed net sales = `lines` − `refunds` on `sums.amount_with_cost` with VAT excluded; the ratios have no drill of their own. Every `amount` is positive; the subtraction is the measure's, never the item's.

**Payments' and lines' own columns** (#394), in `figures.values` as spec 038's kinds carry theirs:
- `payments`: `reference`, `cash_session` (null without one), `verified` (`"true"` once verified, else `"false"`) and `currency` (`MXN`, `USD`, `EUR`).
- `lines`: `unit_price` (the line's stored price before discount, four decimals), `discount` (the line's discount amount, the one `sums.discount` adds up), both with the request's VAT treatment as `amount`; `vat` (the line's VAT, with its document's rounding residual as in the fact) and `order_date` (the order's own date). The confirmation date is already the item's `date`.

**Cost and margin keys**: for callers without the cost privilege, `cost` and `margin` are left out of every item and of `sums` (absent, not null). For holders, an uncosted line has `cost: null`.

**Cost coverage** (#413): `cost` and `margin` add up only the lines that have a cost, while `amount` covers every item, so on `orders`, `lines` and `refunds` `sums` also says how much of the list the cost covers: `amount_with_cost`, the `amount` (with the request's VAT treatment) of the lines that have a cost, counted line by line, so an order or refund with cost on some lines counts only those; and `cost_coverage`, `amount_with_cost` ÷ `amount` to four decimals, null when `amount` is 0. A line has a cost as `cost`, `margin` and the `cost_coverage` measure decide it (the fact's `costed`), so with VAT excluded `amount_with_cost` = `cost` + `margin`. Both cover the whole filtered list, not the page, and are left out of `sums` with `cost` and `margin` for callers without the cost privilege. The other kinds, `orders` with `overdue` included, do not send them. Exports are unchanged: their TOTAL line sums item columns, and neither is one.

A client opens the existing screen for `document_id`: `/sales-orders/{id}`, `/customer-refunds/{id}`, `/fiscal-documents/{id}` or `/customer-payments/{id}`.

## Exports

```
AnalyticsExportRequest:
  format: ExportFormat     # xlsx | pdf | csv
  query: AnalyticsQueryRequest | None
  dashboard: AnalyticsDashboardRequest | None
  detail: AnalyticsDetailRequest | None
  kardex: AnalyticsKardexRequest | None  # spec 038
  customer: AnalyticsCustomerRequest | None  # spec 038

AnalyticsExportResponse:
  analytics_export_id: int
  source: ExportSource     # query | dashboard | detail; spec 038: kardex, customer
  detail_kind: DetailKind | None  # #394: the detail's kind when source is detail
  format: ExportFormat
  status: ExportStatus     # pending | running | ready | failed
  row_count: int | None
  creation_time: datetime
  completion_time: datetime | None
  expiry_time: datetime | None
  download_url: str | None
```

**Sources and formats:**
- Exactly one source per request; otherwise the request is refused with `analytics.export_source_invalid`.
- A dashboard exports to PDF only. A detail export takes every page; its `skip` and `limit` are ignored.

**Small and large exports** (FR-054):
Amended 2026-11-29 (#364): every export answers `202` with `AnalyticsExportResponse`, so the operation has one success body. The OpenAPI declares no file on this route.
- ~~At most 10,000 rows: `200` with the file (`Content-Disposition: attachment`).~~ At most 10,000 rows (and every PDF): written within the request and stored like a background export, so the job comes back `ready` with its `download_url`, `row_count` and `expiry_time`.
- More than 10,000 rows (XLSX, CSV): `202` with `AnalyticsExportResponse`. Poll `GET /analytics/exports/{id}`; when `ready`, download `GET /analytics/exports/{id}/file` until `expiry_time` (24 h).
- Either way the file downloads from `GET /analytics/exports/{id}/file`, for its owner only, until `expiry_time`.

**Detail exports** (#394): each id column is followed by its name: `facility_name` (the facility's), `salesperson_name` (the item's own field, the employee's first and last name), `payment_method_name` (as the ticket prints it, e.g. `Efectivo`) and, on the kinds with a warehouse, `warehouse_name`; empty where the id is. XLSX labels them "Nombre de …". A `payments` export has no `product_code`, `product_name` or `quantity` columns: a payment has no product. Spec 038's `stock` and `receivables` exports leave out the columns that never apply to them too (#425, #427; spec 038 contracts/api.md "Exports"). Payments and lines add their `figures.values` columns after spec 037's, as spec 038's kinds do, and the TOTAL line sums each one `sums` names (`discount` on lines).

**File name** (#394): `GET /analytics/exports/{id}/file` answers `Content-Disposition: attachment; filename="<what>_<start>_<end>.<format>"`, such as `pagos_2026-11-01_2026-11-30.csv`. `<what>` is the detail's kind for a detail (`ventas` orders, `partidas` lines, `devoluciones` refunds, `notas_de_credito` credit notes, `pagos` payments, `existencias` stock, `movimientos` movements, `cartera` receivables, `facturas` invoices, `partidas_sin_facturar` uninvoiced lines, `compras` purchases, `comisiones` commission lines), else the source (`consulta`, `tablero`, `kardex`, `cliente`). The dates are the request's, ISO. ASCII only. The file is still stored under its id.

**The caller's exports** (#394): `GET /analytics/exports?skip=0&limit=20` answers `ListResponse[AnalyticsExportResponse]`, newest `creation_time` first, so a background export is found again after a reload. It is gated as `GET /analytics/exports/{id}`: only the caller's own exports, never another user's, administrators included. It leaves out expired exports (`expiry_time` passed: the single read answers 410, the purge job deletes them) and exports that never finished (`expiry_time` null) begun 24 hours ago or more, which nothing else expires. `limit` is 1–100, default 20.

**PDF** caps at 2,000 table rows. A larger one is refused with `analytics.pdf_too_large`.

**File layout:**
- **XLSX:** sheet "Resumen" holds the title, period, comparison, facility, filters written out, VAT treatment, `as_of`, and the generator's user and name. Every line is in Spanish with names, never ids or keys (#403): a detail is titled with its list's name as mbe-ui shows it, by kind and flag (`orders` + `overdue` is "Pedidos a crédito vencidos", `stock` + `dead` "Inventario sin movimiento", a kind alone its own name such as "Partidas"), a query "Consulta", a kardex "Kardex", a customer "Cliente <name>" and the dashboard "Tablero"; Periodo is `<start> a <end>`, except for the lists that ignore the period, written "Al <date>": `orders` with `overdue` (today), `receivables` (the day they are read at, R8) and `stock` (the end of the period, or today); Sucursal is the facility's name, "Todas" for every facility; Comparación is "Periodo anterior", "Mismo periodo del año pasado" or "Ninguna"; Filtros is each filter as `<dimension>: <values>`, the dimension as mbe-ui names it and the values by name as the query rows label them, with coded values, movement types, buckets and "none" in Spanish as mbe-ui shows them ("Crédito", "Traspaso", "Al corriente", "Sin valor") and a cash session as "Sesión <id>", or "Ninguno". A query with `sort` or `top` adds them as Explorar's definition panel words them (#409): "Ordenar por" `<name> (descendente)` or `(ascendente)`, the measure or dimension by its Spanish name, and "Primeros" with the number of rows. The PDF writes the same lines under its title, a source's own lines included (a kardex's product, warehouse, balances and costs; a customer's name), numbers as it formats them in its table (#434). Sheet "Datos" holds the dimension columns then the measure columns, a frozen header row, an autofilter, typed cells (dates as dates; money as `#,##0.00`; quantities as `#,##0` when whole and `#,##0.####` otherwise, so 12 shows as `12` and 0.47 as `0.47`, the totals row alike (#424); ratios as `0.0%`), and a bold totals row. A detail's coded values (a movement's source, a stock pair's flags, the buckets, statuses and types) are written by their Spanish names here and in the PDF, by their keys in the CSV (#425). VAT treatment is "Incluido" or "Sin IVA" as `vat` asks, except on the lists whose amounts ignore it (#427; spec 038 contracts/api.md "Exports"). A query's column headers are the dimensions' and measures' Spanish names as mbe-ui shows them ("Vendedor", "Ventas netas"), its rows name "none", coded values, weekdays, payment methods and cash sessions as Filtros does ("Sin agente", "Crédito", "Efectivo", "Sesión <id>"), and its remainder row is "(otros)" (#409). With a comparison, each measure is followed by three columns, the engine's `comparison`, `change` and `change_pct` for that row, the remainder and TOTAL alike: "<measure> · comparación" and "<measure> · cambio" in the measure's unit, and "<measure> · cambio %" as a ratio.
- **CSV:** UTF-8 with a BOM, comma separated, ISO dates, dot decimals, raw ratios (0.253). The header row uses the measure and dimension keys, with a final `TOTAL` row; a query's comparison columns are keyed `<measure>_comparison`, `<measure>_change` and `<measure>_change_pct`, and its remainder row is "(otros)" (#409).
- **PDF:**
  - company header, the filters, then the KPIs (dashboard) or the table (query and detail);
  - the charts as inline SVG drawn from the same rows;
  - landscape pages when there are more than 8 columns;
  - headers repeated on every page and a totals row;
  - `Página n de m` page numbers.

## Error codes (added to spec 036's catalog)

They are added to `specs/036-localizable-error-codes/contracts/error-codes.md` under a new `## analytics` section, and to `ErrorCode`.

| Code | Status | Params | Situation |
|---|---|---|---|
| `analytics.too_many_dimensions` | 422 | max: int, given: int | More than three dimensions were requested. |
| `analytics.dimension_not_applicable` | 422 | measure: str, dimension: str | A measure can't be grouped or filtered by a dimension (a payment measure by product). |
| `analytics.period_invalid` | 422 | start: date, end: date, max_days: int | The end is before the start, or the period is longer than five years. |
| `analytics.sort_invalid` | 422 | sort: str | The sort key is neither a requested measure nor a requested dimension. |
| `analytics.export_source_invalid` | 422 | — | An export request must name exactly one source, and a dashboard exports only to PDF. |
| `analytics.pdf_too_large` | 422 | rows: int, max_rows: int | A PDF would hold more than 2,000 table rows; export to XLSX or CSV instead. |
| `analytics.export_not_ready` | 409 | status: enum:ExportStatus | The export is still running or failed. |
| `analytics.export_expired` | 410 | expiry_time: datetime | The export's file was deleted after 24 hours. |

**Reused codes:**
- `auth.forbidden`: a sensitive measure without the cost privilege, or a family without its privilege.
- `facility.other_facility`: another facility without 101.
- `resource.not_found` with resource `analytics_export`: an unknown export, or another user's.
- Unknown measure, dimension, grain or format keys fail request validation (FastAPI's 422 with type `enum`), because the keys are StrEnums published in OpenAPI.

## Changed shapes elsewhere

`SalesOrderResponse` gains `confirmation_time: datetime | None`, when the order was confirmed (null on drafts). The change is additive. No contract doc carries a checked `SalesOrderResponse` block, so nothing else changes.
