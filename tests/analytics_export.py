"""`export`: `POST /analytics/exports`, then the file of an export that is ready at once (#364)."""

from typing import Any

from httpx import AsyncClient, Response

URL = '/api/v1/analytics/exports'


async def export(http: AsyncClient, body: dict[str, Any]) -> Response:
    """The downloaded file of an export ready at once; otherwise the POST's own answer (a refusal,
    or a background export to poll)."""
    response = await http.post(URL, json=body)
    if response.status_code == 202 and response.json()['status'] == 'ready':
        return await http.get(response.json()['download_url'])
    return response
