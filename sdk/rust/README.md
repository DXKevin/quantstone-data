# QuantStone SDK for Rust

这是 QuantStone Data HTTP API 的同步 Rust 客户端，方法语义尽量与项目中的 Python SDK
保持一致：

- `datasets` / `datasets_with_options`
- `contracts` / `contracts_with_options`
- `describe`
- `coverage`
- `read`：返回带 Schema 的 Arrow `Table` 包装
- `download`：支持 Parquet/CSV，写入指定路径
- `Client` 类型别名和默认 API 地址

Rust 的 Arrow crate 不再提供 Python/PyArrow 那样的 `Table` 类型，因此 `read` 返回本 crate
的 `Table`，内部保存 `SchemaRef` 和 `RecordBatch` 列表；时间、日期、整数等类型仍由服务端
Parquet 契约保持。

## 使用

本地 crate 依赖：

```toml
[dependencies]
quantstone-sdk = { path = "../sdk/rust" }
```

```rust
use quantstone_sdk::{DownloadOptions, QuantStoneClient, ReadOptions};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let client = QuantStoneClient::new("http://127.0.0.1:5173/api/v1")?;

    for dataset in client.datasets()? {
        println!("{}", dataset["id"]);
    }

    let table = client.read(
        "tushare.cn.stock.daily",
        &ReadOptions::new()
            .start("2026-11-01")
            .end("2026-11-24")
            .filter("ts_code", "000001.SZ"),
    )?;
    println!("rows: {}", table.num_rows());

    client.download(
        "tushare.cn.stock.daily",
        "daily.parquet",
        &DownloadOptions::new()
            .start("2026-11-01")
            .end("2026-11-24")
            .filter("ts_code", "000001.SZ"),
    )?;
    Ok(())
}
```

分区数据必须提供日期范围或至少一个主键过滤条件；快照数据可以直接完整读取。字符串主键过滤支持 `*`/`?` 通配符。错误类型
`QuantStoneError` 会保留服务端 JSON 的 `detail` 文本。


## 0.2.0：日内时间范围

```rust
let options = ReadOptions::new()
    .start("2026-03-23").end("2026-03-23")
    .filter("symbol", "302132")
    .time_field("generated_time")
    .time_start("2026-03-23T09:30:00")
    .time_end("2026-03-23T09:31:00");
let table = client.read("zhongtai.cn.stock.l2_depth.sz", &options)?;
```

DownloadOptions有同名方法。区间为[start, end)，可省一端；timestamp用无时区完整ISO日期时间，
最多6位小数秒。整数时间按契约原始编码传值，不自动猜单位：event_time可为93000000，
沪市中泰snapshot_time为20260323093000。省略time_field使用契约time_field，date字段不支持日内区间。
日期与时段相交；null不匹配；整数时钟按各日期分别筛选，跨午夜拆两次请求。详见Python说明。

同步更新服务端后使用。path依赖重新编译即可；git依赖更新到包含0.2.0的提交并更新Cargo.lock。
ReadOptions直接结构体初始化的调用方需补上新字段或使用`..Default::default()`，推荐builder。
未发布到crates.io。此版本不修改调用方的回放缓存；read仍加载所选结果，并不承诺全局时间排序。
服务地址示例为5173，兼容保留旧默认8000，建议显式指定。

## 0.3.0：多证券筛选与字段选择

```rust
let options = ReadOptions::new()
    .start("2026-03-23").end("2026-03-23")
    .filter_in("symbol", ["302132", "000001"])
    .columns(["symbol", "generated_time", "last_px"])
    .time_field("generated_time")
    .time_start("2026-03-23T09:30:00")
    .time_end("2026-03-23T09:31:00");
let table = client.read("zhongtai.cn.stock.l2_depth.sz", &options)?;
```

`DownloadOptions`同样支持`filter_in`和`columns`。单证券原有`filter`继续有效；对同一字段
调用`filter`/`filter_in`时，后一次替换前一次。同字段IN、跨字段AND，多值只支持精确值。
省略columns返回全部字段；提供时保持指定顺序，筛选字段不必出现在输出中。
空证券集合、空columns返回InvalidOptions，不发送可能变成全量读取的请求；未知/重复列由服务端422拒绝。

先升级服务端。path依赖重新编译；git依赖更新至0.3.0所在提交并更新Cargo.lock。
ReadOptions新增`filter_sets`和`columns`，直接结构体初始化需使用`..Default::default()`；
原`filters: BTreeMap<String, String>`保持不变。枚举新增InvalidOptions，穷尽匹配需同步调整。
HTTP重复参数及其他细节与Python SDK一致，未增加本地文件读取，未发布到crates.io。
