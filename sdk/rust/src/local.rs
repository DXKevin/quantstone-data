//! Catalog-pinned local Parquet reading. No SQLite access or directory scanning.
use std::collections::HashSet;
use std::fs::File;
use std::path::{Component, Path};
use std::sync::Arc;

use arrow::array::{Array, BooleanArray, RecordBatch, Scalar, StringArray};
use arrow::compute::cast;
use arrow::compute::kernels::{cmp, regexp};
use arrow::datatypes::Schema;
use arrow::error::ArrowError;
use arrow::row::{RowConverter, SortField};
use parquet::arrow::ProjectionMask;
use parquet::arrow::arrow_reader::{
    ArrowPredicate, ArrowPredicateFn, ParquetRecordBatchReaderBuilder, RowFilter,
};
use serde::Deserialize;

use crate::{QuantStoneClient, QuantStoneError, ReadOptions, Table};

#[derive(Deserialize)]
struct Plan {
    version: u32,
    lease_id: String,
    columns: Vec<String>,
    files: Vec<PlannedFile>,
}

#[derive(Deserialize)]
struct PlannedFile {
    path: String,
    size_bytes: u64,
    row_groups: Vec<usize>,
    predicates: Vec<Predicate>,
}

#[derive(Deserialize)]
struct Predicate {
    field: String,
    op: String,
    values: Vec<String>,
}

struct Lease<'a> {
    client: &'a QuantStoneClient,
    id: String,
}
impl Drop for Lease<'_> {
    fn drop(&mut self) {
        if let Ok(url) = self
            .client
            .url(&format!("/datasets/local-reads/{}", self.id), &[])
        {
            let _ = self.client.http.delete(url).send();
        }
    }
}

impl QuantStoneClient {
    pub(crate) fn read_local(
        &self,
        dataset_id: &str,
        options: &ReadOptions,
    ) -> Result<Table, QuantStoneError> {
        let root = self
            .local_data_root
            .as_ref()
            .expect("local mode has a root")
            .canonicalize()?;
        let url = self.url(
            &format!("/datasets/{dataset_id}/local-read"),
            &options.query_pairs()?,
        )?;
        let plan: Plan = self.decode_json(self.http.post(url).send()?)?;
        if plan.lease_id.len() != 32 || !plan.lease_id.bytes().all(|c| c.is_ascii_hexdigit()) {
            return Err(QuantStoneError::Api("无效本地读取租约ID".into()));
        }
        let lease = Lease {
            client: self,
            id: plan.lease_id.clone(),
        };
        if plan.version != 1 || plan.files.is_empty() {
            return Err(QuantStoneError::Api("不支持的本地读取清单".into()));
        }
        let mut batches = Vec::new();
        let mut output_schema = None;
        for item in plan.files {
            let url = self.url(&format!("/datasets/local-reads/{}/renew", lease.id), &[])?;
            let _: serde_json::Value = self.decode_json(self.http.post(url).send()?)?;
            let relative = Path::new(&item.path);
            if relative
                .components()
                .any(|c| !matches!(c, Component::Normal(_)))
            {
                return Err(QuantStoneError::Api("无效本地文件相对路径".into()));
            }
            let path = root.join(relative).canonicalize()?;
            if !path.starts_with(root.join(".local_reads").join(&lease.id)) {
                return Err(QuantStoneError::Api("本地文件不在租约目录内".into()));
            }
            let file = File::open(path)?;
            if file.metadata()?.len() != item.size_bytes {
                return Err(QuantStoneError::Api("本地文件大小与清单不一致".into()));
            }
            let builder = ParquetRecordBatchReaderBuilder::try_new(file)?;
            let schema = builder.schema().clone();
            let mut predicates: Vec<Box<dyn ArrowPredicate>> = Vec::new();
            for predicate in item.predicates {
                let index = schema.index_of(&predicate.field)?;
                let mask = ProjectionMask::roots(builder.parquet_schema(), [index]);
                let dtype = schema.field(index).data_type();
                if predicate.op == "regex" {
                    let pattern = predicate
                        .values
                        .first()
                        .ok_or_else(|| QuantStoneError::Api("空正则条件".into()))?
                        .clone();
                    predicates.push(Box::new(ArrowPredicateFn::new(
                        mask,
                        move |batch: RecordBatch| {
                            let strings = batch
                                .column(0)
                                .as_any()
                                .downcast_ref::<StringArray>()
                                .ok_or_else(|| {
                                    ArrowError::ComputeError("通配符要求字符串字段".into())
                                })?;
                            regexp::regexp_is_match_scalar(strings, &pattern, None)
                        },
                    )));
                } else {
                    let values = cast(&StringArray::from(predicate.values), dtype)?;
                    if values.null_count() > 0 || values.is_empty() {
                        return Err(QuantStoneError::Api("无效的本地筛选值".into()));
                    }
                    match predicate.op.as_str() {
                        "in" | "=" => {
                            let converter = RowConverter::new(vec![SortField::new(dtype.clone())])?;
                            let rows = converter.convert_columns(&[values])?;
                            let wanted: HashSet<Vec<u8>> =
                                rows.iter().map(|r| r.as_ref().to_vec()).collect();
                            predicates.push(Box::new(ArrowPredicateFn::new(
                                mask,
                                move |batch: RecordBatch| {
                                    let column = batch.column(0);
                                    let rows =
                                        converter.convert_columns(std::slice::from_ref(column))?;
                                    Ok(BooleanArray::from_iter(rows.iter().enumerate().map(
                                        |(i, r)| {
                                            Some(!column.is_null(i) && wanted.contains(r.as_ref()))
                                        },
                                    )))
                                },
                            )));
                        }
                        ">=" | "<" => {
                            let lower = predicate.op == ">=";
                            let scalar = Scalar::new(values);
                            predicates.push(Box::new(ArrowPredicateFn::new(
                                mask,
                                move |batch: RecordBatch| {
                                    if lower {
                                        cmp::gt_eq(batch.column(0), &scalar)
                                    } else {
                                        cmp::lt(batch.column(0), &scalar)
                                    }
                                },
                            )));
                        }
                        _ => return Err(QuantStoneError::Api("不支持的本地筛选操作".into())),
                    }
                }
            }
            let indices: Vec<usize> = plan
                .columns
                .iter()
                .map(|c| schema.index_of(c))
                .collect::<Result<_, _>>()?;
            let projection = ProjectionMask::roots(builder.parquet_schema(), indices.clone());
            let reader = builder
                .with_row_groups(item.row_groups)
                .with_projection(projection)
                .with_row_filter(RowFilter::new(predicates))
                .build()?;
            let selected = Arc::new(Schema::new_with_metadata(
                indices
                    .iter()
                    .map(|&i| schema.field(i).clone())
                    .collect::<Vec<_>>(),
                schema.metadata().clone(),
            ));
            if let Some(previous) = &output_schema
                && previous != &selected
            {
                return Err(QuantStoneError::Api("本地文件Schema不一致".into()));
            }
            output_schema = Some(selected);
            for batch in reader {
                let batch = batch?;
                let order: Vec<usize> = plan
                    .columns
                    .iter()
                    .map(|c| batch.schema().index_of(c))
                    .collect::<Result<_, _>>()?;
                batches.push(batch.project(&order)?);
            }
        }
        Ok(Table::new(output_schema.expect("nonempty plan"), batches))
    }
}
