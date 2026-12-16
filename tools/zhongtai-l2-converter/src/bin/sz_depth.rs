//! 深市旧版：有界外部排序、严格一对一full outer join，原始包只读。
use anyhow::{bail, ensure, Context, Result};
use arrow_array::{builder::*, ArrayRef, RecordBatch};
use arrow_schema::{DataType, Field, Schema, TimeUnit};
use chrono::{NaiveDate, NaiveTime};
use parquet::{
    arrow::ArrowWriter,
    basic::{Compression, ZstdLevel},
    file::properties::WriterProperties,
};
use serde_json::{json, Value};
use std::{
    fs::{self, File},
    io::{BufRead, BufReader, BufWriter, Write},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::Arc,
};

const BATCH: usize = 8192;
const BASE: usize = 14;
const DEPTH: usize = BASE + 16;
fn kind(code: &str) -> Option<usize> {
    if ["000", "001", "002", "003", "300", "301"]
        .iter()
        .any(|x| code.starts_with(x))
    {
        Some(0)
    } else if code.starts_with("159") {
        Some(1)
    } else {
        None
    }
}
fn date(s: &str) -> Result<NaiveDate> {
    ensure!(
        s.len() == 8 && s.bytes().all(|b| b.is_ascii_digit()),
        "日期必须为YYYYMMDD"
    );
    Ok(NaiveDate::parse_from_str(s, "%Y%m%d")?)
}
// 无时区的本地墙钟时间；不是把上海时间误标成UTC。
fn timestamp(day: NaiveDate, raw: &str, milliseconds: bool) -> Result<Option<i64>> {
    ensure!(
        !raw.is_empty() && raw.bytes().all(|b| b.is_ascii_digit()),
        "非法时间 {raw:?}"
    );
    let n: u64 = raw.parse()?;
    if milliseconds && n == 0 {
        return Ok(None);
    }
    let seconds = if milliseconds { n / 1000 } else { n };
    let milli = if milliseconds { n % 1000 } else { 0 };
    ensure!(seconds <= 235959, "时间越界 {raw}");
    let t = NaiveTime::from_hms_milli_opt(
        (seconds / 10000) as u32,
        ((seconds / 100) % 100) as u32,
        (seconds % 100) as u32,
        milli as u32,
    )
    .context("非法时分秒")?;
    Ok(Some(day.and_time(t).and_utc().timestamp_millis()))
}
fn schema() -> Arc<Schema> {
    let fields: Value = serde_json::from_str(include_str!("../../sz-legacy-schema.json")).unwrap();
    Arc::new(Schema::new(
        fields
            .as_array()
            .unwrap()
            .iter()
            .map(|f| {
                let t = match f["data_type"].as_str().unwrap() {
                    "string" => DataType::Utf8,
                    "int64" => DataType::Int64,
                    "float64" => DataType::Float64,
                    "date" => DataType::Date32,
                    "timestamp_ms" => DataType::Timestamp(TimeUnit::Millisecond, None),
                    _ => unreachable!(),
                };
                Field::new(
                    f["name"].as_str().unwrap(),
                    t,
                    f["nullable"].as_bool().unwrap(),
                )
            })
            .collect::<Vec<_>>(),
    ))
}
enum Col {
    S(StringBuilder),
    I(Int64Builder),
    F(Float64Builder),
    D(Date32Builder),
    T(TimestampMillisecondBuilder),
}
impl Col {
    fn new(t: &DataType) -> Self {
        match t {
            DataType::Utf8 => Self::S(StringBuilder::new()),
            DataType::Int64 => Self::I(Int64Builder::new()),
            DataType::Float64 => Self::F(Float64Builder::new()),
            DataType::Date32 => Self::D(Date32Builder::new()),
            DataType::Timestamp(_, _) => Self::T(TimestampMillisecondBuilder::new()),
            _ => unreachable!(),
        }
    }
    fn push(&mut self, v: Option<&str>) -> Result<()> {
        // 空字符串与缺失行不同：队列原本为空时仍保留空字符串。
        match self {
            Self::S(b) => b.append_option(v),
            Self::I(b) => b.append_option(
                v.filter(|s| !s.is_empty())
                    .map(str::parse::<i64>)
                    .transpose()?,
            ),
            Self::D(b) => b.append_option(v.map(str::parse::<i32>).transpose()?),
            Self::T(b) => b.append_option(v.map(str::parse::<i64>).transpose()?),
            Self::F(b) => {
                let n = v
                    .filter(|s| !s.is_empty())
                    .map(str::parse::<f64>)
                    .transpose()?;
                ensure!(n.is_none_or(f64::is_finite), "非有限数值");
                b.append_option(n);
            }
        };
        Ok(())
    }
    fn finish(&mut self) -> ArrayRef {
        match self {
            Self::S(b) => Arc::new(b.finish()),
            Self::I(b) => Arc::new(b.finish()),
            Self::F(b) => Arc::new(b.finish()),
            Self::D(b) => Arc::new(b.finish()),
            Self::T(b) => Arc::new(b.finish()),
        }
    }
}
struct Output {
    schema: Arc<Schema>,
    cols: Vec<Col>,
    writer: ArrowWriter<File>,
    pending: usize,
    rows: u64,
}
impl Output {
    fn new(path: &Path) -> Result<Self> {
        let schema = schema();
        let cols = schema
            .fields()
            .iter()
            .map(|f| Col::new(f.data_type()))
            .collect();
        let props = WriterProperties::builder()
            .set_compression(Compression::ZSTD(ZstdLevel::try_new(3)?))
            .set_max_row_group_row_count(Some(262144))
            .set_max_row_group_bytes(Some(256 * 1024 * 1024))
            .build();
        let writer = ArrowWriter::try_new(File::create_new(path)?, schema.clone(), Some(props))?;
        Ok(Self {
            schema,
            cols,
            writer,
            pending: 0,
            rows: 0,
        })
    }
    fn append(&mut self, v: &[Option<String>]) -> Result<()> {
        ensure!(v.len() == self.cols.len(), "输出字段数量不符");
        for (i, (c, x)) in self.cols.iter_mut().zip(v).enumerate() {
            ensure!(
                x.is_some() || self.schema.field(i).is_nullable(),
                "必填字段为空"
            );
            c.push(x.as_deref())
                .with_context(|| format!("字段 {}", self.schema.field(i).name()))?;
        }
        self.pending += 1;
        self.rows += 1;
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
fn archive(root: &Path, name: &str) -> Result<Option<PathBuf>> {
    let plain = root.join(format!("{name}.7z"));
    let split = root.join(format!("{name}.7z.001"));
    ensure!(
        !(plain.exists() && split.exists()),
        "同名压缩包与分卷并存：{name}"
    );
    if plain.is_file() {
        return Ok(Some(plain));
    }
    let mut volumes = fs::read_dir(root)?
        .filter_map(|e| e.ok())
        .filter_map(|e| {
            let n = e.file_name().to_string_lossy().to_string();
            n.strip_prefix(&format!("{name}.7z."))
                .and_then(|s| s.parse::<usize>().ok())
        })
        .collect::<Vec<_>>();
    volumes.sort_unstable();
    if !volumes.is_empty() {
        ensure!(
            volumes == (1..=volumes.len()).collect::<Vec<_>>(),
            "分卷编号不连续：{name}"
        );
        ensure!(split.is_file(), "缺首分卷");
        return Ok(Some(split));
    }
    Ok(None)
}
fn inputs(root: &Path, day: &str, table: &str) -> Result<Vec<PathBuf>> {
    let stem = format!("SZL2_{table}_{day}");
    let whole = archive(root, &stem)?;
    let am = archive(root, &format!("{stem}_AM"))?;
    let pm = archive(root, &format!("{stem}_PM"))?;
    match (whole, am, pm) {
        (Some(p), None, None) => Ok(vec![p]),
        (None, Some(a), Some(p)) => Ok(vec![a, p]),
        _ => bail!("{table}必须是完整全天包或完整AM/PM，不能混用/缺失"),
    }
}
fn stage(
    path: &Path,
    side: usize,
    day: &str,
    file_id: usize,
    out: &mut impl Write,
) -> Result<Value> {
    let mut p = Process(
        Command::new("7z")
            .args(["x", "-so", "-pcninfo"])
            .arg(path)
            .stdout(Stdio::piped())
            .stderr(Stdio::inherit())
            .spawn()?,
    );
    let mut input = BufReader::with_capacity(1024 * 1024, p.0.stdout.take().unwrap());
    let mut line = String::new();
    let mut rows = 0u64;
    let mut selected = [0u64; 2];
    let mut excluded = 0;
    let d = date(day)?;
    loop {
        line.clear();
        if input.read_line(&mut line)? == 0 {
            break;
        }
        rows += 1;
        let raw = line.trim_end_matches(['\n', '\r']);
        let c: Vec<_> = raw.split('\t').collect();
        ensure!(
            c.len() == if side == 0 { 20 } else { 50 },
            "{} 行{rows}字段数错误：{}",
            path.display(),
            c.len()
        );
        ensure!(c[0] == day, "交易日期不一致 {} 行{rows}", path.display());
        ensure!(
            c[2].len() == 6 && c[2].bytes().all(|b| b.is_ascii_digit()),
            "证券代码格式异常"
        );
        let Some(k) = kind(c[2]) else {
            excluded += 1;
            continue;
        };
        timestamp(d, c[1], false)
            .with_context(|| format!("{} 行{rows}发送时间", path.display()))?;
        timestamp(d, c[3], true).with_context(|| format!("{} 行{rows}生成时间", path.display()))?;
        let send: u64 = c[1].parse()?;
        let generated: u64 = c[3].parse()?;
        // 固定宽度字典序等同数值序；原始文本仍完整保留在末尾。
        writeln!(
            out,
            "{}\t{send:06}\t{generated:09}\t{side}\t{file_id}\t{rows}\t{raw}",
            c[2]
        )?;
        selected[k] += 1;
    }
    ensure!(
        p.0.wait()?.success(),
        "7z完整性校验失败：{}",
        path.display()
    );
    ensure!(rows > 0, "空压缩包：{}", path.display());
    eprintln!(
        "读取完成 {}：总{rows}行，股票{} ETF{}",
        path.display(),
        selected[0],
        selected[1]
    );
    Ok(
        json!({"file":path.file_name().unwrap().to_string_lossy(),"side":side,"rows":rows,"selected":selected,"excluded":excluded}),
    )
}
#[derive(Debug)]
struct Row {
    key: (String, u64, u64),
    side: usize,
    file: usize,
    line: u64,
    values: Vec<String>,
}
fn staged(raw: &str) -> Result<Row> {
    let c: Vec<_> = raw.trim_end_matches(['\r', '\n']).split('\t').collect();
    ensure!(c.len() >= 26, "临时记录损坏");
    let side: usize = c[3].parse()?;
    ensure!(side < 2, "临时来源错误");
    ensure!(
        c.len() == 6 + if side == 0 { 20 } else { 50 },
        "临时字段数错误"
    );
    Ok(Row {
        key: (c[0].into(), c[1].parse()?, c[2].parse()?),
        side,
        file: c[4].parse()?,
        line: c[5].parse()?,
        values: c[6..].iter().map(|s| s.to_string()).collect(),
    })
}
fn emit(
    group: &[Row],
    files: &[PathBuf],
    d: NaiveDate,
    outputs: &mut [Output],
    stats: &mut [[u64; 3]; 2],
) -> Result<()> {
    ensure!(!group.is_empty() && group.len() <= 2, "关联组异常");
    let mut sides: [Option<&Row>; 2] = [None, None];
    for row in group {
        ensure!(
            sides[row.side].is_none(),
            "重复关联键 {:?}；{}:{}，不得多对多关联",
            row.key,
            files[row.file].display(),
            row.line
        );
        sides[row.side] = Some(row);
    }
    let r = &group[0];
    let k = kind(&r.key.0).context("未知分类")?;
    let status = if sides[0].is_some() && sides[1].is_some() {
        0
    } else if sides[0].is_some() {
        1
    } else {
        2
    };
    let mut v = vec![None; 76];
    v[0] = Some(r.key.0.clone());
    v[1] = Some(
        (d - NaiveDate::from_ymd_opt(1970, 1, 1).unwrap())
            .num_days()
            .to_string(),
    );
    v[2] = timestamp(d, &r.values[3], true)?.map(|x| x.to_string());
    v[3] = timestamp(d, &r.values[1], false)?.map(|x| x.to_string());
    v[4] = Some("sz_legacy".into());
    v[5] = Some(["matched", "base_only", "depth_only"][status].into());
    for (side, row) in sides.iter().enumerate() {
        if let Some(row) = row {
            let i = 6 + side * 4;
            v[i] = Some(
                files[row.file]
                    .file_name()
                    .unwrap()
                    .to_string_lossy()
                    .to_string(),
            );
            v[i + 1] = Some(row.line.to_string());
            v[i + 2] = Some(row.values[3].clone());
            v[i + 3] = Some(row.values[1].clone());
        }
    }
    if let Some(b) = sides[0] {
        for j in 4..20 {
            v[BASE + j - 4] = Some(b.values[j].clone());
        }
    }
    if let Some(b) = sides[1] {
        for i in 0..10 {
            v[DEPTH + i] = Some(b.values[13 - i].clone()); // 卖价十到一 -> 一到十
            v[DEPTH + 10 + i] = Some(b.values[24 + i].clone()); // XTP更正：卖量一到十
            v[DEPTH + 20 + i] = Some(b.values[14 + i].clone());
            v[DEPTH + 30 + i] = Some(b.values[34 + i].clone());
        }
        for i in 0..6 {
            v[DEPTH + 40 + i] = Some(b.values[44 + i].clone());
        }
    }
    outputs[k]
        .append(&v)
        .with_context(|| format!("关联键 {:?}", r.key))?;
    stats[k][status] += 1;
    Ok(())
}
fn convert(source: &Path, day: &str, root: &Path) -> Result<()> {
    let d = date(day)?;
    ensure!(day < "20160509", "此转换器仅支持20160509前旧版");
    let source = source.canonicalize()?;
    // 先解析既有父目录/符号链接并验证边界，再创建输出目录，避免误写原始目录。
    let root = if root.exists() {
        root.canonicalize()?
    } else {
        let parent = root
            .parent()
            .filter(|p| !p.as_os_str().is_empty())
            .unwrap_or(Path::new("."));
        parent
            .canonicalize()
            .context("输出根的父目录必须存在")?
            .join(root.file_name().context("输出根目录名无效")?)
    };
    ensure!(
        !root.starts_with(&source) && !source.starts_with(&root),
        "源目录与输出根不能互相包含"
    );
    fs::create_dir_all(&root)?;
    let mut files = inputs(&source, day, "SNAPSHOT")?;
    let split = files.len();
    files.extend(inputs(&source, day, "SNAPSHOTDW")?);
    let target = root.join(day);
    ensure!(!target.exists(), "拒绝覆盖已有日期");
    let tmp = root.join(format!(".{day}.partial"));
    fs::create_dir(&tmp).context("临时目录已存在，请先检查失败记录")?;
    let result = (|| -> Result<()> {
        let mut w = BufWriter::with_capacity(1024 * 1024, File::create_new(tmp.join("join.tsv"))?);
        let mut input_stats = Vec::new();
        for (i, p) in files.iter().enumerate() {
            input_stats.push(stage(p, usize::from(i >= split), day, i, &mut w)?);
        }
        w.flush()?;
        drop(w);
        eprintln!("开始有界外部排序（256MiB缓冲）");
        let status = Command::new("sort")
            .env("LC_ALL", "C")
            .args([
                "--parallel=1",
                "-S",
                "256M",
                "-t",
                "\t",
                "-k1,1",
                "-k2,2",
                "-k3,3",
                "-k4,4",
            ])
            .arg("-T")
            .arg(&tmp)
            .arg("-o")
            .arg(tmp.join("sorted.tsv"))
            .arg(tmp.join("join.tsv"))
            .status()?;
        ensure!(status.success(), "外部排序失败");
        fs::remove_file(tmp.join("join.tsv"))?;
        let mut outputs = vec![
            Output::new(&tmp.join("l2_depth_stock.parquet"))?,
            Output::new(&tmp.join("l2_depth_etf.parquet"))?,
        ];
        let mut stats = [[0u64; 3]; 2];
        let mut group: Vec<Row> = Vec::new();
        let mut count = 0u64;
        let input = BufReader::with_capacity(1024 * 1024, File::open(tmp.join("sorted.tsv"))?);
        for line in input.lines() {
            let row = staged(&line?)?;
            if let Some(prev) = group.first() {
                ensure!(prev.key <= row.key, "排序顺序异常");
                if prev.key != row.key {
                    emit(&group, &files, d, &mut outputs, &mut stats)?;
                    group.clear();
                }
            }
            if group.iter().any(|x| x.side == row.side) {
                bail!(
                    "重复关联键 {:?}；{}:{}；已有来源 {:?}",
                    row.key,
                    files[row.file].display(),
                    row.line,
                    group
                        .iter()
                        .map(|r| (files[r.file].file_name(), r.line))
                        .collect::<Vec<_>>()
                );
            }
            group.push(row);
            count += 1;
            if count.is_multiple_of(1_000_000) {
                eprintln!("合并已读{count}行");
            }
        }
        if !group.is_empty() {
            emit(&group, &files, d, &mut outputs, &mut stats)?;
        }
        let mut rows = Vec::new();
        for out in outputs {
            rows.push(out.close()?);
        }
        for k in 0..2 {
            let base: u64 = input_stats
                .iter()
                .filter(|x| x["side"] == 0)
                .map(|x| x["selected"][k].as_u64().unwrap())
                .sum();
            let depth: u64 = input_stats
                .iter()
                .filter(|x| x["side"] == 1)
                .map(|x| x["selected"][k].as_u64().unwrap())
                .sum();
            ensure!(
                stats[k][0] + stats[k][1] == base && stats[k][0] + stats[k][2] == depth,
                "关联行数不守恒"
            );
            ensure!(rows[k] == stats[k].iter().sum::<u64>(), "输出行数不守恒");
        }
        let report = json!({"trade_date":day,"source":source,"format":"sz_legacy","inputs":input_stats,"kinds":["stock","etf"],"status_order":["matched","base_only","depth_only"],"counts":stats,"output_rows":rows,"sort_keys":["symbol","send_time","raw_generated_time_numeric"],"time_semantics":"Asia/Shanghai local wall clock, no timezone; send precision seconds; invalid generated 0 -> null"});
        fs::write(tmp.join("review.json"), serde_json::to_vec_pretty(&report)?)?;
        fs::remove_file(tmp.join("sorted.tsv"))?;
        fs::rename(&tmp, &target)?;
        eprintln!("完成：{}", report);
        Ok(())
    })();
    if let Err(e) = &result {
        let _ = fs::write(tmp.join("error.txt"), format!("{e:#}\n"));
    }
    result
}
fn main() -> Result<()> {
    let args: Vec<_> = std::env::args().skip(1).collect();
    ensure!(
        args.len() == 3,
        "用法：zhongtai-sz-depth-converter 原始日目录 YYYYMMDD 输出根目录"
    );
    convert(Path::new(&args[0]), &args[1], Path::new(&args[2]))
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn times() {
        let d = date("20140102").unwrap();
        assert_eq!(timestamp(d, "0", true).unwrap(), None);
        assert!(timestamp(d, "126000", false).is_err());
        assert!(timestamp(d, "-1", true).is_err());
        assert_eq!(
            timestamp(d, "92500500", true).unwrap().unwrap()
                - timestamp(d, "92500", false).unwrap().unwrap(),
            500
        );
    }
    #[test]
    fn layout() {
        assert_eq!(schema().fields().len(), 76);
        assert_eq!(schema().field(DEPTH).name(), "offer_price_1");
        assert_eq!(kind("159902"), Some(1));
        assert_eq!(kind("200001"), None);
    }
}
