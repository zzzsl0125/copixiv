mod arena;
mod engine;
mod filter;
mod hydrate;
mod interner;
mod model;
mod mutation;
mod postings;
mod query;
mod random;
mod staging;
mod storage;
mod text_index;
mod tracks;

use parking_lot::Mutex;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use crate::engine::NovelIndex;
use crate::filter::{
    IntFilterField, NumericField, QueryFilter, SortAxis, StrFilterField, TrackCursor,
};
use crate::model::{NovelRecord, NovelRecordInput, QueryPage};
use crate::random::hex16_decode;
use crate::staging::StagingBuilder;

fn extract_rows(rows: &Bound<'_, PyAny>) -> PyResult<Vec<NovelRecord>> {
    let cap = rows.len().unwrap_or(0);
    let mut out = Vec::with_capacity(cap);
    for item in rows.try_iter()? {
        let obj = item?;
        if let Ok(rec) = obj.extract::<PyRef<'_, NovelRecord>>() {
            out.push(rec.clone());
        } else {
            let input: NovelRecordInput = obj.extract()?;
            out.push(input.into());
        }
    }
    Ok(out)
}

#[pyclass(name = "QueryFilter", frozen)]
pub struct PyQueryFilter {
    inner: QueryFilter,
}

#[pymethods]
impl PyQueryFilter {
    #[new]
    #[pyo3(signature = (
        tags = vec![],
        keyword_segments = vec![],
        int_filters = vec![],
        str_filters = vec![],
        only_favourite = false,
        only_special_follow = false,
        min_like = None,
        min_text = None,
        exclude_blocked_tags = None,
        count_blocked = false,
        restrict_ids = None,
        exclude_ids = None,
    ))]
    #[allow(clippy::too_many_arguments)]
    fn new(
        tags: Vec<String>,
        keyword_segments: Vec<String>,
        int_filters: Vec<(String, i64)>,
        str_filters: Vec<(String, String)>,
        only_favourite: bool,
        only_special_follow: bool,
        min_like: Option<i64>,
        min_text: Option<i64>,
        exclude_blocked_tags: Option<bool>,
        count_blocked: bool,
        restrict_ids: Option<Vec<i64>>,
        exclude_ids: Option<Vec<i64>>,
    ) -> PyResult<Self> {
        let mut parsed_ints = Vec::with_capacity(int_filters.len());
        for (name, val) in int_filters {
            let field = IntFilterField::parse(&name).map_err(PyValueError::new_err)?;
            parsed_ints.push((field, val));
        }
        let mut parsed_strs = Vec::with_capacity(str_filters.len());
        for (name, val) in str_filters {
            let field = StrFilterField::parse(&name).map_err(PyValueError::new_err)?;
            parsed_strs.push((field, val));
        }
        Ok(Self {
            inner: QueryFilter {
                tags,
                keyword_segments,
                int_filters: parsed_ints,
                str_filters: parsed_strs,
                only_favourite,
                only_special_follow,
                min_like,
                min_text,
                exclude_blocked_tags,
                count_blocked,
                restrict_ids,
                exclude_ids,
            },
        })
    }
}

#[pyclass(name = "StagingEngine", frozen)]
pub struct PyStagingEngine {
    builder: Mutex<Option<StagingBuilder>>,
}

#[pymethods]
impl PyStagingEngine {
    #[new]
    #[pyo3(signature = (capacity = 0))]
    fn new(capacity: usize) -> Self {
        Self {
            builder: Mutex::new(Some(StagingBuilder::new(capacity))),
        }
    }

    fn push_batch(&self, py: Python<'_>, rows: &Bound<'_, PyAny>) -> PyResult<()> {
        let parsed = extract_rows(rows)?;
        py.allow_threads(|| {
            let mut guard = self.builder.lock();
            let builder = guard
                .as_mut()
                .ok_or_else(|| PyValueError::new_err("StagingEngine already finalized"))?;
            builder.push_batch(parsed);
            Ok(())
        })
    }
}

#[pyclass(name = "NovelQueryEngine", frozen)]
pub struct PyNovelQueryEngine {
    index: NovelIndex,
}

#[pymethods]
impl PyNovelQueryEngine {
    #[new]
    fn new() -> Self {
        Self {
            index: NovelIndex::new(),
        }
    }

    fn ready(&self) -> bool {
        self.index.ready()
    }

    fn needs_rebuild(&self) -> bool {
        self.index.needs_rebuild()
    }

    fn mark_needs_rebuild(&self) {
        self.index.mark_needs_rebuild();
    }

    fn needs_interner_compaction(&self) -> bool {
        self.index.needs_interner_compaction()
    }

    fn stats(&self) -> (usize, usize, usize, bool, usize, bool) {
        self.index.stats()
    }

    fn memory_breakdown(&self) -> Vec<(String, usize, usize)> {
        self.index.memory_breakdown()
    }

    fn tag_counts(&self, py: Python<'_>) -> Vec<(i64, String, i32)> {
        py.allow_threads(|| self.index.tag_counts())
    }

    #[pyo3(signature = (
        staging,
        blocked_tags = vec![],
        exclude_blocked_default = true,
    ))]
    fn swap_from_staging(
        &self,
        py: Python<'_>,
        staging: &PyStagingEngine,
        blocked_tags: Vec<String>,
        exclude_blocked_default: bool,
    ) -> PyResult<()> {
        let builder = staging
            .builder
            .lock()
            .take()
            .ok_or_else(|| PyValueError::new_err("StagingEngine already finalized"))?;
        py.allow_threads(|| {
            let state = builder.finalize(blocked_tags, exclude_blocked_default);
            self.index.swap_state(state);
        });
        Ok(())
    }

    #[pyo3(signature = (
        delete_ids = vec![],
        delete_series_ids = vec![],
        upsert_rows = None,
        blocked_tags = None,
        exclude_blocked_default = None,
        special_follow_changes = vec![],
    ))]
    #[allow(clippy::too_many_arguments)]
    fn apply_delta(
        &self,
        py: Python<'_>,
        delete_ids: Vec<i64>,
        delete_series_ids: Vec<i64>,
        upsert_rows: Option<&Bound<'_, PyAny>>,
        blocked_tags: Option<Vec<String>>,
        exclude_blocked_default: Option<bool>,
        special_follow_changes: Vec<(i64, bool)>,
    ) -> PyResult<()> {
        let parsed_rows = match upsert_rows {
            Some(rows) => extract_rows(rows)?,
            None => Vec::new(),
        };
        py.allow_threads(|| {
            self.index.apply_delta(
                &delete_ids,
                &delete_series_ids,
                parsed_rows,
                blocked_tags,
                exclude_blocked_default,
                &special_follow_changes,
            );
        });
        Ok(())
    }

    #[pyo3(signature = (
        filter,
        order_by = "id",
        descending = true,
        limit = 20,
        cursor_int = None,
        cursor_id = None,
        random_seed_hex = None,
        random_h_hex = None,
    ))]
    #[allow(clippy::too_many_arguments)]
    fn query_novel_rows(
        &self,
        py: Python<'_>,
        filter: &PyQueryFilter,
        order_by: &str,
        descending: bool,
        limit: usize,
        cursor_int: Option<i64>,
        cursor_id: Option<i64>,
        random_seed_hex: Option<String>,
        random_h_hex: Option<String>,
    ) -> PyResult<QueryPage<NovelRecord>> {
        let axis = SortAxis::parse(order_by).map_err(PyValueError::new_err)?;
        let cursor = build_cursor(axis, cursor_int, cursor_id, random_seed_hex, random_h_hex)
            .map_err(PyValueError::new_err)?;
        let filter_ref = &filter.inner;
        py.allow_threads(|| {
            self.index
                .query_novel_rows(filter_ref, axis, descending, limit, cursor.as_ref())
        })
        .map_err(PyValueError::new_err)
    }

    fn get_novel_rows_by_ids(&self, py: Python<'_>, novel_ids: Vec<i64>) -> Vec<NovelRecord> {
        py.allow_threads(|| self.index.get_novel_rows_by_ids(&novel_ids))
    }

    fn get_series_rows_by_ids(&self, py: Python<'_>, series_ids: Vec<i64>) -> Vec<NovelRecord> {
        py.allow_threads(|| self.index.get_series_rows_by_ids(&series_ids))
    }

    fn count_novels(&self, py: Python<'_>, filter: &PyQueryFilter, cap: usize) -> (usize, bool) {
        let filter_ref = &filter.inner;
        py.allow_threads(|| self.index.count_novels(filter_ref, cap))
    }

    fn has_match(&self, py: Python<'_>, filter: &PyQueryFilter) -> bool {
        let filter_ref = &filter.inner;
        py.allow_threads(|| self.index.has_match(filter_ref))
    }

    fn list_matching_ids(&self, py: Python<'_>, filter: &PyQueryFilter) -> Vec<i64> {
        let filter_ref = &filter.inner;
        py.allow_threads(|| self.index.list_matching_ids(filter_ref))
    }

    fn list_matching_keys(&self, py: Python<'_>, filter: &PyQueryFilter) -> (Vec<i64>, Vec<i64>) {
        let filter_ref = &filter.inner;
        py.allow_threads(|| self.index.list_matching_keys(filter_ref))
    }

    fn filter_matching_keys(
        &self,
        py: Python<'_>,
        novel_ids: Vec<i64>,
        series_ids: Vec<i64>,
        filter: &PyQueryFilter,
    ) -> (Vec<i64>, Vec<i64>) {
        let filter_ref = &filter.inner;
        py.allow_threads(|| {
            self.index
                .filter_matching_keys(&novel_ids, &series_ids, filter_ref)
        })
    }

    #[pyo3(signature = (novel_ids, order_by = "like", descending = true))]
    fn sort_ids(
        &self,
        py: Python<'_>,
        novel_ids: Vec<i64>,
        order_by: &str,
        descending: bool,
    ) -> PyResult<Vec<i64>> {
        let axis = SortAxis::parse(order_by).map_err(PyValueError::new_err)?;
        Ok(py.allow_threads(|| self.index.sort_ids(&novel_ids, axis, descending)))
    }

    #[pyo3(signature = (novel_ids, series_ids, order_by = "like", descending = true))]
    fn sort_keys(
        &self,
        py: Python<'_>,
        novel_ids: Vec<i64>,
        series_ids: Vec<i64>,
        order_by: &str,
        descending: bool,
    ) -> PyResult<Vec<(bool, i64)>> {
        let axis = SortAxis::parse(order_by).map_err(PyValueError::new_err)?;
        Ok(py.allow_threads(|| {
            self.index
                .sort_keys(&novel_ids, &series_ids, axis, descending)
        }))
    }
}

fn build_cursor(
    axis: SortAxis,
    cursor_int: Option<i64>,
    cursor_id: Option<i64>,
    random_seed_hex: Option<String>,
    random_h_hex: Option<String>,
) -> Result<Option<TrackCursor>, String> {
    let Some(cid) = cursor_id else {
        return Ok(None);
    };
    match axis {
        SortAxis::Numeric(NumericField::Id) => Ok(Some(TrackCursor::Int(cid, cid))),
        SortAxis::Numeric(_) => {
            let val = cursor_int
                .ok_or_else(|| "Cursor missing numeric value for sort axis".to_string())?;
            Ok(Some(TrackCursor::Int(val, cid)))
        }
        SortAxis::Random => {
            let sh = random_seed_hex
                .as_deref()
                .ok_or_else(|| "Random cursor requires random_seed_hex".to_string())?;
            let hh = random_h_hex
                .as_deref()
                .ok_or_else(|| "Random cursor requires random_h_hex".to_string())?;
            Ok(Some(TrackCursor::Random(
                hex16_decode(sh)?,
                hex16_decode(hh)?,
                cid,
            )))
        }
        SortAxis::None => Err("Cannot use cursor with order_by=none".to_string()),
    }
}

#[pymodule]
fn copixiv_rs(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<PyQueryFilter>()?;
    m.add_class::<PyStagingEngine>()?;
    m.add_class::<PyNovelQueryEngine>()?;
    m.add_class::<NovelRecord>()?;
    Ok(())
}
