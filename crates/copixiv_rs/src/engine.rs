use parking_lot::{RwLock, RwLockUpgradableReadGuard};

use crate::filter::{QueryFilter, SortAxis, TrackCursor};
use crate::model::{NovelRecord, QueryPage};
use crate::query::mask::CandidateMask;
use crate::storage::EngineState;

/// Thread-safe in-process query engine for novels and series cards behind a `parking_lot::RwLock`.
pub struct NovelIndex {
    inner: RwLock<EngineState>,
}

impl Default for NovelIndex {
    fn default() -> Self {
        Self::new()
    }
}

impl NovelIndex {
    pub fn new() -> Self {
        Self {
            inner: RwLock::new(EngineState::default()),
        }
    }

    pub fn ready(&self) -> bool {
        self.inner.read().initialized
    }

    pub fn needs_rebuild(&self) -> bool {
        self.inner.read().needs_rebuild
    }

    pub fn mark_needs_rebuild(&self) {
        self.inner.write().needs_rebuild = true;
    }

    pub fn needs_interner_compaction(&self) -> bool {
        self.inner.read().needs_interner_compaction()
    }

    pub fn stats(&self) -> (usize, usize, usize, bool, usize, bool) {
        let s = self.inner.read();
        (
            s.alive.len() as usize,
            s.doc_keys.len(),
            s.blocked_bitmap.len() as usize,
            s.exclude_blocked_default,
            s.tag_postings.iter().filter(|h| !h.is_empty()).count(),
            s.needs_rebuild,
        )
    }

    pub fn memory_breakdown(&self) -> Vec<(String, usize, usize)> {
        self.inner.read().memory_breakdown()
    }

    pub fn tag_counts(&self) -> Vec<(i64, String, i32)> {
        self.inner.read().tag_counts()
    }

    pub fn swap_state(&self, next: EngineState) {
        let mut guard = self.inner.write();
        *guard = next;
    }

    #[allow(clippy::too_many_arguments)]
    pub fn apply_delta(
        &self,
        delete_ids: &[i64],
        delete_series_ids: &[i64],
        upsert_rows: Vec<NovelRecord>,
        blocked_tags: Option<Vec<String>>,
        exclude_blocked_default: Option<bool>,
        special_follow_changes: &[(i64, bool)],
    ) {
        self.inner.write().apply_delta(
            delete_ids,
            delete_series_ids,
            upsert_rows,
            blocked_tags,
            exclude_blocked_default,
            special_follow_changes,
        );
    }

    pub fn query_novel_rows(
        &self,
        filter: &QueryFilter,
        axis: SortAxis,
        descending: bool,
        limit: usize,
        cursor: Option<&TrackCursor>,
    ) -> Result<QueryPage<NovelRecord>, String> {
        if let SortAxis::Numeric(field) = axis {
            let guard = self.inner.read();
            let (mask, matchers) = guard.resolve_candidates(filter);
            if mask.is_empty(&guard.alive) {
                return Ok((Vec::new(), false, None));
            }
            let hot = field.hot_track();
            let can_bypass_track = !guard.tracks_dirty[hot as usize]
                || matches!(&mask, CandidateMask::Bitmap(bm) if bm.len() <= 4096);
            if can_bypass_track {
                let (slots, has_more, rand_out) = guard.query_novels_slots_with_mask(
                    filter, mask, matchers, axis, descending, limit, cursor,
                )?;
                let rows = slots
                    .into_iter()
                    .map(|d| guard.materialize_doc(d))
                    .collect();
                return Ok((rows, has_more, rand_out));
            }
            drop(guard);

            // Large candidate set needs a dirty hot track: build off write lock under
            // `upgradable_read()` so concurrent readers stay unblocked during O(N log N) sort.
            let up = self.inner.upgradable_read();
            let guard = if up.tracks_dirty[hot as usize] {
                let built = up.build_track(hot);
                let mut w = RwLockUpgradableReadGuard::upgrade(up);
                if w.tracks_dirty[hot as usize] {
                    w.tracks[hot as usize] = built;
                    w.tracks_dirty[hot as usize] = false;
                }
                parking_lot::RwLockWriteGuard::downgrade(w)
            } else {
                RwLockUpgradableReadGuard::downgrade(up)
            };

            let (mask, matchers) = guard.resolve_candidates(filter);
            let (slots, has_more, rand_out) = guard.query_novels_slots_with_mask(
                filter, mask, matchers, axis, descending, limit, cursor,
            )?;
            let rows = slots
                .into_iter()
                .map(|d| guard.materialize_doc(d))
                .collect();
            return Ok((rows, has_more, rand_out));
        }

        let guard = self.inner.read();
        let (mask, matchers) = guard.resolve_candidates(filter);
        let (slots, has_more, rand_out) = guard.query_novels_slots_with_mask(
            filter, mask, matchers, axis, descending, limit, cursor,
        )?;
        let rows = slots
            .into_iter()
            .map(|d| guard.materialize_doc(d))
            .collect();
        Ok((rows, has_more, rand_out))
    }

    pub fn get_novel_rows_by_ids(&self, novel_ids: &[i64]) -> Vec<NovelRecord> {
        self.inner.read().get_novel_rows_by_ids(novel_ids)
    }

    pub fn get_series_rows_by_ids(&self, series_ids: &[i64]) -> Vec<NovelRecord> {
        self.inner.read().get_series_rows_by_ids(series_ids)
    }

    pub fn count_novels(&self, filter: &QueryFilter, cap: usize) -> (usize, bool) {
        self.inner.read().count_novels(filter, cap)
    }

    pub fn has_match(&self, filter: &QueryFilter) -> bool {
        self.inner.read().has_match(filter)
    }

    pub fn list_matching_ids(&self, filter: &QueryFilter) -> Vec<i64> {
        self.inner.read().list_matching_ids(filter)
    }

    pub fn list_matching_keys(&self, filter: &QueryFilter) -> (Vec<i64>, Vec<i64>) {
        self.inner.read().list_matching_keys(filter)
    }

    pub fn filter_matching_keys(
        &self,
        novel_ids: &[i64],
        series_ids: &[i64],
        filter: &QueryFilter,
    ) -> (Vec<i64>, Vec<i64>) {
        self.inner
            .read()
            .filter_matching_keys(novel_ids, series_ids, filter)
    }

    pub fn sort_ids(&self, novel_ids: &[i64], axis: SortAxis, descending: bool) -> Vec<i64> {
        self.inner.read().sort_ids(novel_ids, axis, descending)
    }

    pub fn sort_keys(
        &self,
        novel_ids: &[i64],
        series_ids: &[i64],
        axis: SortAxis,
        descending: bool,
    ) -> Vec<(bool, i64)> {
        self.inner
            .read()
            .sort_keys(novel_ids, series_ids, axis, descending)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::filter::{HotTrack, IntFilterField, NumericField, StrFilterField};
    use crate::random::hex16_decode;
    use crate::staging::StagingBuilder;
    use rustc_hash::{FxHashMap, FxHashSet};

    fn sample_row(id: i64, title: &str, tags: Vec<&str>) -> NovelRecord {
        NovelRecord {
            id,
            title: title.to_string(),
            author_id: Some(10),
            author_name: Some("AuthorA".to_string()),
            series_id: None,
            series_name: None,
            series_index: None,
            text: 1000,
            like: id * 10,
            view: id * 100,
            has_epub: false,
            file_missing: false,
            body_locked: false,
            create_time_us: id * 1_000_000,
            source: "pixiv".to_string(),
            source_key: id.to_string(),
            is_favourite: false,
            is_special_follow: false,
            tags: tags.into_iter().map(str::to_string).collect(),
            chapter_count: 1,
            is_series: false,
        }
    }

    fn custom_row(
        id: i64,
        source: &str,
        author_id: Option<i64>,
        series_id: Option<i64>,
        title: &str,
        tags: Vec<&str>,
    ) -> NovelRecord {
        let mut row = sample_row(id, title, tags);
        row.source = source.to_string();
        row.source_key = format!("{source}:{id}");
        row.author_id = author_id;
        row.author_name = author_id.map(|aid| format!("Author{aid}"));
        row.series_id = series_id;
        row.series_name = series_id.map(|sid| format!("Series{sid}"));
        row.series_index = series_id.map(|_| 1);
        row
    }

    fn paginate_id(
        engine: &NovelIndex,
        filter: &QueryFilter,
        descending: bool,
        limit: usize,
    ) -> Vec<i64> {
        let mut collected = Vec::new();
        let mut seen = FxHashSet::default();
        let mut cursor: Option<TrackCursor> = None;
        loop {
            let (rows, has_more, rand_out) = engine
                .query_novel_rows(
                    filter,
                    SortAxis::Numeric(NumericField::Id),
                    descending,
                    limit,
                    cursor.as_ref(),
                )
                .unwrap();
            assert!(rand_out.is_none());
            if has_more {
                assert_eq!(rows.len(), limit);
            } else {
                assert!(rows.len() <= limit);
            }
            for row in &rows {
                assert!(seen.insert(row.id), "duplicate id {} across page", row.id);
                collected.push(row.id);
            }
            if !has_more {
                break;
            }
            let last = rows.last().expect("has_more implies non-empty page");
            cursor = Some(TrackCursor::Int(last.id, last.id));
        }
        collected
    }

    #[test]
    fn search_text_ascii_only_fold_and_1char() {
        let mut b = StagingBuilder::new(4);
        b.push_batch(vec![
            sample_row(1, "Hello Ñ Test", vec!["原神", "百合"]),
            sample_row(2, "ñ lower only", vec!["原神"]),
        ]);
        let engine = NovelIndex::new();
        engine.swap_state(b.finalize(vec![], true));

        let f = QueryFilter {
            keyword_segments: vec!["hello".into(), "Ñ".into()],
            ..Default::default()
        };
        assert_eq!(engine.list_matching_ids(&f), vec![1]);

        let f_1char = QueryFilter {
            keyword_segments: vec!["原".into()],
            ..Default::default()
        };
        assert_eq!(engine.list_matching_ids(&f_1char), vec![1, 2]);
    }

    #[test]
    fn id_and_create_time_ordering_and_cursor_pagination() {
        let mut r1 = sample_row(100, "Older", vec![]);
        r1.create_time_us = 500;
        let mut r2 = sample_row(200, "Middle", vec![]);
        r2.create_time_us = 700;
        let mut r3 = sample_row(300, "Newest", vec![]);
        r3.create_time_us = 900;
        let mut r4 = sample_row(250, "Tie700", vec![]);
        r4.create_time_us = 700;

        let mut b = StagingBuilder::new(4);
        b.push_batch(vec![r1, r2, r3, r4]);
        let engine = NovelIndex::new();
        engine.swap_state(b.finalize(vec![], true));

        let f = QueryFilter::default();
        for limit in [1, 2, 3, 4, 10] {
            assert_eq!(
                paginate_id(&engine, &f, true, limit),
                vec![300, 250, 200, 100]
            );
            assert_eq!(
                paginate_id(&engine, &f, false, limit),
                vec![100, 200, 250, 300]
            );
        }

        let ct_desc: Vec<i64> = engine
            .query_novel_rows(
                &f,
                SortAxis::Numeric(NumericField::CreateTime),
                true,
                10,
                None,
            )
            .unwrap()
            .0
            .into_iter()
            .map(|r| r.id)
            .collect();
        assert_eq!(ct_desc, vec![300, 250, 200, 100]);

        let ct_asc: Vec<i64> = engine
            .query_novel_rows(
                &f,
                SortAxis::Numeric(NumericField::CreateTime),
                false,
                10,
                None,
            )
            .unwrap()
            .0
            .into_iter()
            .map(|r| r.id)
            .collect();
        assert_eq!(ct_asc, vec![100, 200, 250, 300]);

        let after_desc: Vec<i64> = engine
            .query_novel_rows(
                &f,
                SortAxis::Numeric(NumericField::CreateTime),
                true,
                10,
                Some(&TrackCursor::Int(700, 250)),
            )
            .unwrap()
            .0
            .into_iter()
            .map(|r| r.id)
            .collect();
        assert_eq!(after_desc, vec![200, 100]);

        let after_asc: Vec<i64> = engine
            .query_novel_rows(
                &f,
                SortAxis::Numeric(NumericField::CreateTime),
                false,
                10,
                Some(&TrackCursor::Int(700, 200)),
            )
            .unwrap()
            .0
            .into_iter()
            .map(|r| r.id)
            .collect();
        assert_eq!(after_asc, vec![250, 300]);
    }

    #[test]
    fn duplicate_delete_ids_and_random_pagination_and_early_stop_count() {
        let rows: Vec<NovelRecord> = (1..=35)
            .map(|i| sample_row(i, &format!("Book {i}"), vec!["T1"]))
            .collect();
        let mut b = StagingBuilder::new(35);
        b.push_batch(rows);
        let engine = NovelIndex::new();
        engine.swap_state(b.finalize(vec!["T1".into()], true));

        let f = QueryFilter::default();
        assert_eq!(engine.count_novels(&f, 5000), (0, false));
        engine.apply_delta(&[], &[], vec![], Some(vec![]), None, &[]);
        assert_eq!(engine.count_novels(&f, 5000), (35, false));

        let f_min_like = QueryFilter {
            min_like: Some(200),
            ..Default::default()
        };
        assert_eq!(engine.count_novels(&f_min_like, 5000), (16, false));
        let asc_min_like: Vec<i64> = engine
            .query_novel_rows(
                &f_min_like,
                SortAxis::Numeric(NumericField::Like),
                false,
                3,
                None,
            )
            .unwrap()
            .0
            .into_iter()
            .map(|r| r.id)
            .collect();
        assert_eq!(asc_min_like, vec![20, 21, 22]);

        // Deleting duplicate IDs must not push duplicate slots into free_docs
        engine.apply_delta(&[2, 2, 2], &[], vec![], None, None, &[]);
        assert_eq!(engine.inner.read().free_docs.len(), 1);
        assert!(engine.inner.read().tracks_dirty[HotTrack::Like as usize]);

        // Unfiltered Like query lazily rebuilds the clean track under upgradable_read
        let _ = engine
            .query_novel_rows(&f, SortAxis::Numeric(NumericField::Like), true, 5, None)
            .unwrap();
        assert!(!engine.inner.read().tracks_dirty[HotTrack::Like as usize]);

        // Mutation on non-hot field keeps HotTrack::Like clean
        let mut r3 = sample_row(3, "NonHotEdit", vec!["T2"]);
        r3.is_favourite = true;
        engine.apply_delta(&[], &[], vec![r3], None, None, &[]);
        assert!(!engine.inner.read().tracks_dirty[HotTrack::Like as usize]);

        // Exhaustive random walk collects remaining 34 IDs cleanly
        let mut seen = FxHashSet::default();
        let mut cur: Option<TrackCursor> = None;
        loop {
            let (page_rows, more, next_rand) = engine
                .query_novel_rows(&f, SortAxis::Random, true, 10, cur.as_ref())
                .unwrap();
            for row in page_rows {
                assert!(seen.insert(row.id));
            }
            if !more {
                break;
            }
            let (sh, hh, ltie) = next_rand.unwrap();
            cur = Some(TrackCursor::Random(
                hex16_decode(&sh).unwrap(),
                hex16_decode(&hh).unwrap(),
                ltie,
            ));
        }
        assert_eq!(seen.len(), 34);
    }

    #[test]
    fn small_candidate_skips_dirty_track_rebuild_and_tag_counts_tracks_live_tags() {
        let mut r1 = sample_row(1, "Alpha", vec!["unique_small"]);
        r1.has_epub = true;
        let r2 = sample_row(2, "Beta", vec!["other"]);
        let mut r3 = sample_row(3, "Gamma", vec!["unique_small"]);
        r3.file_missing = true;

        let mut b = StagingBuilder::new(8);
        b.push_batch(vec![r1, r2, r3]);
        let engine = NovelIndex::new();
        engine.swap_state(b.finalize(vec![], true));

        let mut r2_mod = sample_row(2, "Beta", vec!["other"]);
        r2_mod.like = 99999;
        engine.apply_delta(&[], &[], vec![r2_mod], None, None, &[]);
        assert!(engine.inner.read().tracks_dirty[HotTrack::Like as usize]);

        let filter = QueryFilter {
            tags: vec!["unique_small".into()],
            ..Default::default()
        };
        let rows = engine
            .query_novel_rows(
                &filter,
                SortAxis::Numeric(NumericField::Like),
                true,
                10,
                None,
            )
            .unwrap()
            .0;
        assert_eq!(rows.iter().map(|r| r.id).collect::<Vec<_>>(), vec![3, 1]);
        assert!(engine.inner.read().tracks_dirty[HotTrack::Like as usize]);

        // HasEpub boolean bitmap filter
        assert_eq!(
            engine.list_matching_ids(&QueryFilter {
                int_filters: vec![(IntFilterField::HasEpub, 1)],
                ..Default::default()
            }),
            vec![1]
        );
        assert_eq!(
            engine.list_matching_ids(&QueryFilter {
                int_filters: vec![(IntFilterField::HasEpub, 0)],
                ..Default::default()
            }),
            vec![2, 3]
        );

        // tag_counts returns live counts and drops zero-count tags
        let counts: FxHashMap<String, i32> = engine
            .tag_counts()
            .into_iter()
            .map(|(_, name, rc)| (name, rc))
            .collect();
        assert_eq!(counts.get("unique_small"), Some(&2));
        assert_eq!(counts.get("other"), Some(&1));

        engine.apply_delta(&[2], &[], vec![], None, None, &[]);
        let counts_after: FxHashMap<String, i32> = engine
            .tag_counts()
            .into_iter()
            .map(|(_, name, rc)| (name, rc))
            .collect();
        assert!(!counts_after.contains_key("other"));
    }

    #[test]
    fn uniform_source_postings_and_source_key_exact_filter() {
        assert_eq!(StrFilterField::parse("source"), Ok(StrFilterField::Source));
        assert_eq!(
            StrFilterField::parse("source_key"),
            Ok(StrFilterField::SourceKey)
        );

        let mut b = StagingBuilder::new(8);
        b.push_batch(vec![
            custom_row(10, "pixiv", Some(1), None, "Pixiv Story", vec!["isekai"]),
            custom_row(20, "local", Some(2), None, "Local Story", vec!["isekai"]),
            custom_row(30, "esj", Some(3), Some(300), "ESJ Dragon", vec!["magic"]),
            custom_row(40, "ao3", Some(4), None, "AO3 Story", vec!["fantasy"]),
        ]);
        let engine = NovelIndex::new();
        engine.swap_state(b.finalize(vec![], true));

        for (src, expected) in [
            ("pixiv", vec![10]),
            ("local", vec![20]),
            ("esj", vec![30]),
            ("ao3", vec![40]),
            ("unknown", vec![]),
        ] {
            let f = QueryFilter {
                str_filters: vec![(StrFilterField::Source, src.into())],
                ..Default::default()
            };
            assert_eq!(engine.list_matching_ids(&f), expected);
        }

        let f_sk = QueryFilter {
            str_filters: vec![(StrFilterField::SourceKey, "esj:30".into())],
            ..Default::default()
        };
        let sk_rows = engine
            .query_novel_rows(&f_sk, SortAxis::Numeric(NumericField::Id), true, 10, None)
            .unwrap()
            .0;
        assert_eq!(sk_rows.len(), 1);
        assert_eq!(sk_rows[0].id, 30);
        assert_eq!(sk_rows[0].source_key, "esj:30");
    }

    #[test]
    fn typed_key_list_filter_and_sort_separate_novels_and_series() {
        let mut s_card = custom_row(100, "esj", Some(1), Some(50), "Folded Book", vec!["magic"]);
        s_card.is_series = true;
        s_card.chapter_count = 3;
        s_card.like = 500;

        let mut n_low = sample_row(10, "Standalone Low", vec!["magic"]);
        n_low.like = 100;
        let mut n_high = sample_row(20, "Standalone High", vec!["romance"]);
        n_high.like = 900;

        let mut b = StagingBuilder::new(8);
        b.push_batch(vec![n_low, n_high, s_card]);
        let engine = NovelIndex::new();
        engine.swap_state(b.finalize(vec![], true));

        let (nids, sids) = engine.list_matching_keys(&QueryFilter::default());
        assert_eq!(nids, vec![10, 20]);
        assert_eq!(sids, vec![50]);

        let f_magic = QueryFilter {
            tags: vec!["magic".into()],
            ..Default::default()
        };
        assert_eq!(
            engine.filter_matching_keys(&[10, 20, 999], &[50, 888], &f_magic),
            (vec![10], vec![50])
        );

        let sorted = engine.sort_keys(
            &[10, 20],
            &[50],
            SortAxis::Numeric(NumericField::Like),
            true,
        );
        assert_eq!(sorted, vec![(false, 20), (true, 50), (false, 10)]);
    }
}
