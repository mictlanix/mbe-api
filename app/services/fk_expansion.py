from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from app.models.core import Employee


async def batch_fetch(
    db: AsyncSession, model: type, pk_column: InstrumentedAttribute, ids: Iterable[Any]
) -> dict[Any, Any]:
    """Fetch all rows of `model` whose `pk_column` is in `ids`, keyed by that PK value.

    Used to batch-load FK targets for response embedding (FR-039) and avoid N+1 queries
    on list endpoints.
    """
    id_set = {i for i in ids if i is not None}
    if not id_set:
        return {}
    rows = (await db.execute(select(model).where(pk_column.in_(id_set)))).scalars().all()
    return {getattr(row, pk_column.key): row for row in rows}


def employee_name(employee: Employee | None) -> str | None:
    """An employee's display name, as every `creator_name` reports it; null for a missing row."""
    return f'{employee.first_name} {employee.last_name}'.strip() if employee else None


def row_name(row: Any) -> str | None:
    """A referenced row's own `name` column: a facility's, warehouse's or point of sale's."""
    return row.name


#: `(id attribute, the referenced table's key column, how to name its row)`, for `attach_names`.
NameSource = tuple[str, InstrumentedAttribute, Callable[[Any], str | None]]


async def attach_names(
    db: AsyncSession, objects: Sequence[Any], names: Mapping[str, NameSource]
) -> None:
    """Write a name beside each referenced id of `objects`, one query per entry of `names` (#370).

    `names` maps the key to write to its source, e.g.
    `{'facility_name': ('facility', Facility.facility_id, row_name)}`. A name is null when the id
    is null or its row is gone, whatever the reader may read of that catalog. Written to
    `__dict__`: there are no such columns, and the instances may be shared through the identity
    map. No query for an empty `objects`, nor for an entry whose ids are all null.
    """
    for key, (attribute, pk_column, name_of) in names.items():
        rows = await batch_fetch(
            db, pk_column.class_, pk_column, (getattr(o, attribute) for o in objects)
        )
        for o in objects:
            row = rows.get(getattr(o, attribute))
            o.__dict__[key] = None if row is None else name_of(row)
