"""Spec 038, T039: commissions against real tables (SQLite), research R11 and R17.

March 2026 is closed: agent 1 sold order A (10000, 1% label, lifetime share 100%), so March stores
one line of 100.00. April is open: agent 2 sold order B (5000) to agent 1's customer, which splits
25.00 each, and half of order A came back on April 5, -50.00 for agent 1. Agent 1's user works in
facility 1; agent 2 has no user until a test gives them one.
"""

from collections.abc import Iterator
from datetime import datetime
from decimal import Decimal
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import CurrentUser, get_current_user, get_signed_in_user
from app.enums import AccessRight, EntityStatus, SystemObject
from app.main import app as fastapi_app
from app.models.commission import Commission
from app.models.user import AccessPrivilege, User, UserSettings
from app.services import commission_service
from app.services.analytics import cache
from tests.analytics_export import export
from tests.integration.commission_seed import (
    AGENT_A,
    AGENT_B,
    order,
    pay,
    refund,
    setup_commissions,
)
from tests.integration.detail_export import assert_export_matches
from tests.integration.seed import seed_facility
from tests.problem import assert_problem

pytestmark = pytest.mark.usefixtures('seeded')

URL = '/api/v1/analytics'
PERIOD = {'start': '2026-03-01', 'end': '2026-04-30'}
ADMIN = CurrentUser(
    user_id='tester', session_version=1, administrator=True, facility_id=1, employee_id=1
)
D = Decimal


def _caller(employee: int) -> CurrentUser:
    return CurrentUser(
        user_id='tester', session_version=1, administrator=False, facility_id=1,
        employee_id=employee,
    )  # fmt: skip


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
    cache.responses.clear()
    yield
    cache.responses.clear()


@pytest.fixture
async def book(db: AsyncSession) -> dict[str, int]:
    await setup_commissions(db)
    db.add(UserSettings(user_id='tester', facility_id=1))
    order_a, line_a = await order(
        db, paid=True, zeroed=datetime(2026, 3, 9), when=datetime(2026, 3, 2)
    )
    with patch.object(commission_service, 'local_now', return_value=datetime(2026, 4, 2)):
        await commission_service.close(db, 2026, 3, current=ADMIN)
    order_b, _ = await order(
        db, salesperson=AGENT_B, price='5000', paid=True, zeroed=datetime(2026, 4, 10),
        when=datetime(2026, 4, 8),
    )  # fmt: skip
    await refund(db, order_a, line_a, quantity='0.5', price='10000', when=datetime(2026, 4, 5))
    return {'a': order_a, 'b': order_b}


async def _query(client: AsyncClient, *measures: str, **body: object) -> dict:
    response = await client.post(
        f'{URL}/query', json={'measures': list(measures), **PERIOD, **body}
    )
    assert response.status_code == 200, response.text
    return response.json()


def _rows(body: dict, measure: str = 'commission') -> dict[tuple, Decimal]:
    return {
        tuple(k['value'] for k in row['keys']): D(row['values'][measure]) for row in body['rows']
    }


def _as(caller: CurrentUser) -> None:
    fastapi_app.dependency_overrides[get_current_user] = lambda: caller


async def _grant(db: AsyncSession, *objects: SystemObject) -> None:
    for system_object in objects:
        db.add(
            AccessPrivilege(
                user_id='tester', system_object=int(system_object), privileges=AccessRight.READ
            )
        )
    await db.commit()


# ── Spec 025's figures ────────────────────────────────────────────────────────


async def test_a_closed_month_reads_its_stored_lines(
    client: AsyncClient, db: AsyncSession, book: dict[str, int]
) -> None:
    # A later rate change cannot reach a closed month.
    await db.execute(update(Commission).values(commission_rate=D('0.05')))
    await db.commit()

    body = await _query(
        client, 'commission', 'commission_lines',
        dimensions=['commission_status', 'salesperson'],
        filters=[{'dimension': 'date', 'values': ['2026-03-01']}], grain='month',
    )  # fmt: skip

    assert _rows(body) == {('closed', str(AGENT_A)): D('100.00')}
    stored = await commission_service.read_period(db, 2026, 3)
    assert stored.status == 'closed'
    assert D(body['totals']['values']['commission']) == sum(x.commission for x in stored.lines)


async def test_an_open_month_equals_the_live_computation(
    client: AsyncClient, db: AsyncSession, book: dict[str, int]
) -> None:
    """April is the first open month of this query, so it is spec 025's live month as it is. A
    later open month of a query shows only the in-order remainder (the tests below)."""
    body = await _query(
        client, 'commission', 'commission_base',
        dimensions=['commission_status', 'salesperson', 'commission_participation'],
        filters=[{'dimension': 'date', 'values': ['2026-04-01']}], grain='month',
    )  # fmt: skip

    computed = await commission_service.compute(db, 2026, 4)
    expected: dict[tuple, Decimal] = {}
    for x in computed:
        key = ('provisional', str(x.salesperson), str(x.participation))
        expected[key] = expected.get(key, D(0)) + x.commission
    assert _rows(body) == expected
    assert expected == {
        ('provisional', str(AGENT_A), '1'): D('-50.00'),
        ('provisional', str(AGENT_A), '3'): D('25.00'),
        ('provisional', str(AGENT_B), '2'): D('25.00'),
    }
    assert D(body['totals']['values']['commission_base']) == sum(x.total for x in computed)


# ── Several open months: counted as if closed in order ───────────────────────


async def _by_month_and_detail(client: AsyncClient, period: dict) -> tuple[dict, dict]:
    response = await client.post(
        f'{URL}/query', json={'measures': ['commission'], 'dimensions': ['date'], **period}
    )
    assert response.status_code == 200, response.text
    detail = await client.post(
        f'{URL}/detail', json={'kind': 'commission_lines', **period, 'limit': 100}
    )
    assert detail.status_code == 200, detail.text
    return response.json(), detail.json()


async def test_a_later_open_month_does_not_count_an_earlier_one_again(
    client: AsyncClient, db: AsyncSession
) -> None:
    """February is closed, so March and April are both open. Spec 025's live April picks up
    March's sale too, as if March were closed with nothing; in one query April adds only what
    closing March first would leave, here nothing."""
    await setup_commissions(db)
    with patch.object(commission_service, 'local_now', return_value=datetime(2026, 3, 2)):
        await commission_service.close(db, 2026, 2, current=ADMIN)
    await order(db, paid=True, zeroed=datetime(2026, 3, 9), when=datetime(2026, 3, 2))
    live_april = await commission_service.compute(db, 2026, 4)

    body, detail = await _by_month_and_detail(client, {'start': '2026-03-01', 'end': '2026-04-30'})

    assert sum(x.commission for x in live_april) == D('100.00')
    assert _rows(body) == {('2026-03-01',): D('100.00')}
    assert D(body['totals']['values']['commission']) == D('100.00')
    assert D(detail['sums']['amount']) == D('100.00') and detail['total'] == 1


async def test_with_no_month_closed_a_later_refund_counts_in_its_own_month(
    client: AsyncClient, db: AsyncSession
) -> None:
    """#301: nothing closed, paid in March, part refunded in April. April deducts the refund, as
    closing March first would, and the in-order deduction leaves it whole."""
    await setup_commissions(db)
    order_id, line_id = await order(
        db, paid=True, zeroed=datetime(2026, 3, 9), when=datetime(2026, 3, 2)
    )
    await refund(db, order_id, line_id, quantity='0.3', price='10000', when=datetime(2026, 4, 2))

    body, detail = await _by_month_and_detail(client, {'start': '2026-03-01', 'end': '2026-04-30'})

    assert _rows(body) == {('2026-03-01',): D('100.00'), ('2026-04-01',): D('-30.00')}
    assert D(detail['sums']['amount']) == D('70.00') and detail['total'] == 2


async def test_partial_payments_over_open_months_add_up_to_the_commission(
    client: AsyncClient, db: AsyncSession
) -> None:
    """Partial-payment scheme, nothing closed: 40% paid in March, the rest in April. Each live
    month gives the commission on everything paid so far; in one query April adds the 60%."""
    await setup_commissions(db, scheme=2)
    order_id, _ = await order(db, when=datetime(2026, 3, 2))
    await pay(db, order_id, '4000', datetime(2026, 3, 10))
    await pay(db, order_id, '6000', datetime(2026, 4, 10))
    live = {m: await commission_service.compute(db, 2026, m) for m in (3, 4)}

    body, detail = await _by_month_and_detail(client, {'start': '2026-03-01', 'end': '2026-04-30'})

    assert [sum(x.commission for x in live[m]) for m in (3, 4)] == [D('40.00'), D('100.00')]
    assert _rows(body) == {('2026-03-01',): D('40.00'), ('2026-04-01',): D('60.00')}
    assert D(detail['sums']['amount']) == D(body['totals']['values']['commission']) == D('100.00')
    assert [i['amount'] for i in detail['items']] == ['60.00', '40.00']
    assert [i['figures']['values']['amount'] for i in detail['items']] == ['60.00', '40.00']


async def test_by_agent_label_participation_and_month(
    client: AsyncClient, book: dict[str, int]
) -> None:
    """Legacy question 37: what each agent earned, from which label and participation, by month;
    the rows add up to the total."""
    by_source = await _query(
        client, 'commission', dimensions=['salesperson', 'label', 'commission_participation']
    )
    by_month = await _query(client, 'commission', dimensions=['date', 'label'], grain='month')

    total = D(by_source['totals']['values']['commission'])
    assert sum(_rows(by_source).values()) == total == sum(_rows(by_month).values())
    assert {keys[1] for keys in _rows(by_source)} == {'1'}  # one label, three participations
    assert {keys[2] for keys in _rows(by_source)} == {'1', '2', '3'}
    assert {keys[0] for keys in _rows(by_month)} == {'2026-03-01', '2026-04-01'}


async def test_participations_are_named_on_every_filled_month(
    client: AsyncClient, book: dict[str, int]
) -> None:
    """#422: a month with no line of a participation still names it, not by its id."""
    body = await _query(
        client, 'commission', dimensions=['date', 'commission_participation'], grain='month',
        start='2026-02-01', fill_dates=True,
    )  # fmt: skip

    keys = [row['keys'][1] for row in body['rows']]
    assert {k['value'] for k in keys} == {'1', '2', '3'}
    assert len(keys) > len({k['value'] for k in keys}), 'some month has no line of one'
    assert all(k['label'] != k['value'] for k in keys)


async def test_by_date_commissions_use_month_grain(
    client: AsyncClient, book: dict[str, int]
) -> None:
    body = await _query(client, 'commission', dimensions=['date'], grain='day')

    assert body['definition']['grain'] == 'month'
    assert _rows(body) == {('2026-03-01',): D('100.00'), ('2026-04-01',): D('0.00')}
    assert [row['keys'][0]['label'] for row in body['rows']] == ['2026-03', '2026-04']


async def test_the_lines_detail_sums_to_the_query(
    client: AsyncClient, book: dict[str, int]
) -> None:
    body = await _query(client, 'commission', 'commission_base', 'commission_lines')
    response = await client.post(
        f'{URL}/detail', json={'kind': 'commission_lines', **PERIOD, 'limit': 100}
    )

    assert response.status_code == 200, response.text
    detail = response.json()
    totals = body['totals']['values']
    assert D(detail['sums']['amount']) == D(totals['commission']) == D('100.00')
    assert D(detail['sums']['base']) == D(totals['commission_base'])
    assert detail['total'] == int(D(totals['commission_lines'])) == 4
    refunded = next(i for i in detail['items'] if i['figures']['values']['movement'] == 'refund')
    assert refunded['document_id'] == book['a']
    assert (
        refunded['figures']['values'].items()
        >= {
            'status': 'provisional',
            'sales_order': str(book['a']),
            'label': '1',
            'label_name': 'CONCRETOS',
            'participation': '1',
            'participation_name': 'CLIENTE VITALICIO',
            'label_rate': '0.010000',
            'participation_rate': '1.000000',
            'base': '-5000.00',
            'amount': '-50.00',
        }.items()
    )
    assert D(refunded['amount']) == D('-50.00')


async def test_the_commission_lines_export_has_the_rates(
    client: AsyncClient, book: dict[str, int]
) -> None:
    lines = await assert_export_matches(client, {'kind': 'commission_lines', **PERIOD})

    refund = next(line for line in lines if line['movement'] == 'refund')
    assert (refund['label_rate'], refund['base'], refund['amount']) == (
        '0.010000', '-5000.00', '-50.00',
    )  # fmt: skip


# ── Who sees what ─────────────────────────────────────────────────────────────


async def test_an_agent_without_112_sees_only_their_own(
    client: AsyncClient, book: dict[str, int]
) -> None:
    _as(_caller(AGENT_A))

    body = await _query(
        client, 'commission', dimensions=['salesperson'],
        filters=[{'dimension': 'salesperson', 'values': [str(AGENT_B)]}],
    )  # fmt: skip
    detail = await client.post(
        f'{URL}/detail',
        json={
            'kind': 'commission_lines', **PERIOD, 'limit': 100,
            'filters': [{'dimension': 'salesperson', 'values': [str(AGENT_B)]}],
        },
    )  # fmt: skip

    assert _rows(body) == {(str(AGENT_A),): D('75.00')}
    assert body['definition']['filters'] == [{'dimension': 'salesperson', 'values': [str(AGENT_A)]}]
    assert detail.status_code == 200, detail.text
    assert {item['salesperson'] for item in detail.json()['items']} == {AGENT_A}
    assert D(detail.json()['sums']['amount']) == D('75.00')


async def test_a_holder_of_112_sees_every_agent(
    client: AsyncClient, db: AsyncSession, book: dict[str, int]
) -> None:
    """With 101 too, so that agent 2, who has no user, is in scope."""
    await _grant(
        db, SystemObject.COMMISSIONS_BY_SALES_PERSON, SystemObject.SEARCH_CREDITS_FROM_ALL_STORES
    )
    _as(_caller(AGENT_A))

    body = await _query(client, 'commission', dimensions=['salesperson'])

    assert _rows(body) == {(str(AGENT_A),): D('75.00'), (str(AGENT_B),): D('25.00')}


async def test_a_non_agent_without_112_is_refused(
    client: AsyncClient, db: AsyncSession, book: dict[str, int]
) -> None:
    _as(_caller(99))
    bare = await client.post(f'{URL}/query', json={'measures': ['commission'], **PERIOD})
    await _grant(db, SystemObject.SALES_BY_CUSTOMER)
    with_sales = await client.post(f'{URL}/query', json={'measures': ['commission'], **PERIOD})
    detail = await client.post(f'{URL}/detail', json={'kind': 'commission_lines', **PERIOD})

    assert_problem(bare, 403, 'auth.forbidden')
    assert_problem(with_sales, 403, 'auth.forbidden')
    assert_problem(detail, 403, 'auth.forbidden')


async def test_facility_scope_is_the_agents_user_facility(
    client: AsyncClient, db: AsyncSession, book: dict[str, int]
) -> None:
    """Agent 2 has no user: only an unscoped caller sees their lines, until a user places them."""
    facility = await seed_facility(db)

    unscoped = await _query(client, 'commission', dimensions=['salesperson', 'facility'])
    first = await _query(client, 'commission', dimensions=['salesperson'], facility=1)
    db.add(
        User(
            user_id='beto', password='x', email='beto@example.com', employee_id=AGENT_B,
            administrator=False, status=EntityStatus.ACTIVE, session_version=1,
        )
    )  # fmt: skip
    await db.flush()
    db.add(UserSettings(user_id='beto', facility_id=facility))
    await db.commit()
    cache.responses.clear()
    second = await _query(client, 'commission', dimensions=['salesperson'], facility=facility)

    assert _rows(unscoped) == {
        (str(AGENT_A), '1'): D('75.00'),
        (str(AGENT_B), None): D('25.00'),
    }
    assert _rows(first) == {(str(AGENT_A),): D('75.00')}
    assert _rows(second) == {(str(AGENT_B),): D('25.00')}


# ── #395: spec 078's month, names, and the agent flag ─────────────────────────

APRIL = {'start': '2026-04-01', 'end': '2026-04-30'}
#: qa090: 112 only (no 101), working in branch 2, while agent 1's user is in branch 1 and agent 2
#: has no user. Not an agent itself.
BRANCH_TWO = CurrentUser(
    user_id='tester', session_version=1, administrator=False, facility_id=2, employee_id=99
)


async def test_a_holder_of_112_reads_spec_078s_month_from_every_branch(
    client: AsyncClient, db: AsyncSession, book: dict[str, int]
) -> None:
    """Spec 078 wins (#395): the query, the detail and the export show every agent, and the
    month's totals are `GET /commissions/periods/2026/4`'s."""
    await _grant(db, SystemObject.COMMISSIONS_BY_SALES_PERSON)
    _as(BRANCH_TWO)
    period = await commission_service.read_period(db, 2026, 4)

    body = await _query(
        client, 'commission', 'commission_lines', dimensions=['salesperson'], **APRIL
    )
    detail = await client.post(
        f'{URL}/detail', json={'kind': 'commission_lines', **APRIL, 'limit': 100}
    )
    branch_one = await _query(client, 'commission', dimensions=['salesperson'], **APRIL, facility=1)
    filtered = await _query(
        client, 'commission', dimensions=['salesperson'], **APRIL,
        filters=[{'dimension': 'facility', 'values': ['1']}],
    )  # fmt: skip
    lines = await assert_export_matches(client, {'kind': 'commission_lines', **APRIL})

    assert _rows(body) == {(str(AGENT_A),): D('-25.00'), (str(AGENT_B),): D('25.00')}
    assert D(body['totals']['values']['commission']) == sum(x.commission for x in period.lines)
    assert int(D(body['totals']['values']['commission_lines'])) == len(period.lines) == 3
    assert detail.status_code == 200, detail.text
    assert {i['salesperson'] for i in detail.json()['items']} == {AGENT_A, AGENT_B}
    assert detail.json()['total'] == len(period.lines)
    assert D(detail.json()['sums']['amount']) == sum(x.commission for x in period.lines)
    assert _rows(branch_one) == _rows(filtered) == {(str(AGENT_A),): D('-25.00')}
    assert {line['salesperson'] for line in lines[:-1]} == {str(AGENT_A), str(AGENT_B)}


async def test_a_holder_of_112_is_still_scoped_on_every_other_family(
    client: AsyncClient, db: AsyncSession, book: dict[str, int]
) -> None:
    """The exemption is the commissions family's alone: in one query, the sales measure keeps the
    caller's branch while the commission reads every branch, and naming branch 1 is refused."""
    await _grant(db, SystemObject.COMMISSIONS_BY_SALES_PERSON, SystemObject.SALES_BY_CUSTOMER)
    _as(BRANCH_TWO)

    mixed = await _query(client, 'commission', 'gross_sales', **APRIL)
    sales = await _query(client, 'gross_sales', **APRIL)
    named = await client.post(
        f'{URL}/query', json={'measures': ['gross_sales'], **APRIL, 'facility': 1}
    )
    named_mixed = await client.post(
        f'{URL}/query', json={'measures': ['commission', 'gross_sales'], **APRIL, 'facility': 1}
    )
    filtered = await client.post(
        f'{URL}/query',
        json={
            'measures': ['commission', 'gross_sales'], **APRIL,
            'filters': [{'dimension': 'facility', 'values': ['1']}],
        },
    )  # fmt: skip
    exported = await export(
        client, {'format': 'csv', 'query': {'measures': ['commission', 'gross_sales'], **APRIL}}
    )

    assert mixed['definition']['facility'] == 2
    assert D(mixed['totals']['values']['commission']) == D('0.00')  # -25 + 25: both agents
    assert D(mixed['totals']['values']['gross_sales']) == D('0.00')  # April's sale is branch 1's
    assert D(sales['totals']['values']['gross_sales']) == D('0.00')
    assert_problem(named, 403, 'facility.other_facility')
    assert_problem(named_mixed, 403, 'facility.other_facility')
    assert_problem(filtered, 403, 'facility.other_facility')
    assert exported.status_code == 200, exported.text
    total = exported.content.decode('utf-8-sig').splitlines()[-1].split(',')
    assert total[0] == 'TOTAL' and D(total[1]) == D('0.00') and D(total[2]) == D('0.00')


async def test_the_exemption_shows_agents_of_another_branch(
    client: AsyncClient, db: AsyncSession, book: dict[str, int]
) -> None:
    """Without it, a branch 2 caller would see no agent at all here: agent 1 is branch 1's."""
    await _grant(db, SystemObject.COMMISSIONS_BY_SALES_PERSON)
    _as(BRANCH_TWO)

    body = await _query(client, 'commission', dimensions=['facility', 'salesperson'], **APRIL)

    assert _rows(body) == {('1', str(AGENT_A)): D('-25.00'), (None, str(AGENT_B)): D('25.00')}


async def test_commission_lines_name_their_salespeople_for_an_agent_too(
    client: AsyncClient, book: dict[str, int]
) -> None:
    """Names don't depend on the reader's rights: agent 1, reading their own lines, gets them, in
    the detail and in its export, as spec 078's lines carry them."""
    _as(_caller(AGENT_A))

    detail = await client.post(
        f'{URL}/detail', json={'kind': 'commission_lines', **APRIL, 'limit': 100}
    )
    lines = await assert_export_matches(client, {'kind': 'commission_lines', **APRIL})

    assert detail.status_code == 200, detail.text
    items = detail.json()['items']
    assert {i['salesperson'] for i in items} == {AGENT_A}
    assert {i['salesperson_name'] for i in items} == {'Ana Ruiz'}
    split = next(i for i in items if i['document_id'] == book['b'])['figures']['values']
    assert split.items() >= {
        'order_salesperson': str(AGENT_B),
        'order_salesperson_name': 'Beto Luna',
        'customer_salesperson': str(AGENT_A),
        'customer_salesperson_name': 'Ana Ruiz',
    }.items()
    assert {line['salesperson_name'] for line in lines[:-1]} == {'Ana Ruiz'}
    assert {line['order_salesperson_name'] for line in lines[:-1]} == {'Ana Ruiz', 'Beto Luna'}


async def test_commission_line_names_cost_one_query_per_page(
    client: AsyncClient, db: AsyncSession, book: dict[str, int]
) -> None:
    from app.services import fk_expansion

    real = fk_expansion.batch_fetch
    calls: list[type] = []

    async def counted(session: AsyncSession, model: type, *args: object) -> dict:
        calls.append(model)
        return await real(session, model, *args)

    with patch.object(fk_expansion, 'batch_fetch', counted):
        detail = await client.post(
            f'{URL}/detail', json={'kind': 'commission_lines', **PERIOD, 'limit': 100}
        )

    assert detail.status_code == 200, detail.text
    assert len(detail.json()['items']) == 4
    assert len(calls) == 1


async def _me(client: AsyncClient, caller: CurrentUser) -> dict:
    fastapi_app.dependency_overrides[get_signed_in_user] = lambda: caller
    response = await client.get('/api/v1/auth/me')
    assert response.status_code == 200, response.text
    return response.json()


async def test_the_user_says_whether_they_read_their_own_commissions_only(
    client: AsyncClient, db: AsyncSession, book: dict[str, int]
) -> None:
    """`reads_own_commissions_only` is the analytics' own rule: an agent without 112, not an
    administrator. `tester` is agent 1's user; `GET /users/{id}` reports it too."""
    await db.execute(update(User).where(User.user_id == 'tester').values(administrator=False))
    await db.commit()
    caller = _caller(AGENT_A)

    as_agent = await _me(client, caller)
    listed = await client.get('/api/v1/users/tester')
    await _grant(db, SystemObject.COMMISSIONS_BY_SALES_PERSON)
    with_112 = await _me(client, caller)
    await db.execute(update(User).where(User.user_id == 'tester').values(administrator=True))
    await db.commit()
    await db.execute(
        AccessPrivilege.__table__.delete().where(AccessPrivilege.user_id == 'tester')
    )
    await db.commit()
    as_admin = await _me(client, caller)

    assert as_agent['reads_own_commissions_only'] is True
    assert listed.status_code == 200, listed.text
    assert listed.json()['reads_own_commissions_only'] is True
    assert with_112['reads_own_commissions_only'] is False
    assert as_admin['reads_own_commissions_only'] is False


async def test_a_user_who_is_no_agent_is_not_flagged(client: AsyncClient, db: AsyncSession) -> None:
    """No commission is set up here, so employee 1 is no agent."""
    await db.execute(update(User).where(User.user_id == 'tester').values(administrator=False))
    await db.commit()

    body = await _me(client, _caller(AGENT_A))

    assert body['reads_own_commissions_only'] is False


# ── Cost ──────────────────────────────────────────────────────────────────────


async def test_each_month_is_read_once_per_request(
    client: AsyncClient, book: dict[str, int]
) -> None:
    """A 12-month query with a comparison reads 24 distinct months: rows, totals and the
    comparison's slices share each month's lines, and the figures are those of every month."""
    real = commission_service.read_period
    calls: list[tuple[int, int]] = []

    async def counted(db: AsyncSession, year: int, month: int, **kw: object) -> object:
        calls.append((year, month))
        return await real(db, year, month, **kw)

    with patch.object(commission_service, 'read_period', counted):
        body = await _query(
            client, 'commission', dimensions=['salesperson'], start='2025-05-01',
            end='2026-04-30', comparison='previous_period',
        )  # fmt: skip

    assert len(calls) == len(set(calls)) == 24
    assert _rows(body) == {(str(AGENT_A),): D('75.00'), (str(AGENT_B),): D('25.00')}
    assert D(body['totals']['values']['commission']) == D('100.00')
    assert D(body['totals']['comparison']['commission']) == D('0.00')
