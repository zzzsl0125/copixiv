use roaring::RoaringBitmap;
use rustc_hash::FxHashMap;

use crate::filter::HotTrack;
use crate::interner::StringInterner;
use crate::model::{DocKey, NovelRecord};
use crate::postings::{PostingHandle, PostingSlab};
use crate::storage::{eq_tag_lower, fxhash_bytes, fxhash_lower, to_lower_string, EngineState};
use crate::text_index::collect_str_char_bigrams;

#[inline]
fn insert_posting_vec(
    interner: &mut StringInterner,
    postings: &mut Vec<PostingHandle>,
    slab: &mut PostingSlab,
    value: &str,
    doc: u32,
) -> u32 {
    let id = interner.intern(value);
    if id as usize >= postings.len() {
        postings.resize(id as usize + 1, PostingHandle::EMPTY);
    }
    slab.insert(&mut postings[id as usize], doc);
    id
}

#[inline]
fn insert_bm(bm: &mut RoaringBitmap, doc: u32, sequential: bool) {
    if sequential {
        if !bm.push(doc) {
            bm.insert(doc);
        }
    } else {
        bm.insert(doc);
    }
}

impl EngineState {
    pub fn push_empty_doc(&mut self, key: DocKey, latest_novel_id: i64) -> u32 {
        let doc = self.doc_keys.len() as u32;
        self.key_to_doc.insert(key, doc);
        self.rep_id_to_doc.insert(latest_novel_id, doc);
        self.doc_keys.push(key);
        self.latest_novel_ids.push(latest_novel_id);
        self.likes.push(0);
        self.views.push(0);
        self.texts.push(0);
        self.chapter_counts.push(1);
        self.create_time_us.push(0);
        self.author_id.push(0);
        self.series_id.push(0);
        self.series_index.push(0);
        self.doc_tags.ensure_slot(doc);
        self.doc_source.push(StringInterner::NONE);
        self.doc_author_name.push(StringInterner::NONE);
        self.doc_series_name.push(StringInterner::NONE);
        doc
    }

    fn alloc_doc(&mut self, key: DocKey, latest_novel_id: i64) -> (u32, bool) {
        if let Some(&doc) = self.key_to_doc.get(&key) {
            let old_id = self.latest_novel_ids[doc as usize];
            if old_id != latest_novel_id {
                if self.rep_id_to_doc.get(&old_id) == Some(&doc) {
                    self.rep_id_to_doc.remove(&old_id);
                }
                self.latest_novel_ids[doc as usize] = latest_novel_id;
                self.rep_id_to_doc.insert(latest_novel_id, doc);
            }
            return (doc, false);
        }
        if let Some(doc) = self.free_docs.pop() {
            self.key_to_doc.insert(key, doc);
            self.doc_keys[doc as usize] = key;
            self.latest_novel_ids[doc as usize] = latest_novel_id;
            self.rep_id_to_doc.insert(latest_novel_id, doc);
            return (doc, true);
        }
        (self.push_empty_doc(key, latest_novel_id), true)
    }

    fn clear_doc_postings(&mut self, doc: u32, bigram_scratch: &mut Vec<u64>, for_delete: bool) {
        let idx = doc as usize;

        // Collect existing title char 2-grams before mutating title arena.
        let old_title_str = self.title_arena.get_str(doc);
        if !old_title_str.is_empty() {
            collect_str_char_bigrams(old_title_str, bigram_scratch);
            if !bigram_scratch.is_empty() {
                self.text_index.remove_doc(doc, bigram_scratch);
            }
        }

        let old_skey = self.source_key_arena.get_bytes(doc);
        if !old_skey.is_empty() {
            let sk_hash = fxhash_bytes(old_skey);
            if let Some(handle) = self.source_key_postings.get_mut(&sk_hash) {
                self.postings_slab.remove(handle, doc);
                if handle.is_empty() {
                    self.source_key_postings.remove(&sk_hash);
                }
            }
        }

        self.has_epub_bitmap.remove(doc);
        self.file_missing_bitmap.remove(doc);
        self.body_locked_bitmap.remove(doc);
        self.fav_bitmap.remove(doc);
        self.sf_bitmap.remove(doc);
        self.series_card_bitmap.remove(doc);
        self.blocked_bitmap.remove(doc);

        if !self.null_author_id.remove(doc) {
            let aid = self.author_id[idx];
            if let Some(handle) = self.author_postings.get_mut(&aid) {
                self.postings_slab.remove(handle, doc);
                if handle.is_empty() {
                    self.author_postings.remove(&aid);
                }
            }
        }
        if !self.null_series_id.remove(doc) {
            let sid = self.series_id[idx];
            if let Some(handle) = self.series_postings.get_mut(&sid) {
                self.postings_slab.remove(handle, doc);
                if handle.is_empty() {
                    self.series_postings.remove(&sid);
                }
            }
        }
        self.null_series_index.remove(doc);

        let old_src_id = self.doc_source[idx];
        if old_src_id != StringInterner::NONE {
            self.postings_slab
                .remove(&mut self.source_postings[old_src_id as usize], doc);
            self.doc_source[idx] = StringInterner::NONE;
        }
        let old_an_id = self.doc_author_name[idx];
        if old_an_id != StringInterner::NONE {
            self.postings_slab
                .remove(&mut self.author_name_postings[old_an_id as usize], doc);
            self.doc_author_name[idx] = StringInterner::NONE;
        }
        let old_sn_id = self.doc_series_name[idx];
        if old_sn_id != StringInterner::NONE {
            self.postings_slab
                .remove(&mut self.series_name_postings[old_sn_id as usize], doc);
            self.doc_series_name[idx] = StringInterner::NONE;
        }

        for &tid in self.doc_tags.get(doc) {
            self.postings_slab
                .remove(&mut self.tag_postings[tid as usize], doc);
        }
        self.doc_tags.clear_slot(doc);

        if for_delete {
            self.title_arena.clear_slot(doc);
            self.source_key_arena.clear_slot(doc);
        }
    }

    pub fn write_row_into_doc(
        &mut self,
        doc: u32,
        row: &NovelRecord,
        sequential_push: bool,
        bigram_scratch: &mut Vec<u64>,
        tag_ids_scratch: &mut Vec<u32>,
    ) {
        let idx = doc as usize;
        if sequential_push {
            self.alive.push(doc);
        } else {
            self.alive.insert(doc);
        }

        self.likes[idx] = Self::clamp_i32(row.like);
        self.views[idx] = Self::clamp_i32(row.view);
        self.texts[idx] = Self::clamp_i32(row.text);
        if row.has_epub {
            insert_bm(&mut self.has_epub_bitmap, doc, sequential_push);
        }
        if row.file_missing {
            insert_bm(&mut self.file_missing_bitmap, doc, sequential_push);
        }
        if row.body_locked {
            insert_bm(&mut self.body_locked_bitmap, doc, sequential_push);
        }
        self.chapter_counts[idx] = row.chapter_count.max(1);
        if row.is_series {
            insert_bm(&mut self.series_card_bitmap, doc, sequential_push);
        }

        self.create_time_us[idx] = row.create_time_us;

        match row.author_id {
            Some(aid) => {
                self.author_id[idx] = aid;
                let handle = self.author_postings.entry(aid).or_default();
                self.postings_slab.insert(handle, doc);
            }
            None => {
                self.author_id[idx] = 0;
                insert_bm(&mut self.null_author_id, doc, sequential_push);
            }
        }

        match row.series_id {
            Some(sid) => {
                self.series_id[idx] = sid;
                let handle = self.series_postings.entry(sid).or_default();
                self.postings_slab.insert(handle, doc);
            }
            None => {
                self.series_id[idx] = 0;
                insert_bm(&mut self.null_series_id, doc, sequential_push);
            }
        }

        match row.series_index {
            Some(sidx) => self.series_index[idx] = Self::clamp_i32(sidx),
            None => {
                self.series_index[idx] = 0;
                insert_bm(&mut self.null_series_index, doc, sequential_push);
            }
        }

        if row.is_favourite {
            insert_bm(&mut self.fav_bitmap, doc, sequential_push);
        }

        if row.is_special_follow {
            insert_bm(&mut self.sf_bitmap, doc, sequential_push);
        }

        let src_id = insert_posting_vec(
            &mut self.source_interner,
            &mut self.source_postings,
            &mut self.postings_slab,
            &row.source,
            doc,
        );
        self.doc_source[idx] = src_id;

        self.source_key_arena.set_str(doc, &row.source_key);
        if !row.source_key.is_empty() {
            let sk_hash = fxhash_bytes(row.source_key.as_bytes());
            let handle = self.source_key_postings.entry(sk_hash).or_default();
            self.postings_slab.insert(handle, doc);
        }

        if let Some(ref an) = row.author_name {
            let an_id = insert_posting_vec(
                &mut self.author_name_interner,
                &mut self.author_name_postings,
                &mut self.postings_slab,
                an,
                doc,
            );
            self.doc_author_name[idx] = an_id;
        } else {
            self.doc_author_name[idx] = StringInterner::NONE;
        }

        if let Some(ref sn) = row.series_name {
            let sn_id = insert_posting_vec(
                &mut self.series_name_interner,
                &mut self.series_name_postings,
                &mut self.postings_slab,
                sn,
                doc,
            );
            self.doc_series_name[idx] = sn_id;
        } else {
            self.doc_series_name[idx] = StringInterner::NONE;
        }

        let mut is_blocked = false;
        tag_ids_scratch.clear();
        for tag in &row.tags {
            let prev_len = self.tag_interner.len();
            let tid = insert_posting_vec(
                &mut self.tag_interner,
                &mut self.tag_postings,
                &mut self.postings_slab,
                tag,
                doc,
            );
            if self.tag_interner.len() > prev_len {
                let lh = fxhash_lower(tag);
                let entry = self.tag_lower_index.entry(lh).or_default();
                if !entry.contains(&tid) {
                    entry.push(tid);
                }
            }
            if !tag_ids_scratch.contains(&tid) {
                tag_ids_scratch.push(tid);
            }
            if !sequential_push && !self.blocked_tag_names.is_empty() && self.is_tag_blocked(tag) {
                is_blocked = true;
            }
        }
        self.doc_tags.set(doc, tag_ids_scratch);
        if is_blocked {
            self.blocked_bitmap.insert(doc);
        }

        self.title_arena.set_str(doc, &row.title);

        collect_str_char_bigrams(&row.title, bigram_scratch);
        self.text_index.insert_doc(doc, bigram_scratch);
    }

    #[inline]
    fn is_tag_blocked(&self, tag: &str) -> bool {
        if tag.is_ascii() {
            if tag.bytes().any(|b| b.is_ascii_uppercase()) {
                self.blocked_tag_names.contains(&tag.to_ascii_lowercase())
            } else {
                self.blocked_tag_names.contains(tag)
            }
        } else {
            self.blocked_tag_names.contains(&tag.to_lowercase())
        }
    }

    pub fn recompute_blocked_bitmap(&mut self) {
        self.blocked_bitmap.clear();
        if self.blocked_tag_names.is_empty() {
            return;
        }
        self.blocked_tag_names = std::mem::take(&mut self.blocked_tag_names)
            .into_iter()
            .map(|name| to_lower_string(&name))
            .collect();
        for blocked in &self.blocked_tag_names {
            let lh = fxhash_lower(blocked);
            if let Some(tids) = self.tag_lower_index.get(&lh) {
                for &tid in tids {
                    let handle = self.tag_postings[tid as usize];
                    if !handle.is_empty() && eq_tag_lower(self.tag_interner.get_str(tid), blocked) {
                        handle.union_into(&self.postings_slab, &mut self.blocked_bitmap);
                    }
                }
            }
        }
    }

    fn diff_hot_mask(&self, doc: u32, row: &NovelRecord) -> u8 {
        let idx = doc as usize;
        let mut mask = 0u8;
        if self.latest_novel_ids[idx] != row.id {
            mask |= HotTrack::Id.bit();
        }
        if self.create_time_us[idx] != row.create_time_us {
            mask |= HotTrack::CreateTime.bit();
        }
        if self.likes[idx] != Self::clamp_i32(row.like) {
            mask |= HotTrack::Like.bit();
        }
        if self.views[idx] != Self::clamp_i32(row.view) {
            mask |= HotTrack::View.bit();
        }
        if self.texts[idx] != Self::clamp_i32(row.text) {
            mask |= HotTrack::Text.bit();
        }
        mask
    }

    fn delete_docs(&mut self, mut docs: Vec<u32>) {
        docs.sort_unstable();
        docs.dedup();
        if docs.is_empty() {
            return;
        }

        // O(1) track invalidation instead of O(N) Vec::remove inside the write lock.
        self.invalidate_hot_tracks(u8::MAX);

        let mut bigram_scratch = Vec::with_capacity(256);
        for doc in docs {
            let key = self.doc_keys[doc as usize];
            let nid = self.latest_novel_ids[doc as usize];
            self.clear_doc_postings(doc, &mut bigram_scratch, true);
            self.alive.remove(doc);
            self.key_to_doc.remove(&key);
            if self.rep_id_to_doc.get(&nid) == Some(&doc) {
                self.rep_id_to_doc.remove(&nid);
            }
            self.free_docs.push(doc);
        }
        self.title_arena.maybe_compact();
        self.source_key_arena.maybe_compact();
        self.doc_tags.maybe_compact();
        self.maybe_compact_postings();
        self.text_index.maybe_compact();
    }

    /// Delete unfolded novel docs (`DocKey::Novel(id)`). Never touches folded `DocKey::Series` cards.
    pub fn delete_ids(&mut self, novel_ids: &[i64]) {
        if novel_ids.is_empty() {
            return;
        }
        let docs: Vec<u32> = novel_ids
            .iter()
            .filter_map(|&nid| self.key_to_doc.get(&DocKey::Novel(nid)).copied())
            .filter(|&doc| self.alive.contains(doc))
            .collect();
        self.delete_docs(docs);
    }

    /// Delete folded series cards (`DocKey::Series(sid)`). Never touches unfolded `DocKey::Novel` chapters.
    pub fn delete_series_ids(&mut self, series_ids: &[i64]) {
        if series_ids.is_empty() {
            return;
        }
        let docs: Vec<u32> = series_ids
            .iter()
            .filter_map(|&sid| self.key_to_doc.get(&DocKey::Series(sid)).copied())
            .filter(|&doc| self.alive.contains(doc))
            .collect();
        self.delete_docs(docs);
    }

    pub fn upsert_batch(&mut self, rows: Vec<NovelRecord>) {
        if rows.is_empty() {
            return;
        }
        let mut dedup: Vec<NovelRecord> = Vec::with_capacity(rows.len());
        let mut seen: FxHashMap<DocKey, usize> =
            FxHashMap::with_capacity_and_hasher(rows.len(), Default::default());
        for row in rows {
            let key = DocKey::from_record(&row);
            if let Some(&pos) = seen.get(&key) {
                dedup[pos] = row;
            } else {
                seen.insert(key, dedup.len());
                dedup.push(row);
            }
        }

        let mut dirty_mask = 0u8;
        for row in &dedup {
            let key = DocKey::from_record(row);
            if let Some(&doc) = self.key_to_doc.get(&key) {
                dirty_mask |= self.diff_hot_mask(doc, row);
            } else {
                dirty_mask = u8::MAX;
                break;
            }
        }
        if dirty_mask != 0 {
            self.invalidate_hot_tracks(dirty_mask);
        }

        let mut bigram_scratch = Vec::with_capacity(256);
        let mut tag_ids_scratch = Vec::with_capacity(32);
        for row in &dedup {
            let key = DocKey::from_record(row);
            let (doc, is_new) = self.alloc_doc(key, row.id);
            if !is_new {
                self.clear_doc_postings(doc, &mut bigram_scratch, false);
            }
            self.write_row_into_doc(doc, row, false, &mut bigram_scratch, &mut tag_ids_scratch);
        }

        self.title_arena.maybe_compact();
        self.source_key_arena.maybe_compact();
        self.doc_tags.maybe_compact();
        self.maybe_compact_postings();
        self.text_index.maybe_compact();
    }

    pub fn toggle_special_follow(&mut self, author_id: i64, is_special_follow: bool) {
        if let Some(&h) = self.author_postings.get(&author_id) {
            if is_special_follow {
                h.union_into(&self.postings_slab, &mut self.sf_bitmap);
            } else {
                h.subtract_from(&self.postings_slab, &mut self.sf_bitmap);
            }
        }
    }

    pub fn set_blocked_tags(&mut self, blocked_tags: Vec<String>) {
        self.blocked_tag_names = blocked_tags.into_iter().collect();
        self.recompute_blocked_bitmap();
    }

    #[allow(clippy::too_many_arguments)]
    pub fn apply_delta(
        &mut self,
        delete_ids: &[i64],
        delete_series_ids: &[i64],
        upsert_rows: Vec<NovelRecord>,
        blocked_tags: Option<Vec<String>>,
        exclude_blocked_default: Option<bool>,
        special_follow_changes: &[(i64, bool)],
    ) {
        if !delete_ids.is_empty() {
            self.delete_ids(delete_ids);
        }
        if !delete_series_ids.is_empty() {
            self.delete_series_ids(delete_series_ids);
        }
        if !upsert_rows.is_empty() {
            self.upsert_batch(upsert_rows);
        }
        if let Some(tags) = blocked_tags {
            self.set_blocked_tags(tags);
        }
        if let Some(val) = exclude_blocked_default {
            self.exclude_blocked_default = val;
        }
        for &(author_id, flag) in special_follow_changes {
            self.toggle_special_follow(author_id, flag);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::engine::NovelIndex;
    use crate::filter::{
        IntFilterField, NumericField, QueryFilter, SortAxis, StrFilterField, TrackCursor,
    };
    use crate::random::hex16_decode;
    use crate::staging::StagingBuilder;

    fn novel(id: i64, tags: Vec<&str>) -> NovelRecord {
        NovelRecord {
            id,
            title: format!("Title {id}"),
            author_id: Some(1),
            author_name: Some("Author".to_string()),
            series_id: None,
            series_name: None,
            series_index: None,
            text: 100,
            like: 10,
            view: 20,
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

    fn sourced_novel(
        id: i64,
        source: &str,
        author_id: Option<i64>,
        series_id: Option<i64>,
        tags: Vec<&str>,
    ) -> NovelRecord {
        let mut r = novel(id, tags);
        r.source = source.to_string();
        r.source_key = format!("{source}:{id}");
        r.author_id = author_id;
        r.author_name = author_id.map(|aid| format!("Author {aid}"));
        r.series_id = series_id;
        r.series_name = series_id.map(|sid| format!("Series {sid}"));
        r.series_index = series_id.map(|_| 1);
        r.like = id * 10;
        r.create_time_us = id * 1_000_000;
        r
    }

    fn collect_id_pages(
        engine: &NovelIndex,
        filter: &QueryFilter,
        descending: bool,
        limit: usize,
    ) -> Vec<i64> {
        let mut ids = Vec::new();
        let mut cursor: Option<TrackCursor> = None;
        loop {
            let (rows, has_more, _) = engine
                .query_novel_rows(
                    filter,
                    SortAxis::Numeric(NumericField::Id),
                    descending,
                    limit,
                    cursor.as_ref(),
                )
                .unwrap();
            for row in &rows {
                ids.push(row.id);
            }
            if !has_more {
                break;
            }
            let last = rows.last().unwrap();
            cursor = Some(TrackCursor::Int(last.id, last.id));
        }
        ids
    }

    fn assert_query_parity(
        mutated: &NovelIndex,
        expected_rows: &[NovelRecord],
        blocked_tags: &[&str],
        probe_ids: &[i64],
    ) {
        let mut b = StagingBuilder::new(expected_rows.len());
        b.push_batch(expected_rows.to_vec());
        let reference = NovelIndex::new();
        reference.swap_state(b.finalize(
            blocked_tags.iter().map(|s| (*s).to_string()).collect(),
            true,
        ));

        let filters = vec![
            QueryFilter::default(),
            QueryFilter {
                str_filters: vec![(StrFilterField::Source, "esj".into())],
                ..Default::default()
            },
            QueryFilter {
                str_filters: vec![(StrFilterField::Source, "ao3".into())],
                ..Default::default()
            },
            QueryFilter {
                str_filters: vec![(StrFilterField::Source, "pixiv".into())],
                ..Default::default()
            },
            QueryFilter {
                str_filters: vec![(StrFilterField::Source, "local".into())],
                ..Default::default()
            },
            QueryFilter {
                str_filters: vec![(StrFilterField::Source, "esj".into())],
                tags: vec!["isekai".into()],
                ..Default::default()
            },
            QueryFilter {
                int_filters: vec![(IntFilterField::AuthorId, 100)],
                ..Default::default()
            },
            QueryFilter {
                int_filters: vec![(IntFilterField::SeriesId, 300)],
                ..Default::default()
            },
            QueryFilter {
                tags: vec!["magic".into()],
                ..Default::default()
            },
            QueryFilter {
                only_special_follow: true,
                ..Default::default()
            },
            QueryFilter {
                only_favourite: true,
                ..Default::default()
            },
            QueryFilter {
                exclude_blocked_tags: Some(false),
                ..Default::default()
            },
            QueryFilter {
                count_blocked: true,
                ..Default::default()
            },
            QueryFilter {
                exclude_tags: vec!["ISEKAI".into()],
                ..Default::default()
            },
            QueryFilter {
                any_tags: vec!["MAGIC".into(), "fanfic".into()],
                ..Default::default()
            },
            QueryFilter {
                any_tags: vec!["magic".into(), "isekai".into()],
                exclude_tags: vec!["old".into()],
                ..Default::default()
            },
        ];

        for f in &filters {
            assert_eq!(
                mutated.list_matching_keys(f),
                reference.list_matching_keys(f)
            );
            assert_eq!(mutated.count_novels(f, 100), reference.count_novels(f, 100));
            assert_eq!(mutated.has_match(f), reference.has_match(f));
            assert_eq!(
                collect_id_pages(mutated, f, true, 2),
                collect_id_pages(&reference, f, true, 2)
            );
            assert_eq!(
                collect_id_pages(mutated, f, false, 2),
                collect_id_pages(&reference, f, false, 2)
            );
        }

        let mut mutated_tc: Vec<(String, i32)> = mutated
            .tag_counts()
            .into_iter()
            .map(|(_, name, rc)| (name, rc))
            .collect();
        let mut ref_tc: Vec<(String, i32)> = reference
            .tag_counts()
            .into_iter()
            .map(|(_, name, rc)| (name, rc))
            .collect();
        mutated_tc.sort();
        ref_tc.sort();
        assert_eq!(mutated_tc, ref_tc);

        assert_eq!(
            mutated.get_novel_rows_by_ids(probe_ids),
            reference.get_novel_rows_by_ids(probe_ids)
        );
    }

    #[test]
    fn blocked_and_filter_tags_match_ascii_case_insensitively() {
        let mut b = StagingBuilder::new(8);
        b.push_batch(vec![
            novel(1, vec!["GAY"]),
            novel(2, vec!["Gay"]),
            novel(3, vec!["Bl"]),
            novel(4, vec!["Normal", "R-18"]),
        ]);
        let engine = NovelIndex::new();
        engine.swap_state(b.finalize(vec!["gay".into(), "BL".into()], true));

        let f = QueryFilter::default();
        assert_eq!(engine.count_novels(&f, 100), (1, false));

        // Case-insensitive tag filter matches "R-18" via "r-18" and "Normal" via "NORMAL".
        let f_ci = QueryFilter {
            tags: vec!["r-18".into(), "NORMAL".into()],
            ..Default::default()
        };
        assert_eq!(engine.list_matching_keys(&f_ci).0, vec![4]);

        engine.apply_delta(
            &[],
            &[],
            vec![novel(5, vec!["gAy"]), novel(6, vec!["clean", "r-18"])],
            None,
            None,
            &[],
        );
        assert_eq!(engine.count_novels(&f, 100), (2, false));
        assert_eq!(
            engine
                .list_matching_keys(&QueryFilter {
                    tags: vec!["R-18".into()],
                    ..Default::default()
                })
                .0,
            vec![4, 6]
        );

        engine.apply_delta(
            &[],
            &[],
            vec![novel(7, vec!["ntr"])],
            Some(vec!["NTR".into()]),
            None,
            &[],
        );
        assert_eq!(engine.count_novels(&f, 100), (6, false));
    }

    #[test]
    fn upsert_and_delete_maintains_source_and_source_key_postings() {
        let mut b = StagingBuilder::new(4);
        b.push_batch(vec![
            sourced_novel(10, "pixiv", Some(1), None, vec!["pixiv_tag"]),
            sourced_novel(101, "esj", Some(10), Some(20), vec!["old_tag", "shared"]),
        ]);
        let mut state = b.finalize(vec![], true);

        let r_ao3 = sourced_novel(102, "ao3", Some(10), Some(30), vec!["ao3_tag"]);
        state.upsert_batch(vec![r_ao3]);
        assert_eq!(
            state
                .list_matching_keys(&QueryFilter {
                    str_filters: vec![(StrFilterField::Source, "ao3".into())],
                    ..Default::default()
                })
                .0,
            vec![102]
        );
        assert_eq!(
            state
                .list_matching_keys(&QueryFilter {
                    str_filters: vec![(StrFilterField::SourceKey, "ao3:102".into())],
                    ..Default::default()
                })
                .0,
            vec![102]
        );

        // Mutate source & source_key on 101 -> old source_key and old source postings cleared.
        let mut r_reassigned = sourced_novel(101, "ao3", Some(11), Some(21), vec!["new_tag"]);
        r_reassigned.source_key = "ao3:101-renamed".into();
        state.upsert_batch(vec![r_reassigned]);
        assert!(state
            .list_matching_keys(&QueryFilter {
                str_filters: vec![(StrFilterField::Source, "esj".into())],
                ..Default::default()
            })
            .0
            .is_empty());
        assert!(state
            .list_matching_keys(&QueryFilter {
                str_filters: vec![(StrFilterField::SourceKey, "esj:101".into())],
                ..Default::default()
            })
            .0
            .is_empty());
        assert_eq!(
            state
                .list_matching_keys(&QueryFilter {
                    str_filters: vec![(StrFilterField::SourceKey, "ao3:101-renamed".into())],
                    ..Default::default()
                })
                .0,
            vec![101]
        );

        // Delete 101 -> frees 1 slot and clears source_key posting.
        state.delete_ids(&[101, 101, 999_999]);
        assert_eq!(state.free_docs.len(), 1);
        assert!(state
            .list_matching_keys(&QueryFilter {
                str_filters: vec![(StrFilterField::SourceKey, "ao3:101-renamed".into())],
                ..Default::default()
            })
            .0
            .is_empty());
    }

    #[test]
    fn incremental_delta_mutations_match_fresh_rebuild_parity() {
        let mut r10 = sourced_novel(10, "pixiv", Some(100), Some(300), vec!["magic"]);
        r10.is_favourite = true;
        r10.has_epub = true;
        let r20 = sourced_novel(20, "local", Some(200), None, vec!["isekai"]);
        let r15 = sourced_novel(15, "esj", Some(100), Some(300), vec!["isekai", "old"]);
        let r25 = sourced_novel(25, "esj", Some(100), Some(300), vec!["isekai"]);
        let r35 = sourced_novel(35, "ao3", Some(200), Some(400), vec!["fanfic"]);

        let mut expected = vec![r10, r20, r15, r25, r35];
        let probe_ids = [10, 15, 20, 25, 35, 45, 55, 65, 999];

        let mut b = StagingBuilder::new(expected.len());
        b.push_batch(expected.clone());
        let engine = NovelIndex::new();
        engine.swap_state(b.finalize(vec![], true));
        assert_query_parity(&engine, &expected, &[], &probe_ids);

        let r45 = sourced_novel(45, "esj", Some(100), Some(301), vec!["isekai", "magic"]);
        let mut r55 = sourced_novel(55, "ao3", Some(201), None, vec!["fanfic"]);
        r55.is_favourite = true;
        let mut r15_mod = sourced_novel(15, "ao3", Some(200), Some(400), vec!["fanfic", "magic"]);
        r15_mod.title = "Rewritten ESJ to AO3".to_string();
        r15_mod.like = 999;

        engine.apply_delta(
            &[],
            &[],
            vec![r45.clone(), r55.clone(), r15_mod.clone()],
            None,
            None,
            &[],
        );
        expected.retain(|r| r.id != 15);
        expected.extend([r45, r55, r15_mod]);
        assert_query_parity(&engine, &expected, &[], &probe_ids);

        let mut r25_cleared = sourced_novel(25, "esj", None, None, vec!["blocked_neg"]);
        r25_cleared.title = "Blocked ESJ".to_string();

        engine.apply_delta(
            &[35, 45, 35],
            &[],
            vec![r25_cleared.clone()],
            Some(vec!["BLOCKED_NEG".into()]),
            None,
            &[(200, true)],
        );
        expected.retain(|r| !matches!(r.id, 35 | 45 | 25));
        expected.push(r25_cleared);
        for row in &mut expected {
            if row.author_id == Some(200) {
                row.is_special_follow = true;
            }
        }
        assert_query_parity(&engine, &expected, &["BLOCKED_NEG"], &probe_ids);
    }

    #[test]
    fn series_dockey_in_place_update_preserves_random_hash_and_isolates_unfolded_novels() {
        let mut s1 = sourced_novel(10, "esj", Some(1), Some(100), vec!["magic"]);
        s1.source_key = "100".into();
        s1.chapter_count = 2;
        s1.is_series = true;

        let unfolded_ch = sourced_novel(201, "pixiv", Some(2), Some(500), vec!["solo"]);
        let mut b = StagingBuilder::new(4);
        b.push_batch(vec![s1, unfolded_ch]);
        let engine = NovelIndex::new();
        engine.swap_state(b.finalize(vec![], true));

        // Record the random hash cursor of folded series 100 under a fixed seed.
        let seed = 0x1234_5678_9abc_def0_u64;
        let expected_h = crate::random::splitmix64(DocKey::Series(100).hash_input() ^ seed);
        let (rows_before, _, rand_before) = engine
            .query_novel_rows(
                &QueryFilter {
                    str_filters: vec![(StrFilterField::Source, "esj".into())],
                    ..Default::default()
                },
                SortAxis::Random,
                true,
                1,
                Some(&TrackCursor::Random(seed, 0, i64::MIN)),
            )
            .unwrap();
        assert_eq!(rows_before.len(), 1);
        assert_eq!(rows_before[0].id, 10);
        assert!(rand_before.is_none());

        // Add a new chapter to series 100 -> rep.id updates 10 -> 11 IN-PLACE without deleting DocKey::Series(100).
        let mut s1_new_rep = sourced_novel(11, "esj", Some(1), Some(100), vec!["magic", "action"]);
        s1_new_rep.source_key = "100".into();
        s1_new_rep.chapter_count = 3;
        s1_new_rep.is_series = true;

        // Also pass delete_series_ids=[500] (unfolded Pixiv series!) -> MUST NOT delete unfolded chapter 201!
        engine.apply_delta(&[], &[500], vec![s1_new_rep], None, None, &[]);

        // Slot count stayed 2 (in-place update, zero freed/leaked slots!)
        assert_eq!(engine.stats().0, 2);
        assert_eq!(engine.stats().1, 2);
        assert_eq!(engine.get_novel_rows_by_ids(&[10]).len(), 0);
        // Folded series 100's representative novel_id 11 must NOT appear under DocKey::Novel lookup.
        assert_eq!(engine.get_novel_rows_by_ids(&[11]).len(), 0);
        assert_eq!(engine.get_series_rows_by_ids(&[100])[0].id, 11);
        assert_eq!(engine.get_series_rows_by_ids(&[100])[0].chapter_count, 3);
        // Unfolded chapter 201 with series_id=500 survived delete_series_ids=[500]!
        assert_eq!(engine.get_novel_rows_by_ids(&[201]).len(), 1);

        // Verify random order / cursor hash for Series(100) did NOT change when rep.id changed 10 -> 11.
        let (after_cursor, _, _) = engine
            .query_novel_rows(
                &QueryFilter {
                    str_filters: vec![(StrFilterField::Source, "esj".into())],
                    ..Default::default()
                },
                SortAxis::Random,
                true,
                10,
                Some(&TrackCursor::Random(
                    seed,
                    expected_h,
                    DocKey::Series(100).cursor_tie_id(),
                )),
            )
            .unwrap();
        assert!(after_cursor.is_empty());

        let (before_cursor, has_more, rc) = engine
            .query_novel_rows(
                &QueryFilter::default(),
                SortAxis::Random,
                true,
                1,
                Some(&TrackCursor::Random(seed, 0, i64::MIN)),
            )
            .unwrap();
        assert_eq!(before_cursor.len(), 1);
        assert!(has_more);
        let (_, h_hex, _) = rc.unwrap();
        let h_val = hex16_decode(&h_hex).unwrap();
        assert!(
            h_val == expected_h
                || h_val == crate::random::splitmix64(DocKey::Novel(201).hash_input() ^ seed)
        );

        // Deleting folded series 100 via delete_series_ids removes Series(100) cleanly.
        engine.apply_delta(&[], &[100], vec![], None, None, &[]);
        assert!(engine.get_series_rows_by_ids(&[100]).is_empty());
        assert!(engine.get_novel_rows_by_ids(&[11]).is_empty());
        assert_eq!(engine.get_novel_rows_by_ids(&[201]).len(), 1);
    }

    #[test]
    fn exclude_tags_and_any_tags_filtering_and_combinations() {
        let mut b = StagingBuilder::new(8);
        b.push_batch(vec![
            novel(1, vec!["Fantasy", "R-18"]),
            novel(2, vec!["fantasy", "Isekai"]),
            novel(3, vec!["Romance", "r-18"]),
            novel(4, vec!["SciFi", "BlockedTag"]),
            novel(5, vec!["Fantasy", "BlockedTag", "Excluded"]),
        ]);
        let engine = NovelIndex::new();
        engine.swap_state(b.finalize(vec!["blockedtag".into()], true));

        // exclude_tags removes matching docs case-insensitively and ignores unknown tags.
        let f_ex = QueryFilter {
            exclude_tags: vec!["r-18".into(), "nonexistent".into()],
            ..Default::default()
        };
        assert_eq!(engine.list_matching_keys(&f_ex).0, vec![2]);

        // exclude_tags works independently of exclude_blocked_tags=Some(false).
        let f_ex_unblocked = QueryFilter {
            exclude_tags: vec!["EXCLUDED".into()],
            exclude_blocked_tags: Some(false),
            ..Default::default()
        };
        assert_eq!(
            engine.list_matching_keys(&f_ex_unblocked).0,
            vec![1, 2, 3, 4]
        );

        // exclude_tags also applies when count_blocked=true.
        let f_count_blocked_ex = QueryFilter {
            exclude_tags: vec!["excluded".into()],
            count_blocked: true,
            ..Default::default()
        };
        assert_eq!(engine.list_matching_keys(&f_count_blocked_ex).0, vec![4]);
        assert_eq!(engine.count_novels(&f_count_blocked_ex, 100), (1, false));

        // any_tags unions postings case-insensitively and intersects with mask.
        let f_any = QueryFilter {
            any_tags: vec!["ISEKAI".into(), "romance".into(), "missing".into()],
            ..Default::default()
        };
        assert_eq!(engine.list_matching_keys(&f_any).0, vec![2, 3]);

        // any_tags non-empty with zero matching live tags -> empty result.
        let f_any_miss = QueryFilter {
            any_tags: vec!["no_such_tag".into()],
            ..Default::default()
        };
        assert!(engine.list_matching_keys(&f_any_miss).0.is_empty());
        assert!(!engine.has_match(&f_any_miss));

        // Combined tags + any_tags + exclude_tags.
        let f_combo = QueryFilter {
            tags: vec!["FANTASY".into()],
            any_tags: vec!["r-18".into(), "isekai".into()],
            exclude_tags: vec!["R-18".into()],
            ..Default::default()
        };
        assert_eq!(engine.list_matching_keys(&f_combo).0, vec![2]);

        // tags + exclude_tags referencing the same tag -> empty.
        let f_contradict = QueryFilter {
            tags: vec!["fantasy".into()],
            exclude_tags: vec!["FANTASY".into()],
            ..Default::default()
        };
        assert!(engine.list_matching_keys(&f_contradict).0.is_empty());

        // After deleting the only doc with "Isekai", any_tags=["isekai"] yields empty.
        engine.apply_delta(&[2], &[], vec![], None, None, &[]);
        let f_any_dead = QueryFilter {
            any_tags: vec!["isekai".into()],
            ..Default::default()
        };
        assert!(engine.list_matching_keys(&f_any_dead).0.is_empty());
    }

    #[test]
    fn unicode_case_insensitive_tags_and_blocked_tags() {
        let long_ascii_upper = "A".repeat(150);
        let long_ascii_lower = "a".repeat(150);

        let mut b = StagingBuilder::new(8);
        b.push_batch(vec![
            novel(1, vec!["Café", "Ñoño"]),
            novel(2, vec!["CAFÉ", "Привет"]),
            novel(3, vec!["Übung", "ΜΟΣ"]),
            novel(4, vec!["\u{212A}", &long_ascii_upper]),
            novel(5, vec!["Жизнь", "clean"]),
        ]);
        let engine = NovelIndex::new();
        engine.swap_state(b.finalize(vec!["ЖИЗНЬ".into()], true));

        // Blocked tag "ЖИЗНЬ" blocks doc 5 ("Жизнь") on initial finalize.
        assert_eq!(
            engine.list_matching_keys(&QueryFilter::default()).0,
            vec![1, 2, 3, 4]
        );
        assert_eq!(
            engine
                .list_matching_keys(&QueryFilter {
                    count_blocked: true,
                    ..Default::default()
                })
                .0,
            vec![5]
        );

        // tags matches Unicode case-insensitively across variants.
        assert_eq!(
            engine
                .list_matching_keys(&QueryFilter {
                    tags: vec!["café".into()],
                    ..Default::default()
                })
                .0,
            vec![1, 2]
        );
        assert_eq!(
            engine
                .list_matching_keys(&QueryFilter {
                    tags: vec!["ñoño".into()],
                    ..Default::default()
                })
                .0,
            vec![1]
        );
        assert_eq!(
            engine
                .list_matching_keys(&QueryFilter {
                    tags: vec!["ПРИВЕТ".into()],
                    ..Default::default()
                })
                .0,
            vec![2]
        );
        // Greek final sigma ("ΜΟΣ".to_lowercase() == "μος") and German umlaut.
        assert_eq!(
            engine
                .list_matching_keys(&QueryFilter {
                    tags: vec!["übung".into(), "μος".into()],
                    ..Default::default()
                })
                .0,
            vec![3]
        );
        // Kelvin sign '\u{212A}' lowercases to ASCII 'k'; long ASCII >128 bytes works too.
        assert_eq!(
            engine
                .list_matching_keys(&QueryFilter {
                    tags: vec!["K".into(), long_ascii_lower],
                    ..Default::default()
                })
                .0,
            vec![4]
        );

        // any_tags and exclude_tags match Unicode case-insensitively.
        assert_eq!(
            engine
                .list_matching_keys(&QueryFilter {
                    any_tags: vec!["ÑOÑO".into(), "übung".into()],
                    exclude_tags: vec!["café".into()],
                    ..Default::default()
                })
                .0,
            vec![3]
        );

        // Incremental delta upsert with non-ASCII blocked tag matches blocked_tag_names.
        engine.apply_delta(
            &[],
            &[],
            vec![novel(6, vec!["жизнь"]), novel(7, vec!["Éclair"])],
            None,
            None,
            &[],
        );
        assert_eq!(
            engine
                .list_matching_keys(&QueryFilter {
                    count_blocked: true,
                    ..Default::default()
                })
                .0,
            vec![5, 6]
        );

        // Replacing blocked_tags with Unicode uppercase recomputes blocked_bitmap accurately.
        engine.apply_delta(&[], &[], vec![], Some(vec!["ÉCLAIR".into()]), None, &[]);
        assert_eq!(
            engine
                .list_matching_keys(&QueryFilter {
                    count_blocked: true,
                    ..Default::default()
                })
                .0,
            vec![7]
        );
        assert_eq!(
            engine.list_matching_keys(&QueryFilter::default()).0,
            vec![1, 2, 3, 4, 5, 6]
        );
    }

    #[test]
    fn tag_counts_accuracy_across_mutations_deletes_series_and_rebuild() {
        let mut s1 = sourced_novel(100, "esj", Some(1), Some(50), vec!["magic", "series_only"]);
        s1.is_series = true;
        s1.chapter_count = 2;

        let mut b = StagingBuilder::new(8);
        b.push_batch(vec![
            novel(1, vec!["alpha", "alpha", "shared"]),
            novel(2, vec!["beta", "shared"]),
            s1,
        ]);
        let engine = NovelIndex::new();
        engine.swap_state(b.finalize(vec![], true));

        let counts_map = |eng: &NovelIndex| -> FxHashMap<String, i32> {
            eng.tag_counts()
                .into_iter()
                .map(|(_, name, rc)| (name, rc))
                .collect()
        };

        let c0 = counts_map(&engine);
        assert_eq!(c0.get("alpha"), Some(&1));
        assert_eq!(c0.get("beta"), Some(&1));
        assert_eq!(c0.get("shared"), Some(&2));
        assert_eq!(c0.get("magic"), Some(&1));
        assert_eq!(c0.get("series_only"), Some(&1));
        assert_eq!(c0.len(), 5);

        // Mutate novel 1 tags ("alpha" drops to 0) and update folded series 50 in-place.
        let mut s1_upd = sourced_novel(101, "esj", Some(1), Some(50), vec!["magic", "shared"]);
        s1_upd.is_series = true;
        s1_upd.chapter_count = 3;
        engine.apply_delta(
            &[],
            &[],
            vec![novel(1, vec!["gamma", "shared"]), s1_upd],
            None,
            None,
            &[],
        );
        let c1 = counts_map(&engine);
        assert!(!c1.contains_key("alpha"));
        assert!(!c1.contains_key("series_only"));
        assert_eq!(c1.get("gamma"), Some(&1));
        assert_eq!(c1.get("beta"), Some(&1));
        assert_eq!(c1.get("shared"), Some(&3));
        assert_eq!(c1.get("magic"), Some(&1));
        assert_eq!(c1.len(), 4);

        // Delete novel 2 and folded series 50, plus duplicate/missing IDs.
        engine.apply_delta(&[2, 2, 999], &[50, 50], vec![], None, None, &[]);
        let c2 = counts_map(&engine);
        assert_eq!(c2.get("gamma"), Some(&1));
        assert_eq!(c2.get("shared"), Some(&1));
        assert_eq!(c2.len(), 2);

        // Recycle freed doc slot and revive previously zero-count tag "alpha".
        engine.apply_delta(
            &[],
            &[],
            vec![novel(3, vec!["alpha", "shared"])],
            None,
            None,
            &[],
        );
        let c3 = counts_map(&engine);
        assert_eq!(c3.get("alpha"), Some(&1));
        assert_eq!(c3.get("gamma"), Some(&1));
        assert_eq!(c3.get("shared"), Some(&2));
        assert_eq!(c3.len(), 3);

        // Full staging rebuild yields identical counts.
        let mut b2 = StagingBuilder::new(2);
        b2.push_batch(vec![
            novel(1, vec!["gamma", "shared"]),
            novel(3, vec!["alpha", "shared"]),
        ]);
        engine.swap_state(b2.finalize(vec![], true));
        assert_eq!(counts_map(&engine), c3);
    }
}
