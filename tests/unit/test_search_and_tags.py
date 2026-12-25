"""Layer 1 unit tests: keyword search parsing, segment normalization, and tag normalization."""

from __future__ import annotations

import pytest

from copixiv.core.exceptions import ValidationError
from copixiv.core.search import OrderBy, normalize_search_segments, parse_search_keyword
from copixiv.core.text import normalize_tag, parse_tags, validate_tags


def test_parse_search_keyword_combines_typed_and_bare_conditions():
    raw = "tags:A;tags:B；author_name:Alice;series_name:Saga;id:123;author_id:456;source:local;hello;1234567"
    assert parse_search_keyword(raw) == [
        ("tags", "A"),
        ("tags", "B"),
        ("author_name", "Alice"),
        ("series_name", "Saga"),
        ("id", "123"),
        ("author_id", "456"),
        ("source", "local"),
        ("keyword", "hello"),
        ("id", "1234567"),
    ]


def test_parse_search_keyword_empty_and_punctuation():
    assert parse_search_keyword("") == []
    assert parse_search_keyword("   ; ； ") == []
    assert parse_search_keyword("tags:") == []
    assert parse_search_keyword("123456") == [("keyword", "123456")]


def test_parse_search_keyword_preserves_colons_for_non_dsl_terms():
    assert parse_search_keyword("崩坏:星穹铁道") == [("keyword", "崩坏:星穹铁道")]
    assert parse_search_keyword("明日方舟:终末地") == [("keyword", "明日方舟:终末地")]
    assert parse_search_keyword("Re:Zero;tags:崩坏:星穹铁道") == [
        ("keyword", "Re:Zero"),
        ("tags", "崩坏:星穹铁道"),
    ]
    assert parse_search_keyword("foo:") == [("keyword", "foo:")]
    assert parse_search_keyword(":bar") == [("keyword", ":bar")]
    assert "none" not in {m.value for m in OrderBy}


def test_normalize_search_segments_drops_punctuation_only():
    assert normalize_search_segments("") == []
    assert normalize_search_segments("--- ... !!") == []
    assert normalize_search_segments("哈利 波特 ---") == ["哈利", "波特"]
    assert normalize_search_segments("BanG_Dream! %100") == ["BanG_Dream!", "%100"]


def test_parse_tags_normalizes_splits_and_deduplicates_in_order():
    assert parse_tags([]) == []
    assert parse_tags([None, "", "  ", {"name": ""}]) == []

    tags = parse_tags(
        [
            "  Sci-Fi (SF) ",
            {"name": "R-18/中文|百合#校园、日常\\短篇"},
            "sci-fi sf",
            "百合",
            "ALPHA",
        ]
    )
    assert tags == ["sci-fi sf", "r-18", "中文", "百合", "校园", "日常", "短篇", "alpha"]
    assert normalize_tag("  FooBar ") == "foobar"


def test_normalize_tag_applies_nfkc_and_lowercase():
    assert normalize_tag("Ｒ－１８") == "r-18"
    assert normalize_tag("ＢＬ") == "bl"
    assert normalize_tag("\u3000百合\u3000") == "百合"
    assert normalize_tag("　Ｓｃｉ－Ｆｉ　１２３　") == "sci-fi 123"
    assert parse_tags(["Ｒ－１８/ＢＬ", "r-18", "\u3000bl\u3000"]) == ["r-18", "bl"]


def test_suggest_aliases_case_insensitive_trad_simp_and_nfkc():
    from copixiv.features.tags.suggestions import _TRAD_TO_SIMP_MAP, suggest_tag_aliases_from_counts

    # Every entry in the curated Trad->Simp map must be a valid single-char non-identity mapping.
    for k, v in _TRAD_TO_SIMP_MAP.items():
        assert len(k) == 1
        assert len(v) == 1
        assert k != v

    counts = [
        (1, "原创", 10),
        (2, "原創", 3),
        (3, "中国语", 9),
        (4, "中國語", 2),
        (5, "异世界", 8),
        (6, "異世界", 4),
        (7, "后宫", 7),
        (8, "後宮", 3),
        (9, "轻小说", 6),
        (10, "輕小說", 2),
        (11, "r-18", 12),
        (12, "Ｒ-18", 5),
        (13, "Alpha", 4),
        (14, "alpha_extra", 2),
    ]

    for target, expected_cand in (
        ("原创", "原創"),
        ("中国语", "中國語"),
        ("异世界", "異世界"),
        ("后宫", "後宮"),
        ("轻小说", "輕小說"),
        ("r-18", "Ｒ-18"),
    ):
        res = suggest_tag_aliases_from_counts(counts, [], limit=5, target_tag=target)
        assert len(res["items"]) == 1
        # Original tag names preserved verbatim in DTOs
        assert res["items"][0]["target"]["name"] == target
        cand_names = [c["name"] for c in res["items"][0]["candidates"]]
        assert cand_names[0] == expected_cand

    # Case-insensitive target_tag & aliased_tags
    res_upper = suggest_tag_aliases_from_counts(counts, [], limit=5, target_tag="ALPHA")
    assert len(res_upper["items"]) == 1
    assert res_upper["items"][0]["target"]["name"] == "Alpha"
    assert [c["name"] for c in res_upper["items"][0]["candidates"]] == ["alpha_extra"]

    res_aliased = suggest_tag_aliases_from_counts(counts, ["alpha"], limit=5, target_tag="Alpha")
    assert res_aliased == {"items": [], "next_cursor": None, "next_after_tag": None}


def test_suggest_aliases_after_tag_exclude_targets_and_exact_end_boundary():
    from copixiv.features.tags.suggestions import suggest_tag_aliases_from_counts

    counts = [
        (1, "cat", 10),
        (2, "cat_girl", 9),
        (3, "dog", 8),
        (4, "dog_boy", 7),
    ]

    # Exact end boundary: limit=4 matches all 4 entries -> pos == len - 1 -> cursors must be None!
    full = suggest_tag_aliases_from_counts(counts, [], limit=4)
    assert len(full["items"]) == 4
    assert full["next_cursor"] is None
    assert full["next_after_tag"] is None

    # Name-based pagination with after_tag
    p1 = suggest_tag_aliases_from_counts(counts, [], limit=2)
    assert [i["target"]["name"] for i in p1["items"]] == ["cat", "cat_girl"]
    assert p1["next_after_tag"] == "cat_girl"
    assert p1["next_cursor"] == 2

    p2 = suggest_tag_aliases_from_counts(counts, [], limit=2, after_tag=p1["next_after_tag"])
    assert [i["target"]["name"] for i in p2["items"]] == ["dog", "dog_boy"]
    # Hits exact last entry -> no spurious trailing page
    assert p2["next_after_tag"] is None
    assert p2["next_cursor"] is None

    # exclude_targets skips targets while still allowing them as candidates
    skipped = suggest_tag_aliases_from_counts(counts, [], limit=5, exclude_targets=["CAT", "dog"])
    assert [i["target"]["name"] for i in skipped["items"]] == ["cat_girl", "dog_boy"]
    assert any(c["name"] == "cat" for c in skipped["items"][0]["candidates"])
    assert any(c["name"] == "dog" for c in skipped["items"][1]["candidates"])
    assert skipped["next_after_tag"] is None
    assert skipped["next_cursor"] is None

    # Missing after_tag returns empty instead of looping from start
    assert suggest_tag_aliases_from_counts(counts, [], limit=5, after_tag="missing_tag") == {
        "items": [],
        "next_cursor": None,
        "next_after_tag": None,
    }


def test_validate_tags_enforces_empty_count_and_length_bounds():
    with pytest.raises(ValidationError, match="请至少输入一个标签"):
        validate_tags([" ", None], require_non_empty=True)
    with pytest.raises(ValidationError, match="一次最多操作 2 个标签"):
        validate_tags(["a", "b", "c"], max_count=2)
    with pytest.raises(ValidationError, match="标签过长"):
        validate_tags(["abcdef"], max_length=5)
    assert validate_tags(["  Alpha ", "beta/ALPHA"], max_count=5) == ["alpha", "beta"]


def test_has_epub_filter_conditions_and_bool_normalization():
    from copixiv.core.search import QuerySpec
    from copixiv.features.novels.repo.read_repo import SQLAlchemyNovelReadRepository
    from copixiv.features.novels.routes.query import build_query_conditions
    from copixiv.features.novels.schemas import NovelFilterParams

    cond_true, _ = build_query_conditions(NovelFilterParams(has_epub=True))
    cond_false, _ = build_query_conditions(NovelFilterParams(has_epub=False))
    assert cond_true == [("has_epub", "1")]
    assert cond_false == [("has_epub", "0")]

    for raw, expected in (("1", 1), ("0", 0), ("true", 1), ("FALSE", 0)):
        _, _, _, _, int_filters, _, _, _ = SQLAlchemyNovelReadRepository._parse_spec_conditions(
            QuerySpec(conditions=[("has_epub", raw)])
        )
        assert int_filters == [("has_epub", expected)]
