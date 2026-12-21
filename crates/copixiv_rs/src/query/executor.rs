use rayon::prelude::*;
use roaring::RoaringBitmap;
use rustc_hash::FxHashSet;

use crate::filter::{CanonNumKey, HotTrack, NumericRankItem, QueryFilter, SortAxis, TrackCursor};
use crate::model::QueryPage;
use crate::query::mask::CandidateMask;
use crate::query::planner::ResidualMatcher;
use crate::random::{
    collect_top_k, fresh_seed, hex16_encode, top_k_random_bitmap, top_k_random_parallel,
    top_k_random_slice,
};
use crate::storage::EngineState;

impl EngineState {
    #[inline]
    fn min_bound_track_end(&self, hot: HotTrack, min_like: i64, min_text: i64) -> usize {
        let track = &self.tracks[hot as usize];
        match hot {
            HotTrack::Like if min_like > 0 => {
                track.partition_point(|&doc| (self.likes[doc as usize] as i64) >= min_like)
            }
            HotTrack::Text if min_text > 0 => {
                track.partition_point(|&doc| (self.texts[doc as usize] as i64) >= min_text)
            }
            _ => track.len(),
        }
    }

    fn verify_all_matching(
        &self,
        mask: &CandidateMask,
        min_like: i64,
        min_text: i64,
        matchers: &[ResidualMatcher],
    ) -> RoaringBitmap {
        let base_bm = mask.as_bitmap(&self.alive);
        if matchers.is_empty() && min_like <= 0 && min_text <= 0 {
            return base_bm.clone();
        }

        let docs: Vec<u32> = base_bm.iter().collect();
        if docs.len() >= 2048 && !matchers.is_empty() {
            let chunk_matched: Vec<Vec<u32>> = docs
                .par_chunks(1024)
                .map(|chunk| {
                    chunk
                        .iter()
                        .copied()
                        .filter(|&d| self.doc_passes_inline(d, min_like, min_text, matchers))
                        .collect()
                })
                .collect();
            let mut bm = RoaringBitmap::new();
            for part in chunk_matched {
                for d in part {
                    bm.push(d);
                }
            }
            bm
        } else {
            let mut bm = RoaringBitmap::new();
            for d in docs {
                if self.doc_passes_inline(d, min_like, min_text, matchers) {
                    bm.push(d);
                }
            }
            bm
        }
    }

    pub fn count_novels(&self, filter: &QueryFilter, cap: usize) -> (usize, bool) {
        let (mask, matchers) = self.resolve_candidates(filter);
        let base_bm = mask.as_bitmap(&self.alive);
        if base_bm.is_empty() {
            return (0, false);
        }

        let min_like = filter.min_like.unwrap_or(0);
        let min_text = filter.min_text.unwrap_or(0);

        if matchers.is_empty() && min_like <= 0 && min_text <= 0 {
            let total = base_bm.len();
            return ((total as usize).min(cap), total > cap as u64);
        }

        // Exact O(log N) binary-search counts when unfiltered by keywords/bitmaps.
        if matchers.is_empty() && matches!(mask, CandidateMask::AllAlive) {
            if min_like > 0 && min_text <= 0 && !self.tracks_dirty[HotTrack::Like as usize] {
                let cnt = self.min_bound_track_end(HotTrack::Like, min_like, 0);
                return (cnt.min(cap), cnt > cap);
            }
            if min_text > 0 && min_like <= 0 && !self.tracks_dirty[HotTrack::Text as usize] {
                let cnt = self.min_bound_track_end(HotTrack::Text, 0, min_text);
                return (cnt.min(cap), cnt > cap);
            }
        }

        let like_slice = (min_like > 0 && !self.tracks_dirty[HotTrack::Like as usize]).then(|| {
            let end = self.min_bound_track_end(HotTrack::Like, min_like, 0);
            &self.tracks[HotTrack::Like as usize][..end]
        });
        let text_slice = (min_text > 0 && !self.tracks_dirty[HotTrack::Text as usize]).then(|| {
            let end = self.min_bound_track_end(HotTrack::Text, 0, min_text);
            &self.tracks[HotTrack::Text as usize][..end]
        });

        let best_track_slice = match (like_slice, text_slice) {
            (Some(a), Some(b)) => Some(if a.len() <= b.len() { a } else { b }),
            (Some(a), None) => Some(a),
            (None, Some(b)) => Some(b),
            (None, None) => None,
        };

        if let Some(slice) = best_track_slice {
            if slice.len() <= base_bm.len() as usize {
                let mut matched = 0usize;
                for &doc in slice {
                    if (matches!(mask, CandidateMask::AllAlive) || base_bm.contains(doc))
                        && self.doc_passes_inline(doc, min_like, min_text, &matchers)
                    {
                        matched += 1;
                        if matched > cap {
                            return (cap, true);
                        }
                    }
                }
                return (matched, false);
            }
        }

        let mut matched = 0usize;
        for doc in base_bm.iter() {
            if self.doc_passes_inline(doc, min_like, min_text, &matchers) {
                matched += 1;
                if matched > cap {
                    return (cap, true);
                }
            }
        }
        (matched, false)
    }

    pub fn has_match(&self, filter: &QueryFilter) -> bool {
        self.count_novels(filter, 0).1
    }

    pub fn list_matching_ids(&self, filter: &QueryFilter) -> Vec<i64> {
        let (mask, matchers) = self.resolve_candidates(filter);
        let min_like = filter.min_like.unwrap_or(0);
        let min_text = filter.min_text.unwrap_or(0);
        let bm = self.verify_all_matching(&mask, min_like, min_text, &matchers);
        let mut ids: Vec<i64> = bm
            .iter()
            .map(|d| self.latest_novel_ids[d as usize])
            .collect();
        ids.par_sort_unstable();
        ids
    }

    pub fn list_matching_keys(&self, filter: &QueryFilter) -> (Vec<i64>, Vec<i64>) {
        let (mask, matchers) = self.resolve_candidates(filter);
        let min_like = filter.min_like.unwrap_or(0);
        let min_text = filter.min_text.unwrap_or(0);
        let bm = self.verify_all_matching(&mask, min_like, min_text, &matchers);
        let mut novel_ids: Vec<i64> = Vec::new();
        let mut series_ids: Vec<i64> = Vec::new();
        for d in bm.iter() {
            match self.doc_keys[d as usize] {
                crate::model::DocKey::Novel(nid) => novel_ids.push(nid),
                crate::model::DocKey::Series(sid) => series_ids.push(sid),
            }
        }
        novel_ids.par_sort_unstable();
        series_ids.par_sort_unstable();
        (novel_ids, series_ids)
    }

    pub fn filter_matching_keys(
        &self,
        novel_ids: &[i64],
        series_ids: &[i64],
        filter: &QueryFilter,
    ) -> (Vec<i64>, Vec<i64>) {
        if novel_ids.is_empty() && series_ids.is_empty() {
            return (Vec::new(), Vec::new());
        }
        let (mask, matchers) = self.resolve_candidates(filter);
        let min_like = filter.min_like.unwrap_or(0);
        let min_text = filter.min_text.unwrap_or(0);

        let mut matched_novels: Vec<i64> = Vec::new();
        let mut seen_novels =
            FxHashSet::with_capacity_and_hasher(novel_ids.len(), Default::default());
        for &nid in novel_ids {
            if !seen_novels.insert(nid) {
                continue;
            }
            if let Some(&doc) = self.key_to_doc.get(&crate::model::DocKey::Novel(nid)) {
                if mask.contains_slot(doc, &self.alive)
                    && self.doc_passes_inline(doc, min_like, min_text, &matchers)
                {
                    matched_novels.push(nid);
                }
            }
        }

        let mut matched_series: Vec<i64> = Vec::new();
        let mut seen_series =
            FxHashSet::with_capacity_and_hasher(series_ids.len(), Default::default());
        for &sid in series_ids {
            if !seen_series.insert(sid) {
                continue;
            }
            if let Some(&doc) = self.key_to_doc.get(&crate::model::DocKey::Series(sid)) {
                if mask.contains_slot(doc, &self.alive)
                    && self.doc_passes_inline(doc, min_like, min_text, &matchers)
                {
                    matched_series.push(sid);
                }
            }
        }

        matched_novels.sort_unstable();
        matched_series.sort_unstable();
        (matched_novels, matched_series)
    }

    pub fn sort_ids(&self, novel_ids: &[i64], axis: SortAxis, descending: bool) -> Vec<i64> {
        if novel_ids.is_empty() {
            return Vec::new();
        }
        let mut docs: Vec<u32> = Vec::with_capacity(novel_ids.len());
        let mut seen = FxHashSet::with_capacity_and_hasher(novel_ids.len(), Default::default());
        for &nid in novel_ids {
            if let Some(&doc) = self.rep_id_to_doc.get(&nid) {
                if self.alive.contains(doc) && seen.insert(doc) {
                    docs.push(doc);
                }
            }
        }
        if let SortAxis::Numeric(field) = axis {
            docs.sort_unstable_by(|&a, &b| {
                let ka = self.numeric_key(field, a);
                let kb = self.numeric_key(field, b);
                if descending {
                    ka.cmp(&kb)
                } else {
                    kb.cmp(&ka)
                }
            });
        }
        docs.into_iter()
            .map(|d| self.latest_novel_ids[d as usize])
            .collect()
    }

    pub fn sort_keys(
        &self,
        novel_ids: &[i64],
        series_ids: &[i64],
        axis: SortAxis,
        descending: bool,
    ) -> Vec<(bool, i64)> {
        if novel_ids.is_empty() && series_ids.is_empty() {
            return Vec::new();
        }
        let cap = novel_ids.len() + series_ids.len();
        let mut docs: Vec<u32> = Vec::with_capacity(cap);
        let mut seen = FxHashSet::with_capacity_and_hasher(cap, Default::default());
        for &nid in novel_ids {
            if let Some(&doc) = self.key_to_doc.get(&crate::model::DocKey::Novel(nid)) {
                if self.alive.contains(doc) && seen.insert(doc) {
                    docs.push(doc);
                }
            }
        }
        for &sid in series_ids {
            if let Some(&doc) = self.key_to_doc.get(&crate::model::DocKey::Series(sid)) {
                if self.alive.contains(doc) && seen.insert(doc) {
                    docs.push(doc);
                }
            }
        }
        if let SortAxis::Numeric(field) = axis {
            docs.sort_unstable_by(|&a, &b| {
                let ka = self.numeric_key(field, a);
                let kb = self.numeric_key(field, b);
                if descending {
                    ka.cmp(&kb)
                } else {
                    kb.cmp(&ka)
                }
            });
        }
        docs.into_iter()
            .map(|d| match self.doc_keys[d as usize] {
                crate::model::DocKey::Novel(nid) => (false, nid),
                crate::model::DocKey::Series(sid) => (true, sid),
            })
            .collect()
    }

    #[allow(clippy::too_many_arguments)]
    pub fn query_novels_slots_with_mask(
        &self,
        filter: &QueryFilter,
        mask: CandidateMask,
        matchers: Vec<ResidualMatcher>,
        axis: SortAxis,
        descending: bool,
        limit: usize,
        cursor: Option<&TrackCursor>,
    ) -> Result<QueryPage<u32>, String> {
        let base_bm = mask.as_bitmap(&self.alive);
        if base_bm.is_empty() {
            return Ok((Vec::new(), false, None));
        }

        let min_like = filter.min_like.unwrap_or(0);
        let min_text = filter.min_text.unwrap_or(0);

        match axis {
            SortAxis::Random => {
                let (seed, rand_cursor) = match cursor {
                    Some(TrackCursor::Random(s, h, ctie)) => (*s, Some((*h, *ctie))),
                    None => (fresh_seed(), None),
                    Some(_) => return Err("Expected Random cursor".into()),
                };

                let total_slots = self.doc_keys.len() as u64;
                let cand_len = base_bm.len();
                let (hits, has_more) = if limit == 0 || cand_len < 8192 {
                    top_k_random_bitmap(base_bm, &self.doc_keys, seed, rand_cursor, limit, |d| {
                        self.doc_passes_inline(d, min_like, min_text, &matchers)
                    })
                } else if cand_len.saturating_mul(2) >= total_slots {
                    top_k_random_parallel(
                        self.doc_keys.len() as u32,
                        &self.doc_keys,
                        seed,
                        rand_cursor,
                        limit,
                        |d| {
                            mask.contains_slot(d, &self.alive)
                                && self.doc_passes_inline(d, min_like, min_text, &matchers)
                        },
                    )
                } else {
                    let docs: Vec<u32> = base_bm.iter().collect();
                    top_k_random_slice(&docs, &self.doc_keys, seed, rand_cursor, limit, |d| {
                        self.doc_passes_inline(d, min_like, min_text, &matchers)
                    })
                };

                let rand_out = if has_more && !hits.is_empty() {
                    let (last_h, last_tie, _) = hits[hits.len() - 1];
                    Some((hex16_encode(seed), hex16_encode(last_h), last_tie))
                } else {
                    None
                };
                let slots = hits.into_iter().map(|(_, _, doc)| doc).collect();
                Ok((slots, has_more, rand_out))
            }
            SortAxis::None => {
                if cursor.is_some() {
                    return Err("Invalid order_by for cursor pagination: none".into());
                }
                let mut slots = Vec::with_capacity(limit + 1);
                for d in base_bm.iter() {
                    if self.doc_passes_inline(d, min_like, min_text, &matchers) {
                        slots.push(d);
                        if slots.len() > limit {
                            break;
                        }
                    }
                }
                let has_more = slots.len() > limit;
                slots.truncate(limit);
                Ok((slots, has_more, None))
            }
            SortAxis::Numeric(field) => {
                let cursor_key = match cursor {
                    Some(TrackCursor::Int(v, cid)) => Some(CanonNumKey::new(*v, *cid)),
                    None => None,
                    Some(_) => return Err("Expected integer/datetime cursor".into()),
                };

                let hot = field.hot_track();
                let use_top_k = self.tracks_dirty[hot as usize]
                    || (matches!(&mask, CandidateMask::Bitmap(_)) && base_bm.len() <= 4096);

                if use_top_k {
                    let iter = base_bm.iter().filter_map(|doc| {
                        if !self.doc_passes_inline(doc, min_like, min_text, &matchers) {
                            return None;
                        }
                        let key = self.numeric_key(field, doc);
                        if let Some(ckey) = cursor_key {
                            let ok = if descending { key > ckey } else { key < ckey };
                            if !ok {
                                return None;
                            }
                        }
                        Some(NumericRankItem {
                            descending,
                            key,
                            doc,
                        })
                    });
                    let (hits, has_more) = collect_top_k(iter, limit);
                    return Ok((hits.into_iter().map(|h| h.doc).collect(), has_more, None));
                }

                let track = &self.tracks[hot as usize];
                let mut out = Vec::with_capacity(limit + 1);
                if descending {
                    let start = match cursor_key {
                        None => 0,
                        Some(ckey) => {
                            track.partition_point(|&doc| self.numeric_key(field, doc) <= ckey)
                        }
                    };
                    for &doc in &track[start..] {
                        if hot == HotTrack::Like
                            && min_like > 0
                            && (self.likes[doc as usize] as i64) < min_like
                        {
                            break;
                        }
                        if hot == HotTrack::Text
                            && min_text > 0
                            && (self.texts[doc as usize] as i64) < min_text
                        {
                            break;
                        }
                        if (matches!(mask, CandidateMask::AllAlive) || base_bm.contains(doc))
                            && self.doc_passes_inline(doc, min_like, min_text, &matchers)
                        {
                            out.push(doc);
                            if out.len() > limit {
                                break;
                            }
                        }
                    }
                } else {
                    let threshold_end = match hot {
                        HotTrack::Like if min_like > 0 => {
                            self.min_bound_track_end(HotTrack::Like, min_like, 0)
                        }
                        HotTrack::Text if min_text > 0 => {
                            self.min_bound_track_end(HotTrack::Text, 0, min_text)
                        }
                        _ => track.len(),
                    };
                    let end = match cursor_key {
                        None => threshold_end,
                        Some(ckey) => track
                            .partition_point(|&doc| self.numeric_key(field, doc) < ckey)
                            .min(threshold_end),
                    };
                    for &doc in track[..end].iter().rev() {
                        if (matches!(mask, CandidateMask::AllAlive) || base_bm.contains(doc))
                            && self.doc_passes_inline(doc, min_like, min_text, &matchers)
                        {
                            out.push(doc);
                            if out.len() > limit {
                                break;
                            }
                        }
                    }
                }
                let has_more = out.len() > limit;
                out.truncate(limit);
                Ok((out, has_more, None))
            }
        }
    }
}
