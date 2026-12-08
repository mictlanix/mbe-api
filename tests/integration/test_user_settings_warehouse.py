"""The point of sale's warehouse in a user's settings, against a real schema (#369).

The mocked `/auth/me` tests set the relationship by hand, so only here does the join through
`point_sale` run: the seeded point of sale 1 sits on warehouse 1, "Almacén".
"""

from httpx import AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession


async def _user(client: AsyncClient, user_id: str, settings: dict) -> tuple[dict, dict]:
    """The settings as the update answered them, and as a later read does."""
    created = await client.post(
        '/api/v1/users',
        json={
            'user_id': user_id,
            'password': 'Secret123',
            'email': f'{user_id}@example.com',
            'employee_id': 1,
        },
    )
    assert created.status_code == 201, created.text
    updated = await client.put(f'/api/v1/users/{user_id}', json={'settings': settings})
    assert updated.status_code == 200, updated.text
    read = await client.get(f'/api/v1/users/{user_id}')
    assert read.status_code == 200, read.text
    return updated.json()['settings'], read.json()['settings']


async def test_a_point_of_sale_brings_its_warehouse(
    client: AsyncClient, db: AsyncSession, seeded: None
) -> None:
    answered, _ = await _user(client, 'wclerk', {'facility_id': 1, 'point_sale_id': 1})
    assert answered['point_sale_warehouse_id'] == 1

    warehouse_selects: list[str] = []

    def _record(_conn, _cursor, statement, _params, _context, _many) -> None:  # noqa: ANN001
        if 'warehouse' in statement and statement.lstrip().upper().startswith('SELECT'):
            warehouse_selects.append(statement)

    engine = db.get_bind()
    event.listen(engine, 'before_cursor_execute', _record)
    try:
        read = await client.get('/api/v1/users/wclerk')
    finally:
        event.remove(engine, 'before_cursor_execute', _record)

    settings = read.json()['settings']
    assert settings['point_sale_id'] == 1
    assert settings['point_sale_name'] == 'Caja 1'
    assert settings['point_sale_warehouse_id'] == 1
    assert settings['point_sale_warehouse_name'] == 'Almacén'
    # Joined into the settings query, not a lookup of its own.
    assert len(warehouse_selects) == 1, warehouse_selects


async def test_without_a_point_of_sale_the_warehouse_is_null(
    client: AsyncClient, seeded: None
) -> None:
    _, settings = await _user(client, 'wnopos', {'facility_id': 1})

    assert settings['point_sale_id'] is None
    assert settings['point_sale_warehouse_id'] is None
    assert settings['point_sale_warehouse_name'] is None
