from collections.abc import AsyncGenerator
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.deps import CurrentUser, get_signed_in_user, require_admin
from app.core.security import create_access_token
from app.db.session import get_db
from app.enums import EntityStatus
from app.main import app
from app.models.core import CashDrawer, Facility, PointSale, Warehouse
from app.models.user import User, UserSettings
from app.schemas.user import UserResponse
from tests.problem import assert_problem


def _make_user(
    user_id: str = 'jdoe',
    administrator: bool = False,
    session_version: int = 1,
    status: int = 0,
) -> User:
    user = User(
        user_id=user_id,
        password='hash',
        email=f'{user_id}@example.com',
        employee_id=7,
        administrator=administrator,
        status=status,
        session_version=session_version,
        must_change_password=False,
    )
    user.settings = None
    user.privileges = []
    return user


def _make_settings(
    user_id: str = 'jdoe',
    point_sale: PointSale | None = None,
    cash_drawer: CashDrawer | None = None,
    warehouse: Warehouse | None = None,
) -> UserSettings:
    settings = UserSettings(user_id=user_id, facility_id=51)
    settings.facility = Facility(facility_id=51, code='CMZ', name='CASA MAESTRA ZUMPANGO')
    settings.point_sale = point_sale
    settings.point_sale_warehouse = warehouse
    settings.cash_drawer = cash_drawer
    settings.point_sale_id = point_sale.point_sale_id if point_sale else None
    settings.cash_drawer_id = cash_drawer.cash_drawer_id if cash_drawer else None
    return settings


class _FakeSession:
    def __init__(self, user: User | None) -> None:
        self._user = user

    async def get(self, model: type, pk: Any) -> User | None:
        if self._user is not None and pk == self._user.user_id:
            return self._user
        return None


def _db_override(user: User | None) -> Any:
    async def _get_db() -> AsyncGenerator[_FakeSession, None]:
        yield _FakeSession(user)

    return _get_db


@pytest.fixture(autouse=True)
def _clear_overrides() -> AsyncGenerator[None, None]:
    yield
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_auth_me_returns_own_profile_for_non_admin() -> None:
    user = _make_user(user_id='jdoe', administrator=False, session_version=1)
    app.dependency_overrides[get_signed_in_user] = lambda: CurrentUser(
        user_id=user.user_id,
        session_version=user.session_version,
        administrator=False,
        facility_id=None, employee_id=7,
    )
    app.dependency_overrides[get_db] = _db_override(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        response = await client.get('/api/v1/auth/me', headers={'Authorization': 'Bearer dummy'})

    assert response.status_code == 200
    body = response.json()
    assert body['user_id'] == 'jdoe'
    assert body['administrator'] is False
    assert body['status'] == 0
    assert 'disabled' not in body
    assert body['session_version'] == 1
    assert body['settings'] is None
    assert body['privileges'] == []


@pytest.mark.asyncio
async def test_auth_me_returns_own_profile_for_admin() -> None:
    user = _make_user(user_id='admin', administrator=True, session_version=2)
    app.dependency_overrides[get_signed_in_user] = lambda: CurrentUser(
        user_id=user.user_id,
        session_version=user.session_version,
        administrator=True,
        facility_id=1, employee_id=7,
    )
    app.dependency_overrides[get_db] = _db_override(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        response = await client.get('/api/v1/auth/me', headers={'Authorization': 'Bearer dummy'})

    assert response.status_code == 200
    assert response.json()['administrator'] is True


@pytest.mark.asyncio
async def test_auth_me_includes_location_names() -> None:
    user = _make_user(user_id='jdoe')
    user.settings = _make_settings(
        user_id='jdoe',
        point_sale=PointSale(point_sale_id=18, code='01', name='PV ZUMPANGO'),
        cash_drawer=CashDrawer(cash_drawer_id=14, code='01', name='CC ZUMPANGO'),
        warehouse=Warehouse(warehouse_id=12, code='01', name='ALMACEN ZUMPANGO'),
    )
    app.dependency_overrides[get_signed_in_user] = lambda: CurrentUser(
        user_id=user.user_id, session_version=1, administrator=False, facility_id=51, employee_id=7
    )
    app.dependency_overrides[get_db] = _db_override(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        response = await client.get('/api/v1/auth/me', headers={'Authorization': 'Bearer dummy'})

    assert response.status_code == 200
    settings = response.json()['settings']
    assert settings['facility_id'] == 51
    assert settings['facility_code'] == 'CMZ'
    assert settings['facility_name'] == 'CASA MAESTRA ZUMPANGO'
    assert settings['point_sale_id'] == 18
    assert settings['point_sale_code'] == '01'
    assert settings['point_sale_name'] == 'PV ZUMPANGO'
    assert settings['point_sale_warehouse_id'] == 12
    assert settings['point_sale_warehouse_name'] == 'ALMACEN ZUMPANGO'
    assert settings['cash_drawer_id'] == 14
    assert settings['cash_drawer_code'] == '01'
    assert settings['cash_drawer_name'] == 'CC ZUMPANGO'


@pytest.mark.asyncio
async def test_auth_me_omits_names_for_unset_locations() -> None:
    user = _make_user(user_id='jdoe')
    user.settings = _make_settings(user_id='jdoe', point_sale=None, cash_drawer=None)
    app.dependency_overrides[get_signed_in_user] = lambda: CurrentUser(
        user_id=user.user_id, session_version=1, administrator=False, facility_id=51, employee_id=7
    )
    app.dependency_overrides[get_db] = _db_override(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        response = await client.get('/api/v1/auth/me', headers={'Authorization': 'Bearer dummy'})

    assert response.status_code == 200
    settings = response.json()['settings']
    assert settings['facility_name'] == 'CASA MAESTRA ZUMPANGO'
    assert settings['point_sale_id'] is None
    assert settings['point_sale_code'] is None
    assert settings['point_sale_name'] is None
    assert settings['point_sale_warehouse_id'] is None
    assert settings['point_sale_warehouse_name'] is None
    assert settings['cash_drawer_id'] is None
    assert settings['cash_drawer_code'] is None
    assert settings['cash_drawer_name'] is None


@pytest.mark.asyncio
async def test_auth_me_omits_the_warehouse_when_the_point_of_sale_has_none() -> None:
    """#369: the schema forbids it, but a warehouse row gone missing reads as null, not a 500."""
    user = _make_user(user_id='jdoe')
    user.settings = _make_settings(
        user_id='jdoe', point_sale=PointSale(point_sale_id=18, code='01', name='PV ZUMPANGO')
    )
    app.dependency_overrides[get_signed_in_user] = lambda: CurrentUser(
        user_id=user.user_id, session_version=1, administrator=False, facility_id=51, employee_id=7
    )
    app.dependency_overrides[get_db] = _db_override(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        response = await client.get('/api/v1/auth/me', headers={'Authorization': 'Bearer dummy'})

    assert response.status_code == 200
    settings = response.json()['settings']
    assert settings['point_sale_id'] == 18
    assert settings['point_sale_warehouse_id'] is None
    assert settings['point_sale_warehouse_name'] is None


@pytest.mark.asyncio
async def test_auth_me_requires_authentication() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        response = await client.get('/api/v1/auth/me')

    assert_problem(response, 401, 'auth.not_authenticated')
    assert response.headers['www-authenticate'] == 'Bearer'


@pytest.mark.asyncio
async def test_auth_me_rejects_stale_session_version() -> None:
    stored_user = _make_user(user_id='jdoe', session_version=2)
    token = create_access_token(
        user_id='jdoe', session_version=1, administrator=False, facility_id=None
    )
    app.dependency_overrides[get_db] = _db_override(stored_user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        response = await client.get('/api/v1/auth/me', headers={'Authorization': f'Bearer {token}'})

    assert_problem(response, 401, 'auth.not_authenticated')
    assert response.json()['detail'] == 'Invalid or expired credentials'


@pytest.mark.asyncio
async def test_auth_me_rejects_disabled_user() -> None:
    stored_user = _make_user(user_id='jdoe', session_version=1, status=1)
    token = create_access_token(
        user_id='jdoe', session_version=1, administrator=False, facility_id=None
    )
    app.dependency_overrides[get_db] = _db_override(stored_user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        response = await client.get('/api/v1/auth/me', headers={'Authorization': f'Bearer {token}'})

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_create_user_rejects_invalid_status() -> None:
    app.dependency_overrides[require_admin] = lambda: CurrentUser(
        user_id='admin', session_version=1, administrator=True, facility_id=None, employee_id=7
    )
    app.dependency_overrides[get_db] = _db_override(None)

    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        response = await client.post(
            '/api/v1/users',
            json={
                'user_id': 'newuser1',
                'password': 'Secret123',
                'email': 'new@example.com',
                'status': 5,
            },
        )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_list_users_filters_by_status() -> None:
    app.dependency_overrides[require_admin] = lambda: CurrentUser(
        user_id='admin', session_version=1, administrator=True, facility_id=None, employee_id=7
    )
    app.dependency_overrides[get_db] = _db_override(None)
    inactive = _make_user(user_id='jdoe', status=1)

    with patch(
        'app.services.user_service.list_users',
        new=AsyncMock(return_value=([inactive], 1)),
    ) as mock_list:
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            response = await client.get('/api/v1/users?status=1')

    assert response.status_code == 200
    body = response.json()
    assert body['total'] == 1
    assert body['items'][0]['status'] == 1
    assert mock_list.await_args.kwargs['status'] == EntityStatus.INACTIVE


@pytest.mark.asyncio
async def test_list_users_rejects_invalid_status_filter() -> None:
    app.dependency_overrides[require_admin] = lambda: CurrentUser(
        user_id='admin', session_version=1, administrator=True, facility_id=None, employee_id=7
    )
    app.dependency_overrides[get_db] = _db_override(None)

    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        response = await client.get('/api/v1/users?status=9')

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_auth_me_rejects_archived_user() -> None:
    stored_user = _make_user(user_id='jdoe', session_version=1, status=2)
    token = create_access_token(
        user_id='jdoe', session_version=1, administrator=False, facility_id=None
    )
    app.dependency_overrides[get_db] = _db_override(stored_user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        response = await client.get('/api/v1/auth/me', headers={'Authorization': f'Bearer {token}'})

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_user_admin_routes_pass_the_acting_employee_as_updater() -> None:
    """Spec 021 US3: PUT, DELETE and recover-password audit under the admin's employee id."""
    app.dependency_overrides[require_admin] = lambda: CurrentUser(
        user_id='admin', session_version=1, administrator=True, facility_id=None, employee_id=7
    )
    app.dependency_overrides[get_db] = _db_override(None)
    target = _make_user(user_id='jdoe')
    mock_update = AsyncMock(return_value=target)
    mock_delete = AsyncMock(return_value=None)
    mock_recover = AsyncMock(return_value=('tok', datetime.now()))
    with (
        patch('app.services.user_service.get_user', new=AsyncMock(return_value=target)),
        patch('app.services.user_service.update_user', new=mock_update),
        patch('app.services.user_service.delete_user', new=mock_delete),
        patch('app.services.user_service.initiate_recovery', new=mock_recover),
        patch(
            'app.services.user_service.to_response',
            new=AsyncMock(return_value=UserResponse.model_validate(target)),
        ),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            await client.put('/api/v1/users/jdoe', json={'email': 'x@example.com'})
            await client.delete('/api/v1/users/jdoe')
            await client.post('/api/v1/users/jdoe/recover-password')

    assert mock_update.await_args.kwargs['updater'] == 7
    assert mock_delete.await_args.kwargs['updater'] == 7
    assert mock_recover.await_args.kwargs['updater'] == 7


# ── Coded refusals (spec 036) ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_login_with_a_wrong_password_is_invalid_credentials() -> None:
    app.dependency_overrides[get_db] = _db_override(None)
    with patch(
        'app.services.user_service.authenticate_user', new=AsyncMock(return_value=None)
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as c:
            response = await c.post(
                '/api/v1/auth/login', data={'username': 'jdoe', 'password': 'nope'}
            )

    body = assert_problem(response, 401, 'auth.invalid_credentials')
    assert body['detail'] == 'Invalid username or password'
    assert response.headers['www-authenticate'] == 'Bearer'


@pytest.mark.asyncio
async def test_a_bad_recovery_token_is_coded() -> None:
    app.dependency_overrides[get_db] = _db_override(None)
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as c:
        response = await c.post(
            '/api/v1/auth/recover',
            json={'recovery_token': 'not-a-jwt', 'new_password': 'Abcdef12345!xyz'},
        )

    assert_problem(response, 400, 'auth.recovery_token_invalid')


@pytest.mark.asyncio
async def test_a_wrong_current_password_is_coded() -> None:
    user = _make_user()
    app.dependency_overrides[get_signed_in_user] = lambda: CurrentUser(
        user_id='jdoe', session_version=1, administrator=False, facility_id=None, employee_id=7
    )
    app.dependency_overrides[get_db] = _db_override(user)
    with patch('app.core.security.verify_password', return_value=False):
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as c:
            response = await c.post(
                '/api/v1/auth/change-password',
                json={'old_password': 'wrong', 'new_password': 'Abcdef12345!xyz'},
            )

    assert_problem(response, 400, 'auth.incorrect_current_password')


@pytest.mark.asyncio
async def test_a_missing_own_profile_is_not_found_with_its_id() -> None:
    app.dependency_overrides[get_signed_in_user] = lambda: CurrentUser(
        user_id='ghost', session_version=1, administrator=False, facility_id=None, employee_id=7
    )
    app.dependency_overrides[get_db] = _db_override(None)
    with patch('app.services.user_service.get_user', new=AsyncMock(return_value=None)):
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as c:
            response = await c.get('/api/v1/auth/me')

    body = assert_problem(response, 404, 'resource.not_found')
    assert body['params'] == {'resource': 'user', 'id': 'ghost'}
    assert body['detail'] == 'User not found'
