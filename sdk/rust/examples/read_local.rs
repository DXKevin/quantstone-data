//! 同机本地模式与HTTP模式的有限窗口一致性检查。
use quantstone_sdk::{QuantStoneClient, ReadOptions};
use std::time::Instant;

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let options = ReadOptions::new()
        .start("2026-03-23")
        .end("2026-03-23")
        .filter_in("symbol", ["302132", "000001"])
        .columns(["symbol", "generated_time", "last_px"])
        .time_field("generated_time")
        .time_start("2026-03-23T09:30:00")
        .time_end("2026-03-23T09:31:00");
    let client = QuantStoneClient::new("http://127.0.0.1:5173/api/v1")?;
    let start = Instant::now();
    let http = client
        .read("zhongtai.cn.stock.l2_depth.sz", &options)
        .map_err(|e| format!("HTTP读取失败：{e}"))?;
    let http_elapsed = start.elapsed();
    let start = Instant::now();
    let local = client
        .local_mode("/home/hhd_data/quantstone-data")
        .read("zhongtai.cn.stock.l2_depth.sz", &options)
        .map_err(|e| format!("本地读取失败：{e}"))?;
    let local_elapsed = start.elapsed();
    assert_eq!(
        arrow::compute::concat_batches(http.schema(), http.batches())?,
        arrow::compute::concat_batches(local.schema(), local.batches())?
    );
    println!(
        "rows={} columns={} HTTP={:?} local={:?}; values equal (warm-cache check)",
        local.num_rows(),
        local.num_columns(),
        http_elapsed,
        local_elapsed
    );
    Ok(())
}
