"""List endpoints must issue a constant number of queries, not one per row (T093).

Every list service originally attached its derived figures inside a loop, which is an N+1: a page
of 20 cost 20-60 extra round trips. The `attach_summary_*` helpers batch each page instead.

These tests assert the count stays **flat** as the page grows. A plain "does it work" test passes
either way, so only a count catches the regression — which is exactly how the N+1 got written in
the first place.
"""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import inventory_documents as inv
from app.services.cash_session_service import attach_relations, attach_summary_amounts
from app.services.credit_note_service import list_credit_notes
from app.services.customer_payment_service import (
    attach_customer_names,
    attach_last_rejections,
    attach_summary_unapplied,
)
from app.services.customer_refund_service import (
    attach_customer_names as refund_customer_names,
)
from app.services.customer_refund_service import (
    attach_payouts as refund_payouts,
)
from app.services.customer_refund_service import (
    attach_summary_totals as refund_summary_totals,
)
from app.services.purchase_order_service import attach_place_names, order_receipts
from app.services.purchase_request_service import (
    _summaries as request_summaries,
)
from app.services.purchase_request_service import (
    attach_last_rejections as request_last_rejections,
)
from app.services.sales_order_service import (
    attach_customer_names as order_customer_names,
)
from app.services.sales_order_service import attach_summary_totals as order_summary_totals
from app.services.sales_quote_service import attach_summary_totals as quote_summary_totals
from app.services.supplier_payment_service import _summaries as payment_summaries


def _db(*result_sets) -> AsyncMock:
    """A session whose `execute` returns the given result sets in order, counting calls."""
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=list(result_sets))
    return db


def _rows(rows: list) -> SimpleNamespace:
    return SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: rows), all=lambda: rows
    )


PAGE_SIZES = [1, 5, 50]


class TestSalesOrders:
    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_a_fixed_number_of_queries_regardless_of_page_size(self, size: int) -> None:
        """Four since spec 033 added credit notes to the balance (#223 made it three with refunds),
        and four for a page of one or of fifty: the credit-note lookup finds no invoice here.

        The number is not the point and never was — what this guards is that it does not grow with
        the page, which is the shape that made these lists slow enough to notice.
        """
        orders = [
            SimpleNamespace(sales_order_id=i, completed=False, cancelled=False, paid=False)
            for i in range(1, size + 1)
        ]
        db = _db(_rows([]), _rows([]), _rows([]), _rows([]))

        await order_summary_totals(db, orders)

        assert db.execute.await_count == 4

    @pytest.mark.asyncio
    async def test_empty_page_issues_no_queries(self) -> None:
        db = _db()

        await order_summary_totals(db, [])

        assert db.execute.await_count == 0

    @pytest.mark.asyncio
    async def test_totals_are_still_attached_to_every_row(self) -> None:
        """Batching must not silently drop the values it exists to compute."""
        orders = [
            SimpleNamespace(sales_order_id=i, completed=True, cancelled=False, paid=False)
            for i in (1, 2)
        ]
        line = SimpleNamespace(
            sales_order=1,
            quantity=Decimal('2'),
            price=Decimal('100'),
            discount_rate=Decimal('0'),
            tax_rate=Decimal('0.16'),
            tax_included=False,
        )
        db = _db(_rows([line]), _rows([]), _rows([]), _rows([]))

        await order_summary_totals(db, orders)

        assert orders[0].__dict__['total'] == Decimal('232.00')
        assert orders[1].__dict__['total'] == Decimal('0.00')
        assert orders[0].__dict__['status'] == 'completed'

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_customer_names_cost_one_query_regardless_of_page_size(
        self, size: int
    ) -> None:
        """#172 — one customer query for the whole page, never one per row."""
        orders = [SimpleNamespace(sales_order_id=i, customer=i) for i in range(1, size + 1)]
        db = _db(_rows([]))

        await order_customer_names(db, orders)

        assert db.execute.await_count == 1

    @pytest.mark.asyncio
    async def test_repeated_customers_share_the_one_lookup(self) -> None:
        """A page of walk-in sales is one customer repeated — it must not be fetched per row."""
        orders = [SimpleNamespace(sales_order_id=i, customer=4) for i in (1, 2, 3)]
        db = _db(_rows([(4, 'PÚBLICO EN GENERAL')]))

        await order_customer_names(db, orders)

        assert db.execute.await_count == 1
        assert [o.__dict__['customer_display_name'] for o in orders] == [
            'PÚBLICO EN GENERAL'
        ] * 3

    @pytest.mark.asyncio
    async def test_a_missing_customer_row_leaves_the_name_null(self) -> None:
        """Null, not a KeyError: the column is cosmetic and must not 500 a whole page."""
        orders = [SimpleNamespace(sales_order_id=1, customer=99)]
        db = _db(_rows([]))

        await order_customer_names(db, orders)

        assert orders[0].__dict__['customer_display_name'] is None

    @pytest.mark.asyncio
    async def test_empty_page_issues_no_customer_query(self) -> None:
        db = _db()

        await order_customer_names(db, [])

        assert db.execute.await_count == 0


class TestSalesQuotes:
    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_one_query_regardless_of_page_size(self, size: int) -> None:
        quotes = [
            SimpleNamespace(
                sales_quote_id=i, completed=False, cancelled=False, due_date=None
            )
            for i in range(1, size + 1)
        ]
        db = _db(_rows([]))

        await quote_summary_totals(db, quotes)

        assert db.execute.await_count == 1


class TestCustomerPayments:
    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_one_query_regardless_of_page_size(self, size: int) -> None:
        payments = [
            SimpleNamespace(customer_payment_id=i, amount=Decimal('100'))
            for i in range(1, size + 1)
        ]
        db = _db(_rows([]))

        await attach_summary_unapplied(db, payments)

        assert db.execute.await_count == 1

    @pytest.mark.asyncio
    async def test_unapplied_reflects_the_batched_aggregate(self) -> None:
        payments = [
            SimpleNamespace(customer_payment_id=1, amount=Decimal('100')),
            SimpleNamespace(customer_payment_id=2, amount=Decimal('50')),
        ]
        db = _db(_rows([(1, Decimal('40'))]))

        await attach_summary_unapplied(db, payments)

        assert payments[0].__dict__['unapplied'] == Decimal('60')
        assert payments[1].__dict__['unapplied'] == Decimal('50')


class TestCustomerRefunds:
    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_one_query_regardless_of_page_size(self, size: int) -> None:
        refunds = [
            SimpleNamespace(customer_refund_id=i, completed=False, cancelled=False)
            for i in range(1, size + 1)
        ]
        db = _db(_rows([]))

        await refund_summary_totals(db, refunds)

        assert db.execute.await_count == 1


class TestCreditNotes:
    """Spec 034: the page and its count, each one query; balances come with the page's rows."""

    @staticmethod
    def _current() -> SimpleNamespace:
        return SimpleNamespace(facility_id=1, administrator=True, user_id='tester')

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_two_queries_regardless_of_page_size(self, size: int) -> None:
        rows = [
            (
                SimpleNamespace(credit_note_id=i, cash_session=None),
                Decimal('100'),
                1,
                Decimal('40'),
                'Cliente',
                'Matriz',
            )
            for i in range(1, size + 1)
        ]
        db = _db(SimpleNamespace(scalar_one=lambda: size), _rows(rows))

        notes, total = await list_credit_notes(db, current=self._current(), open_only=True)

        assert db.execute.await_count == 2
        assert total == size and len(notes) == size

    @pytest.mark.asyncio
    async def test_remaining_comes_from_the_rows_unapplied_amount(self) -> None:
        note = SimpleNamespace(credit_note_id=1, cash_session=None)
        row = (note, Decimal('116'), 1, Decimal('100'), 'Cliente Dos', 'Matriz')
        db = _db(SimpleNamespace(scalar_one=lambda: 1), _rows([row]))

        (listed,), _ = await list_credit_notes(db, current=self._current())

        assert listed.__dict__['remaining'] == Decimal('100')
        assert listed.__dict__['amount'] == Decimal('116')
        assert listed.__dict__['customer_display_name'] == 'Cliente Dos'
        assert listed.__dict__['facility_name'] == 'Matriz'


class TestCashSessions:
    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_two_queries_regardless_of_page_size(self, size: int) -> None:
        sessions = [SimpleNamespace(cash_session_id=i) for i in range(1, size + 1)]
        db = _db(_rows([]), _rows([]))

        await attach_summary_amounts(db, sessions)

        assert db.execute.await_count == 2

    @pytest.mark.asyncio
    async def test_opening_amount_and_methods_are_attached_per_session(self) -> None:
        sessions = [SimpleNamespace(cash_session_id=1), SimpleNamespace(cash_session_id=2)]
        db = _db(
            _rows([(1, Decimal('500'))]),
            _rows([(1, 1, Decimal('1200'))]),
        )

        await attach_summary_amounts(db, sessions)

        assert sessions[0].__dict__['opening_amount'] == Decimal('500')
        assert sessions[0].__dict__['payments_by_method'] == [
            {'method': 1, 'total': Decimal('1200')}
        ]
        assert sessions[1].__dict__['opening_amount'] == Decimal('0')
        assert sessions[1].__dict__['payments_by_method'] == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_expanding_the_fks_costs_two_queries_regardless_of_page_size(
        self, size: int
    ) -> None:
        """#141 — one drawer query and one employee query for the whole page, never per row."""
        sessions = [
            SimpleNamespace(cash_session_id=i, cash_drawer=i, cashier=i, cash_supervisor=None)
            for i in range(1, size + 1)
        ]
        db = _db(_rows([]), _rows([]))

        await attach_relations(db, sessions)

        assert db.execute.await_count == 2

    @pytest.mark.asyncio
    async def test_both_employee_fks_come_from_the_one_employee_query(self) -> None:
        """The cashier and the supervisor are the same table, so they share a single fetch."""
        cashier = SimpleNamespace(employee_id=7)
        supervisor = SimpleNamespace(employee_id=12)
        drawer = SimpleNamespace(cash_drawer_id=5)
        session = SimpleNamespace(
            cash_session_id=1, cash_drawer=5, cashier=7, cash_supervisor=12
        )
        db = _db(_rows([drawer]), _rows([cashier, supervisor]))

        await attach_relations(db, [session])

        assert db.execute.await_count == 2
        assert session.__dict__['cash_drawer_detail'] is drawer
        assert session.__dict__['cashier_detail'] is cashier
        assert session.__dict__['cash_supervisor_detail'] is supervisor
        # The raw FKs survive untouched — see #95.
        assert (session.cash_drawer, session.cashier, session.cash_supervisor) == (5, 7, 12)


class TestDeliveryListsAreFlat:
    """The delivery list endpoints attach nothing per row, so their cost must not track page size.

    `list_orders` issues a count and a page; `pending_deliveries` issues one join, which also
    carries the names a line shows (#326). Written as a
    count assertion rather than a "does it work" test because only a count catches the day someone
    adds a per-row lookup (T101).
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize('page_size', PAGE_SIZES)
    async def test_delivery_order_listing_is_two_queries(self, page_size: int) -> None:
        from app.core.deps import CurrentUser
        from app.services.delivery_order_service import list_orders

        orders = [SimpleNamespace(delivery_order_id=i) for i in range(page_size)]
        db = _db(SimpleNamespace(scalar_one=lambda: page_size), _rows(orders))

        await list_orders(
            db,
            current=CurrentUser(
                user_id='t', session_version=1, administrator=True, facility_id=1, employee_id=7
            ),
            limit=page_size,
        )

        assert db.execute.await_count == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize('page_size', PAGE_SIZES)
    async def test_itinerary_listing_is_two_queries(self, page_size: int) -> None:
        from app.services.delivery_itinerary_service import list_itineraries

        rows = [SimpleNamespace(deliveries_itinerary_id=i) for i in range(page_size)]
        db = _db(SimpleNamespace(scalar_one=lambda: page_size), _rows(rows))

        await list_itineraries(db, limit=page_size)

        assert db.execute.await_count == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize('page_size', PAGE_SIZES)
    async def test_pending_deliveries_is_one_query(self, page_size: int) -> None:
        from datetime import date

        from app.core.deps import CurrentUser
        from app.services.delivery_itinerary_service import pending_deliveries

        pairs = [
            (
                SimpleNamespace(
                    delivery_order_id=i, serial=i, customer=1, ship_to=1, date=None, priority=1
                ),
                SimpleNamespace(
                    delivery_order_detail_id=i,
                    product=1,
                    product_code='X',
                    product_name='Y',
                    warehouse=1,
                    quantity=Decimal('5'),
                    committed_quantity=Decimal('0'),
                    delivered_quantity=Decimal('0'),
                    returned_quantity=Decimal('0'),
                ),
                'Cliente',
                None,
                'Almacén',
            )
            for i in range(page_size)
        ]
        db = _db(_rows(pairs))

        grouped = await pending_deliveries(
            db,
            current=CurrentUser(
                user_id='t', session_version=1, administrator=True, facility_id=1, employee_id=7
            ),
            today=date(2026, 7, 27),
        )

        assert db.execute.await_count == 1
        assert len(grouped['later']) == page_size


class TestPaymentCustomerNames:
    """#270 — one query for the page's customers, however many rows share them."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_one_query_regardless_of_page_size(self, size: int) -> None:
        payments = [SimpleNamespace(customer_payment_id=i, customer=i % 3) for i in range(size)]
        db = _db(_rows([(0, 'A'), (1, 'B'), (2, 'C')]))

        await attach_customer_names(db, payments)

        assert db.execute.await_count == 1
        names = [p.__dict__['customer_display_name'] for p in payments]
        assert names == ['ABC'[i % 3] for i in range(size)]


class TestRefundCustomerNames:
    """#284 — one query for the page's customers, however many rows share them."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_one_query_regardless_of_page_size(self, size: int) -> None:
        refunds = [SimpleNamespace(customer_refund_id=i, customer=i % 3) for i in range(size)]
        db = _db(_rows([(0, 'A'), (1, 'B'), (2, 'C')]))

        await refund_customer_names(db, refunds)

        assert db.execute.await_count == 1
        names = [r.__dict__['customer_display_name'] for r in refunds]
        assert names == ['ABC'[i % 3] for i in range(size)]


class TestRefundPayouts:
    """#286 — one query for the page's credit notes and their payments."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_one_query_regardless_of_page_size(self, size: int) -> None:
        refunds = [SimpleNamespace(customer_refund_id=i) for i in range(1, size + 1)]
        db = _db(_rows([(1, 10, 100, Decimal('-50')), (2, 20, 200, Decimal('50'))]))

        await refund_payouts(db, refunds)

        assert db.execute.await_count == 1
        payouts = [r.__dict__['payout'] for r in refunds]
        assert payouts == ['cash', 'credit_note', *[None] * (size - 2)][:size]


class TestPaymentLastRejections:
    """#310 — one query for the page's rejections, the latest per payment."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_one_query_regardless_of_page_size(self, size: int) -> None:
        payments = [SimpleNamespace(customer_payment_id=i) for i in range(size)]
        older = SimpleNamespace(instance_id=0, comment='old', updater=1, modification_time=1)
        newer = SimpleNamespace(instance_id=0, comment='new', updater=2, modification_time=2)
        db = _db(_rows([older, newer]))

        await attach_last_rejections(db, payments)

        assert db.execute.await_count == 1
        assert payments[0].__dict__['last_rejection']['reason'] == 'new'
        assert all(p.__dict__['last_rejection'] is None for p in payments[1:])


class TestPurchaseRequestLastRejections:
    """#352 — one query for the page's rejections; an approved request needs none."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_one_query_regardless_of_page_size(self, size: int) -> None:
        requests = [SimpleNamespace(purchase_request_id=i, approved=False) for i in range(size)]
        older = SimpleNamespace(instance_id=0, comment='old', updater=1, modification_time=1)
        newer = SimpleNamespace(instance_id=0, comment='new', updater=2, modification_time=2)
        db = _db(_rows([older, newer]))

        await request_last_rejections(db, requests)

        assert db.execute.await_count == 1
        assert (requests[0].rejection_reason, requests[0].rejected_by) == ('new', 2)
        assert all(r.rejection_reason is None for r in requests[1:])

    @pytest.mark.asyncio
    async def test_a_page_of_approved_requests_issues_no_query(self) -> None:
        requests = [SimpleNamespace(purchase_request_id=i, approved=True) for i in range(5)]
        db = _db()

        await request_last_rejections(db, requests)

        assert db.execute.await_count == 0
        assert all(r.rejection_time is None for r in requests)


class TestPurchaseRequestNames:
    """#370 — warehouse, facility and employee names: one query each for the whole page."""

    @staticmethod
    def _requests(size: int) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(
                purchase_request_id=i,
                warehouse=1 + i % 2,
                creator=1,
                updater=i,
                approved=False,
                completed=False,
                cancelled=False,
            )
            for i in range(1, size + 1)
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_five_queries_regardless_of_page_size(self, size: int) -> None:
        warehouse = SimpleNamespace(warehouse_id=1, facility=1, name='W')
        # Warehouses, line counts, rejections, facilities, employees.
        db = _db(_rows([warehouse]), _rows([]), _rows([]), _rows([]), _rows([]))

        await request_summaries(db, self._requests(size))

        assert db.execute.await_count == 5

    @pytest.mark.asyncio
    async def test_names_are_attached_and_a_missing_row_is_null(self) -> None:
        requests = self._requests(2)
        warehouse = SimpleNamespace(warehouse_id=2, facility=1, name='Almacén')
        rejection = SimpleNamespace(instance_id=1, comment='no', updater=1, modification_time=1)
        facility = SimpleNamespace(facility_id=1, name='Matriz')
        ana = SimpleNamespace(employee_id=1, first_name='Ana', last_name='Ruiz')
        db = _db(_rows([warehouse]), _rows([]), _rows([rejection]), _rows([facility]), _rows([ana]))

        await request_summaries(db, requests)

        assert db.execute.await_count == 5
        names = (
            'warehouse_name',
            'facility_name',
            'creator_name',
            'updater_name',
            'rejected_by_name',
        )
        assert [tuple(r.__dict__[n] for n in names) for r in requests] == [
            ('Almacén', 'Matriz', 'Ana Ruiz', 'Ana Ruiz', 'Ana Ruiz'),
            (None, None, 'Ana Ruiz', None, None),
        ]

    @pytest.mark.asyncio
    async def test_line_warehouses_share_the_header_warehouse_query(self) -> None:
        """#378 — the lines' warehouse names add no query; a missing row is null."""
        (request,) = self._requests(1)
        lines = [SimpleNamespace(warehouse=w) for w in (2, 3, None)]
        warehouses = [
            SimpleNamespace(warehouse_id=2, facility=1, name='W2'),
            SimpleNamespace(warehouse_id=3, facility=1, name='W3'),
        ]
        db = _db(_rows(warehouses), _rows([]), _rows([]), _rows([]), _rows([]))

        await request_summaries(db, [request], lines)

        assert db.execute.await_count == 5
        assert [line.__dict__['warehouse_name'] for line in lines] == ['W2', 'W3', None]


class TestSupplierPaymentNames:
    """#370 — facility and creator names: one query each for the whole page."""

    @staticmethod
    def _payments(size: int) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(
                supplier_payment_id=i,
                supplier=1,
                facility=None if i == 2 else 1,
                creator=i,
                cancelled=False,
                amount=Decimal(1),
                serial=i,
            )
            for i in range(1, size + 1)
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_four_queries_regardless_of_page_size(self, size: int) -> None:
        # Supplier names, applied amounts, facilities, creators.
        db = _db(_rows([]), _rows([]), _rows([]), _rows([]))

        await payment_summaries(db, self._payments(size))

        assert db.execute.await_count == 4

    @pytest.mark.asyncio
    async def test_names_are_attached_and_a_missing_row_is_null(self) -> None:
        payments = self._payments(2)
        facility = SimpleNamespace(facility_id=1, name='Matriz')
        ana = SimpleNamespace(employee_id=1, first_name='Ana', last_name='Ruiz')
        db = _db(_rows([]), _rows([]), _rows([facility]), _rows([ana]))

        await payment_summaries(db, payments)

        assert [(p.__dict__['facility_name'], p.__dict__['creator_name']) for p in payments] == [
            ('Matriz', 'Ana Ruiz'),
            (None, None),
        ]


class TestPurchaseOrderReceipts:
    """#355 — an order's receipts and their line counts in one query, however many there are."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_one_query_regardless_of_receipt_count(self, size: int) -> None:
        rows = [(i, 1, 1, i % 2 == 0, False, 3) for i in range(size)]
        db = _db(_rows(rows))

        receipts = await order_receipts(db, 7)

        assert db.execute.await_count == 1
        assert [r['status'] for r in receipts[:2]] == ['completed', 'draft'][: len(receipts)]


class TestPurchaseOrderPlaceNames:
    """#378 — the lines' and receipts' warehouse names in one query, the receipts' facility names
    in another, however many lines and receipts the order has."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_two_queries_regardless_of_line_and_receipt_count(self, size: int) -> None:
        lines = [SimpleNamespace(warehouse=i) for i in range(size)]
        receipts = [{'warehouse': i, 'facility': i} for i in range(size)]
        db = _db(_rows([]), _rows([]))

        await attach_place_names(db, lines, receipts)

        assert db.execute.await_count == 2

    @pytest.mark.asyncio
    async def test_no_receipts_cost_one_query_and_nothing_costs_none(self) -> None:
        line = SimpleNamespace(warehouse=1)
        db = _db(_rows([SimpleNamespace(warehouse_id=1, name='W1')]))

        await attach_place_names(db, [line], [])

        assert db.execute.await_count == 1
        assert line.__dict__['warehouse_name'] == 'W1'
        await attach_place_names(_db(), [], [])

    @pytest.mark.asyncio
    async def test_names_are_attached_and_a_missing_row_is_null(self) -> None:
        lines = [SimpleNamespace(warehouse=1), SimpleNamespace(warehouse=9)]
        receipts = [{'warehouse': 1, 'facility': 1}, {'warehouse': 9, 'facility': 9}]
        db = _db(
            _rows([SimpleNamespace(warehouse_id=1, name='W1')]),
            _rows([SimpleNamespace(facility_id=1, name='Matriz')]),
        )

        await attach_place_names(db, lines, receipts)

        assert [line.__dict__['warehouse_name'] for line in lines] == ['W1', None]
        assert [(r['warehouse_name'], r['facility_name']) for r in receipts] == [
            ('W1', 'Matriz'),
            (None, None),
        ]


class TestInventoryDocumentNames:
    """#327-#329, #368, #370 — warehouse, facility, creator and updater names: one query each
    for the whole page."""

    @staticmethod
    def _transfers(size: int) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(
                facility=1, warehouse=1, warehouse_to=i, creator=i, updater=size + 1 - i
            )
            for i in range(1, size + 1)
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_three_queries_regardless_of_page_size(self, size: int) -> None:
        db = _db(_rows([]), _rows([]), _rows([]))

        await inv.attach_names(db, inv.TRANSFER, self._transfers(size))

        assert db.execute.await_count == 3

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_counts_take_three_queries_regardless_of_page_size(self, size: int) -> None:
        """#368 — the count list rows, and #370's single count, share one employee query."""
        counts = [
            SimpleNamespace(facility=1, warehouse=i, creator=i, updater=i + 1)
            for i in range(1, size + 1)
        ]
        db = _db(_rows([]), _rows([]), _rows([]))

        await inv.attach_names(db, inv.COUNT, counts)

        assert db.execute.await_count == 3

    @pytest.mark.asyncio
    async def test_empty_page_issues_no_queries(self) -> None:
        db = _db()

        await inv.attach_names(db, inv.TRANSFER, [])

        assert db.execute.await_count == 0

    @pytest.mark.asyncio
    async def test_names_are_attached_and_a_missing_row_is_null(self) -> None:
        documents = self._transfers(2)
        warehouse = SimpleNamespace(warehouse_id=1, name='Almacén')
        facility = SimpleNamespace(facility_id=1, name='Matriz')
        employee = SimpleNamespace(employee_id=1, first_name='Ana', last_name='Ruiz')
        db = _db(_rows([warehouse]), _rows([facility]), _rows([employee]))

        await inv.attach_names(db, inv.TRANSFER, documents)

        names = (
            'warehouse_name',
            'warehouse_to_name',
            'facility_name',
            'creator_name',
            'updater_name',
        )
        assert [tuple(d.__dict__[n] for n in names) for d in documents] == [
            ('Almacén', 'Almacén', 'Matriz', 'Ana Ruiz', None),
            ('Almacén', None, 'Matriz', None, 'Ana Ruiz'),
        ]


class TestDeliveryOrderNames:
    """#324, #325 — one query per kind of name for the whole page, never one per row."""

    @staticmethod
    def _orders(size: int) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(delivery_order_id=i, customer=i % 3, ship_to=i % 2, facility=1)
            for i in range(size)
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_three_queries_regardless_of_page_size(self, size: int) -> None:
        from app.services.delivery_order_service import attach_names

        orders = self._orders(size)
        address = SimpleNamespace(
            address_id=1,
            street='Av. Reforma',
            exterior_number='100',
            interior_number=None,
            neighborhood='Centro',
            city=None,
            state='CDMX',
        )
        db = _db(_rows([(0, 'A'), (1, 'B'), (2, 'C')]), _rows([address]), _rows([(1, 'Matriz')]))

        await attach_names(db, orders)

        assert db.execute.await_count == 3
        assert [o.__dict__['customer_display_name'] for o in orders] == [
            'ABC'[i % 3] for i in range(size)
        ]
        assert [o.__dict__['ship_to_label'] for o in orders] == [
            'Av. Reforma 100, Centro, CDMX' if i % 2 else None for i in range(size)
        ]
        assert all(o.__dict__['facility_name'] == 'Matriz' for o in orders)

    @pytest.mark.asyncio
    async def test_a_page_of_counter_pickups_skips_the_address_query(self) -> None:
        from app.services.delivery_order_service import attach_names

        orders = [SimpleNamespace(delivery_order_id=1, customer=1, ship_to=None, facility=1)]
        db = _db(_rows([(1, 'A')]), _rows([(1, 'Matriz')]))

        await attach_names(db, orders)

        assert db.execute.await_count == 2
        assert orders[0].__dict__['ship_to_label'] is None

    @pytest.mark.asyncio
    async def test_empty_page_issues_no_queries(self) -> None:
        from app.services.delivery_order_service import attach_names

        db = _db()

        await attach_names(db, [])

        assert db.execute.await_count == 0


class TestItineraryNames:
    """#343 — vehicle, operator and warehouse names: one query each for the whole page."""

    @staticmethod
    def _itineraries(size: int) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(vehicle=i % 2 or None, vehicle_operator=1, warehouse=1)
            for i in range(size)
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', [2, 5, 50])
    async def test_three_queries_regardless_of_page_size(self, size: int) -> None:
        from app.services.delivery_itinerary_service import attach_names

        itineraries = self._itineraries(size)
        vehicle = SimpleNamespace(vehicle_id=1, nickname='Torton', license_plate='ABC-123')
        driver = SimpleNamespace(first_name='Chofer', last_name='Gomez')
        db = _db(_rows([vehicle]), _rows([(1, driver)]), _rows([(1, 'Almacén')]))

        await attach_names(db, itineraries)

        assert db.execute.await_count == 3
        assert [i.__dict__['vehicle_name'] for i in itineraries] == [
            'Torton · ABC-123' if n % 2 else None for n in range(size)
        ]
        assert all(i.__dict__['vehicle_operator_name'] == 'Chofer Gomez' for i in itineraries)
        assert all(i.__dict__['warehouse_name'] == 'Almacén' for i in itineraries)

    @pytest.mark.asyncio
    async def test_empty_page_issues_no_queries(self) -> None:
        from app.services.delivery_itinerary_service import attach_names

        db = _db()

        await attach_names(db, [])

        assert db.execute.await_count == 0


class TestItineraryStops:
    """#343 — an itinerary's stops and lines cost four queries, never one per stop or line."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_four_queries_regardless_of_stop_count(self, size: int) -> None:
        from app.services.delivery_itinerary_service import stops_with_lines

        stops = [
            SimpleNamespace(deliveries_itinerary_stop_id=i, delivery_order=i) for i in range(size)
        ]
        lines = [
            (SimpleNamespace(deliveries_itinerary_stop=i), 100 + i, 'P1', 'Producto Uno', 1)
            for i in range(size)
            for _ in range(2)
        ]
        unit = SimpleNamespace(
            sat_unit_of_measurement_id='H87', name='Pieza', description=None, symbol='pz'
        )
        db = _db(
            _rows(stops),
            _rows(lines),
            _rows([(1, unit)]),
            _rows([(i, 'Cliente', None) for i in range(size)]),
        )

        await stops_with_lines(db, 1)

        assert db.execute.await_count == 4
        assert [s.__dict__['delivery_orders'] for s in stops] == [[i, 100 + i] for i in range(size)]
        assert all(len(s.__dict__['lines']) == 2 for s in stops)
        assert all(s.__dict__['customer_display_name'] == 'Cliente' for s in stops)


class TestReceivableSalespersonNames:
    """#363: the drill-down names each order's salesperson in one query, however many orders."""

    @staticmethod
    def _document(i: int, salesperson: int | None):
        from datetime import datetime

        from app.enums import CurrencyCode
        from app.services.accounts_service import Document

        return Document(
            id=i, party=1, serial=i, date=datetime(2026, 1, 1), due_date=None, facility=1,
            facility_code='F1', salesperson=salesperson, linked=(), currency=CurrencyCode.MXN,
            exchange_rate=Decimal(1), total=Decimal(1), deductions=Decimal(0),
            applied=Decimal(0), balance=Decimal(1),
        )  # fmt: skip

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_one_query_regardless_of_document_count(self, size: int) -> None:
        from datetime import date

        from app.services.accounts_service import _document_rows

        # Salesperson 99 has no employee row left: its name is null, as sales_agent_name would be.
        documents = [self._document(i, 7 if i % 2 else 99) for i in range(size)]
        ana = SimpleNamespace(employee_id=7, first_name='Ana', last_name='Ruiz')
        db = _db(_rows([ana]))

        rows = await _document_rows(db, documents, date(2026, 1, 1))

        assert db.execute.await_count == 1
        assert [r['salesperson_name'] for r in rows] == [
            'Ana Ruiz' if i % 2 else None for i in range(size)
        ]

    @pytest.mark.asyncio
    async def test_no_query_when_nothing_has_a_salesperson(self) -> None:
        from datetime import date

        from app.services.accounts_service import _document_rows

        db = _db()

        rows = await _document_rows(db, [self._document(1, None)], date(2026, 1, 1))

        assert db.execute.await_count == 0
        assert rows[0]['salesperson_name'] is None


class TestSalesDocumentNames:
    """#370 — the names beside a sales document's ids: one query per kind of name, for the
    document and all its lines or for a whole page, never one per row."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_one_query_per_kind_and_null_for_a_missing_row(self, size: int) -> None:
        from app.models.core import Employee, Facility
        from app.services import fk_expansion

        # Facility 2 and employee 2 have no row left; employee is null on every other object.
        objects = [
            SimpleNamespace(facility=1 + i % 2, employee=None if i % 2 else 2) for i in range(size)
        ]
        db = _db(_rows([SimpleNamespace(facility_id=1, name='Matriz')]), _rows([]))

        await fk_expansion.attach_names(
            db,
            objects,
            {
                'facility_name': ('facility', Facility.facility_id, fk_expansion.row_name),
                'employee_name': ('employee', Employee.employee_id, fk_expansion.employee_name),
            },
        )

        assert db.execute.await_count == 2
        assert [o.facility_name for o in objects] == [
            None if i % 2 else 'Matriz' for i in range(size)
        ]
        assert {o.employee_name for o in objects} == {None}

    @pytest.mark.asyncio
    async def test_no_query_for_no_objects_or_only_null_ids(self) -> None:
        from app.models.core import Warehouse
        from app.services import fk_expansion

        names = {'warehouse_name': ('warehouse', Warehouse.warehouse_id, fk_expansion.row_name)}
        line = SimpleNamespace(warehouse=None)
        db = _db()

        await fk_expansion.attach_names(db, [], names)
        await fk_expansion.attach_names(db, [line], names)

        assert db.execute.await_count == 0
        assert line.warehouse_name is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_a_sales_order_and_its_lines_cost_four_queries(self, size: int) -> None:
        from app.services import sales_order_service

        lines = [SimpleNamespace(warehouse=i) for i in range(size)]
        order = SimpleNamespace(facility=1, point_sale=1, salesperson=1, lines=lines)
        db = _db(*[_rows([])] * 4)

        await sales_order_service.attach_names(db, order)

        assert db.execute.await_count == 4

    @pytest.mark.asyncio
    async def test_a_sales_quote_costs_three_queries(self) -> None:
        from app.services import sales_quote_service

        db = _db(*[_rows([])] * 3)

        await sales_quote_service.attach_names(
            db, SimpleNamespace(customer=1, facility=1, salesperson=1)
        )

        assert db.execute.await_count == 3

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_a_refund_and_its_lines_cost_two_queries(self, size: int) -> None:
        from app.services import customer_refund_service

        lines = [SimpleNamespace(warehouse=i) for i in range(size)]
        db = _db(_rows([]), _rows([]))

        await customer_refund_service.attach_names(db, SimpleNamespace(facility=1, lines=lines))

        assert db.execute.await_count == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_a_page_of_payments_costs_three_queries(self, size: int) -> None:
        """The facilities, the cash sessions and their cashiers (#394), whatever the page's size."""
        from app.services import customer_payment_service

        sessions = [SimpleNamespace(cash_session_id=i, cashier=i) for i in range(size)]
        db = _db(_rows(sessions), _rows([]), _rows([]))

        await customer_payment_service.attach_names(
            db, [SimpleNamespace(facility=i, cash_session=i) for i in range(size)]
        )

        assert db.execute.await_count == 3

    @pytest.mark.asyncio
    async def test_an_expense_voucher_costs_one_query(self) -> None:
        from app.services import expense_voucher_service

        db = _db(_rows([]))

        await expense_voucher_service.attach_names(db, SimpleNamespace(facility=1))

        assert db.execute.await_count == 1

    @pytest.mark.asyncio
    async def test_a_fiscal_document_costs_two_queries(self) -> None:
        from app.services import fiscal_document_service

        db = _db(_rows([]), _rows([]))

        await fiscal_document_service.attach_names(db, SimpleNamespace(customer=1, facility=1))

        assert db.execute.await_count == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_delivery_lines_and_events_cost_one_query_each(self, size: int) -> None:
        from app.services import delivery_order_service

        db = _db(_rows([]), _rows([]))

        await delivery_order_service.attach_line_names(
            db, [SimpleNamespace(warehouse=i) for i in range(size)]
        )
        await delivery_order_service.attach_event_names(
            db, [SimpleNamespace(employee=i) for i in range(size)]
        )

        assert db.execute.await_count == 2


class TestCatalogNames:
    """#370 — the names beside a catalog response's ids: one query for a whole page or period
    view, never one per row, and none where the route has already read the named row."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_a_commission_period_costs_one_query(self, size: int) -> None:
        from app.services import commission_service

        # Employee 2 has no row left.
        lines = [
            SimpleNamespace(salesperson=1 + i % 2, order_salesperson=1, customer_salesperson=2)
            for i in range(size)
        ]
        totals = [SimpleNamespace(salesperson=1), SimpleNamespace(salesperson=2)]
        ana = SimpleNamespace(employee_id=1, first_name='Ana', last_name='Ruiz')
        db = _db(_rows([ana]))

        await commission_service.attach_period_names(
            db, SimpleNamespace(lines=lines, totals=totals)
        )

        assert db.execute.await_count == 1
        assert [line.salesperson_name for line in lines] == [
            None if i % 2 else 'Ana Ruiz' for i in range(size)
        ]
        assert {line.order_salesperson_name for line in lines} == {'Ana Ruiz'}
        assert {line.customer_salesperson_name for line in lines} == {None}
        assert [t.salesperson_name for t in totals] == ['Ana Ruiz', None]

    @pytest.mark.asyncio
    async def test_an_empty_commission_period_costs_no_query(self) -> None:
        from app.services import commission_service

        db = _db()

        await commission_service.attach_period_names(db, SimpleNamespace(lines=[], totals=[]))

        assert db.execute.await_count == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_a_list_of_agent_rates_costs_one_query(self, size: int) -> None:
        from app.services import commission_service

        db = _db(_rows([]))

        await commission_service.attach_rate_names(
            db, [SimpleNamespace(salesperson=i) for i in range(size)]
        )

        assert db.execute.await_count == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', PAGE_SIZES)
    async def test_a_supplier_names_its_agreements_without_a_query(self, size: int) -> None:
        from unittest.mock import patch

        from app.services import supplier_service

        supplier = SimpleNamespace(supplier_id=1, name='Proveedora')
        agreements = [SimpleNamespace(supplier=1) for _ in range(size)]
        db = _db()

        with patch.object(
            supplier_service, '_get_links', AsyncMock(return_value=([], [], [], agreements))
        ):
            await supplier_service._attach_links(db, supplier, frozenset())

        assert db.execute.await_count == 0
        assert {a.supplier_name for a in agreements} == ({'Proveedora'} if size else set())
