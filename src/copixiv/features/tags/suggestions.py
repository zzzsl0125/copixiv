"""On-demand tag alias similarity suggester computed from Rust ``tag_counts()``."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Sequence

_MAX_CANDIDATES = 50
_PREFIX_CANDIDATE_CAP = 200
_SCAN_FLOOR = 20
_SCAN_CAP = 200
_ASCII_LOWER_TRANS = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "abcdefghijklmnopqrstuvwxyz",
)


def _ascii_lower(text: str) -> str:
    return text.translate(_ASCII_LOWER_TRANS)


def _char_bigrams(lower: str) -> frozenset[str]:
    compact = "".join(ch for ch in lower if not ch.isspace())
    if len(compact) < 2:
        return frozenset()
    return frozenset(compact[i : i + 2] for i in range(len(compact) - 1))


def _jaccard_permille(
    a_bgs: frozenset[str],
    b_bgs: frozenset[str],
    a_len: int,
    b_len: int,
) -> int:
    if not a_bgs or not b_bgs:
        return (min(a_len, b_len) * 1000) // max(a_len, b_len, 1)
    inter = len(a_bgs & b_bgs)
    union = len(a_bgs) + len(b_bgs) - inter
    return (inter * 1000) // union if union > 0 else 0


def _to_dto(entry: tuple[int, str, int, str]) -> dict[str, int | str]:
    return {"id": entry[0], "name": entry[1], "reference_count": entry[2]}


def suggest_tag_aliases_from_counts(
    tag_counts: Sequence[tuple[int, str, int]],
    aliased_tags: Iterable[str],
    *,
    limit: int = 5,
    offset: int = 0,
    target_tag: str | None = None,
) -> dict:
    """Compute grouped alias suggestions on-demand from live ``(id, name, rc)`` tag counts."""
    aliased = set(aliased_tags)
    # Keep live non-aliased tags sorted by (reference_count DESC, id DESC).
    # Each entry is (tag_id, name, rc, lower_name).
    all_by_id: dict[int, tuple[int, str, int, str]] = {}
    live_entries: list[tuple[int, str, int, str]] = []
    by_name: dict[str, tuple[int, str, int, str]] = {}
    for tid, name, rc in tag_counts:
        if rc <= 0 or not name:
            continue
        entry = (int(tid), name, int(rc), _ascii_lower(name))
        all_by_id[entry[0]] = entry
        if name not in aliased:
            live_entries.append(entry)
            by_name[name] = entry

    live_entries.sort(key=lambda e: (-e[2], -e[0]))

    def _suggest_single_linear(target: tuple[int, str, int, str]) -> list[dict]:
        tgt_id, _, _, tgt_low = target
        tgt_bgs = _char_bigrams(tgt_low)
        tgt_len = len(tgt_low)
        tgt_first = tgt_low[0] if tgt_low else ""

        matched: dict[int, tuple[int, int, tuple[int, str, int, str]]] = {}
        prefix_taken = 0

        for cand in live_entries:
            cand_id, _, _, cand_low = cand
            if cand_id == tgt_id:
                continue
            tier = 0
            sim: int | None = None
            if tgt_low in cand_low:
                tier = 3
            else:
                if len(cand_low) >= 2 and cand_low in tgt_low:
                    tier = 2
                elif len(tgt_bgs) >= 2:
                    cand_bgs = _char_bigrams(cand_low)
                    sim = _jaccard_permille(tgt_bgs, cand_bgs, tgt_len, len(cand_low))
                    if sim >= 500:
                        tier = 2
                if (
                    tier == 0
                    and tgt_first
                    and cand_low
                    and cand_low[0] == tgt_first
                    and prefix_taken < _PREFIX_CANDIDATE_CAP
                ):
                    tier = 1
                    prefix_taken += 1
            if tier > 0:
                if sim is None:
                    sim = _jaccard_permille(tgt_bgs, _char_bigrams(cand_low), tgt_len, len(cand_low))
                matched[cand_id] = (tier, sim, cand)

        if not matched:
            return []
        ranked = sorted(
            matched.values(),
            key=lambda item: (-item[0], -item[1], -item[2][2], -item[2][0]),
        )[:_MAX_CANDIDATES]
        return [_to_dto(item[2]) for item in ranked]

    if target_tag:
        target = by_name.get(target_tag)
        if target is None:
            return {"items": [], "next_cursor": None}
        candidates = _suggest_single_linear(target)
        if not candidates:
            return {"items": [], "next_cursor": None}
        return {
            "items": [{"target": _to_dto(target), "candidates": candidates}],
            "next_cursor": None,
        }

    if limit <= 0 or not live_entries:
        return {"items": [], "next_cursor": None}

    # Build temporary inverted indexes once for multi-target pagination.
    first_char_idx: dict[str, list[int]] = {}
    bigram_idx: dict[str, list[int]] = {}
    entry_bigrams: list[frozenset[str]] = []
    for pos, (_, _, _, low) in enumerate(live_entries):
        if low:
            first_char_idx.setdefault(low[0], []).append(pos)
        bgs = _char_bigrams(low)
        entry_bigrams.append(bgs)
        for bg in bgs:
            bigram_idx.setdefault(bg, []).append(pos)

    def _suggest_indexed(tgt_pos: int) -> list[dict]:
        tgt = live_entries[tgt_pos]
        tgt_low = tgt[3]
        tgt_bgs = entry_bigrams[tgt_pos]
        tgt_len = len(tgt_low)
        matched_tier: dict[int, int] = {}
        sim_cache: dict[int, int] = {}

        # 1. Superstring containment (`tgt in cand`).
        if tgt_bgs:
            postings = [bigram_idx.get(bg) for bg in tgt_bgs]
            if all(postings):
                sorted_lists = sorted((p for p in postings if p is not None), key=len)
                cand_positions = set(sorted_lists[0])
                for plist in sorted_lists[1:6]:
                    if len(cand_positions) <= 64:
                        break
                    cand_positions.intersection_update(plist)
                for pos in cand_positions:
                    if pos != tgt_pos and tgt_low in live_entries[pos][3]:
                        matched_tier[pos] = 3
        else:
            for pos, cand in enumerate(live_entries):
                if pos != tgt_pos and tgt_low in cand[3]:
                    matched_tier[pos] = 3

        # 2. Bigram Jaccard >= 0.5 & reverse containment (`cand in tgt`).
        if len(tgt_bgs) >= 2:
            ranked_lists = sorted(
                (bigram_idx[bg] for bg in tgt_bgs if bg in bigram_idx),
                key=len,
            )
            probe_count = min((len(tgt_bgs) // 2) + 1, len(ranked_lists))
            probed: set[int] = set()
            for plist in ranked_lists[:probe_count]:
                for pos in plist:
                    if pos != tgt_pos and pos not in matched_tier:
                        probed.add(pos)
            for pos in probed:
                cand_low = live_entries[pos][3]
                sim = _jaccard_permille(tgt_bgs, entry_bigrams[pos], tgt_len, len(cand_low))
                if sim >= 500 or (len(cand_low) >= 2 and cand_low in tgt_low):
                    sim_cache[pos] = sim
                    matched_tier[pos] = max(matched_tier.get(pos, 0), 2)
            for plist in ranked_lists[probe_count:]:
                for pos in plist:
                    if pos == tgt_pos or pos in matched_tier or pos in probed:
                        continue
                    cand_low = live_entries[pos][3]
                    if 2 <= len(cand_low) < tgt_len and cand_low in tgt_low:
                        matched_tier[pos] = 2

        # 3. Same first-char prefix candidates (live_entries is already rc DESC, id DESC).
        if tgt_low:
            bucket = first_char_idx.get(tgt_low[0])
            if bucket:
                taken = 0
                for pos in bucket:
                    if pos == tgt_pos:
                        continue
                    matched_tier.setdefault(pos, 1)
                    taken += 1
                    if taken >= _PREFIX_CANDIDATE_CAP:
                        break

        if not matched_tier:
            return []

        scored: list[tuple[int, int, int, int, int]] = []
        for pos, tier in matched_tier.items():
            cand = live_entries[pos]
            sim_val = sim_cache.get(pos)
            if sim_val is None:
                sim_val = _jaccard_permille(tgt_bgs, entry_bigrams[pos], tgt_len, len(cand[3]))
            scored.append((tier, sim_val, cand[2], cand[0], pos))
        scored.sort(key=lambda x: (-x[0], -x[1], -x[2], -x[3]))
        return [_to_dto(live_entries[item[4]]) for item in scored[:_MAX_CANDIDATES]]

    if offset <= 0:
        start_idx = 0
    else:
        cur_entry = all_by_id.get(int(offset))
        if cur_entry is None or cur_entry[2] <= 0:
            return {"items": [], "next_cursor": None}
        sort_keys = [(-e[2], -e[0]) for e in live_entries]
        start_idx = bisect_right(sort_keys, (-cur_entry[2], -cur_entry[0]))

    scan_limit = max(_SCAN_FLOOR, min(limit * 4, _SCAN_CAP))
    items: list[dict] = []
    scanned = 0
    last_scanned_id: int | None = None

    for pos in range(start_idx, len(live_entries)):
        entry = live_entries[pos]
        scanned += 1
        last_scanned_id = entry[0]
        candidates = _suggest_indexed(pos)
        if candidates:
            items.append({"target": _to_dto(entry), "candidates": candidates})
            if len(items) >= limit:
                return {"items": items, "next_cursor": last_scanned_id}
        if scanned >= scan_limit:
            break

    next_cursor = last_scanned_id if scanned >= scan_limit else None
    return {"items": items, "next_cursor": next_cursor}
