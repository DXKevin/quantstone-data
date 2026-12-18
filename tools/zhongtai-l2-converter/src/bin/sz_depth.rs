//! 深市新旧版：内存索引/有界外部排序、严格一对一full outer join，原始包只读。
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
    io::{BufRead, BufReader, BufWriter, Read, Write},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::Arc,
};

const BATCH: usize = 8192;
const BASE: usize = 14;
const DEPTH: usize = BASE + 16;
fn kind(code: &str) -> Option<usize> {
    if ["000", "001", "002", "003", "300", "301", "302"]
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
    if raw.len() == 17 {
        ensure!(
            raw[..8] == day.format("%Y%m%d").to_string(),
            "时间日期与交易日不一致"
        );
        if raw[8..].bytes().all(|b| b == b'0') {
            return Ok(Some(
                day.and_hms_opt(0, 0, 0)
                    .unwrap()
                    .and_utc()
                    .timestamp_millis(),
            ));
        }
        return timestamp(day, &raw[8..], true);
    }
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
// 仅旧版生成时间允许保留数字占位值；发送时间和新版日期/时间仍严格检查。
fn generated_timestamp(day: NaiveDate, raw: &str, modern: bool) -> Result<Option<i64>> {
    if modern {
        return timestamp(day, raw, true);
    }
    ensure!(
        !raw.is_empty() && raw.len() <= 10 && raw.bytes().all(|b| b.is_ascii_digit()),
        "旧版生成时间必须为1至10位无符号数字：{raw:?}"
    );
    Ok(timestamp(day, raw, true).ok().flatten())
}
fn send_timestamp(day: NaiveDate, raw: &str, modern: bool) -> Result<Option<i64>> {
    if !modern {
        return timestamp(day, raw, false);
    }
    ensure!(
        raw.len() == 17 && raw.bytes().all(|b| b.is_ascii_digit()),
        "新版发送时间必须17位数字"
    );
    timestamp(date(&raw[..8])?, raw, false)
}
fn schema() -> Arc<Schema> {
    let fields: Value = serde_json::from_str(include_str!(
        "../../../../src/quantstone_data/converters/zhongtai_sz_depth_schema.json"
    ))
    .unwrap();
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
                    "timestamp" => DataType::Timestamp(TimeUnit::Microsecond, None),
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
// 原供应商有把整数列序列化为100.000000的情况；禁止浮点中转/截断。
fn integer(raw: &str) -> Result<i64> {
    if let Some((whole, fraction)) = raw.split_once('.') {
        ensure!(
            !fraction.is_empty() && fraction.bytes().all(|b| b == b'0'),
            "整数列存在非零小数或非法文本"
        );
        return Ok(whole.parse()?);
    }
    Ok(raw.parse()?)
}
// 用户批准仅修复20161031两项总委托量；按十进制原文向零截断，不经浮点。
fn truncated_quantity(raw: &str) -> Result<(i64, bool)> {
    let (negative, text) = if let Some(s) = raw.strip_prefix('-') {
        (true, s)
    } else {
        (false, raw.strip_prefix('+').unwrap_or(raw))
    };
    let (mantissa, exponent) = match text.find(['e', 'E']) {
        Some(i) => (&text[..i], text[i + 1..].parse::<i32>()?),
        None => (text, 0),
    };
    let (whole, fraction) = mantissa.split_once('.').unwrap_or((mantissa, ""));
    ensure!(!whole.is_empty() || !fraction.is_empty(), "数量为空");
    ensure!(
        whole
            .bytes()
            .chain(fraction.bytes())
            .all(|b| b.is_ascii_digit()),
        "非法数量文本"
    );
    let digits = format!("{whole}{fraction}");
    let trimmed = digits.trim_start_matches('0');
    if trimmed.is_empty() {
        return Ok((0, false));
    }
    let position = whole.len() as i64 + i64::from(exponent) - (digits.len() - trimmed.len()) as i64;
    if position <= 0 {
        return Ok((0, true));
    }
    ensure!(position <= 19, "数量超出int64范围");
    let take = (position as usize).min(trimmed.len());
    let changed = trimmed[take..].bytes().any(|b| b != b'0');
    let mut integral = trimmed[..take].to_string();
    integral.extend(std::iter::repeat_n('0', position as usize - take));
    if negative {
        integral.insert(0, '-');
    }
    Ok((integral.parse()?, changed))
}
enum Col {
    S(StringBuilder),
    I(Int64Builder),
    F(Float64Builder),
    D(Date32Builder),
    T(TimestampMicrosecondBuilder),
}
impl Col {
    fn new(t: &DataType) -> Self {
        match t {
            DataType::Utf8 => Self::S(StringBuilder::new()),
            DataType::Int64 => Self::I(Int64Builder::new()),
            DataType::Float64 => Self::F(Float64Builder::new()),
            DataType::Date32 => Self::D(Date32Builder::new()),
            DataType::Timestamp(_, _) => Self::T(TimestampMicrosecondBuilder::new()),
            _ => unreachable!(),
        }
    }
    fn push(&mut self, v: Option<&str>) -> Result<()> {
        // 空字符串与缺失行不同：队列原本为空时仍保留空字符串。
        match self {
            Self::S(b) => b.append_option(v),
            Self::I(b) => b.append_option(v.filter(|s| !s.is_empty()).map(integer).transpose()?),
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
fn identical_archives(left: &Path, right: &Path) -> Result<bool> {
    let spawn = |path: &Path| -> Result<Process> {
        Ok(Process(
            Command::new("7z")
                .args(["x", "-so", "-pcninfo"])
                .arg(path)
                .stdout(Stdio::piped())
                .stderr(Stdio::inherit())
                .spawn()?,
        ))
    };
    let mut a = spawn(left)?;
    let mut b = spawn(right)?;
    let mut ar = BufReader::new(a.0.stdout.take().unwrap());
    let mut br = BufReader::new(b.0.stdout.take().unwrap());
    let mut ab = [0u8; 65536];
    let mut bb = [0u8; 65536];
    loop {
        let n = ar.read(&mut ab)?;
        if n == 0 {
            if br.read(&mut bb[..1])? != 0 {
                return Ok(false);
            }
            break;
        }
        if br.read_exact(&mut bb[..n]).is_err() || ab[..n] != bb[..n] {
            return Ok(false);
        }
    }
    ensure!(
        a.0.wait()?.success() && b.0.wait()?.success(),
        "重复压缩包完整性校验失败"
    );
    Ok(true)
}
fn archive(root: &Path, name: &str) -> Result<Option<PathBuf>> {
    let plain = root.join(format!("{name}.7z"));
    let split = root.join(format!("{name}.7z.001"));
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
        if plain.is_file() {
            ensure!(
                identical_archives(&plain, &split)?,
                "同名压缩包与分卷内容不同：{name}"
            );
            return Ok(Some(plain));
        }
        return Ok(Some(split));
    }
    Ok(plain.is_file().then_some(plain))
}
fn inputs(root: &Path, day: &str, table: &str) -> Result<Vec<PathBuf>> {
    if day >= "20160509" {
        let table = if table == "SNAPSHOT" {
            "hq_snap_spot"
        } else {
            "snap_level_spot"
        };
        return ["am", "pm"]
            .iter()
            .map(|part| archive(root, &format!("{part}_{table}"))?.context("新版缺上/下午包"))
            .collect();
    }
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
    out: &mut impl FnMut(Index, &str) -> Result<()>,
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
    let modern = day >= "20160509";
    let mut width = None;
    let mut selected = [0u64; 2];
    let mut prefixes = std::collections::BTreeMap::<String, u64>::new();
    let mut excluded = 0;
    let mut invalid_generated = [0u64; 2];
    let mut cross_day_send = [0u64; 2];
    let mut padded_empty_queue = [0u64; 2];
    let mut invalid_examples = Vec::new();
    let d = date(day)?;
    loop {
        line.clear();
        if input.read_line(&mut line)? == 0 {
            break;
        }
        rows += 1;
        let raw = line.trim_end_matches(['\n', '\r']);
        let mut c: Vec<_> = raw.split('\t').collect();
        let missing_width = if modern { 54 } else { 49 };
        let padded = side == 1
            && c.len() == missing_width
            && c[missing_width - 2] == "0"
            && c[missing_width - 1] == "0";
        if padded {
            c.push("");
        }
        ensure!(
            if modern {
                if side == 0 {
                    c.len()
                        == if day < "20170512" {
                            32
                        } else if day < "20240104" {
                            35
                        } else {
                            39
                        }
                } else {
                    c.len() == 55
                }
            } else {
                c.len() == if side == 0 { 20 } else { 50 }
            },
            "{} 行{rows}字段数错误：{}",
            path.display(),
            c.len()
        );
        ensure!(width.is_none_or(|w| w == c.len()), "单包混合布局");
        width = Some(c.len());
        let (code, generated_raw, send_raw) = if modern {
            (c[6], c[1], c[2])
        } else {
            (c[2], c[3], c[1])
        };
        ensure!(c[0] == day, "交易日期不一致 {} 行{rows}", path.display());
        ensure!(
            code.len() == 6 && code.bytes().all(|b| b.is_ascii_digit()),
            "证券代码格式异常"
        );
        *prefixes.entry(code[..3].to_string()).or_default() += 1;
        let Some(k) = kind(code) else {
            excluded += 1;
            continue;
        };
        if !modern {
            ensure!(
                generated_raw.len() <= 10 && send_raw.len() <= 6,
                "旧版时间宽度异常"
            );
        }
        if modern {
            ensure!(
                generated_raw.len() == 17 && send_raw.len() == 17,
                "新版时间必须17位"
            );
        }
        send_timestamp(d, send_raw, modern)
            .with_context(|| format!("{} 行{rows}发送时间", path.display()))?;
        let parsed_generated = generated_timestamp(d, generated_raw, modern)
            .with_context(|| format!("{} 行{rows}生成时间", path.display()))?;
        if !modern && parsed_generated.is_none() && generated_raw.parse::<u64>()? != 0 {
            invalid_generated[k] += 1;
            if invalid_examples.len() < 10 {
                invalid_examples.push(json!({"row":rows,"symbol":code,"raw":generated_raw}));
            }
        }
        if modern && &send_raw[..8] != day {
            cross_day_send[k] += 1;
        }
        if padded {
            padded_empty_queue[k] += 1;
        }
        let send: u64 = send_raw.parse()?;
        let generated: u64 = generated_raw.parse()?;
        // 新版按官方代码+OrigTime；旧版必须包含发送时间。固定宽度便于外部排序。
        let (first, second) = if modern {
            (generated, 0)
        } else {
            (send, generated)
        };
        let normalized;
        let raw = if padded {
            normalized = format!("{raw}\t");
            &normalized
        } else {
            raw
        };
        out(
            Index {
                code: code.parse()?,
                first,
                second,
                side: side as u32,
                file: file_id as u32,
                line: rows,
                chunk: 0,
                offset: 0,
                len: 0,
            },
            raw,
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
        json!({"file":path.file_name().unwrap().to_string_lossy(),"side":side,"rows":rows,"selected":selected,"excluded":excluded,"prefix_counts":prefixes,"width":width,"invalid_generated_time":invalid_generated,"invalid_generated_examples":invalid_examples,"cross_day_send_time":cross_day_send,"padded_empty_offer_queue":padded_empty_queue}),
    )
}
// 原始文本按块连续保存，仅排序紧凑索引；不为每个字段分配String。
#[derive(Clone, Copy)]
struct Index {
    first: u64,
    second: u64,
    line: u64,
    code: u32,
    side: u32,
    file: u32,
    chunk: u32,
    offset: u32,
    len: u32,
}
impl Index {
    fn key(&self) -> (u32, u64, u64, u32, u32, u64) {
        (
            self.code,
            self.first,
            self.second,
            self.side,
            self.file,
            self.line,
        )
    }
}
struct MemoryRows {
    chunks: Vec<Vec<u8>>,
    index: Vec<Index>,
    budget: usize,
    text_capacity: usize,
    position: usize,
}
impl MemoryRows {
    fn new(budget: usize) -> Self {
        Self {
            chunks: Vec::new(),
            index: Vec::new(),
            budget,
            text_capacity: 0,
            position: 0,
        }
    }
    fn push(&mut self, mut row: Index, raw: &str) -> Result<()> {
        const CHUNK: usize = 8 * 1024 * 1024;
        const INDEX_GROW: usize = 65536;
        let need_chunk = self
            .chunks
            .last()
            .is_none_or(|c| c.capacity() - c.len() < raw.len());
        let chunk_size = if need_chunk { CHUNK.max(raw.len()) } else { 0 };
        let grow = if self.index.len() == self.index.capacity() {
            INDEX_GROW
        } else {
            0
        };
        let new_index_bytes = (self.index.capacity() + grow) * std::mem::size_of::<Index>();
        // 扩容时旧索引可能仍在；预算保守包含这段瞬时额外占用。
        let realloc_bytes = if grow > 0 {
            self.index.capacity() * std::mem::size_of::<Index>()
        } else {
            0
        };
        ensure!(
            self.text_capacity + chunk_size + new_index_bytes + realloc_bytes <= self.budget,
            "内存排序工作区预算不足：拒绝继续，不落盘回退；请减少并发并提高memory-mib"
        );
        if grow > 0 {
            self.index.try_reserve_exact(grow)?;
        }
        if need_chunk {
            let mut chunk = Vec::new();
            chunk.try_reserve_exact(chunk_size)?;
            self.text_capacity += chunk.capacity();
            self.chunks.push(chunk);
        }
        row.chunk = (self.chunks.len() - 1).try_into()?;
        let chunk = self.chunks.last_mut().unwrap();
        row.offset = chunk.len().try_into()?;
        row.len = raw.len().try_into()?;
        chunk.extend_from_slice(raw.as_bytes());
        self.index.push(row);
        Ok(())
    }
    fn allocated_bytes(&self) -> usize {
        self.text_capacity + self.index.capacity() * std::mem::size_of::<Index>()
    }
}
impl Iterator for MemoryRows {
    type Item = Result<Row>;
    fn next(&mut self) -> Option<Self::Item> {
        let i = *self.index.get(self.position)?;
        self.position += 1;
        let raw =
            &self.chunks[i.chunk as usize][i.offset as usize..(i.offset as usize + i.len as usize)];
        Some(
            std::str::from_utf8(raw)
                .map_err(anyhow::Error::from)
                .map(|raw| Row {
                    key: (format!("{:06}", i.code), i.first, i.second),
                    side: i.side as usize,
                    file: i.file as usize,
                    line: i.line,
                    values: raw.split('\t').map(str::to_owned).collect(),
                }),
        )
    }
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
        if side == 0 {
            [26, 38, 41, 45].contains(&c.len())
        } else {
            [56, 61].contains(&c.len())
        },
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
    channel_mismatches: &mut [u64; 2],
    quantity_truncations: &mut [[u64; 2]; 2],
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
    let modern = r.values.len() != 20 && r.values.len() != 50;
    let mut v = vec![None; outputs[0].cols.len()];
    v[0] = Some(r.key.0.clone());
    v[1] = Some(
        (d - NaiveDate::from_ymd_opt(1970, 1, 1).unwrap())
            .num_days()
            .to_string(),
    );
    let preferred = sides[0].unwrap_or(r);
    v[2] = generated_timestamp(d, &preferred.values[if modern { 1 } else { 3 }], modern)?
        .map(|x| (x * 1000).to_string());
    v[3] = send_timestamp(d, &preferred.values[if modern { 2 } else { 1 }], modern)?
        .map(|x| (x * 1000).to_string());
    v[4] = Some(if modern { "sz_v5" } else { "sz_legacy" }.into());
    if modern {
        if let (Some(a), Some(b)) = (sides[0], sides[1]) {
            // 两侧频道是各自来源信息，不是(symbol, OrigTime)业务关联键。
            if a.values[5] != b.values[5] {
                channel_mismatches[k] += 1;
            }
            for j in [7, 8] {
                ensure!(a.values[j] == b.values[j], "关联行代码源/行情类别冲突");
            }
        }
    }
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
            v[i + 2] = Some(row.values[if modern { 1 } else { 3 }].clone());
            v[i + 3] = Some(row.values[if modern { 2 } else { 1 }].clone());
            if modern {
                for (offset, j) in [3, 4, 5, 7, 8].iter().enumerate() {
                    v[91 + side * 5 + offset] = Some(row.values[*j].clone());
                }
            }
        }
    }
    if let Some(b) = sides[0] {
        if modern {
            for (offset, j) in [
                9,
                12,
                13,
                14,
                15,
                16,
                17,
                18,
                31,
                19,
                20,
                usize::MAX,
                22,
                23,
                24,
                25,
            ]
            .iter()
            .enumerate()
            {
                if *j != usize::MAX {
                    v[BASE + offset] = Some(b.values[*j].clone());
                }
            }
            for (offset, j) in [10, 11, 21, 26, 27, 28, 29, 30, 32, 33, 34, 35, 36, 37, 38]
                .iter()
                .enumerate()
            {
                if *j < b.values.len() {
                    v[76 + offset] = Some(b.values[*j].clone());
                }
            }
        } else {
            for j in 4..20 {
                v[BASE + j - 4] = Some(b.values[j].clone());
            }
        }
    }
    if modern && d == NaiveDate::from_ymd_opt(2016, 10, 31).unwrap() {
        for (field, offset) in [12, 14].iter().enumerate() {
            if let Some(raw) = &v[BASE + offset] {
                if !raw.is_empty() {
                    let (number, changed) = truncated_quantity(raw)?;
                    quantity_truncations[k][field] += u64::from(changed);
                    v[BASE + offset] = Some(number.to_string());
                }
            }
        }
    }
    if let Some(b) = sides[1] {
        if modern {
            for i in 0..10 {
                for (offset, j) in [(0, 9), (10, 11), (20, 10), (30, 12)] {
                    v[DEPTH + offset + i] = Some(b.values[j + 4 * i].clone());
                }
            }
            for i in 0..6 {
                v[DEPTH + 40 + i] = Some(b.values[49 + i].clone());
            }
        } else {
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
    }
    v[101] = Some((outputs[k].rows + 1).to_string());
    outputs[k]
        .append(&v)
        .with_context(|| format!("关联键 {:?}", r.key))?;
    stats[k][status] += 1;
    Ok(())
}
fn convert(
    source: &Path,
    day: &str,
    root: &Path,
    sort_buffer_mib: u64,
    memory_mib: Option<usize>,
) -> Result<()> {
    let d = date(day)?;
    let modern = day >= "20160509";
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
        let mut input_stats = Vec::new();
        let mut memory_allocated_bytes = None;
        let input: Box<dyn Iterator<Item = Result<Row>>> = if let Some(mib) = memory_mib {
            let mut rows = MemoryRows::new(mib.checked_mul(1024 * 1024).context("内存预算溢出")?);
            for (i, p) in files.iter().enumerate() {
                input_stats.push(stage(
                    p,
                    usize::from(i >= split),
                    day,
                    i,
                    &mut |row, raw| rows.push(row, raw),
                )?);
            }
            memory_allocated_bytes = Some(rows.allocated_bytes());
            eprintln!(
                "开始内存索引排序：{}行，工作区{}MiB",
                rows.index.len(),
                rows.allocated_bytes() / 1024 / 1024
            );
            rows.index.sort_unstable_by_key(Index::key);
            Box::new(rows)
        } else {
            let mut w =
                BufWriter::with_capacity(1024 * 1024, File::create_new(tmp.join("join.tsv"))?);
            for (i, p) in files.iter().enumerate() {
                input_stats.push(stage(
                    p,
                    usize::from(i >= split),
                    day,
                    i,
                    &mut |row: Index, raw: &str| {
                        writeln!(
                            w,
                            "{:06}\t{:017}\t{:017}\t{}\t{}\t{}\t{}",
                            row.code, row.first, row.second, row.side, row.file, row.line, raw
                        )?;
                        Ok(())
                    },
                )?);
            }
            w.flush()?;
            drop(w);
            eprintln!("开始有界外部排序（{sort_buffer_mib}MiB缓冲）");
            let sort_buffer = format!("{sort_buffer_mib}M");
            let status = Command::new("sort")
                .env("LC_ALL", "C")
                .args([
                    "--parallel=1",
                    "-S",
                    &sort_buffer,
                    "-t",
                    "\t",
                    "-k1,1",
                    "-k2,2",
                    "-k3,3",
                    "-k4,4",
                    "-k5,5n",
                    "-k6,6n",
                ])
                .arg("-T")
                .arg(&tmp)
                .arg("-o")
                .arg(tmp.join("sorted.tsv"))
                .arg(tmp.join("join.tsv"))
                .status()?;
            ensure!(status.success(), "外部排序失败");
            fs::remove_file(tmp.join("join.tsv"))?;
            let reader = BufReader::with_capacity(1024 * 1024, File::open(tmp.join("sorted.tsv"))?);
            Box::new(reader.lines().map(|line| staged(&line?)))
        };
        let mut outputs = vec![
            Output::new(&tmp.join("l2_depth_stock.parquet"))?,
            Output::new(&tmp.join("l2_depth_etf.parquet"))?,
        ];
        let mut stats = [[0u64; 3]; 2];
        let mut channel_mismatches = [0u64; 2];
        let mut quantity_truncations = [[0u64; 2]; 2];
        let mut group: Vec<Row> = Vec::new();
        let mut duplicates = [[0u64; 2]; 2]; // kind / side
        let mut duplicate_sources = Vec::new();
        let mut count = 0u64;
        for row in input {
            let row = row?;
            if let Some(prev) = group.first() {
                ensure!(prev.key <= row.key, "排序顺序异常");
                if prev.key != row.key {
                    emit(
                        &group,
                        &files,
                        d,
                        &mut outputs,
                        &mut stats,
                        &mut channel_mismatches,
                        &mut quantity_truncations,
                    )?;
                    group.clear();
                }
            }
            if let Some(previous) = group.iter().find(|x| x.side == row.side) {
                ensure!(
                    modern
                        && previous.values.len() == row.values.len()
                        && previous
                            .values
                            .iter()
                            .zip(&row.values)
                            .enumerate()
                            .all(|(i, (a, b))| (2..=4).contains(&i) || a == b),
                    "重复关联键业务字段冲突 {:?}；{}:{}",
                    row.key,
                    files[row.file].display(),
                    row.line
                );
                duplicates[kind(&row.key.0).unwrap()][row.side] += 1;
                duplicate_sources.push(json!({"symbol":row.key.0,"generated_time":row.key.1,
                    "side":row.side,"kept_file":files[previous.file].file_name().unwrap().to_string_lossy(),"kept_row":previous.line,
                    "dropped_file":files[row.file].file_name().unwrap().to_string_lossy(),"dropped_row":row.line,
                    "kept_transport":previous.values[2..5],"dropped_transport":row.values[2..5]}));
                continue;
            }
            group.push(row);
            count += 1;
            if count.is_multiple_of(1_000_000) {
                eprintln!("合并已读{count}行");
            }
        }
        if !group.is_empty() {
            emit(
                &group,
                &files,
                d,
                &mut outputs,
                &mut stats,
                &mut channel_mismatches,
                &mut quantity_truncations,
            )?;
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
                stats[k][0] + stats[k][1] + duplicates[k][0] == base
                    && stats[k][0] + stats[k][2] + duplicates[k][1] == depth,
                "关联行数不守恒"
            );
            ensure!(rows[k] == stats[k].iter().sum::<u64>(), "输出行数不守恒");
        }
        let report = json!({"trade_date":day,"source":source,"schema_version":3,"format":if modern {"sz_v5"} else {"sz_legacy"},"inputs":input_stats,"deduplicated_rows":duplicates,"deduplicated_sources":duplicate_sources,"channel_mismatch_rows":channel_mismatches,"quantity_truncation":{"date":"20161031","fields":["total_offer_qty","total_bid_qty"],"rounding":"toward_zero","counts":quantity_truncations},
            "sort_mode":if memory_mib.is_some() {"memory"} else {"external"},"memory_budget_mib":memory_mib,"memory_allocated_bytes":memory_allocated_bytes,"sort_buffer_mib":sort_buffer_mib,"duplicate_policy":"modern same key and exact business fields excluding transport indices 2,3,4; first file then numeric source row",
            "verified_duplicate_archives":files.iter().filter(|p| p.extension().is_some_and(|e| e == "7z") && PathBuf::from(format!("{}.001",p.display())).exists()).collect::<Vec<_>>(),"kinds":["stock","etf"],"status_order":["matched","base_only","depth_only"],"counts":stats,"output_rows":rows,"sort_keys":if modern {vec!["symbol","generated_time"]} else {vec!["symbol","send_time","raw_generated_time_numeric"]},"time_semantics":"Asia/Shanghai local wall clock, no timezone; legacy send precision seconds, v5 milliseconds; legacy generated zero/invalid numeric clock -> null; raw join keys preserved; modern send uses its own calendar date"});
        fs::write(tmp.join("review.json"), serde_json::to_vec_pretty(&report)?)?;
        if memory_mib.is_none() {
            fs::remove_file(tmp.join("sorted.tsv"))?;
        }
        fs::rename(&tmp, &target)?;
        eprintln!("完成：日期{day}，输出{rows:?}，去重{duplicates:?}；审计详见review.json");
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
        args.len() == 3 || args.len() == 4 || (args.len() == 5 && args[3] == "--memory-mib"),
        "用法：zhongtai-sz-depth-converter 原始日目录 YYYYMMDD 输出根目录 [排序缓冲MiB | --memory-mib 工作区预算MiB]"
    );
    let memory_mib = if args.len() == 5 {
        Some(args[4].parse::<usize>()?)
    } else {
        None
    };
    ensure!(
        memory_mib.is_none_or(|n| (1..=65536).contains(&n)),
        "内存工作区必须为1至65536 MiB"
    );
    let sort_buffer_mib = args
        .get(3)
        .filter(|_| memory_mib.is_none())
        .map(|s| s.parse::<u64>())
        .transpose()?
        .unwrap_or(256);
    ensure!(
        sort_buffer_mib > 0 && sort_buffer_mib <= 65536,
        "排序缓冲必须为1至65536 MiB"
    );
    convert(
        Path::new(&args[0]),
        &args[1],
        Path::new(&args[2]),
        sort_buffer_mib,
        memory_mib,
    )
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn exact_quantity_truncation() {
        for (raw, expected, changed) in [
            ("1234976.3", 1234976, true),
            ("496165.1", 496165, true),
            ("1.23338073E7", 12333807, true),
            ("1.2349763E7", 12349763, false),
            ("100.000000", 100, false),
            ("-123.9", -123, true),
            (".9", 0, true),
            ("0001.200e1", 12, false),
            ("9223372036854775807.9", i64::MAX, true),
            ("-9223372036854775808.9", i64::MIN, true),
        ] {
            assert_eq!(
                truncated_quantity(raw).unwrap(),
                (expected, changed),
                "{raw}"
            );
        }
        for raw in [
            "NaN",
            "inf",
            "1.2.3",
            "1e",
            "",
            "9223372036854775808",
            "1e20",
        ] {
            assert!(truncated_quantity(raw).is_err(), "{raw}");
        }
    }
    #[test]
    fn times() {
        let d = date("20140102").unwrap();
        assert_eq!(timestamp(d, "0", true).unwrap(), None);
        assert!(timestamp(d, "126000", false).is_err());
        assert!(timestamp(d, "-1", true).is_err());
        assert!(timestamp(d, "20140102000000000", true).unwrap().is_some());
        assert!(timestamp(d, "20140103093000000", true).is_err());
        assert_eq!(
            timestamp(d, "92500500", true).unwrap().unwrap()
                - timestamp(d, "92500", false).unwrap().unwrap(),
            500
        );
    }
    #[test]
    fn exact_integer_text() {
        assert_eq!(
            integer("9007199254740993.000000").unwrap(),
            9007199254740993
        );
        assert_eq!(integer("-2.00").unwrap(), -2);
        for s in [
            "1.1",
            "1.000001",
            "1.",
            "1.0.0",
            "NaN",
            "9223372036854775808.0",
        ] {
            assert!(integer(s).is_err(), "{s}");
        }
    }
    #[test]
    fn layout() {
        assert_eq!(schema().fields().len(), 102);
        assert_eq!(schema().field(DEPTH).name(), "offer_price_1");
        assert_eq!(kind("159902"), Some(1));
        assert_eq!(kind("200001"), None);
    }
}
