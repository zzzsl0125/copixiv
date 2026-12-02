"""Settings repository — runtime key-value configuration stored in the DB.

Values are stored as plain strings; callers interpret them (booleans as
``"true"`` / ``"false"``, etc.).  A missing key means "unset" and the
caller decides the default.
"""

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from copixiv.core.search import EXCLUDE_BLOCKED_SETTING_KEY, parse_bool_setting
from copixiv.db import delta as engine_delta
from copixiv.db import models


class SQLAlchemySettingRepository:
    """Repository for runtime settings."""

    def __init__(self, session: Session):
        self.session = session

    def get_value(self, key: str) -> str | None:
        row = self.session.execute(
            select(models.Setting).where(models.Setting.key == key)
        ).scalar_one_or_none()
        return row.value if row else None

    def get_values(self, keys: Sequence[str]) -> dict[str, str]:
        """Batch-load existing runtime settings for *keys* as ``{key: value}``."""
        unique_keys = tuple(dict.fromkeys(keys))
        if not unique_keys:
            return {}
        rows = self.session.execute(
            select(models.Setting.key, models.Setting.value).where(models.Setting.key.in_(unique_keys))
        ).all()
        return {key: value for key, value in rows}

    def set_value(self, key: str, value: str) -> str:
        """Upsert a setting value and return it."""
        self.session.execute(
            pg_insert(models.Setting)
            .values(key=key, value=value)
            .on_conflict_do_update(
                index_elements=[models.Setting.key],
                set_={"value": value},
            )
        )
        if key == EXCLUDE_BLOCKED_SETTING_KEY:
            engine_delta.record_exclude_setting_dirty(self.session)
        return value

    def get_bool(self, key: str, default: bool = False) -> bool:
        """Read a boolean setting; missing/unparsable → *default*."""
        return parse_bool_setting(self.get_value(key), default=default)

    def get_int(self, key: str, default: int = 0) -> int:
        """Read an integer setting."""
        raw = self.get_value(key)
        if not raw:
            return default
        try:
            return int(raw.strip())
        except (TypeError, ValueError):
            return default

    def set_int(self, key: str, value: int) -> None:
        """Persist an integer setting."""
        self.set_value(key, str(int(value)))
