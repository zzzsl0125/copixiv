use pyo3::prelude::*;

pub type QueryPage<T> = (Vec<T>, bool, Option<(String, String, i64)>);

/// Stable typed identity for indexed documents: unfolded novels vs folded series cards.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub enum DocKey {
    Novel(i64),
    Series(i64),
}

impl DocKey {
    #[inline]
    pub fn from_record(row: &NovelRecord) -> Self {
        if row.is_series {
            if let Some(sid) = row.series_id {
                return Self::Series(sid);
            }
        }
        Self::Novel(row.id)
    }

    #[inline]
    pub fn hash_input(self) -> u64 {
        match self {
            Self::Novel(id) => id as u64,
            // Domain-separate Series keys from Novel keys so series_id=N never collides with novel_id=N.
            Self::Series(sid) => (sid as u64) ^ (1u64 << 63),
        }
    }

    /// Stable cursor tie-breaker for random pagination: never changes when a folded series
    /// gains a new representative chapter (`latest_novel_id`).
    #[inline]
    pub fn cursor_tie_id(self) -> i64 {
        match self {
            Self::Novel(id) => id,
            Self::Series(sid) => sid.wrapping_neg(),
        }
    }
}

/// Canonical row projected from PostgreSQL (slim columns, without heavy `content`).
/// Directly exposed as `copixiv_rs.NovelRecord`.
#[pyclass(name = "NovelRecord", frozen, get_all)]
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct NovelRecord {
    pub id: i64,
    pub title: String,
    pub author_id: Option<i64>,
    pub author_name: Option<String>,
    pub series_id: Option<i64>,
    pub series_name: Option<String>,
    pub series_index: Option<i64>,
    pub text: i64,
    pub like: i64,
    pub view: i64,
    pub has_epub: bool,
    pub file_missing: bool,
    pub body_locked: bool,
    pub create_time_us: i64,
    pub source: String,
    pub source_key: String,
    pub is_favourite: bool,
    pub is_special_follow: bool,
    pub tags: Vec<String>,
    pub chapter_count: i32,
    pub is_series: bool,
}

#[pymethods]
impl NovelRecord {
    #[new]
    #[pyo3(signature = (
        *,
        id,
        title,
        author_id = None,
        author_name = None,
        series_id = None,
        series_name = None,
        series_index = None,
        text = 0,
        like = 0,
        view = 0,
        has_epub = false,
        file_missing = false,
        body_locked = false,
        create_time_us = 0,
        source = "pixiv".to_string(),
        source_key = String::new(),
        is_favourite = false,
        is_special_follow = false,
        tags = vec![],
        chapter_count = 1,
        is_series = false,
    ))]
    #[allow(clippy::too_many_arguments)]
    fn py_new(
        id: i64,
        title: String,
        author_id: Option<i64>,
        author_name: Option<String>,
        series_id: Option<i64>,
        series_name: Option<String>,
        series_index: Option<i64>,
        text: i64,
        like: i64,
        view: i64,
        has_epub: bool,
        file_missing: bool,
        body_locked: bool,
        create_time_us: i64,
        source: String,
        source_key: String,
        is_favourite: bool,
        is_special_follow: bool,
        tags: Vec<String>,
        chapter_count: i32,
        is_series: bool,
    ) -> Self {
        Self {
            id,
            title,
            author_id,
            author_name,
            series_id,
            series_name,
            series_index,
            text,
            like,
            view,
            has_epub,
            file_missing,
            body_locked,
            create_time_us,
            source,
            source_key,
            is_favourite,
            is_special_follow,
            tags,
            chapter_count,
            is_series,
        }
    }
}

/// Named-attribute PyO3 extractor for Python dataclass records (`SlimNovelRecord`),
/// replacing fragile positional tuple ABI extraction.
#[derive(FromPyObject)]
pub struct NovelRecordInput {
    pub id: i64,
    pub title: String,
    pub author_id: Option<i64>,
    pub author_name: Option<String>,
    pub series_id: Option<i64>,
    pub series_name: Option<String>,
    pub series_index: Option<i64>,
    pub text: i64,
    pub like: i64,
    pub view: i64,
    pub has_epub: bool,
    pub file_missing: bool,
    pub body_locked: bool,
    pub create_time_us: i64,
    pub source: String,
    pub source_key: String,
    pub is_favourite: bool,
    pub is_special_follow: bool,
    pub tags: Vec<String>,
    pub chapter_count: i32,
    pub is_series: bool,
}

impl From<NovelRecordInput> for NovelRecord {
    #[inline]
    fn from(v: NovelRecordInput) -> Self {
        Self {
            id: v.id,
            title: v.title,
            author_id: v.author_id,
            author_name: v.author_name,
            series_id: v.series_id,
            series_name: v.series_name,
            series_index: v.series_index,
            text: v.text,
            like: v.like,
            view: v.view,
            has_epub: v.has_epub,
            file_missing: v.file_missing,
            body_locked: v.body_locked,
            create_time_us: v.create_time_us,
            source: v.source,
            source_key: v.source_key,
            is_favourite: v.is_favourite,
            is_special_follow: v.is_special_follow,
            tags: v.tags,
            chapter_count: v.chapter_count,
            is_series: v.is_series,
        }
    }
}
