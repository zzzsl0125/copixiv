use std::hash::Hasher;
use std::mem::size_of;

use roaring::RoaringBitmap;
use rustc_hash::{FxHashMap, FxHashSet, FxHasher};
use smallvec::SmallVec;

use crate::arena::{PackedArena, PackedU32Arena};
use crate::filter::{CanonNumKey, HotTrack, NumericField};
use crate::interner::StringInterner;
use crate::model::DocKey;
use crate::postings::{PostingHandle, PostingSlab};
use crate::text_index::CharBigramIndex;

#[inline]
pub fn fxhash_bytes(bytes: &[u8]) -> u64 {
    let mut h = FxHasher::default();
    h.write(bytes);
    h.finish()
}

#[inline]
pub fn to_lower_string(s: &str) -> String {
    if s.is_ascii() {
        s.to_ascii_lowercase()
    } else {
        s.to_lowercase()
    }
}

#[inline]
pub fn fxhash_lower(s: &str) -> u64 {
    if s.is_ascii() {
        if s.len() <= 128 {
            let mut buf = [0u8; 128];
            for (dst, &src) in buf[..s.len()].iter_mut().zip(s.as_bytes()) {
                *dst = src.to_ascii_lowercase();
            }
            fxhash_bytes(&buf[..s.len()])
        } else {
            let lowered = s.to_ascii_lowercase();
            fxhash_bytes(lowered.as_bytes())
        }
    } else {
        let lowered = s.to_lowercase();
        fxhash_bytes(lowered.as_bytes())
    }
}

/// Case-insensitive comparison where `target_lower` is already Unicode-lowercased.
#[inline]
pub fn eq_tag_lower(stored: &str, target_lower: &str) -> bool {
    if stored.is_ascii() {
        stored.eq_ignore_ascii_case(target_lower)
    } else {
        stored.to_lowercase() == target_lower
    }
}

/// Full Unicode case-insensitive equality with a zero-allocation ASCII fast path.
#[inline]
pub fn eq_tag_ci(a: &str, b: &str) -> bool {
    if a.is_ascii() && b.is_ascii() {
        a.eq_ignore_ascii_case(b)
    } else if b.is_ascii() {
        a.to_lowercase().eq_ignore_ascii_case(b)
    } else if a.is_ascii() {
        b.to_lowercase().eq_ignore_ascii_case(a)
    } else {
        a.to_lowercase() == b.to_lowercase()
    }
}

/// Compact in-memory storage state for all indexed novels and series cards.
pub struct EngineState {
    pub initialized: bool,
    pub needs_rebuild: bool,

    // Stable typed document key (`DocKey::Novel` / `DocKey::Series`) + mutable representative novel ID.
    pub key_to_doc: FxHashMap<DocKey, u32>,
    pub rep_id_to_doc: FxHashMap<i64, u32>,
    pub doc_keys: Vec<DocKey>,
    pub latest_novel_ids: Vec<i64>,
    pub alive: RoaringBitmap,
    pub free_docs: Vec<u32>,

    // Narrowed numeric columns (nullable author/series fields tracked via null_* bitmaps).
    pub likes: Vec<i32>,
    pub views: Vec<i32>,
    pub texts: Vec<i32>,
    pub chapter_counts: Vec<i32>,
    pub create_time_us: Vec<i64>,
    pub author_id: Vec<i64>,
    pub series_id: Vec<i64>,
    pub series_index: Vec<i32>,
    pub null_author_id: RoaringBitmap,
    pub null_series_id: RoaringBitmap,
    pub null_series_index: RoaringBitmap,

    // Flags & follow state
    pub has_epub_bitmap: RoaringBitmap,
    pub file_missing_bitmap: RoaringBitmap,
    pub body_locked_bitmap: RoaringBitmap,
    pub fav_bitmap: RoaringBitmap,
    pub sf_bitmap: RoaringBitmap,
    pub series_card_bitmap: RoaringBitmap,

    // Block / default settings (stored Unicode-lowercased)
    pub blocked_tag_names: FxHashSet<String>,
    pub blocked_bitmap: RoaringBitmap,
    pub exclude_blocked_default: bool,

    // Inverted postings (8B PostingHandle + contiguous PostingSlab + lasso StringInterners)
    pub postings_slab: PostingSlab,
    pub tag_interner: StringInterner,
    pub tag_postings: Vec<PostingHandle>,
    pub tag_lower_index: FxHashMap<u64, SmallVec<[u32; 2]>>,
    pub doc_tags: PackedU32Arena,

    pub author_postings: FxHashMap<i64, PostingHandle>,
    pub series_postings: FxHashMap<i64, PostingHandle>,

    pub source_interner: StringInterner,
    pub source_postings: Vec<PostingHandle>,
    pub doc_source: Vec<u32>,

    pub source_key_arena: PackedArena,
    pub source_key_postings: FxHashMap<u64, PostingHandle>,

    pub author_name_interner: StringInterner,
    pub author_name_postings: Vec<PostingHandle>,
    pub doc_author_name: Vec<u32>,

    pub series_name_interner: StringInterner,
    pub series_name_postings: Vec<PostingHandle>,
    pub doc_series_name: Vec<u32>,

    // Exact title + title-only sparse char 2-gram index
    pub title_arena: PackedArena,
    pub text_index: CharBigramIndex,

    // Hot pre-sorted tracks (`val DESC, id DESC`)
    pub tracks: [Vec<u32>; HotTrack::COUNT],
    pub tracks_dirty: [bool; HotTrack::COUNT],
}

impl Default for EngineState {
    fn default() -> Self {
        Self::with_capacity(0)
    }
}

impl EngineState {
    pub fn with_capacity(docs: usize) -> Self {
        Self {
            initialized: false,
            needs_rebuild: false,
            key_to_doc: FxHashMap::with_capacity_and_hasher(docs, Default::default()),
            rep_id_to_doc: FxHashMap::with_capacity_and_hasher(docs, Default::default()),
            doc_keys: Vec::with_capacity(docs),
            latest_novel_ids: Vec::with_capacity(docs),
            alive: RoaringBitmap::new(),
            free_docs: Vec::new(),
            likes: Vec::with_capacity(docs),
            views: Vec::with_capacity(docs),
            texts: Vec::with_capacity(docs),
            chapter_counts: Vec::with_capacity(docs),
            create_time_us: Vec::with_capacity(docs),
            author_id: Vec::with_capacity(docs),
            series_id: Vec::with_capacity(docs),
            series_index: Vec::with_capacity(docs),
            null_author_id: RoaringBitmap::new(),
            null_series_id: RoaringBitmap::new(),
            null_series_index: RoaringBitmap::new(),
            has_epub_bitmap: RoaringBitmap::new(),
            file_missing_bitmap: RoaringBitmap::new(),
            body_locked_bitmap: RoaringBitmap::new(),
            fav_bitmap: RoaringBitmap::new(),
            sf_bitmap: RoaringBitmap::new(),
            series_card_bitmap: RoaringBitmap::new(),
            blocked_tag_names: FxHashSet::default(),
            blocked_bitmap: RoaringBitmap::new(),
            exclude_blocked_default: true,
            postings_slab: PostingSlab::new(),
            tag_interner: StringInterner::new(),
            tag_postings: Vec::new(),
            tag_lower_index: FxHashMap::default(),
            doc_tags: PackedU32Arena::with_capacity(docs, docs.saturating_mul(12)),
            author_postings: FxHashMap::default(),
            series_postings: FxHashMap::default(),
            source_interner: StringInterner::new(),
            source_postings: Vec::new(),
            doc_source: Vec::with_capacity(docs),
            source_key_arena: PackedArena::with_capacity(docs, docs.saturating_mul(12)),
            source_key_postings: FxHashMap::with_capacity_and_hasher(docs, Default::default()),
            author_name_interner: StringInterner::new(),
            author_name_postings: Vec::new(),
            doc_author_name: Vec::with_capacity(docs),
            series_name_interner: StringInterner::new(),
            series_name_postings: Vec::new(),
            doc_series_name: Vec::with_capacity(docs),
            title_arena: PackedArena::with_capacity(docs, docs.saturating_mul(56)),
            text_index: CharBigramIndex::with_capacity(docs.saturating_mul(2)),
            tracks: std::array::from_fn(|_| Vec::new()),
            tracks_dirty: [true; HotTrack::COUNT],
        }
    }

    #[inline]
    pub fn clamp_i32(val: i64) -> i32 {
        val.clamp(i32::MIN as i64, i32::MAX as i64) as i32
    }

    #[inline]
    pub fn numeric_key(&self, field: NumericField, doc: u32) -> CanonNumKey {
        let idx = doc as usize;
        let nid = self.latest_novel_ids[idx];
        match field {
            NumericField::Id => CanonNumKey::new(nid, nid),
            NumericField::CreateTime => CanonNumKey::new(self.create_time_us[idx], nid),
            NumericField::Like => CanonNumKey::new(self.likes[idx] as i64, nid),
            NumericField::View => CanonNumKey::new(self.views[idx] as i64, nid),
            NumericField::Text => CanonNumKey::new(self.texts[idx] as i64, nid),
        }
    }

    /// Return `(tag_id, tag_name, ref_count)` for every live tag (`ref_count > 0`).
    /// Used by Python's on-demand tag alias suggester.
    pub fn tag_counts(&self) -> Vec<(i64, String, i32)> {
        let total = self.tag_postings.len().min(self.tag_interner.len());
        let mut out = Vec::with_capacity(total);
        for (tid, handle) in self.tag_postings.iter().enumerate().take(total) {
            let rc = handle.len(&self.postings_slab) as i32;
            if rc > 0 {
                out.push((
                    (tid as i64) + 1,
                    self.tag_interner.get_str(tid as u32).to_owned(),
                    rc,
                ));
            }
        }
        out
    }

    /// Heuristic signal that append-only `StringInterner`s have accumulated stale entries
    /// and should be compacted via a background `StagingEngine` rebuild.
    pub fn needs_interner_compaction(&self) -> bool {
        let live_tags = self.tag_postings.iter().filter(|h| !h.is_empty()).count();
        if self.tag_interner.len() > live_tags.saturating_mul(2).saturating_add(4096) {
            return true;
        }
        let live_authors = self
            .author_name_postings
            .iter()
            .filter(|h| !h.is_empty())
            .count();
        if self.author_name_interner.len() > live_authors.saturating_mul(2).saturating_add(2048) {
            return true;
        }
        let live_series = self
            .series_name_postings
            .iter()
            .filter(|h| !h.is_empty())
            .count();
        self.series_name_interner.len() > live_series.saturating_mul(2).saturating_add(2048)
    }

    pub fn compact_postings(&mut self) {
        self.postings_slab.compact(
            self.tag_postings
                .iter_mut()
                .chain(self.author_postings.values_mut())
                .chain(self.series_postings.values_mut())
                .chain(self.source_postings.iter_mut())
                .chain(self.source_key_postings.values_mut())
                .chain(self.author_name_postings.iter_mut())
                .chain(self.series_name_postings.iter_mut()),
        );
    }

    pub fn maybe_compact_postings(&mut self) {
        self.postings_slab.maybe_compact(
            self.tag_postings
                .iter_mut()
                .chain(self.author_postings.values_mut())
                .chain(self.series_postings.values_mut())
                .chain(self.source_postings.iter_mut())
                .chain(self.source_key_postings.values_mut())
                .chain(self.author_name_postings.iter_mut())
                .chain(self.series_name_postings.iter_mut()),
        );
    }

    pub fn optimize_and_shrink(&mut self) {
        self.compact_postings();
        self.text_index.compact_and_shrink();
        self.title_arena.shrink_to_fit();
        self.source_key_arena.shrink_to_fit();
        self.doc_tags.shrink_to_fit();

        self.key_to_doc.shrink_to_fit();
        self.rep_id_to_doc.shrink_to_fit();
        self.doc_keys.shrink_to_fit();
        self.latest_novel_ids.shrink_to_fit();
        self.likes.shrink_to_fit();
        self.views.shrink_to_fit();
        self.texts.shrink_to_fit();
        self.chapter_counts.shrink_to_fit();
        self.create_time_us.shrink_to_fit();
        self.author_id.shrink_to_fit();
        self.series_id.shrink_to_fit();
        self.series_index.shrink_to_fit();
        self.doc_source.shrink_to_fit();
        self.doc_author_name.shrink_to_fit();
        self.doc_series_name.shrink_to_fit();
        self.tag_postings.shrink_to_fit();
        self.tag_lower_index.shrink_to_fit();
        self.author_postings.shrink_to_fit();
        self.series_postings.shrink_to_fit();
        self.source_postings.shrink_to_fit();
        self.source_key_postings.shrink_to_fit();
        self.author_name_postings.shrink_to_fit();
        self.series_name_postings.shrink_to_fit();
        for track in &mut self.tracks {
            track.shrink_to_fit();
        }
    }

    pub fn memory_breakdown(&self) -> Vec<(String, usize, usize)> {
        let key_map_bytes = self.key_to_doc.capacity()
            * (size_of::<DocKey>() + size_of::<u32>() + 1)
            + self.rep_id_to_doc.capacity() * (size_of::<i64>() + size_of::<u32>() + 1);
        let scalar_cols = self.doc_keys.capacity() * size_of::<DocKey>()
            + self.latest_novel_ids.capacity() * 8
            + self.likes.capacity() * 4
            + self.views.capacity() * 4
            + self.texts.capacity() * 4
            + self.chapter_counts.capacity() * 4
            + self.create_time_us.capacity() * 8
            + self.author_id.capacity() * 8
            + self.series_id.capacity() * 8
            + self.series_index.capacity() * 4
            + self.doc_source.capacity() * 4
            + self.doc_author_name.capacity() * 4
            + self.doc_series_name.capacity() * 4;
        let tracks_bytes: usize = self.tracks.iter().map(|t| t.capacity() * 4).sum();
        let title_arena_bytes =
            self.title_arena.data.capacity() + self.title_arena.slots.capacity() * 8;
        let source_key_arena_bytes =
            self.source_key_arena.data.capacity() + self.source_key_arena.slots.capacity() * 8;
        let doc_tags_bytes = self.doc_tags.data.capacity() * 4 + self.doc_tags.slots.capacity() * 8;

        let posting_handles_bytes = self.tag_postings.capacity() * size_of::<PostingHandle>()
            + self.tag_lower_index.capacity()
                * (size_of::<u64>() + size_of::<SmallVec<[u32; 2]>>() + 1)
            + self.author_postings.capacity() * (size_of::<i64>() + size_of::<PostingHandle>() + 1)
            + self.series_postings.capacity() * (size_of::<i64>() + size_of::<PostingHandle>() + 1)
            + self.source_postings.capacity() * size_of::<PostingHandle>()
            + self.source_key_postings.capacity()
                * (size_of::<u64>() + size_of::<PostingHandle>() + 1)
            + self.author_name_postings.capacity() * size_of::<PostingHandle>()
            + self.series_name_postings.capacity() * size_of::<PostingHandle>();
        let slab_bytes = self.postings_slab.approx_heap_bytes();
        let interner_bytes = self.tag_interner.approx_bytes()
            + self.author_name_interner.approx_bytes()
            + self.series_name_interner.approx_bytes()
            + self.source_interner.approx_bytes();
        let text_bytes = self.text_index.approx_heap_bytes();

        let misc_bms = self.alive.serialized_size()
            + self.null_author_id.serialized_size()
            + self.null_series_id.serialized_size()
            + self.null_series_index.serialized_size()
            + self.has_epub_bitmap.serialized_size()
            + self.file_missing_bitmap.serialized_size()
            + self.body_locked_bitmap.serialized_size()
            + self.fav_bitmap.serialized_size()
            + self.sf_bitmap.serialized_size()
            + self.series_card_bitmap.serialized_size()
            + self.blocked_bitmap.serialized_size();

        vec![
            ("key_maps".into(), self.key_to_doc.len(), key_map_bytes),
            ("scalar_cols".into(), self.doc_keys.len(), scalar_cols),
            ("hot_tracks".into(), self.tracks.len(), tracks_bytes),
            (
                "title_arena".into(),
                self.title_arena.data.len(),
                title_arena_bytes,
            ),
            (
                "source_key_arena".into(),
                self.source_key_arena.data.len(),
                source_key_arena_bytes,
            ),
            ("doc_tags".into(), self.doc_tags.data.len(), doc_tags_bytes),
            ("posting_handles".into(), 0, posting_handles_bytes),
            ("postings_slab".into(), 0, slab_bytes),
            ("interners".into(), 0, interner_bytes),
            (
                "text_index".into(),
                self.text_index.postings.len(),
                text_bytes,
            ),
            ("misc_bitmaps".into(), 0, misc_bms),
        ]
    }
}
