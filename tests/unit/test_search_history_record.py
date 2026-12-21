"""Unit tests for structured query condition building and search history recording."""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from copixiv.features.novels.routes.query import build_query_conditions
from copixiv.features.novels.schemas import NovelFilterParams
from copixiv.features.search_history import record_search_history
from copixiv.sources import LocalSourcePlugin, PixivSourcePlugin, SourceRegistry
from copixiv.sources.esj import EsjSourcePlugin


def test_build_query_conditions_structured_and_preserves_semicolons_in_free_text():
    registry = SourceRegistry([PixivSourcePlugin(), LocalSourcePlugin(), EsjSourcePlugin()])

    # Pure shelf navigation produces zero recordable history conditions
    conds, rec = build_query_conditions(NovelFilterParams(view="favourites"), source_registry=registry)
    assert conds == [("is_favourite", "true")]
    assert rec == []

    conds, rec = build_query_conditions(NovelFilterParams(view="special_follow"), source_registry=registry)
    assert conds == [("is_special_follow", "true")]
    assert rec == []

    conds, rec = build_query_conditions(NovelFilterParams(source="local"), source_registry=registry)
    assert conds == [("source", "local")]
    assert rec == []

    # Free-text q containing ';' or ':' is NEVER split into DSL tokens
    conds, rec = build_query_conditions(
        NovelFilterParams(source="local", q="Steins;Gate: Zero"),
        source_registry=registry,
    )
    assert conds == [("source", "local"), ("keyword", "Steins;Gate: Zero")]
    assert rec == [("keyword", "Steins;Gate: Zero")]

    # Bare 7+ digit external ID resolves to source_key
    conds, rec = build_query_conditions(NovelFilterParams(q="12345678"), source_registry=registry)
    assert conds == [("source_key", "12345678")]
    assert rec == [("source_key", "12345678")]

    # Full Pixiv URL resolves to source + source_key
    conds, rec = build_query_conditions(
        NovelFilterParams(q="https://www.pixiv.net/novel/show.php?id=99887766"),
        source_registry=registry,
    )
    assert conds == [("source", "pixiv"), ("source_key", "99887766")]
    assert rec == [("source_key", "99887766")]

    # Explicit tags list + view filter
    conds, rec = build_query_conditions(
        NovelFilterParams(view="favourites", tags=["百合", "科幻"]),
        source_registry=registry,
    )
    assert conds == [("is_favourite", "true"), ("tags", "百合"), ("tags", "科幻")]
    assert rec == [("tags", "百合"), ("tags", "科幻")]


def test_record_search_history_avoids_savepoints_and_prunes_to_50():
    session = MagicMock()
    uow = MagicMock()

    @contextmanager
    def _begin():
        yield

    uow.begin = _begin
    uow.session = session

    with (
        patch("copixiv.features.search_history.SQLAlchemyAuthorRepository") as author_cls,
        patch("copixiv.features.search_history.SQLAlchemySeriesRepository") as series_cls,
        patch("copixiv.features.search_history.SQLAlchemySearchHistoryRepository") as history_cls,
    ):
        author_cls.return_value.get_by_id.return_value = {"author_name": "Alice"}
        series_cls.return_value.get_by_id.return_value = {"series_name": "Saga"}

        record_search_history(
            [("author_id", "123"), ("series_id", "456"), ("tags", "A")],
            lambda: uow,
        )

    session.begin_nested.assert_not_called()
    assert author_cls.call_count == 1
    assert series_cls.call_count == 1
    assert history_cls.call_count == 1

    history_repo = history_cls.return_value
    assert history_repo.add_or_update.call_count == 3
    history_repo.add_or_update.assert_any_call("author_id", "123", "Alice")
    history_repo.add_or_update.assert_any_call("series_id", "456", "Saga")
    history_repo.add_or_update.assert_any_call("tags", "A", None)
    history_repo.prune_old.assert_called_once_with(keep=50)
