"""Layer 2 DB tests: alias guards, retroactive dedup, and Rust lazy TagIndex sync."""

from __future__ import annotations

import pytest
from tests.factories import seed_novels

from copixiv.core.draft import build_novel
from copixiv.core.exceptions import ValidationError
from copixiv.db import models
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.novels.repo import SQLAlchemyNovelRepository
from copixiv.features.tags.repo import SQLAlchemyTagRepository


def _candidate_counts(tag_repo: SQLAlchemyTagRepository, target_tag: str) -> dict[str, int]:
    res = tag_repo.suggest_aliases(limit=10, offset=0, target_tag=target_tag)
    if not res["items"]:
        return {}
    item = res["items"][0]
    counts = {item["target"]["name"]: item["target"]["reference_count"]}
    for cand in item["candidates"]:
        counts[cand["name"]] = cand["reference_count"]
    return counts


def test_rust_tag_index_tracks_insert_update_delete_without_pg_tag_table(uow: SqlUnitOfWork):
    with uow.begin():
        seed_novels(
            uow,
            [
                build_novel(
                    id=1,
                    title="T1",
                    author_id=1,
                    author_name="A",
                    tags=["alpha", "alpha_pair", "beta"],
                ),
                build_novel(
                    id=2,
                    title="T2",
                    author_id=1,
                    author_name="A",
                    tags=["alpha"],
                ),
            ],
        )

    with uow.begin():
        counts = _candidate_counts(SQLAlchemyTagRepository(uow.session), "alpha")
        assert counts == {"alpha": 2, "alpha_pair": 1}

    # Update tags: remove beta & alpha_pair, add alpha_extra on novel 1
    with uow.begin():
        repo = SQLAlchemyNovelRepository(uow.session)
        repo.remove_tags_from_novels([1], {"beta", "alpha_pair"})
        repo.add_tags_to_novels([1], {"alpha_extra"})

    with uow.begin():
        counts = _candidate_counts(SQLAlchemyTagRepository(uow.session), "alpha")
        assert counts == {"alpha": 2, "alpha_extra": 1}

    # Delete novel 1 -> alpha drops to 1, alpha_extra drops to 0 and disappears
    with uow.begin():
        SQLAlchemyNovelRepository(uow.session).delete(1)

    with uow.begin():
        assert (
            SQLAlchemyTagRepository(uow.session).suggest_aliases(limit=5, offset=0, target_tag="alpha")[
                "items"
            ]
            == []
        )
        assert (
            SQLAlchemyTagRepository(uow.session).suggest_aliases(limit=5, offset=0, target_tag="alpha_extra")[
                "items"
            ]
            == []
        )

    # Non-tag UPDATE keeps derived tag counts intact
    with uow.begin():
        SQLAlchemyNovelRepository(uow.session).toggle_favourite(2)
        SQLAlchemyNovelRepository(uow.session).add_tags_to_novels([2], {"alpha_v2"})

    with uow.begin():
        counts = _candidate_counts(SQLAlchemyTagRepository(uow.session), "alpha")
        assert counts == {"alpha": 1, "alpha_v2": 1}


def test_aliased_tags_excluded_until_alias_deleted(uow: SqlUnitOfWork):
    with uow.begin():
        seed_novels(
            uow,
            [
                build_novel(
                    id=20,
                    title="Aliased",
                    author_id=1,
                    author_name="A",
                    tags=["src_alias", "dst_alias_pair"],
                ),
                build_novel(
                    id=21,
                    title="Dest",
                    author_id=1,
                    author_name="A",
                    tags=["dst_alias"],
                ),
            ],
        )

    with uow.begin():
        tag_repo = SQLAlchemyTagRepository(uow.session)
        alias = tag_repo.create_alias({"source": "src_alias", "target": "dst_alias"})
        tag_repo.apply_alias_retroactively("src_alias", "dst_alias")

    with uow.begin():
        tag_repo = SQLAlchemyTagRepository(uow.session)
        assert tag_repo.get_aliases() == [{"id": alias["id"], "source": "src_alias", "target": "dst_alias"}]
        assert tag_repo.suggest_aliases(limit=5, offset=0, target_tag="src_alias")["items"] == []
        assert tag_repo.suggest_aliases(limit=5, offset=0, target_tag="dst_alias")["items"] == []

        # Deleting the alias restores dst_alias suggestions while 0-ref src_alias stays absent
        assert tag_repo.delete_aliases_by_ids([alias["id"]]) == 1

    with uow.begin():
        tag_repo = SQLAlchemyTagRepository(uow.session)
        assert tag_repo.get_aliases() == []
        counts = _candidate_counts(tag_repo, "dst_alias")
        assert counts == {"dst_alias": 2, "dst_alias_pair": 1}
        assert tag_repo.suggest_aliases(limit=5, offset=0, target_tag="src_alias")["items"] == []


def test_alias_single_hop_and_cycle_guards(uow: SqlUnitOfWork):
    with uow.begin():
        tag_repo = SQLAlchemyTagRepository(uow.session)
        with pytest.raises(ValidationError, match="不能和目标标签相同"):
            tag_repo.create_alias({"source": "a", "target": "a"})

        tag_repo.create_alias({"source": "a", "target": "b"})

        # Reverse cycle: b -> a
        with pytest.raises(ValidationError, match="循环别名"):
            tag_repo.create_alias({"source": "b", "target": "a"})

        # Multi-hop: b -> c
        with pytest.raises(ValidationError, match="多级别名"):
            tag_repo.create_alias({"source": "b", "target": "c"})

        # Multi-hop: c -> a
        with pytest.raises(ValidationError, match="多级别名"):
            tag_repo.create_alias({"source": "c", "target": "a"})


def test_apply_alias_retroactively_deduplicates_tags_and_updates_counts(uow: SqlUnitOfWork):
    with uow.begin():
        seed_novels(
            uow,
            [
                build_novel(
                    id=10,
                    title="Both",
                    author_id=1,
                    author_name="A",
                    tags=["old_tag", "new_tag", "new_tag_pair", "other"],
                ),
                build_novel(
                    id=11,
                    title="OnlyOld",
                    author_id=1,
                    author_name="A",
                    tags=["old_tag"],
                ),
            ],
        )

    with uow.begin():
        tag_repo = SQLAlchemyTagRepository(uow.session)
        affected = tag_repo.apply_alias_retroactively("old_tag", "new_tag")
        assert affected == 2

        n10 = uow.session.get(models.Novel, 10)
        n11 = uow.session.get(models.Novel, 11)
        assert n10 is not None
        assert sorted(n10.tags) == ["new_tag", "new_tag_pair", "other"]
        assert n11 is not None
        assert n11.tags == ["new_tag"]

    with uow.begin():
        tag_repo = SQLAlchemyTagRepository(uow.session)
        assert _candidate_counts(tag_repo, "new_tag") == {"new_tag": 2, "new_tag_pair": 1}
        assert tag_repo.suggest_aliases(limit=5, offset=0, target_tag="old_tag")["items"] == []


def test_suggest_aliases_end_to_end_via_rust_tag_index(uow: SqlUnitOfWork):
    with uow.begin():
        seed_novels(
            uow,
            [
                build_novel(id=101, title="N1", author_id=1, author_name="A", tags=["百合", "百合漫画"]),
                build_novel(
                    id=102, title="N2", author_id=1, author_name="A", tags=["日常", "%高中生", "%高中生女子"]
                ),
                build_novel(
                    id=103,
                    title="N3",
                    author_id=1,
                    author_name="A",
                    tags=["aliased_src", "aliased_tgt", "aliased_tgt_pair"],
                ),
            ],
        )
    with uow.begin():
        tag_repo = SQLAlchemyTagRepository(uow.session)
        created_alias = tag_repo.create_alias({"source": "aliased_src", "target": "aliased_tgt"})
        alias_id = created_alias["id"]

    with uow.begin():
        tag_repo = SQLAlchemyTagRepository(uow.session)
        # Literal '%' does not act as SQL wildcard
        pct = tag_repo.suggest_aliases(limit=5, offset=0, target_tag="%高中生")
        assert pct["next_cursor"] is None
        assert len(pct["items"]) == 1
        assert [c["name"] for c in pct["items"][0]["candidates"]] == ["%高中生女子"]

        # Aliased source AND target are both excluded from suggestions
        assert tag_repo.suggest_aliases(limit=5, offset=0, target_tag="aliased_src")["items"] == []
        assert tag_repo.suggest_aliases(limit=5, offset=0, target_tag="aliased_tgt")["items"] == []

        # New novel committed -> TagIndex syncs incrementally without restart
        seed_novels(
            uow,
            [build_novel(id=104, title="N4", author_id=1, author_name="A", tags=["百合小説"])],
        )

    with uow.begin():
        yuri = SQLAlchemyTagRepository(uow.session).suggest_aliases(limit=5, offset=0, target_tag="百合")
        cand_names = [c["name"] for c in yuri["items"][0]["candidates"]]
        assert "百合漫画" in cand_names
        assert "百合小説" in cand_names

        # Core bulk delete via delete_aliases_by_ids marks aliases_dirty so TagIndex refreshes
        deleted_count = SQLAlchemyTagRepository(uow.session).delete_aliases_by_ids([alias_id])
        assert deleted_count == 1

    with uow.begin():
        tgt_after = SQLAlchemyTagRepository(uow.session).suggest_aliases(
            limit=5, offset=0, target_tag="aliased_tgt"
        )
        assert len(tgt_after["items"]) == 1
        assert [c["name"] for c in tgt_after["items"][0]["candidates"]] == [
            "aliased_tgt_pair",
            "aliased_src",
        ]

        # needs_rebuild() self-heals asynchronously on commit and synchronously on read entrypoints
        eng = uow.session.info["query_engine"]
        eng.mark_needs_rebuild()
        assert eng.needs_rebuild() is True

    assert eng.wait_for_rebuild(timeout=10.0) is True
    assert eng.needs_rebuild() is False

    with uow.begin():
        eng.mark_needs_rebuild()
        assert eng.needs_rebuild() is True
        res = SQLAlchemyTagRepository(uow.session).suggest_aliases(limit=5, offset=0, target_tag="百合")
        assert len(res["items"]) == 1
        assert eng.needs_rebuild() is False


def test_tag_preference_alias_resolution_migration_and_missing_cursor(uow: SqlUnitOfWork):
    from copixiv.features.tags.repo import create_and_apply_aliases_batch, replace_alias_group

    with uow.begin():
        seed_novels(
            uow,
            [
                build_novel(id=201, title="N1", author_id=1, author_name="A", tags=["old_a", "old_b"]),
                build_novel(id=202, title="N2", author_id=1, author_name="A", tags=["old_b", "pref_src"]),
            ],
        )

    with uow.begin():
        tag_repo = SQLAlchemyTagRepository(uow.session)
        # Missing cursor returns empty page instead of resetting to 0
        assert tag_repo.suggest_aliases(limit=5, offset=999999) == {
            "items": [],
            "next_cursor": None,
            "next_after_tag": None,
        }

        # Create preference on old_a before aliasing old_a -> mid_tgt
        tag_repo.create_preference({"tag": "old_a", "preference": "blocked"})
        create_and_apply_aliases_batch(uow.session, ["old_a", "old_b"], "mid_tgt")
        prefs = tag_repo.get_preferences()
        assert [p.tag for p in prefs] == ["mid_tgt"]

        # Creating a preference via an alias source resolves to canonical target (conflict detected)
        with pytest.raises(ValidationError, match="已存在"):
            tag_repo.create_preference({"tag": "OLD_A", "preference": "favourite"})

        # Creating preference on pref_src, then renaming alias group mid_tgt -> final_tgt (with conflict)
        tag_repo.create_preference({"tag": "final_tgt", "preference": "favourite"})
        renamed = replace_alias_group(uow.session, "mid_tgt", "final_tgt", ["old_a", "old_b"])
        # Old target is automatically added as source pointing to new target
        assert {a["source"] for a in renamed} == {"old_a", "old_b", "mid_tgt"}
        assert all(a["target"] == "final_tgt" for a in renamed)
        # Conflicting mid_tgt preference was merged cleanly into existing final_tgt
        assert [p.tag for p in tag_repo.get_preferences()] == ["final_tgt"]
        assert uow.session.get(models.Novel, 201).tags == ["final_tgt"]


def test_tag_alias_resolver_normalizes_legacy_rows_and_provides_one_and_list(uow: SqlUnitOfWork):
    from copixiv.features.tags.resolver import TagAliasResolver

    with uow.begin():
        # Insert legacy mixed-case & fullwidth alias rows directly
        uow.session.add_all(
            [
                models.TagAlias(source="LegacySrc", target="LegacyTgt"),
                models.TagAlias(source="Ｒ－１８", target="Adult"),
            ]
        )
        uow.session.flush()

        resolver = TagAliasResolver(uow.session)
        assert resolver.alias_map == {"legacysrc": "legacytgt", "r-18": "adult"}
        assert resolver.resolve_one("LEGACYSRC") == "legacytgt"
        assert resolver.resolve_one("Ｒ－１８") == "adult"
        assert resolver.resolve_one("  \u3000 ") == ""
        assert resolver.resolve_set(["LEGACYSRC", "  ", "\u3000", "Plain", "r-18"]) == {
            "legacytgt",
            "plain",
            "adult",
        }
        assert resolver.resolve_list(["Plain", "LEGACYSRC", "legacytgt", "", "PLAIN", "Ｒ－１８"]) == [
            "plain",
            "legacytgt",
            "adult",
        ]


def test_replace_alias_group_not_found_merge_and_blocked_preference_priority(uow: SqlUnitOfWork):
    from copixiv.core.exceptions import NotFoundError
    from copixiv.features.tags.repo import create_and_apply_aliases_batch, replace_alias_group

    with uow.begin():
        seed_novels(
            uow,
            [
                build_novel(id=301, title="N1", author_id=1, author_name="A", tags=["g1_src", "g1_tgt"]),
                build_novel(id=302, title="N2", author_id=1, author_name="A", tags=["g2_src", "g2_tgt"]),
            ],
        )

    with uow.begin():
        tag_repo = SQLAlchemyTagRepository(uow.session)
        # Renaming a non-existent alias group raises NotFoundError
        with pytest.raises(NotFoundError, match="not found"):
            replace_alias_group(uow.session, "nonexistent", "new_tgt", ["x"])

        create_and_apply_aliases_batch(uow.session, ["g1_src"], "g1_tgt")
        create_and_apply_aliases_batch(uow.session, ["g2_src"], "g2_tgt")

        # Merge g1_tgt into existing g2_tgt: returns COMPLETE alias list for g2_tgt including g1_tgt
        merged = replace_alias_group(uow.session, "g1_tgt", "g2_tgt", ["g1_src"])
        assert {row["source"] for row in merged} == {"g2_src", "g1_src", "g1_tgt"}
        assert all(row["target"] == "g2_tgt" for row in merged)
        assert uow.session.get(models.Novel, 301).tags == ["g2_tgt"]

        # Deterministic preference migration: blocked beats favourite even with higher sort_index/id
        tag_repo.create_preference({"tag": "fav_src", "preference": "favourite", "sort_index": 0})
        tag_repo.create_preference({"tag": "blk_src", "preference": "blocked", "sort_index": 10})
        create_and_apply_aliases_batch(uow.session, ["fav_src", "blk_src"], "merged_pref_tgt")
        prefs = {p.tag: p.preference for p in tag_repo.get_preferences()}
        assert prefs["merged_pref_tgt"] == "blocked"
        assert "fav_src" not in prefs
        assert "blk_src" not in prefs


def test_tags_browse_preference_patch_and_suggest_http_api(db_session_factory, tmp_path):
    from fastapi.testclient import TestClient
    from tests.factories import make_test_app

    uow = SqlUnitOfWork(db_session_factory)
    with uow.begin():
        seed_novels(
            uow,
            [
                build_novel(
                    id=401,
                    title="N1",
                    author_id=1,
                    author_name="A",
                    tags=["SciFi", "r-18", "原创", "原創"],
                ),
                build_novel(
                    id=402,
                    title="N2",
                    author_id=1,
                    author_name="A",
                    tags=["scifi", "scifi_space", "my_scifi", "原创"],
                ),
            ],
        )
        tag_repo = SQLAlchemyTagRepository(uow.session)
        tag_repo.create_alias({"source": "sf_old", "target": "scifi"})

    with TestClient(make_test_app(db_session_factory, tmp_path), base_url="http://localhost") as client:
        # Create preference and verify reference_count is populated from Rust tag_counts()
        created = client.post("/api/tag-preferences", json={"tag": "r-18", "preference": "favourite"})
        assert created.status_code == 200
        pref = created.json()
        assert pref["tag"] == "r-18"
        assert pref["preference"] == "favourite"
        assert pref["reference_count"] == 1

        # GET /api/tag-preferences includes reference_count
        prefs = client.get("/api/tag-preferences").json()
        assert len(prefs) == 1
        assert prefs[0]["reference_count"] == 1

        # PATCH /api/tag-preferences/{pref_id} toggles in-place and updates Rust blocked filter
        patched = client.patch(f"/api/tag-preferences/{pref['id']}", json={"preference": "blocked"})
        assert patched.status_code == 200
        assert patched.json()["tag"] == "r-18"
        assert patched.json()["preference"] == "blocked"
        assert patched.json()["reference_count"] == 1
        assert client.patch("/api/tag-preferences/999999", json={"preference": "blocked"}).status_code == 404

        # Verify blocked_tags_dirty synced into Rust query engine: novel 401 is now excluded by default
        novels_after_block = client.get("/api/novels").json()["novels"]
        assert [n["id"] for n in novels_after_block] == [402]

        # Toggle back to favourite -> novel 401 returns immediately
        unblocked = client.patch(f"/api/tag-preferences/{pref['id']}", json={"preference": "favourite"})
        assert unblocked.status_code == 200
        novels_after_unblock = client.get("/api/novels").json()["novels"]
        assert sorted(n["id"] for n in novels_after_unblock) == [401, 402]

        # GET /api/tags: case-insensitive aggregation ("SciFi" + "scifi" -> "scifi" count=2) + annotations
        all_tags = client.get("/api/tags", params={"sort": "count"}).json()
        by_name = {item["name"]: item for item in all_tags["items"]}
        assert all_tags["total"] == len(all_tags["items"])
        assert by_name["scifi"] == {
            "name": "scifi",
            "reference_count": 2,
            "preference": None,
            "alias_count": 1,
        }
        assert by_name["r-18"]["preference"] == "favourite"
        assert by_name["r-18"]["reference_count"] == 1

        # Search ranking: exact > prefix > substring, plus NFKC query support
        search_res = client.get("/api/tags", params={"q": "ＳＣＩＦＩ"}).json()
        assert [item["name"] for item in search_res["items"]] == ["scifi", "scifi_space", "my_scifi"]
        assert search_res["total"] == 3

        # Pagination + sort=name
        paged = client.get("/api/tags", params={"sort": "name", "limit": 2, "offset": 1}).json()
        assert len(paged["items"]) == 2
        assert paged["total"] == all_tags["total"]

        # GET /api/tag-aliases/suggest supports Trad/Simp Tier 3, after_tag, and exclude_targets
        sug_trad = client.get("/api/tag-aliases/suggest", params={"target_tag": "原创"}).json()
        assert len(sug_trad["items"]) == 1
        assert sug_trad["items"][0]["candidates"][0]["name"] == "原創"
        assert sug_trad["next_after_tag"] is None

        sug_page1 = client.get(
            "/api/tag-aliases/suggest",
            params={"limit": 1, "exclude_targets": ["scifi_space"]},
        ).json()
        assert len(sug_page1["items"]) == 1
        assert sug_page1["items"][0]["target"]["name"] != "scifi_space"
        assert sug_page1["next_after_tag"] == sug_page1["items"][0]["target"]["name"]

        sug_page2 = client.get(
            "/api/tag-aliases/suggest",
            params={"limit": 5, "after_tag": sug_page1["next_after_tag"], "exclude_targets": ["scifi_space"]},
        ).json()
        assert all(i["target"]["name"] != sug_page1["items"][0]["target"]["name"] for i in sug_page2["items"])
        assert all(i["target"]["name"] != "scifi_space" for i in sug_page2["items"])
