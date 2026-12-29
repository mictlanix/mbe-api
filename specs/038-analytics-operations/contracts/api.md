# API contract: Operations analytics (spec 038)

This spec extends spec 037's contract ([`specs/037-business-analytics/contracts/api.md`](../../037-business-analytics/contracts/api.md)). All routes are under `/api/v1/analytics`; every one of them requires authentication, and errors are spec 036 Problems. Money, quantity, ratio, date and `as_of` conventions are spec 037's. **Days** are decimal strings with one decimal.

The pseudo-schemas below are checked against `/openapi.json` by `tests/unit/test_contract_docs.py`.

## Routes

| Method | Path | Gate | Purpose |
|---|---|---|---|
| GET | `/analytics/catalog` | any family | Now also lists this spec's measures and dimensions, each with its `kind` (flow or balance) |
| POST | `/analytics/query` | the family of every measure | Unchanged shape; new measures, dimensions and `stock_options` |
| GET | `/analytics/dashboard` | any family | New tiles and alerts (FR-180) |
| POST | `/analytics/detail` | family + read on the kind | New kinds and flags |
| POST | `/analytics/exports` | as the source | Sources now include `kardex` and `customer` |
| GET | `/analytics/kardex` | inventory | Kardex with value, any range from the history start, paged (FR-104) |
| GET | `/analytics/customers/{customer_id}` | sales or receivables; each section its family | Customer 360 (FR-125) |
| GET | `/analytics/views` | authenticated | The caller's views and those shared with them |
| POST | `/analytics/views` | authenticated; the definition's families | Save a view |
| GET | `/analytics/views/{analytics_view_id}` | owner or shared | One view |
| PATCH | `/analytics/views/{analytics_view_id}` | owner | Rename, change definition, period or sharing |
| DELETE | `/analytics/views/{analytics_view_id}` | owner | Delete, with its schedules |
| POST | `/analytics/views/{analytics_view_id}/run` | owner or shared; the definition's families | Run with the period resolved today, as the caller |
| GET | `/analytics/schedules` | authenticated | The caller's schedules (administrators: all) |
| POST | `/analytics/schedules` | the view's owner | Schedule a view |
| GET | `/analytics/schedules/{analytics_schedule_id}` | owner, administrator | One schedule |
| PATCH | `/analytics/schedules/{analytics_schedule_id}` | owner | Change or enable/disable |
| DELETE | `/analytics/schedules/{analytics_schedule_id}` | owner | Delete (its send history is deleted with it) |
| GET | `/analytics/schedules/{analytics_schedule_id}/sends` | owner, administrator | Send history, newest first, paged |
| GET | `/analytics/recipients` | any analytics family | Active users to share with or send to, paged (#400) |

**Families** (research R17), checked as `require_any_privilege(..., READ)`:
- **Inventory**: 67, 32, 99. Value, turnover, days of inventory and the purchase-sale spread also need the cost privilege (37, 38, 39).
- **Receivables**: 18, 46. **Payables**: 19.
- **Commissions**: 112 for every agent. Without it, a commission agent gets only their own lines (a forced `salesperson` filter: the commission line's earning agent); anyone else gets `auth.forbidden`.
- **Fiscal**: 23, 48. **Purchases**: 20, 75.

Facility scope is spec 037's (FR-061), applied per family as R17 states. The commissions family is the exception (#395): a holder of 112 reads it from every facility, as spec 078's month (`GET /commissions/periods/{y}/{m}`) shows every agent. The `facility` parameter or filter then narrows the agents and is never refused; with no facility named, every agent is read. In a query that also asks for another family's measures, those keep the caller's scope, and naming another facility is refused (`facility.other_facility`) as before. A commission agent without 112 keeps their own lines, in their own scope. `GET /auth/me` reports the agent case as `reads_own_commissions_only`, computed with the same predicate.

## Catalog

```
AnalyticsMeasure:
  key: MeasureKey
  label: str
  unit: str              # money | quantity | count | ratio | days
  family: str            # NEW
  kind: str              # NEW: flow | balance
  sensitive: bool
  vat: bool
  additive: bool
  dimensions: [DimensionKey, ...]
  definition: str        # NEW: the written definition, with caveats such as "at current cost"
```

The three new fields are also added to spec 037's `AnalyticsMeasure` block, since `test_contract_docs` checks both documents against the same component.

`MeasureKey` and `DimensionKey` gain the keys listed in [data-model.md](../data-model.md#catalog-additions). Balance measures:
- The totals row is the value at the period's end.
- Shares are taken within that moment.
- With a date dimension, each bucket holds the value at that bucket's end.

## Query

```
AnalyticsQueryRequest:
  measures: [MeasureKey, ...]
  dimensions: [DimensionKey, ...]
  grain: Grain
  start: date
  end: date
  facility: int | None
  filters: [AnalyticsFilter, ...]
  comparison: Comparison | None
  vat: VatTreatment
  sort: str | None
  top: int | None
  stock_options: StockOptions | None
  fill_dates: bool       # #402: with a date dimension, every bucket of the period (spec 037)

StockOptions:
  velocity_days: int     # 30-365, default 90
  dead_days: int         # 90 | 180 | 365, default 180
  slow_cover_days: int   # 30-730, default 180
  lead_days: int         # 0-120, default settings.restock_lead_days (7)
  cover_days: int        # 1-365, default settings.restock_cover_days (30)
```

Rules beyond spec 037's:
- **Stock dates:** a stock or movement measure whose period starts before `stock_history_start` (2025-02-07) gives `analytics.before_history` (history `stock`).
- **Receivable history:** a receivable balance at a past date reads the stored month-end. A date that is neither a month-end nor today rounds down to the month-end before it, and the response's `definition` shows the moment used: for a query of receivable balances only without a date dimension, `end` is the month-end read and `start` no later than it (so a comparison is the period before that month-end). With a date dimension each bucket's key is its period; a query that also sums a flow keeps its period, over which the flow is summed. A month-end before 2025-01-31 gives `analytics.before_history` (history `receivables`).
- **Month-ends never written** (#414): a past month-end with no stored row and no empty-month marker was never written (after a database refresh, until `snapshot_receivables --from 2025-01` runs). Every receivable measure read there is null, not 0, and the response's `warnings` holds one `analytics.history_missing` naming those month-ends (`month_ends`, ISO dates). With a date dimension only the buckets read there are null; when only the comparison's month-end is missing, only `comparison`, `change` and `change_pct` are. A month-end written with no open order is an honest 0 without a warning; today is read live and never warns. The written month-ends are read in one query per request. The same warning is on the dashboard (top-level `warnings`; only the receivable tiles reading such a month-end are null), the `receivables` detail (an empty list, `sums.amount` null, #435), customer 360 (its `receivable` section and top-level `warnings`; `credit_utilization` and `owed_company` null) and `GET /accounts-receivable?as_of=` (an empty list, `totals.owed`, `overdue` and `buckets` null, #435).
- **Bucket order** (#412): rows by `due_bucket` sort and break ties in bucket order, `overdue`, `1-7`, `8-30`, `31-60`, `60+`, as `aging_bucket` does in spec 037; "none" last. Spec 037's rule for groups only the comparison has (#411) applies to these measures too.
- **DSO and CEI:** they need `start` on a 1st and `end` on a month-end or today; otherwise `analytics.period_not_month_end`.
- **Warehouse on sales** (#387): sale and refund lines carry their warehouse, so a measure read only from them, turnover and days of inventory included, groups and filters by `warehouse`; one that also reads credit notes or payments still gives `analytics.dimension_not_applicable`. An order with lines in two warehouses counts in both rows for `orders` and `average_ticket` (`overlapping` is true), as by product. A line with no warehouse falls under "none". Sales stay scoped by the order's facility and stock by the warehouse's, so under a facility scope a warehouse of another facility shows the scoped facility's sales from it but none of its stock.
- **Today-only measures:** `reserved`, `available` and the payable measures are null at any moment but now.
- **Labels** (#387): a `facility` key's label is the facility's name, and a `movement_type` key's the type's name, as the movements detail's `source` (`sales_order`, `inventory_adjustment`, …). A `supplier` key's label is the supplier's name, and an `issuer` key's the issuer's name, or its RFC when it has none (#399). A `warehouse` key's label is the warehouse's name, and a `commission_participation` key's the participation's name, also on a row the commission lines do not name, such as a filled date bucket (#422). The key itself, the drill value, stays the id, the number or the RFC.
- **Sale price by supplier** (#399): `average_sale_price`, `purchase_sale_spread` and `purchase_sale_spread_pct` take `supplier` as a dimension and a filter, although the sale line fact has no supplier: a sale line counts for a supplier when its product was bought from that supplier in the request's period and scope (the lines the purchase fact sums, by the whole period, not by each date bucket). Grouped by supplier, a product bought from two suppliers counts in both rows, and one bought from none is under "none"; the totals are every sale, as without the grouping. A filter keeps the lines of the products bought from any supplier it names, each line once, and `""` the products bought from none. Every other sales measure still refuses `supplier`, as do the `orders` and `lines` details.
- **Coverage and issuer** (#399): `invoiced_sales`, `uninvoiced_sales`, `invoice_coverage` and `invoicing_lag` refuse `issuer` (`analytics.dimension_not_applicable`). An uninvoiced sale has no issuer, and its facility does not tell which one it will have: each facility has one configured taxpayer (`facility.taxpayer`), but on mbe_dev about a quarter of 2026's invoices of sales were stamped by another one. The measures' definitions say so.
- **Commissions:** a line belongs to its month, so a period starting or ending mid-month reads the whole months it touches, and a `day` or `week` grain is raised to `month` (the response's `definition` shows it). Rows carry `commission_status`. An open month in a query that also includes earlier open months shows only what closing them in order would add (research R11); the `commission_lines` detail lists the same remainders. For a commission agent without 112 the response's `definition` shows the forced `salesperson` filter, which replaces any the caller named. Being a commission agent opens the analytics routes, as a family privilege does.

## Dashboard

`GET /analytics/dashboard` takes an optional repeated `families` (R18):

```
AnalyticsDashboardRequest:
  start: date
  end: date
  facility: int | None
  comparison: Comparison | None
  families: [Family, ...] | None  # sales | payments | inventory | receivables | payables | fiscal | …
```

- **Null or absent** (the default): every family the caller holds, as before.
- **A list**: only the KPIs, series and alerts of those families the caller holds; a family the caller lacks gives nothing, not an error, and an unknown one is a 422. Cost is not a tile group: it still widens the sales and inventory tiles of a holder, and alone it gives nothing, as do bulk, commissions and purchases, which have no tiles.
- Each family's request reads only its own facts; the union of one request per family is the whole dashboard, tile for tile and value for value. The cache key, saved dashboard views and the dashboard export carry the field.

`AnalyticsDashboardResponse` (spec 037) gains these, omitted per family:
- **KPIs:** `stock_value` (cost), `receivable_overdue`, `dso`, `uninvoiced_sales`.
- **Series:**
  - `stock_value_by_facility` (bar, cost);
  - `receivable_overdue_trend` (line, 12 month-ends and now);
  - `top_debtors` (bar, top 10 with others);
  - `collected_vs_due` (bar: due in period, due collected, collected on credit);
  - `invoice_coverage` (bar by facility).
- **Alerts:**
  - `stock_outs` (detail `stock`, flag `stock_out`);
  - `below_reorder` (`stock`, `below_reorder`);
  - `dead_stock` (`stock`, `dead`, cost: amount is the value);
  - `uncosted_stock` (`stock`, `uncosted`);
  - `payables_overdue` (once the cutoff is set): the open POs past due now and their payable. Its `detail` is null, since there is no payables detail kind.

The `overdue_credit_orders` alert of spec 037 is unchanged.

Inventory tiles appear for an inventory reader when the period starts within the stock history (2025-02-07 on). When the comparison period starts before it, `stock_value` has no comparison (`comparison`, `change` and `change_pct` null, and its `drill` has none), since the query refuses one with `analytics.before_history`. The `stock_value` KPI's sparkline is the value at each bucket's end. The inventory alerts count the pairs as of the period's end at the default `StockOptions` (dead after 180 days), from one stock query shared with `stock_value_by_facility`'s totals (R18); each `count` is its detail's `total`. Only `dead_stock` has an `amount`, the dead pairs' value; the others' is null.

## Detail

`DetailKind` gains these kinds:

| Kind | Rows | Flags | Extra read privilege |
|---|---|---|---|
| `stock` | product × warehouse pairs at the moment: on hand, reserved, available, velocity, cover, reorder point, suggested quantity, last movement, cost and value (cost) | `stock_out`, `below_reorder`, `dead`, `slow`, `uncosted` | — |
| `movements` | ledger entries: date, type, document, warehouse, product, quantity | — | 32 |
| `receivables` | open credit orders at the moment: balance, due date, days past due, bucket | `overdue` | 7 |
| `invoices` | fiscal documents: type, status, issuer, series-folio, UUID, issued, stamped, cancelled, subtotal, VAT, total | — | 23 |
| `uninvoiced_lines` | sale lines with their not-invoiced quantity and amount | — | 7 |
| `purchases` | PO lines: date, supplier, product, quantity, unit price, previous price, change, change % | `price_change` | 20 |
| `commission_lines` | spec 025 lines: order, line, product, label, participation, label rate, agent share, base, amount, status | — | — |

`AnalyticsDetailRequest` gains `price_change_pct`, the threshold of the `price_change` flag (R13). The field is also added to spec 037's block.

```
AnalyticsDetailRequest:
  kind: DetailKind
  start: date
  end: date
  facility: int | None
  filters: [AnalyticsFilter, ...]
  flag: DetailFlag | None
  vat: VatTreatment
  sort: str | None
  skip: int
  limit: int
  search: str | None             # NEW (#387): stock only; see below
  price_change_pct: int | None   # NEW: whole percent, 0-1000, default 10; purchases with flag price_change only
```

```
AnalyticsDetailItem:
  kind: DetailKind
  id: int
  document_id: int | None
  folio: str | None
  date: datetime | None
  facility: int | None
  customer: int | None
  customer_name: str | None
  salesperson: int | None
  salesperson_name: str | None  # #394: the salesperson's name on every kind with one; #395 fills commission_lines'
  product: int | None
  product_code: str | None
  product_name: str | None
  quantity: Decimal | None
  amount: Decimal | None
  cost: Decimal | None
  margin: Decimal | None
  payment_method: int | None
  warehouse: int | None
  figures: AnalyticsDetailFigures | None

AnalyticsDetailFigures:
  values: dict
  flags: [DetailFlag, ...] | None   # NEW (#387): stock only, null for other kinds
```

`figures.values` carries the kind's own columns as decimal strings or ISO dates: on hand, cover, bucket, status, rates and the like. The contract lists them per kind, as in the table above, so the shared item shape stays one schema. Sums over every page are in `sums`, as in spec 037.

**Exports** of these kinds hold what the screen shows: spec 037's detail columns, then `warehouse` (stock, movements and purchases), then each `figures.values` column in the order listed below, typed in XLSX (numbers, dates). A figure that repeats an item field (a commission line's `amount`) is not repeated. A stock pair's `value` is a column only with the cost privilege. The TOTAL line holds each column that `sums` names, under `TOTAL` in the first column.
- **Columns that never apply** are left out in every format (#425, #427): a `stock` export has no `document_id`, `folio`, `date`, `customer`, `customer_name`, `salesperson`, `salesperson_name`, `amount`, `margin`, `payment_method` or `payment_method_name`, so it starts at `facility`; a `receivables` export has no `product_code`, `product_name`, `quantity`, `cost`, `margin`, `payment_method` or `payment_method_name`; a `movements` export has no `customer`, `customer_name`, `salesperson`, `salesperson_name`, `amount`, `cost`, `margin`, `payment_method` or `payment_method_name`.
- **Coded values** are written by their Spanish names in XLSX and PDF, and by their keys in the CSV, whose header is keys too (#425): `source` (movements and the kardex) by its movement type as mbe-ui names it ("Pedido", "Devolución", "Traspaso"…, "Movimiento" for a type it doesn't name); `flags` each as Existencias names it ("Agotado", "Por reabastecer", "Sin movimiento", "Lento", "Sin costo"), joined by ", "; `bucket` and `due_bucket` as Filtros writes them ("Al corriente", "Vence en 1–7 días"); an invoice's `type` and `status` and a commission line's `status` likewise; a commission line's `movement` "Venta" or "Devolución"; a payment's `verified` "Sí" or "No".
- **IVA** on the cover (#427): the lists whose amounts ignore `vat` say what they hold. `receivables` (both "Cartera abierta" and "Cartera vencida"), `orders` with `overdue`, `payments` and `commission_lines` say "Incluido"; `purchases`, `stock` and `movements` say "Sin IVA". Every other list says what `vat` asks.

**`stock`** lists the pairs as of the end of the period (now when it reaches today), at the default `StockOptions`, which is what the dashboard's alerts count:
- `id` and `product` are the product, `warehouse` the warehouse, `facility` the warehouse's; `quantity` is on hand; `cost` the unit cost (cost privilege, null when uncosted); `document_id`, `date` and `amount` are null.
- `figures.values`: `on_hand`, `reserved` and `available` (null at a past moment), `in_transit`, `velocity`, `cover`, `reorder_point`, `suggested`, `last_movement`, and `value` (cost privilege only, absent otherwise).
- `figures.flags` (#387): the flags that select the pair, in the order `stock_out`, `below_reorder`, `dead`, `slow`, `uncosted`; empty when none does. A pair is in a flag's list exactly when its flags name it. Exports carry them as a `flags` column, joined by ", ".
- Without a flag, every pair with stock, sales or reservations. Each flag selects R5's pairs.
- `search` (#387) keeps the pairs of the products that `GET /products?search=` finds: code, name, model, SKU or brand containing the text, case-insensitive, or a barcode equal to it trimmed. `sums` and `total` follow it. Any other kind refuses it with a 422 validation error (`analytics_search_kind`).
- `sums`: `quantity` (on hand: `on_hand`, `dead_stock_quantity`, `slow_stock_quantity` or `uncosted_quantity` with the matching flag), `suggested` (`suggested_quantity`), and `value` (cost privilege only: `stock_value`, `dead_stock_value`, …). `total` is the pair count (`stock_out_pairs`, `below_reorder_pairs`).
- `sort`: `date` is the last movement, `amount` the on hand, `document` the product code; and for stock only (#387), `value` the value (needs the cost privilege, else `auth.forbidden` listing 37–39), `cover` the days of cover, `suggested` the suggested quantity and `name` the product name, case-insensitive. Ties keep the code and warehouse order, nulls (an uncosted value, cover without sales) go last either way, and the page is cut after sorting every pair. Another kind given a stock sort gives `analytics.sort_invalid`.

**`movements`** lists the ledger entries of the period:
- `id` is the entry, `document_id` and `folio` its document when it resolves (as spec 030's kardex), `quantity` signed, `amount` null.
- `figures.values`: `movement_type`, `source` (the type's name) and `reference`.
- `sums`: `quantity` (net), `units_in` and `units_out`, equal to the measures. `sort`: `amount` is the quantity, `document` the reference.

**`receivables`** lists the open credit orders the receivable fact sums at the end of the period (now when it reaches today, else the stored month-end on or before it), with flag `overdue` those past due then:
- `id` and `document_id` are the order, `folio` its serial, `date` its confirmation, `facility`, `customer` and `salesperson` the order's; `amount` the balance in base currency.
- `figures.values`: `balance` (in the order's currency), `exchange_rate`, `due_date`, `days_past_due`, `bucket` (aging) and `due_bucket` (forecast).
- `sums`: `amount` (`receivable`, or `receivable_overdue` with the flag). `sort`: `date` is the confirmation, `amount` the balance, `document` the order.

**`invoices`** lists the fiscal documents the invoice fact sums (invoices, credit notes and payment receipts), stamped only unless the request filters by `document_status`, as the query counts them:
- `id` and `document_id` are the fiscal document, `folio` its series-folio, `date` its issue, `facility` the issuing facility; `amount` the invoice's or credit note's lines (with the request's VAT treatment), or a receipt's payment amount.
- `figures.values`: `type` (invoice, credit_note, payment_receipt), `status` (stamped, cancelled, pending), `issuer`, `uuid`, `issued`, `stamped`, `cancelled` (the cancellation date, for a cancelled one), `subtotal`, `vat` and `total`.
- `sums`: `invoiced`, `credited` (#399), `output_vat` and `payment_receipts`, equal to the measures; `total` is `fiscal_documents` (#399), and with a `document_type` filter of `invoice`, `invoices`. `sort`: `amount` is the amount, `document` the fiscal document id.

**`uninvoiced_lines`** lists the sale lines of the period not wholly invoiced by live stamped invoices, from the coverage fact (R12):
- `id` is the sale line, `document_id` and `folio` its order; `quantity` and `amount` are what is not invoiced (the amount with the request's VAT treatment).
- `figures.values`: `sold`, `invoiced` (capped at sold), `invoiced_amount`, `first_invoiced` and `lag_days` (days from the sale to the first invoice; null when none).
- `sums`: `amount` (`uninvoiced_sales`) and `quantity`. `sort`: `amount` is the amount, `document` the order.

**`purchases`** lists the lines the purchase fact sums (R13): lines of confirmed, not cancelled purchase orders dated in the period, each placed by its own warehouse's facility:
- `id` is the purchase order line, `document_id` its purchase order and `folio` the order's number, its id (#399: purchase orders have no serial), `date` the order's confirmation (`modification_time`), `facility` and `warehouse` the line's; `quantity` the line's, `amount` quantity × price × (1 − discount), before tax whatever `vat` says.
- `figures.values`: `supplier`, `supplier_name`, `unit_price` (after discount, before tax), `previous_price`, `change`, `change_pct` (a ratio: 0.1429 is 14.29%) and `received` (from confirmed receipts).
- The previous price is the unit price of the product's purchase before it, by (date, line id), from any supplier, facility or date before the period (`LAG` over the product's history), whatever the request's filters and scope. Lines at price 0 after discount are listed, since they are purchases, but are left out of the history: they have no previous price and are never one.
- Flag `price_change`: the lines whose |change| is more than `price_change_pct` percent (default 10) of the previous price.
- `sums`: `amount` (`purchases`), `quantity` (`purchase_quantity`) and `received` (`received_quantity`). `sort`: `amount` is the amount, `document` the purchase order.
- **Export:** a `purchases` export over more than one day with no filter and no flag is a bulk download under spec 037's rule (FR-055, legacy row 38): it needs Download CSV files (113), as `lines` and `payments` do. No other export needs 113: a `commission_lines` export, for one, needs only the commissions family's read right (112, or being a commission agent for their own lines), as its detail does (#395).

**`commission_lines`** lists spec 025's lines of the months the period touches, as `read_period` gives them (stored once a month is closed, live while it is open):
- `id` is the sale line, `document_id` and `folio` its order, `date` the paid date (a refund's date for a refund line), `facility` the agent's user's, `salesperson` the earning agent and `salesperson_name` their name (whoever reads the line, #395), `quantity` the line's (or the refund's), `amount` the commission.
- `figures.values`: `month`, `status` (provisional, closed), `movement` (sale, refund), `scheme`, `sales_order`, `sales_order_detail`, `customer_refund_detail`, `order_date`, `paid_date`, `order_salesperson`, `order_salesperson_name`, `customer_salesperson`, `customer_salesperson_name` (as spec 078's lines name them, #395), `product`, `label`, `label_name`, `label_rate`, `participation`, `participation_name`, `participation_rate` (the agent's share), `rate`, `price`, `base` (price × quantity, negative for a refund), `share` (paid share, partial-payment scheme), `full_commission` and `amount`.
- `sums`: `amount` (`commission`) and `base` (`commission_base`); `total` is the line count (`commission_lines`). `sort`: `date` is the paid date, `amount` the commission, `document` the order.
- An agent without 112 gets their own lines only, whatever `salesperson` filter they send.

## Kardex

`GET /analytics/kardex?product=&warehouse=&start=&end=&skip=0&limit=100` (limit at most 500).

The same parameters, as `AnalyticsKardexRequest`, are the `kardex` source of `POST /analytics/exports` (spec 037's `AnalyticsExportRequest` gains the field). An export takes every entry of the range; its `skip` and `limit` are ignored. Its Resumen, and the PDF's header alike (#434), names the product (`<code> <name>`) and the warehouse and gives Saldo inicial, Entradas and Salidas before the cover's other lines, and, with the cost privilege, Costo unitario, Valor inicial and Valor final ("Sin costo" when unknown) after them; XLSX writes the figures as number cells, the PDF as it writes quantities and money in its table.

```
AnalyticsKardexRequest:
  product: int
  warehouse: int
  start: date
  end: date
  skip: int
  limit: int             # 1-500, default 100

AnalyticsKardexResponse:
  as_of: datetime
  product: int
  warehouse: int
  warehouse_name: str | None
  start: date
  end: date
  opening: Decimal
  unit_cost: Decimal | None
  rows: [AnalyticsKardexRow, ...]
  total: int
  closing: Decimal
  units_in: Decimal                # NEW (#387): Σ positive quantities over the whole range
  units_out: Decimal               # NEW (#387): −Σ negative quantities over the whole range
  opening_value: Decimal | None    # NEW (#387): opening × unit_cost
  closing_value: Decimal | None    # NEW (#387): closing × unit_cost

AnalyticsKardexRow:
  date: datetime
  movement_type: int
  source: str
  reference: int
  document_id: int | None
  folio: str | None                # NEW (#423): the document's folio; see below
  quantity: Decimal
  balance: Decimal
  value: Decimal | None
  movement_value: Decimal | None   # NEW (#387): quantity × unit_cost, signed
```

- **Folio** (#423): the document's `serial`, the number its own screen shows, as the `movements` detail's `folio` (sales order, customer refund, inventory issue, receipt (also an adjustment's), transfer, physical count, delivery pickup). Null when the entry does not resolve (`document_id` null), when that kind of document has no folio (an itinerary); a purchase order's folio is its id, as in the `purchases` detail (#399) or when the document was never numbered (some legacy transfers). `reference` and `document_id` are unchanged; the folios are read with the documents, one query per document type per page. The export gains a `folio` column after `document_id`.

- **Balances:** `opening` is the balance before `start`; each page's first row continues from the rows skipped.
- **Cost:** `unit_cost`, `value`, `movement_value`, `opening_value` and `closing_value` are present only with the cost privilege.
- **Cost basis** (#387): every value is at `unit_cost`, today's list-0 cost, each rounded to the cent. The ledger keeps no cost per entry, and the costs the system does keep cover only some movements (a sale line's cost at the sale, a purchase receipt's order price, average-cost steps since 2026-10-26), so valuing each entry at its own cost would not add up from the opening value to the closing one. At one cost they do: `opening_value` + Σ `movement_value` = `closing_value`, give or take a cent of rounding per row.
- **Units:** `units_in` and `units_out` sum the whole range whatever the page, so `opening` + `units_in` − `units_out` = `closing`. The export's cover sheet carries them, and with the cost privilege the unit cost and the opening and closing values, each as a number cell ("Sin costo" when uncosted); it names the product as `<code> <name>` and the warehouse by its name (#425). Its `source` column is written as the movements export's is. Its TOTAL line holds the closing value and the range's `movement_value` (closing − opening value).
- **Range:** `start` before 2025-02-07 gives `analytics.before_history`. There is no range cap. An `end` before `start` gives spec 030's `kardex.range_reversed`.
- **Scope:** a warehouse of another facility is refused with `facility.other_facility` unless the caller sees every facility.
- **Uncosted:** with the cost privilege, `unit_cost` and every value are null when the product's cost is 0 or at least the placeholder (R4).

## Customer 360

`GET /analytics/customers/{customer_id}?start=&end=&facility=`

```
AnalyticsCustomerRequest:
  customer: int
  start: date
  end: date
  facility: int | None

AnalyticsCustomerResponse:
  as_of: datetime
  customer: int
  customer_name: str
  start: date
  end: date
  sales: AnalyticsQueryResponse | None
  receivable: AnalyticsQueryResponse | None
  top_products: AnalyticsQueryResponse | None
  last_purchase: datetime | None
  orders_per_month: Decimal | None
  days_between_orders: Decimal | None
  credit_limit: Decimal | None
  credit_utilization: Decimal | None
  owed_company: Decimal | None
  warnings: [WarningPart, ...]   # #414: the receivable section's
```

- **Sections:** each section is the same response the query route gives for its definition, which it echoes with the customer's filter forced. `sales` holds `net_sales` and `refunds`, `collected` (spec 037's payments; payments family) and `gross_margin`, `margin_pct` and `cost_coverage` (cost), with the previous period; `cost_coverage` is null without net sales (#421). `receivable` holds `receivable`, `receivable_current` and `receivable_overdue` at `end`, by `aging_bucket`: now (start = end = today) when `end` is today or later, else the stored month-end on or before `end` (start = end = that month-end), the query's rule (#388). When that month-end is before 2025-01-31 the section and the credit figures are null. When it was never written (#414) the section's values are null with `analytics.history_missing`, which the response's `warnings` repeats, and `credit_utilization` and `owed_company` are null. `top_products` is `net_sales` and `units` (sold − refunded) by product, the top 10 by `-net_sales` (#388).
- **Missing families:** a section is null when the caller lacks its family. Without the payments family `collected` is absent from `sales`; without cost the margin measures are. The route needs the sales or the receivables family (`auth.forbidden` otherwise).
- **Purchase frequency:** over the 12 months up to `end` (from the day after the same date a year earlier): `orders_per_month` is the `orders` measure ÷ 12, two decimals; `days_between_orders` is the window's days (365, or 366 across a February 29) ÷ the same `orders`, two decimals, null with fewer than 2 orders (#388): the same frequency in days, so a customer who stopped buying reads as rarer, not as their old cadence; and `last_purchase` the latest confirmation of an order it counts, null when none. Both need the sales family.
- **Credit:** `credit_limit`, `credit_utilization` and `owed_company` are spec 033's summary for the customer, at the `receivable` section's moment (`GET /accounts-receivable?as_of=`). Credit is company-wide (#388): the limit is one per customer, not per facility, and utilization reads `owed_company`, what the customer owes across every facility, null without a limit. For a facility-scoped reader the `receivable` section stays the facility's, so `owed_company` is the balance to show beside the utilization. Receivables family.
- **Unknown customer:** `resource.not_found`.
- **Export:** `AnalyticsExportRequest.customer` takes `AnalyticsCustomerRequest`. The file has one line per section row and measure: `section`, `row` (the keys' labels joined by " / ", `(others)` or `TOTAL`), `measure`, `value`, `comparison`; then `customer` lines for `last_purchase`, `orders_per_month`, `days_between_orders`, `credit_limit`, `credit_utilization` and `owed_company`, as far as the families allow. In XLSX and PDF (#433) the sections are named as the Cliente 360 screen names them ("Ventas", "Antigüedad del saldo", "Productos más comprados", "Cliente"), the measures as a query export names them ("Ventas netas", "Por cobrar vigente") and the figures as the screen does ("Última compra", "Pedidos por mes", "Días entre compras", "Límite de crédito", "Uso del crédito", "Saldo en toda la empresa"), the aging buckets as Filtros writes them ("Al corriente") and the remainder "(otros)"; the CSV keeps the keys and "(others)". The cover's IVA line says what the amounts hold, since the sales sections never include VAT (the request has no `vat`) and the receivable balances always do: "Sin IVA en ventas; los saldos por cobrar incluyen IVA" with both, "Incluido" with the receivable section only, "Sin IVA" with the sales sections only.
- **Facility scope:** a customer whose orders are all outside the caller's facility scope still opens, but every figure is scoped. Asking for another facility explicitly is refused as in spec 037.

## Saved views

```
AnalyticsViewCreate:
  name: str
  kind: ViewKind         # query | dashboard | detail | customer
  definition: dict
  period: AnalyticsPeriod
  shared_with: [str, ...]
  presentation: dict | None   # #400

AnalyticsViewUpdate:
  name: str | None
  definition: dict | None
  period: AnalyticsPeriod | None
  shared_with: [str, ...] | None
  presentation: dict | None   # given: replaces it; null clears it

AnalyticsPeriod:
  key: RelativePeriod
  days: int | None
  start: date | None
  end: date | None

AnalyticsViewResponse:
  analytics_view_id: int
  name: str
  kind: ViewKind
  owner: str
  definition: dict
  period: AnalyticsPeriod
  shared_with: [str, ...]
  presentation: dict | None
  valid: bool              # #400
  problem: str | None      # the code a run would answer when not valid
  creation_time: datetime
  modification_time: datetime
```

- **Relative periods:** `RelativePeriod` is one of `today`, `yesterday`, `this_week`, `this_month`, `this_quarter`, `this_year`, `last_week`, `last_month`, `last_quarter`, `last_year`, `last_n_days` (needs `days`, 1–3,650; the N days ending today) or `fixed` (needs `start` and `end`, start not after end). `days` goes only with `last_n_days`, and `start`/`end` only with `fixed`; otherwise 422. A `fixed` period whose start follows its end, or any period over five years, is 422 `analytics.period_invalid`, as the routes answer it (#400).
- **Validity:** `valid` and `problem` say whether the view would run today: its period resolved and its definition parsed against the catalog, as a run checks them before querying, with nothing run (#400). `problem` is `analytics.view_invalid` or `analytics.period_invalid`, null when valid. The caller's privileges are not part of it: a run still checks them.
- **Presentation:** `presentation` is the client's own (chart or table, hidden rows, and so on). The server stores it beside the definition and returns it as given, never reading it (#400).
- **Run:** `POST /views/{id}/run` returns the same response as the view's route (query, dashboard, detail or customer). It takes the optional `If-None-Match` and caching of that route. Each answer carries the dates the period resolved to: the query's `definition`, the dashboard's and customer 360's `start` and `end`, and since #400 the detail's `start` and `end`.
- **Sharing:** `shared_with` holds user ids, which must be active users (an unknown or inactive one is `resource.not_found` for `user`). The owner is left out of the list. Only the owner changes or deletes a view; a shared user is refused with `auth.forbidden` (empty `required`), anyone else gets `resource.not_found`. `shared_with` is shown only to the owner; shared users see an empty list.

## Schedules

```
AnalyticsScheduleCreate:
  analytics_view: int
  cadence: Cadence       # daily | weekly | monthly
  weekdays: [int, ...]   # 1 (Monday) to 7; weekly only
  month_day: int | None  # 1-31; monthly only
  time_of_day: time
  format: ExportFormat
  subject: str
  recipients: [str, ...]
  enabled: bool

AnalyticsScheduleUpdate:
  cadence: Cadence | None
  weekdays: [int, ...] | None
  month_day: int | None
  time_of_day: time | None
  format: ExportFormat | None
  subject: str | None
  recipients: [str, ...] | None
  enabled: bool | None

AnalyticsScheduleResponse:
  analytics_schedule_id: int
  analytics_view: int
  view_name: str           # #400
  owner: str               # the view's owner
  owner_name: str | None   # the owner's employee name
  cadence: Cadence
  weekdays: [int, ...]
  month_day: int | None
  time_of_day: time
  format: ExportFormat
  subject: str
  recipients: [str, ...]
  enabled: bool
  next_run_time: datetime
  last_send: AnalyticsLastSend | None   # the latest attempt; null before any

AnalyticsLastSend:
  occurrence: datetime
  outcome: SendOutcome
  code: str | None

AnalyticsSendResponse:
  analytics_send_id: int
  occurrence: datetime
  started_at: datetime
  finished_at: datetime | None
  outcome: SendOutcome   # running | sent | failed | skipped
  code: str | None
  sent_to: [str, ...]
  dropped: [str, ...]
  size: int | None
  row_count: int | None

AnalyticsRecipient:
  user_id: str
  name: str | None         # the employee's name
```

- **Recipients:** user ids, at most 10, each an active user who holds the view's families (and the cost privilege when it has a sensitive measure). Otherwise `analytics.recipient_ineligible`.
- **No recipients:** an empty `recipients` sends to the owner alone, recorded in `sent_to` (#400). When the owner's record has no email the send is skipped with `email.no_recipients`.
- **The list:** each schedule names its view (`view_name`), its owner (`owner`, `owner_name`) and its latest send (`last_send`, as the send history reads it: a row left running over 10 minutes is failed), so an administrator's list needs no other call.
- **Choosing users:** `GET /analytics/recipients?search=&view=&skip=&limit=` (default 20, at most 100) lists active users by user id, `ListResponse[AnalyticsRecipient]`, for any holder of an analytics family. `search` matches part of the user id or the employee name. With `view`, a view the caller can open (`resource.not_found` otherwise), only the users who may receive it, by the rule above, with the view's export checked as its owner (#400).
- **The mail:** the email goes to the address on each user record, with the report attached and a one-line body naming the view, the period and `as_of`.
- **The run job:** `uv run python -m app.jobs.send_scheduled_reports`, every 5 minutes, on the one instance where `SCHEDULED_REPORTS_ENABLED=true`.

## Error codes (added to spec 036's catalog)

| Code | Status | Params | Situation |
|---|---|---|---|
| `analytics.before_history` | 422 | history: str, requested: date, earliest: date | Stock before 2025-02-07, or a receivable month-end before 2025-01-31 |
| `analytics.period_not_month_end` | 422 | measure: str, start: date, end: date | DSO or CEI over a period that doesn't start on a 1st and end on a month-end or today |
| `analytics.view_invalid` | 422 | key: str, reason: str | A saved view no longer validates against the catalog |
| `analytics.recipient_ineligible` | 422 | user: str, family: str | A recipient is inactive or lacks a family the view reads |
| `analytics.attachment_too_large` | 422 | size: int, max_size: int | Recorded on a send whose attachment exceeds 10 MB |
| `analytics.stock_options_invalid` | 422 | option: str, value: int, min: int, max: int | A stock option out of range |
| `analytics.history_missing` | 200 | month_ends: list[date] | A `warnings[]` item: a receivable measure read a past month-end never written; its values are null (#414) |

The catalog goes from 251 to 257 codes.

## Changed shapes elsewhere

None. Spec 033's `order_balances` and `open_credit_orders` gain a keyword (`as_of`) used internally; their routes and responses don't change.
