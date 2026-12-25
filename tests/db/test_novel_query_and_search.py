"""Layer 2 DB tests: Rust keyword search, tag filters, 400 validation, and mixed-ID cursor pagination."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from tests.factories import seed_novels

from copixiv.core.draft import build_novel
from copixiv.core.exceptions import ValidationError
from copixiv.core.search import QuerySpec
from copixiv.db import models
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.novels.repo import SQLAlchemyNovelRepository


def _seed_search_corpus(uow: SqlUnitOfWork) -> None:
    now = datetime.now(UTC)
    with uow.begin():
        seed_novels(
            uow,
            [
                build_novel(
                    id=5000,
                    title="星辰之海 Chinese",
                    author_id=1,
                    author_name="Alice",
                    series_id=None,
                    series_name=None,
                    likes=500,
                    views=2000,
                    char_count=5000,
                    tags=["百合", "校园", "r-18"],
                ),
                build_novel(
                    id=3000,
                    title="暗夜行者",
                    author_id=2,
                    author_name="Bob",
                    series_id=None,
                    series_name=None,
                    likes=200,
                    views=1000,
                    char_count=4000,
                    tags=["百合", "ntr"],
                ),
                build_novel(
                    id=1000,
                    title="日常随笔",
                    author_id=1,
                    author_name="Alice",
                    series_id=None,
                    series_name=None,
                    likes=100,
                    views=500,
                    char_count=3000,
                    tags=["日常"],
                ),
            ],
        )
        # Insert two local positive-ID novels interleaved on ID timeline: 4000 and 2000
        for pos_id, title in [(4000, "本地星辰"), (2000, "本地旧作")]:
            uow.session.add(
                models.Novel(
                    id=pos_id,
                    title=title,
                    author_id=1,
                    path=f"download/0000/{title}_{pos_id}.txt",
                    likes=150,
                    views=600,
                    char_count=3500,
                    has_epub=False,
                    file_missing=False,
                    create_time=now,
                    tags=["百合"],
                    source="local",
                    source_key=f"sha_{pos_id}",
                )
            )
        uow.session.add(models.TagPreference(tag="ntr", preference=models.TagPreferenceORM.blocked))


def test_keyword_search_and_tag_predicates(uow: SqlUnitOfWork):
    _seed_search_corpus(uow)

    with uow.begin():
        repo = SQLAlchemyNovelRepository(uow.session)

        # CJK substring + ASCII case-insensitive search via Rust query engine
        res_upper = repo.get_novels(QuerySpec(conditions=[("keyword", "星辰 Chinese")]))
        res_lower = repo.get_novels(QuerySpec(conditions=[("keyword", "星辰 chinese")]))
        assert [n.id for n in res_upper["novels"]] == [5000]
        assert [n.id for n in res_lower["novels"]] == [5000]

        # Single CJK char across title / series_name / author_name / tags
        res_single = repo.get_novels(QuerySpec(conditions=[("keyword", "海")]))
        assert [n.id for n in res_single["novels"]] == [5000]

        # Tag AND filter (@>) + automatic blocked-tag exclusion (NOT &&)
        res_tag = repo.get_novels(QuerySpec(conditions=[("tags", "百合")]))
        ids_tag = {n.id for n in res_tag["novels"]}
        assert 3000 not in ids_tag  # excluded because it carries blocked tag "ntr"
        assert {5000, 4000, 2000} == ids_tag
        assert repo.has_excluded_novels(QuerySpec(conditions=[("tags", "百合")])) is True
        res_blocked = repo.get_novels(QuerySpec(conditions=[("tags", "百合")]), only_blocked=True)
        assert [n.id for n in res_blocked["novels"]] == [3000]

        # Explicit override shows blocked novel
        res_all = repo.get_novels(QuerySpec(conditions=[("tags", "百合")], exclude_blocked_tags=False))
        assert {n.id for n in res_all["novels"]} == {5000, 3000, 4000, 2000}


@pytest.mark.parametrize(
    "spec",
    [
        QuerySpec(conditions=[("id", "abc")]),
        QuerySpec(conditions=[("author_id", "xyz")]),
        QuerySpec(conditions=[("series_id", "bad")]),
        QuerySpec(conditions=[("nonexistent_col", "1")]),
        QuerySpec(order_by="id", cursor={"id": "not_an_int"}),
        QuerySpec(order_by="like", cursor={"id": 1}),
    ],
)
def test_query_builder_raises_validation_error_not_db_error(uow: SqlUnitOfWork, spec: QuerySpec):
    with uow.begin():
        repo = SQLAlchemyNovelRepository(uow.session)
        with pytest.raises(ValidationError):
            repo.get_novels(spec)


def test_mixed_positive_negative_id_cursor_pagination(uow: SqlUnitOfWork):
    _seed_search_corpus(uow)

    with uow.begin():
        repo = SQLAlchemyNovelRepository(uow.session)
        collected: list[int] = []
        cursor = None
        while True:
            page = repo.get_novels(
                QuerySpec(
                    order_by="id",
                    order_direction="DESC",
                    per_page=2,
                    cursor=cursor,
                    exclude_blocked_tags=False,
                )
            )
            collected.extend(n.id for n in page["novels"])
            cursor = page["cursor"]
            if cursor is None:
                break

        # Strict positive id DESC order across Pixiv and local rows, zero drops/dupes
        assert collected == [5000, 4000, 3000, 2000, 1000]


def test_exclude_tags_and_any_tags_rust_and_series_pg_parity(uow: SqlUnitOfWork):
    _seed_search_corpus(uow)
    now = datetime.now(UTC)
    with uow.begin():
        uow.session.add(
            models.Series(series_id=77, series_name="TagSeries", author_id=1, source="pixiv", source_key="77")
        )
        uow.session.flush()
        uow.session.add_all(
            [
                models.Novel(
                    id=6001,
                    title="Ch1",
                    author_id=1,
                    series_id=77,
                    series_index=1,
                    likes=10,
                    views=20,
                    char_count=100,
                    create_time=now,
                    tags=["百合", "R-18"],
                    source="pixiv",
                    source_key="6001",
                ),
                models.Novel(
                    id=6002,
                    title="Ch2",
                    author_id=1,
                    series_id=77,
                    series_index=2,
                    likes=10,
                    views=20,
                    char_count=100,
                    create_time=now,
                    tags=["百合", "日常"],
                    source="pixiv",
                    source_key="6002",
                ),
                models.Novel(
                    id=6003,
                    title="Ch3",
                    author_id=1,
                    series_id=77,
                    series_index=3,
                    likes=10,
                    views=20,
                    char_count=100,
                    create_time=now,
                    tags=["科幻"],
                    source="pixiv",
                    source_key="6003",
                ),
            ]
        )

    with uow.begin(read_only=True):
        repo = SQLAlchemyNovelRepository(uow.session)

        # Rust path: exclude_tags (case-insensitive) + tags
        res_excl = repo.get_novels(
            QuerySpec(
                conditions=[("tags", "百合")],
                exclude_tags=["R-18"],
                order_by="id",
                order_direction="ASC",
            )
        )
        assert [n.id for n in res_excl["novels"]] == [2000, 4000, 6002]

        # Rust path: exclude_tags applies even with only_blocked=True / exclude_blocked_tags=False
        res_blk_excl = repo.get_novels(
            QuerySpec(conditions=[("tags", "百合")], exclude_tags=["ntr"]),
            only_blocked=True,
        )
        assert res_blk_excl["novels"] == []

        # Rust path: any_tags union match
        res_any = repo.get_novels(QuerySpec(any_tags=["日常", "科幻"], order_by="id", order_direction="ASC"))
        assert [n.id for n in res_any["novels"]] == [1000, 6002, 6003]

        # Rust path: empty any_tags=[] must return 0 across all read methods
        empty_spec = QuerySpec(any_tags=[])
        assert repo.get_novels(empty_spec) == {"novels": [], "cursor": None}
        assert repo.count_novels(empty_spec).value == 0
        assert repo.has_excluded_novels(empty_spec) is False
        assert repo.list_matching_keys(empty_spec) == ([], [])
        assert repo.filter_keys_in_scope([5000, 6001], [], empty_spec) == ([], [])

        # PG explicit series_id drilldown path: exclude_tags + any_tags parity
        series_excl = repo.get_novels(
            QuerySpec(
                conditions=[("series_id", "77")],
                exclude_tags=["r-18"],
                order_by="id",
                order_direction="ASC",
            )
        )
        assert [n.id for n in series_excl["novels"]] == [6002, 6003]
        assert (
            repo.count_novels(QuerySpec(conditions=[("series_id", "77")], exclude_tags=["r-18"])).value == 2
        )

        series_any = repo.get_novels(
            QuerySpec(
                conditions=[("series_id", "77")],
                any_tags=["R-18", "科幻"],
                order_by="id",
                order_direction="ASC",
            )
        )
        assert [n.id for n in series_any["novels"]] == [6001, 6003]

        series_empty_any = QuerySpec(conditions=[("series_id", "77")], any_tags=[])
        assert repo.get_novels(series_empty_any) == {"novels": [], "cursor": None}
        assert repo.count_novels(series_empty_any).value == 0
        assert repo.list_matching_keys(series_empty_any) == ([], [])
