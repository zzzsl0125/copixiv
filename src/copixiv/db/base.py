"""Shared SQLAlchemy repository helpers."""

from collections.abc import Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

__all__ = [
    "delete_by_id",
    "model_to_dict",
    "reorder_rows",
    "update_attrs",
]


def model_to_dict(obj: Any) -> dict:
    """Convert a single ORM instance to a plain dict."""
    return {c.name: getattr(obj, c.name) for c in obj.__table__.columns}


def update_attrs[ModelType: Any](
    session: Session,
    model_class: type[ModelType],
    item_id: Any,
    data: dict,
    *,
    allow_none_fields: Iterable[str] = (),
) -> ModelType | None:
    """Set the given attributes on an existing row.

    Returns the updated instance, or ``None`` when the row doesn't exist.
    ``None`` values are skipped unless the field name is listed in
    *allow_none_fields*.
    """
    obj = session.get(model_class, item_id)
    if obj is None:
        return None
    nullable = set(allow_none_fields)
    for k, v in data.items():
        if (v is not None or k in nullable) and hasattr(obj, k):
            setattr(obj, k, v)
    return obj


def delete_by_id[ModelType: Any](session: Session, model_class: type[ModelType], item_id: Any) -> bool:
    """Delete a row by id; returns False when it doesn't exist."""
    obj = session.get(model_class, item_id)
    if obj is None:
        return False
    session.delete(obj)
    session.flush()
    return True


def reorder_rows[ModelType: Any](
    session: Session,
    model_class: type[ModelType],
    sort_field: str,
    ids: list[int],
) -> int:
    """Assign sort indices 0..n-1 with the listed *ids* placed first.

    Loads all rows in a single query, places valid *ids* in caller order
    (skipping duplicates), keeps remaining rows in their existing
    ``(sort_field, id)`` order, and assigns dense indices. Returns the
    number of listed rows that were found.
    """
    rows = (
        session.execute(select(model_class).order_by(getattr(model_class, sort_field), model_class.id))
        .scalars()
        .all()
    )
    by_id = {obj.id: obj for obj in rows}
    ordered: list[Any] = []
    seen: set[int] = set()
    matched = 0
    for obj_id in ids:
        if obj_id in seen:
            continue
        seen.add(obj_id)
        obj = by_id.get(obj_id)
        if obj is not None:
            ordered.append(obj)
            matched += 1
    for obj in rows:
        if obj.id not in seen:
            ordered.append(obj)
    for idx, obj in enumerate(ordered):
        setattr(obj, sort_field, idx)
    return matched
