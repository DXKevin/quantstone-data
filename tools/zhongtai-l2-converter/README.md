# 中泰上海历史盘口 Rust 转换器

构建（需 Rust、Cargo 和系统 7z）：

```bash
cargo build --release --manifest-path tools/zhongtai-l2-converter/Cargo.toml
```

转换单日（第二个参数是扫描器使用的根目录）：

```bash
tools/zhongtai-l2-converter/target/release/zhongtai-l2-converter \
  /mnt/ntfs_hdd/SHJYS/2024/20240102 \
  /home/hhd_data/quantstone-data/imports/zhongtai_l2_sh_rust
```

输出 `YYYYMMDD/l2_depth_stock.parquet` 与 `l2_depth_etf.parquet`，209 列契约。
支持 Snapshot v1（194列）、v2（201列）及早期 Auction（6列）。
旧版缺失字段写 null；原始零值、负值、状态保持不变。按源顺序编号，股票、ETF各自计数。
证券分类按沪市代码前缀，排除 519 开放式基金申赎代码；样本代码与 ETF 名录交叉复核。
买卖成交最大等待时间使用字符串，完整保留早期超出 int64 的 18446744073709551615；
特殊值语义待核实，不转换成零或 null。全历史分类覆盖仍需逐批核对。

Rust 按列累积 Arrow 数组、ZSTD 压缩，使用固定批次控制内存，7z负责读取分卷压缩包。
每百万行输出进度。两个输出使用同一解析流顺序写入。
输出目录已存在时拒绝覆盖；临时目录 `.YYYYMMDD.partial` 中完成后整体重命名。
解析错误、日期错误、解压失败均不生成正式日期目录。强制断电残留临时目录需人工检查。
源文件始终只读。不创建在线采集器，不自动发布，不自动启动全历史转换。

`schema.json` 是当前预置契约的字段快照，修改契约后必须同步并运行兼容测试。

## 2024-01-02 实测

Rust release 转换 48.50 秒：股票 8,618,091 行、ETF 2,086,955 行。
与 Python 产物逐批对比全部209列（包括 null、类型、行顺序）完全一致。
输出共 1,908,668,100 字节（约1.78 GiB）；Python 原产物约2.38 GiB。
相较之前约24分钟的 Python 转换约快29倍，但输入热缓存、输出设备与行组大小不同，
该倍数不是同设备冷缓存基准。`time -v` 报告最大RSS约2.17 GiB，包含7z子进程的影响。
验证产物位于 `/tmp/quantstone-rust-depth-validation/20240102`，未自动导入或替换原文件。

批量运行可以按日期顺序调用同一个二进制；每个日期独立完成后才能扫描导入。
现有日期会报错退出，避免误覆盖。不要将 `.partial` 目录作为完成产物。

注意：上方原始 2024 基准为字段修订前结果；旧产物的两个等待时间字段是 int64，
不能直接导入修订后的契约，必须重新转换。
