//! 有界分批排序和多轮归并；只操作日期临时目录，保留 source_row_no。
use anyhow::{ensure, Context, Result};
use arrow_array::{Array, Int64Array, RecordBatch, StringArray, UInt32Array};
use arrow_schema::SchemaRef;
use arrow_select::{interleave::interleave_record_batch, take::take_record_batch};
use parquet::{
    arrow::{arrow_reader::ParquetRecordBatchReaderBuilder, ArrowWriter},
    basic::{Compression, ZstdLevel},
    file::metadata::SortingColumn,
    file::properties::WriterProperties,
};
use std::{
    cmp::Reverse,
    collections::BinaryHeap,
    fs::{self, File},
    path::{Path, PathBuf},
};

const RUN_ROWS: usize = 65_536;
const FAN_IN: usize = 16;
const READ_ROWS: usize = 2_048;
const WRITE_ROWS: usize = 8_192;
const FINAL_ROWS: usize = 262_144;

type Key = (String, i64, i64);

fn key(batch: &RecordBatch, row: usize) -> Key {
    (
        batch
            .column_by_name("symbol")
            .unwrap()
            .as_any()
            .downcast_ref::<StringArray>()
            .unwrap()
            .value(row)
            .to_owned(),
        batch
            .column_by_name("snapshot_time")
            .unwrap()
            .as_any()
            .downcast_ref::<Int64Array>()
            .unwrap()
            .value(row),
        batch
            .column_by_name("source_row_no")
            .unwrap()
            .as_any()
            .downcast_ref::<Int64Array>()
            .unwrap()
            .value(row),
    )
}

fn writer(path: &Path, schema: SchemaRef, final_output: bool) -> Result<ArrowWriter<File>> {
    let sorting = ["symbol", "snapshot_time", "source_row_no"]
        .iter()
        .map(|name| {
            Ok(SortingColumn {
                column_idx: schema.index_of(name)? as i32,
                descending: false,
                nulls_first: false,
            })
        })
        .collect::<Result<Vec<_>>>()?;
    let props = WriterProperties::builder()
        .set_compression(Compression::ZSTD(ZstdLevel::try_new(if final_output {
            3
        } else {
            1
        })?))
        .set_max_row_group_row_count(Some(if final_output { FINAL_ROWS } else { RUN_ROWS }))
        .set_max_row_group_bytes(Some(512 * 1024 * 1024))
        .set_sorting_columns(Some(sorting))
        .build();
    Ok(ArrowWriter::try_new(
        File::create_new(path)?,
        schema,
        Some(props),
    )?)
}

// 保留归并批次引用直到本次输出完成，避免游标换批后引用到错误行。
fn flush_merge(
    writer: &mut ArrowWriter<File>,
    pool: &[RecordBatch],
    indices: &mut Vec<(usize, usize)>,
) -> Result<()> {
    if !indices.is_empty() {
        let refs: Vec<_> = pool.iter().collect();
        writer.write(&interleave_record_batch(&refs, indices)?)?;
        indices.clear();
    }
    Ok(())
}

fn merge(paths: &[PathBuf], target: &Path, schema: SchemaRef, final_output: bool) -> Result<u64> {
    let mut readers = paths
        .iter()
        .map(|p| {
            Ok(ParquetRecordBatchReaderBuilder::try_new(File::open(p)?)?
                .with_batch_size(READ_ROWS)
                .build()?)
        })
        .collect::<Result<Vec<_>>>()?;
    let mut batches = Vec::new();
    for reader in &mut readers {
        batches.push(reader.next().transpose()?.context("排序分片为空")?);
    }
    let mut pool = batches.clone();
    let mut slots: Vec<_> = (0..batches.len()).collect();
    let mut rows = vec![0; batches.len()];
    let mut heap = BinaryHeap::new();
    for (i, batch) in batches.iter().enumerate() {
        heap.push(Reverse((key(batch, 0), i)));
    }
    let mut output = writer(target, schema, final_output)?;
    let mut indices = Vec::with_capacity(WRITE_ROWS);
    let mut count = 0;
    let mut previous: Option<Key> = None;
    while let Some(Reverse((current, i))) = heap.pop() {
        ensure!(
            previous.as_ref().is_none_or(|p| p <= &current),
            "归并顺序异常"
        );
        previous = Some(current);
        indices.push((slots[i], rows[i]));
        count += 1;
        rows[i] += 1;
        if rows[i] == batches[i].num_rows() {
            if let Some(next) = readers[i].next() {
                batches[i] = next?;
                rows[i] = 0;
                slots[i] = pool.len();
                pool.push(batches[i].clone());
            }
        }
        if rows[i] < batches[i].num_rows() {
            heap.push(Reverse((key(&batches[i], rows[i]), i)));
        }
        if indices.len() == WRITE_ROWS {
            flush_merge(&mut output, &pool, &mut indices)?;
            pool.clone_from(&batches);
            for (i, slot) in slots.iter_mut().enumerate() {
                *slot = i;
            }
        }
    }
    flush_merge(&mut output, &pool, &mut indices)?;
    output.close()?;
    Ok(count)
}

pub fn sort_file(source: &Path, work: &Path) -> Result<()> {
    sort_with_limits(source, work, RUN_ROWS, FAN_IN)
}

fn sort_with_limits(source: &Path, work: &Path, run_rows: usize, fan_in: usize) -> Result<()> {
    ensure!(run_rows > 0 && fan_in >= 2, "排序参数无效");
    fs::create_dir(work).context("排序临时目录已存在")?;
    let builder = ParquetRecordBatchReaderBuilder::try_new(File::open(source)?)?;
    let expected = builder.metadata().file_metadata().num_rows() as u64;
    let schema = builder.schema().clone();
    let reader = builder.with_batch_size(run_rows).build()?;
    let mut runs = Vec::new();
    let mut count = 0;
    for (i, batch) in reader.enumerate() {
        let batch = batch?;
        for name in ["symbol", "snapshot_time", "source_row_no"] {
            ensure!(
                batch
                    .column_by_name(name)
                    .context("缺少排序键")?
                    .null_count()
                    == 0,
                "排序键为空"
            );
        }
        let keys: Vec<_> = (0..batch.num_rows()).map(|r| key(&batch, r)).collect();
        let mut indices: Vec<u32> = (0..batch.num_rows() as u32).collect();
        indices.sort_unstable_by(|a, b| keys[*a as usize].cmp(&keys[*b as usize]));
        let sorted = take_record_batch(&batch, &UInt32Array::from(indices))?;
        let path = work.join(format!("run_0_{i}.parquet"));
        let mut out = writer(&path, schema.clone(), false)?;
        out.write(&sorted)?;
        out.close()?;
        count += batch.num_rows() as u64;
        runs.push(path);
    }
    ensure!(count == expected && count > 0, "排序输入行数不符或为空");
    eprintln!(
        "排序 {}：{count}行，{}个分片，最多{fan_in}路归并",
        source.display(),
        runs.len()
    );
    let mut pass = 1;
    while runs.len() > fan_in {
        let mut next = Vec::new();
        let mut merged = 0;
        for (i, chunk) in runs.chunks(fan_in).enumerate() {
            let path = work.join(format!("run_{pass}_{i}.parquet"));
            merged += merge(chunk, &path, schema.clone(), false)?;
            for old in chunk {
                fs::remove_file(old)?;
            }
            next.push(path);
        }
        ensure!(merged == expected, "归并中间行数不符");
        runs = next;
        eprintln!("归并第{pass}轮完成，剩余{}个分片", runs.len());
        pass += 1;
    }
    let target = work.join("sorted.parquet");
    ensure!(
        merge(&runs, &target, schema, true)? == expected,
        "归并输出行数不符"
    );
    let actual = ParquetRecordBatchReaderBuilder::try_new(File::open(&target)?)?
        .metadata()
        .file_metadata()
        .num_rows();
    ensure!(actual as u64 == expected, "Parquet行数不符");
    fs::rename(target, source)?;
    fs::remove_dir_all(work)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use arrow_array::{ArrayRef, Float64Array};
    use arrow_schema::{DataType, Field, Schema};
    use std::{
        sync::Arc,
        time::{SystemTime, UNIX_EPOCH},
    };

    #[test]
    fn multipass_merge_preserves_rows_nulls_bits_and_ties() -> Result<()> {
        let root = std::env::temp_dir().join(format!(
            "quantstone-sort-{}-{}",
            std::process::id(),
            SystemTime::now().duration_since(UNIX_EPOCH)?.as_nanos()
        ));
        fs::create_dir(&root)?;
        let path = root.join("input.parquet");
        let schema = Arc::new(Schema::new(vec![
            Field::new("symbol", DataType::Utf8, false),
            Field::new("snapshot_time", DataType::Int64, false),
            Field::new("source_row_no", DataType::Int64, false),
            Field::new("price", DataType::Float64, true),
            Field::new("duration", DataType::Utf8, true),
        ]));
        let n = 40003;
        let batch = RecordBatch::try_new(
            schema.clone(),
            vec![
                Arc::new(StringArray::from_iter_values(
                    (0..n).map(|i| format!("{:06}", 600000 + (i * 13) % 19)),
                )) as ArrayRef,
                Arc::new(Int64Array::from_iter_values((0..n).map(|i| (n - i) % 11))),
                Arc::new(Int64Array::from_iter_values(0..n)),
                Arc::new(Float64Array::from_iter((0..n).map(|i| match i % 4 {
                    0 => None,
                    1 => Some(-0.0),
                    2 => Some(0.0),
                    _ => Some(i as f64 / 10.0),
                }))),
                Arc::new(StringArray::from_iter((0..n).map(|i| {
                    if i % 3 == 0 {
                        None
                    } else {
                        Some("18446744073709551615")
                    }
                }))),
            ],
        )?;
        // 输入不声明排序元数据。
        let mut input = ArrowWriter::try_new(File::create_new(&path)?, schema, None)?;
        input.write(&batch)?;
        input.close()?;
        sort_with_limits(&path, &root.join("work"), 5000, 2)?;
        assert!(!root.join("work").exists());
        let mut indices: Vec<u32> = (0..n as u32).collect();
        indices.sort_unstable_by_key(|i| key(&batch, *i as usize));
        let expected = take_record_batch(&batch, &UInt32Array::from(indices))?;
        let builder = ParquetRecordBatchReaderBuilder::try_new(File::open(&path)?)?;
        assert_eq!(
            builder
                .metadata()
                .row_group(0)
                .sorting_columns()
                .unwrap()
                .len(),
            3
        );
        let mut offset = 0;
        for actual in builder.with_batch_size(777).build()? {
            let actual = actual?;
            let reference = expected.slice(offset, actual.num_rows());
            assert_eq!(actual, reference);
            let floats = actual
                .column(3)
                .as_any()
                .downcast_ref::<Float64Array>()
                .unwrap();
            let original = reference
                .column(3)
                .as_any()
                .downcast_ref::<Float64Array>()
                .unwrap();
            for i in 0..floats.len() {
                if !floats.is_null(i) {
                    assert_eq!(floats.value(i).to_bits(), original.value(i).to_bits());
                }
            }
            offset += actual.num_rows();
        }
        assert_eq!(offset, n as usize);
        fs::remove_dir_all(root)?;
        Ok(())
    }
}
