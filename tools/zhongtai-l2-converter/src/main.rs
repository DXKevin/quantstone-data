mod external_sort;

use anyhow::{bail, ensure, Context, Result};
use arrow_array::{builder::*, ArrayRef, RecordBatch};
use arrow_schema::{DataType, Field, Schema};
use chrono::NaiveDate;
use parquet::{arrow::ArrowWriter, basic::Compression, file::properties::WriterProperties};
use std::{
    fs::{self, File},
    io::{BufRead, BufReader},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::Arc,
    time::Instant,
};

const BATCH: usize = 16384;
fn kind(code: &str) -> Option<usize> {
    if ["600", "601", "603", "605", "688", "689"]
        .iter()
        .any(|p| code.starts_with(p))
    {
        Some(0)
    } else if [
        "510", "511", "512", "513", "515", "516", "517", "518", "520", "530", "551", "560", "561",
        "562", "563", "588", "589",
    ]
    .iter()
    .any(|p| code.starts_with(p))
    {
        Some(1)
    } else {
        None
    }
}
fn schema() -> Arc<Schema> {
    let specs: serde_json::Value = serde_json::from_str(include_str!("../schema.json")).unwrap();
    Arc::new(Schema::new(
        specs
            .as_array()
            .unwrap()
            .iter()
            .map(|s| {
                let t = match s["data_type"].as_str().unwrap() {
                    "string" => DataType::Utf8,
                    "date" => DataType::Date32,
                    "int32" => DataType::Int32,
                    "int64" => DataType::Int64,
                    "float64" => DataType::Float64,
                    _ => unreachable!(),
                };
                Field::new(
                    s["name"].as_str().unwrap(),
                    t,
                    s["nullable"].as_bool().unwrap(),
                )
            })
            .collect::<Vec<_>>(),
    ))
}
enum Col {
    S(StringBuilder),
    I(Int64Builder),
    J(Int32Builder),
    D(Date32Builder),
    F(Float64Builder),
}
impl Col {
    fn new(t: &DataType) -> Self {
        match t {
            DataType::Utf8 => Self::S(StringBuilder::new()),
            DataType::Int64 => Self::I(Int64Builder::new()),
            DataType::Int32 => Self::J(Int32Builder::new()),
            DataType::Date32 => Self::D(Date32Builder::new()),
            DataType::Float64 => Self::F(Float64Builder::new()),
            _ => unreachable!(),
        }
    }
    fn push(&mut self, v: Option<&str>) -> Result<()> {
        let v = v.filter(|s| !s.is_empty());
        match self {
            Self::S(b) => b.append_option(v),
            Self::I(b) => b.append_option(v.map(str::parse::<i64>).transpose()?),
            Self::J(b) => b.append_option(v.map(str::parse::<i32>).transpose()?),
            Self::D(b) => b.append_option(v.map(str::parse::<i32>).transpose()?),
            Self::F(b) => {
                let n = v.map(str::parse::<f64>).transpose()?;
                ensure!(n.is_none_or(f64::is_finite), "非有限数值");
                b.append_option(n)
            }
        };
        Ok(())
    }
    fn finish(&mut self) -> ArrayRef {
        match self {
            Self::S(b) => Arc::new(b.finish()),
            Self::I(b) => Arc::new(b.finish()),
            Self::J(b) => Arc::new(b.finish()),
            Self::D(b) => Arc::new(b.finish()),
            Self::F(b) => Arc::new(b.finish()),
        }
    }
}
struct Output {
    cols: Vec<Col>,
    writer: ArrowWriter<File>,
    schema: Arc<Schema>,
    rows: u64,
    pending: usize,
}
impl Output {
    fn new(path: &Path, schema: Arc<Schema>) -> Result<Self> {
        let props = WriterProperties::builder()
            .set_compression(Compression::ZSTD(Default::default()))
            .set_max_row_group_row_count(Some(65536))
            .build();
        Ok(Self {
            cols: schema
                .fields()
                .iter()
                .map(|f| Col::new(f.data_type()))
                .collect(),
            writer: ArrowWriter::try_new(File::create(path)?, schema.clone(), Some(props))?,
            schema,
            rows: 0,
            pending: 0,
        })
    }
    fn append(&mut self, values: &[Option<&str>]) -> Result<()> {
        for (i, (col, v)) in self.cols.iter_mut().zip(values).enumerate() {
            col.push(*v)
                .with_context(|| format!("字段 {}", self.schema.field(i).name()))?;
        }
        self.rows += 1;
        self.pending += 1;
        if self.pending == BATCH {
            self.flush()?;
        }
        Ok(())
    }
    fn flush(&mut self) -> Result<()> {
        if self.pending > 0 {
            let arrays = self.cols.iter_mut().map(Col::finish).collect();
            self.writer
                .write(&RecordBatch::try_new(self.schema.clone(), arrays)?)?;
            self.pending = 0;
        }
        Ok(())
    }
    fn close(mut self) -> Result<u64> {
        self.flush()?;
        self.writer.close()?;
        Ok(self.rows)
    }
}
struct Process(Child);
impl Drop for Process {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}
// HEAD版本并不等于快照布局版本：v2文件在2021-12-01之前仍使用194列。
fn snapshot_width(version: &str, date: &str) -> Result<usize> {
    let day = NaiveDate::parse_from_str(date, "%Y%m%d")?;
    match version {
        "v1" => Ok(194),
        "v2" if day >= NaiveDate::from_ymd_opt(2021, 4, 26).unwrap()
            && day < NaiveDate::from_ymd_opt(2021, 12, 1).unwrap() =>
        {
            Ok(194)
        }
        "v2" => Ok(201),
        _ => bail!("不支持版本 {version}"),
    }
}

fn read_archive(path: &Path, auction: bool, date: &str, outputs: &mut [Output]) -> Result<()> {
    let mut child = Process(
        Command::new("7z")
            .args(["x", "-so"])
            .arg(path)
            .stdout(Stdio::piped())
            .stderr(Stdio::inherit())
            .spawn()?,
    );
    let mut reader = BufReader::with_capacity(1024 * 1024, child.0.stdout.take().unwrap());
    let mut header = String::new();
    reader.read_line(&mut header)?;
    let version = header
        .trim()
        .split(',')
        .next()
        .unwrap_or("")
        .strip_prefix("HEAD:")
        .context("缺少 HEAD 版本")?;
    let width = if auction {
        6
    } else {
        snapshot_width(version, date)?
    };
    let day = NaiveDate::parse_from_str(date, "%Y%m%d")?;
    let days = (day - NaiveDate::from_ymd_opt(1970, 1, 1).unwrap())
        .num_days()
        .to_string();
    let mut csv = csv::ReaderBuilder::new()
        .has_headers(false)
        .flexible(true)
        .from_reader(reader);
    let mut record = csv::StringRecord::new();
    let mut line = 1u64;
    while csv.read_record(&mut record)? {
        line += 1;
        ensure!(
            record.len() == width,
            "{} 行 {line}: 预期 {width} 列，实际 {}",
            path.display(),
            record.len()
        );
        let Some(k) = kind(&record[0]) else { continue };
        ensure!(
            record[1].len() == 14 && record[1].starts_with(date),
            "日期或时间不匹配，行 {line}"
        );
        NaiveDate::parse_from_str(&record[1][..8], "%Y%m%d")?;
        chrono::NaiveTime::parse_from_str(&record[1][8..], "%H%M%S")?;
        let seq = outputs[k].rows.to_string();
        let mut values = [None; 209];
        values[0] = Some(&record[0]);
        values[1] = Some(&days);
        values[2] = Some(&record[1]);
        values[208] = Some(&seq);
        if auction {
            values[10] = Some("OCALL");
            values[202] = Some("auction");
            for j in 2..6 {
                values[202 + j] = Some(&record[j]);
            }
        } else {
            for j in 2..width {
                values[j + 1] = Some(&record[j]);
            }
            values[202] = Some("snapshot");
            values[203] = Some(version);
        }
        outputs[k]
            .append(&values)
            .with_context(|| format!("{} 行 {line}", path.display()))?;
        if (outputs[0].rows + outputs[1].rows).is_multiple_of(1_000_000) {
            eprintln!("{date}: stock={} etf={}", outputs[0].rows, outputs[1].rows);
        }
    }
    ensure!(child.0.wait()?.success(), "7z 解压失败 {}", path.display());
    Ok(())
}
fn convert(source: &Path, root: &Path) -> Result<()> {
    let date = source
        .file_name()
        .and_then(|s| s.to_str())
        .context("日期目录无效")?;
    NaiveDate::parse_from_str(date, "%Y%m%d")?;
    ensure!(source.join("Snapshot.7z.001").is_file(), "缺少 Snapshot");
    fs::create_dir_all(root)?;
    let target = root.join(date);
    ensure!(!target.exists(), "输出已存在：{}", target.display());
    let temporary = root.join(format!(".{date}.partial"));
    fs::create_dir(&temporary).context("临时目录已存在，请检查上次结果")?;
    let result = (|| -> Result<()> {
        let s = schema();
        let mut outputs = vec![
            Output::new(&temporary.join("l2_depth_stock.parquet"), s.clone())?,
            Output::new(&temporary.join("l2_depth_etf.parquet"), s)?,
        ];
        let start = Instant::now();
        let auction = source.join("Auction.7z.001");
        if auction.exists() {
            read_archive(&auction, true, date, &mut outputs)?;
        }
        read_archive(&source.join("Snapshot.7z.001"), false, date, &mut outputs)?;
        let mut counts = Vec::new();
        for output in outputs {
            counts.push(output.close()?);
        }
        ensure!(counts.iter().all(|n| *n > 0), "股票或 ETF 输出为空");
        for kind in ["stock", "etf"] {
            let path = temporary.join(format!("l2_depth_{kind}.parquet"));
            external_sort::sort_file(&path, &temporary.join(format!("sort_{kind}")))?;
        }
        fs::rename(&temporary, &target)?;
        eprintln!(
            "完成 {date}: stock={} etf={} elapsed={:.2}s",
            counts[0],
            counts[1],
            start.elapsed().as_secs_f64()
        );
        Ok(())
    })();
    if result.is_err() {
        let _ = fs::remove_dir_all(&temporary);
    }
    result
}
fn main() -> Result<()> {
    let args: Vec<_> = std::env::args().skip(1).collect();
    ensure!(
        args.len() == 2,
        "用法：zhongtai-l2-converter 原始YYYYMMDD目录 输出根目录"
    );
    convert(&PathBuf::from(&args[0]), &PathBuf::from(&args[1]))
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn schema_layout() {
        let s = schema();
        assert_eq!(s.fields().len(), 209);
        assert_eq!(s.field(201).name(), "num_image_status");
        assert_eq!(s.field(204).name(), "auction_price");
    }
    #[test]
    fn invalid_number_rejected() {
        assert!(Col::I(Int64Builder::new()).push(Some("1.2")).is_err());
        assert!(Col::F(Float64Builder::new()).push(Some("NaN")).is_err());
    }
}

#[cfg(test)]
mod layout_tests {
    use super::*;
    use arrow_array::{Array, StringArray};
    use parquet::arrow::arrow_reader::ParquetRecordBatchReaderBuilder;
    use std::sync::atomic::{AtomicUsize, Ordering};

    static NEXT: AtomicUsize = AtomicUsize::new(0);

    fn check(version: &str, date: &str, widths: &[usize], succeeds: bool) {
        let root = std::env::temp_dir().join(format!(
            "sh-layout-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir(&root).unwrap();
        let mut contents = format!("HEAD:{version},fixture\n");
        for width in widths {
            let mut row = vec!["0".to_string(); *width];
            row[0] = "600000".into();
            row[1] = format!("{date}093000");
            contents.push_str(&row.join(","));
            contents.push('\n');
        }
        fs::write(root.join("Snapshot.csv"), contents).unwrap();
        assert!(Command::new("7z")
            .current_dir(&root)
            .args(["a", "Snapshot.7z", "Snapshot.csv"])
            .stdout(Stdio::null())
            .status()
            .unwrap()
            .success());
        let output = root.join("stock.parquet");
        let mut outputs = vec![
            Output::new(&output, schema()).unwrap(),
            Output::new(&root.join("etf.parquet"), schema()).unwrap(),
        ];
        let result = read_archive(&root.join("Snapshot.7z"), false, date, &mut outputs);
        assert_eq!(
            result.is_ok(),
            succeeds,
            "{version}/{date}/{widths:?}: {result:?}"
        );
        for out in outputs {
            out.close().unwrap();
        }
        if succeeds {
            let mut reader = ParquetRecordBatchReaderBuilder::try_new(File::open(output).unwrap())
                .unwrap()
                .build()
                .unwrap();
            let batch = reader.next().unwrap().unwrap();
            assert_eq!(batch.num_rows(), widths.len());
            assert_eq!(batch.num_columns(), 209);
            for index in 195..202 {
                assert_eq!(batch.column(index).is_null(0), widths[0] == 194);
            }
            let versions = batch
                .column(203)
                .as_any()
                .downcast_ref::<StringArray>()
                .unwrap();
            assert_eq!(versions.value(0), version);
        }
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn supported_layouts_preserve_version_and_null_tail() {
        check("v1", "20210423", &[194], true);
        check("v2", "20210426", &[194, 194], true);
        check("v2", "20211130", &[194], true);
        check("v2", "20211201", &[201], true);
    }

    #[test]
    fn wrong_date_unknown_width_and_mixed_layout_are_rejected() {
        check("v2", "20210425", &[194], false);
        check("v2", "20211201", &[194], false);
        check("v2", "20210426", &[193], false);
        check("v2", "20210426", &[194, 201], false);
        check("v3", "20210426", &[194], false);
    }
}
