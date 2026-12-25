"""Layer 1 property-based tests: copixiv_rs full pure-Python oracle & on-demand tag suggestions."""

from __future__ import annotations

import operator

from hypothesis import given, settings
from hypothesis import strategies as st

from copixiv.core.search import normalize_search_segments
from copixiv.core.snapshot_types import SlimNovelRecord
from copixiv.features.tags.suggestions import suggest_tag_aliases_from_counts
from copixiv.query_engine.adapter import RustNovelQueryEngine
from copixiv.query_engine.port import EngineCursor, EngineQuery

_TAGS_POOL = [
    "百合",
    "校园",
    "R-18",
    "blocked_tag",
    "科幻",
    "fantasy",
    "原神",
    "Café",
    "Ñoño",
    "Привет",
]


def _ascii_lower(s: str) -> str:
    """Replicate PostgreSQL C-locale ``lower()`` (folds ASCII A-Z only)."""
    return "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in s)


def _search_text_oracle(row: SlimNovelRecord) -> str:
    parts = [p for p in (row.title, row.author_name, row.series_name, " ".join(row.tags)) if p]
    return _ascii_lower(" ".join(parts))


@st.composite
def _novel_rows(draw) -> list[SlimNovelRecord]:
    ids = draw(
        st.lists(
            st.integers(1, 5000),
            min_size=1,
            max_size=30,
            unique=True,
        )
    )
    rows: list[SlimNovelRecord] = []
    for nid in ids:
        title = draw(st.text(alphabet="abcdeABCDE恋星月 ", min_size=1, max_size=16))
        author_id = draw(st.one_of(st.none(), st.integers(1, 8)))
        author_name = f"Auth{author_id}" if author_id is not None else None
        series_id = draw(st.one_of(st.none(), st.integers(1, 5)))
        series_name = f"Ser{series_id}" if series_id is not None else None
        series_index = draw(st.one_of(st.none(), st.integers(1, 10))) if series_id else None
        text_len = draw(st.integers(0, 20000))
        likes = draw(st.integers(0, 5000))
        views = draw(st.integers(0, 50000))
        has_epub = draw(st.booleans())
        file_missing = draw(st.booleans())
        create_time_us = draw(st.integers(1_500_000_000_000_000, 1_800_000_000_000_000))
        source = draw(st.sampled_from(["pixiv", "local", "esj"]))
        is_fav = draw(st.booleans())
        is_sf = draw(st.booleans()) if author_id is not None else False
        tags = draw(st.lists(st.sampled_from(_TAGS_POOL), max_size=4, unique=True))
        rows.append(
            SlimNovelRecord(
                id=nid,
                title=title,
                author_id=author_id,
                author_name=author_name,
                series_id=series_id,
                series_name=series_name,
                series_index=series_index,
                text=text_len,
                like=likes,
                view=views,
                has_epub=has_epub,
                file_missing=file_missing,
                create_time_us=create_time_us,
                source=source,
                source_key=f"{source}-{nid}",
                is_favourite=is_fav,
                is_special_follow=is_sf,
                tags=tags,
                chapter_count=1,
                is_series=False,
            )
        )
    return rows


def _cursor_from_last_row(order_by: str, row, rand_cursor: dict | None) -> EngineCursor:
    if order_by == "random":
        assert rand_cursor is not None
        return EngineCursor(
            cursor_id=int(rand_cursor["id"]),
            random_seed_hex=rand_cursor["seed"],
            random_h_hex=rand_cursor["h"],
        )
    if order_by == "id":
        return EngineCursor(cursor_id=row.id, cursor_int=row.id)
    val_map = {
        "like": row.like,
        "text": row.text,
        "view": row.view,
        "create_time": row.create_time_us,
    }
    return EngineCursor(
        cursor_id=row.id,
        cursor_int=int(val_map[order_by]),
    )


def _oracle_matches(
    rows: list[SlimNovelRecord],
    blocked_tags: set[str],
    exclude_blocked_default: bool,
    query: EngineQuery,
) -> list[SlimNovelRecord]:
    exclude_active = (
        query.exclude_blocked_tags if query.exclude_blocked_tags is not None else exclude_blocked_default
    )
    blocked_low = {t.lower() for t in blocked_tags}
    out: list[SlimNovelRecord] = []
    for row in rows:
        if query.restrict_ids is not None and row.id not in query.restrict_ids:
            continue
        if query.exclude_ids is not None and row.id in query.exclude_ids:
            continue
        if query.only_favourite and not row.is_favourite:
            continue
        if query.only_special_follow and not row.is_special_follow:
            continue
        if query.min_like is not None and row.like < query.min_like:
            continue
        if query.min_text is not None and row.text < query.min_text:
            continue

        int_vals = {
            "id": row.id,
            "author_id": row.author_id,
            "series_id": row.series_id,
            "series_index": row.series_index,
            "like": row.like,
            "view": row.view,
            "text": row.text,
            "has_epub": 1 if row.has_epub else 0,
        }
        if any(int_vals.get(k) != v for k, v in query.int_filters):
            continue
        str_vals = {
            "title": row.title,
            "author_name": row.author_name,
            "series_name": row.series_name,
            "source": row.source,
            "source_key": row.source_key,
        }
        if any(str_vals.get(k) != v for k, v in query.str_filters):
            continue

        tag_lows = {t.lower() for t in row.tags}
        if any(t.lower() not in tag_lows for t in query.tags):
            continue
        if query.any_tags and not any(t.lower() in tag_lows for t in query.any_tags):
            continue
        if query.exclude_tags and any(t.lower() in tag_lows for t in query.exclude_tags):
            continue
        has_blocked = bool(tag_lows & blocked_low)
        if query.count_blocked:
            if not (exclude_active and has_blocked):
                continue
        elif exclude_active and has_blocked:
            continue

        if query.keyword_segments:
            stext = _search_text_oracle(row)
            if not all(_ascii_lower(seg) in stext for seg in query.keyword_segments):
                continue
        out.append(row)
    return out


def _oracle_sort(rows: list[SlimNovelRecord], order_by: str, descending: bool) -> list[SlimNovelRecord]:
    if order_by == "id":
        return sorted(rows, key=lambda r: r.id, reverse=descending)
    key_map = {
        "text": lambda r: (r.text, r.id),
        "like": lambda r: (r.like, r.id),
        "view": lambda r: (r.view, r.id),
        "create_time": lambda r: (r.create_time_us, r.id),
    }
    return sorted(rows, key=key_map[order_by], reverse=descending)


@settings(max_examples=50, deadline=None)
@given(
    rows=_novel_rows(),
    order_by=st.sampled_from(["id", "like", "text", "view", "create_time", "random"]),
    descending=st.booleans(),
    page_size=st.integers(1, 7),
    min_like=st.one_of(st.none(), st.just(0), st.just(500)),
    only_favourite=st.booleans(),
    only_sf=st.booleans(),
    exclude_blocked_default=st.booleans(),
    exclude_override=st.one_of(st.none(), st.booleans()),
    count_blocked=st.booleans(),
    keyword=st.sampled_from(["", "ab", "恋", "auth", "a b", "r-18"]),
    tag_filter=st.one_of(st.none(), st.sampled_from(["百合", "r-18", "R-18", "café", "ПРИВЕТ"])),
    exclude_tags=st.lists(
        st.sampled_from(["百合", "r-18", "CAFÉ", "ñoño", "missing_tag"]),
        max_size=2,
        unique=True,
    ),
    any_tags=st.lists(
        st.sampled_from(["校园", "FANTASY", "café", "привет", "missing_tag"]),
        max_size=2,
        unique=True,
    ),
)
def test_rust_engine_full_reference_oracle(
    rows: list[SlimNovelRecord],
    order_by: str,
    descending: bool,
    page_size: int,
    min_like: int | None,
    only_favourite: bool,
    only_sf: bool,
    exclude_blocked_default: bool,
    exclude_override: bool | None,
    count_blocked: bool,
    keyword: str,
    tag_filter: str | None,
    exclude_tags: list[str],
    any_tags: list[str],
):
    engine = RustNovelQueryEngine()
    staging = engine.create_staging(capacity=len(rows))
    staging.push_batch(rows)
    blocked = {"blocked_tag", "ÑOÑO"}
    engine.swap_from_staging(
        staging,
        blocked_tags=list(blocked),
        exclude_blocked_default=exclude_blocked_default,
    )
    assert engine.ready()

    query = EngineQuery(
        tags=(tag_filter,) if tag_filter else (),
        exclude_tags=tuple(exclude_tags),
        any_tags=tuple(any_tags),
        keyword_segments=tuple(normalize_search_segments(keyword)),
        only_favourite=only_favourite,
        only_special_follow=only_sf,
        min_like=min_like,
        exclude_blocked_tags=exclude_override,
        count_blocked=count_blocked,
    )

    oracle_rows = _oracle_matches(rows, blocked, exclude_blocked_default, query)
    oracle_ids = sorted(r.id for r in oracle_rows)

    matching_nids, matching_sids = engine.list_matching_keys(query)
    assert matching_nids == oracle_ids
    assert matching_sids == []
    count_res = engine.count_novels(query, cap=10_000)
    assert count_res.truncated is False
    assert count_res.count == len(oracle_ids)
    assert engine.has_match(query) is (len(oracle_ids) > 0)

    # Full cursor traversal collects every oracle matching ID without dupes/drops
    collected: list[int] = []
    cursor: EngineCursor | None = None
    for _ in range(len(rows) + 2):
        page = engine.query_novel_rows(
            query,
            order_by=order_by,
            descending=descending,
            limit=page_size,
            cursor=cursor,
        )
        collected.extend(r.id for r in page.rows)
        if not page.has_more:
            break
        assert page.rows
        cursor = _cursor_from_last_row(order_by, page.rows[-1], page.random_cursor)

    assert len(collected) == len(oracle_ids)
    assert set(collected) == set(oracle_ids)

    if order_by != "random":
        expected_sorted = [r.id for r in _oracle_sort(oracle_rows, order_by, descending)]
        assert collected == expected_sorted
        assert engine.sort_keys(list(reversed(oracle_ids)), [], order_by=order_by, descending=descending) == [
            (False, nid) for nid in expected_sorted
        ]
        first_page = engine.query_novel_rows(
            query, order_by=order_by, descending=descending, limit=len(rows) + 10
        )
        assert [r.id for r in first_page.rows] == expected_sorted


@settings(max_examples=20, deadline=None)
@given(rows=_novel_rows(), data=st.data())
def test_rust_engine_incremental_upsert_and_delete_roundtrip(rows: list[SlimNovelRecord], data):
    engine = RustNovelQueryEngine()
    staging = engine.create_staging(capacity=len(rows))
    staging.push_batch(rows)
    engine.swap_from_staging(staging, blocked_tags=[], exclude_blocked_default=False)

    all_ids = [r.id for r in rows]
    to_delete = data.draw(st.lists(st.sampled_from(all_ids), unique=True, max_size=len(all_ids)))
    engine.apply_delta(delete_ids=to_delete)

    remaining = set(all_ids) - set(to_delete)
    assert set(engine.list_matching_keys(EngineQuery())[0]) == remaining
    assert engine.count_novels(EngineQuery(), cap=10_000).count == len(remaining)
    assert engine.get_novel_rows_by_ids(to_delete) == []

    expected_counts: dict[str, int] = {}
    for row in rows:
        if row.id in remaining:
            for tag in set(row.tags):
                expected_counts[tag] = expected_counts.get(tag, 0) + 1
    actual_counts = {name: rc for _, name, rc in engine.tag_counts()}
    assert actual_counts == expected_counts


def _novel_record(novel_id: int, tags: list[str]) -> SlimNovelRecord:
    return SlimNovelRecord(
        id=novel_id,
        title=f"Book {novel_id}",
        author_id=1,
        author_name="Auth1",
        text=1000,
        like=10,
        view=100,
        create_time_us=1_700_000_000_000_000,
        source="pixiv",
        source_key=str(novel_id),
        tags=tags,
    )


def test_tag_suggestions_incremental_deltas_and_cursor_pagination():
    engine = RustNovelQueryEngine()
    stg = engine.create_staging(capacity=4)
    stg.push_batch(
        [
            _novel_record(1, ["Alpha", "AlphaTwo", "AlphaThree"]),
            _novel_record(2, ["Alpha", "BetaSource", "BetaTarget"]),
            _novel_record(3, ["%PercentTag", "%PercentTagSub"]),
        ]
    )
    engine.swap_from_staging(stg, [], True)
    aliased = ["BetaSource", "BetaTarget"]

    # Alias source & target excluded as both target and candidate
    assert (
        suggest_tag_aliases_from_counts(engine.tag_counts(), aliased, limit=5, target_tag="BetaSource")[
            "items"
        ]
        == []
    )
    assert (
        suggest_tag_aliases_from_counts(engine.tag_counts(), aliased, limit=5, target_tag="BetaTarget")[
            "items"
        ]
        == []
    )

    # Literal '%' wildcard does not match 'Alpha'
    pct = suggest_tag_aliases_from_counts(engine.tag_counts(), aliased, limit=5, target_tag="%PercentTag")
    assert [c["name"] for c in pct["items"][0]["candidates"]] == ["%PercentTagSub"]

    # Paginated cursor walk returns disjoint items
    p1 = suggest_tag_aliases_from_counts(engine.tag_counts(), aliased, limit=2, offset=0)
    assert len(p1["items"]) == 2
    assert p1["next_cursor"] is not None
    p2 = suggest_tag_aliases_from_counts(engine.tag_counts(), aliased, limit=5, offset=p1["next_cursor"])
    assert not ({x["target"]["id"] for x in p1["items"]} & {x["target"]["id"] for x in p2["items"]})

    # Incremental delta: remove %PercentTagSub, add novel with AlphaFour, clear aliases
    engine.apply_delta(
        upsert_rows=[
            _novel_record(3, ["%PercentTag"]),
            _novel_record(4, ["AlphaFour"]),
        ],
    )
    assert (
        suggest_tag_aliases_from_counts(engine.tag_counts(), [], limit=5, target_tag="%PercentTag")["items"]
        == []
    )
    alpha = suggest_tag_aliases_from_counts(engine.tag_counts(), [], limit=5, target_tag="Alpha")
    assert any(c["name"] == "AlphaFour" for c in alpha["items"][0]["candidates"])
    beta = suggest_tag_aliases_from_counts(engine.tag_counts(), [], limit=5, target_tag="BetaSource")
    assert len(beta["items"]) == 1
    assert operator.eq(beta["items"][0]["target"]["name"], "BetaSource")
