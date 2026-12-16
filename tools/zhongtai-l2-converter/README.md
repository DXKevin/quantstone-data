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
支持 Snapshot v1（194列）、v2（通常201列）及早期 Auction（6列）。
2021-04-26至2021-11-30的v2文件仍为194列，按已确认日期窗口识别；尾7字段填null，
source_version仍保留v2。2021-12-01起v2要求201列；每行严格校验，不接受混合布局或任意截断。
旧版缺失字段写 null；原始零值、负值、状态保持不变。按源顺序编号，股票、ETF各自计数。
证券分类按沪市代码前缀，排除 519 开放式基金申赎代码；样本代码与 ETF 名录交叉复核。
买卖成交最大等待时间使用字符串，完整保留早期超出 int64 的 18446744073709551615；
特殊值语义待核实，不转换成零或 null。全历史分类覆盖仍需逐批核对。

Rust 按列累积 Arrow 数组，7z负责读取分卷压缩包。解析完后进行外部排序：

- 每65,536行排序为一个临时Parquet分片，键为symbol、snapshot_time、source_row_no；
- 最多16路归并，每路读取2,048行，每8,192行提交输出，多轮处理更多分片；
- 最终使用ZSTD 3、最多262,144行/行组，同时设置512MiB行组大小阈值；
- 所有209列和值保持不变，source_row_no仍为原始转换顺序编号，排序后不重新编号；
- 股票和ETF逐个排序，临时分片全部位于日期.partial目录，合并成功后清理。

这会额外使用临时磁盘和排序时间，避免像实验脚本一样把整天209列载入内存。
临时峰值需预留原始转换Parquet加两份排序中间结果的空间；具体取决于数据压缩率。
运行失败不会生成最终日期目录，强制中断残留.partial需要人工检查，不自动覆盖重跑。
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

## 外部排序版本

新版本默认按代码、时间、原始行号排序。2024-01-02股票+ETF完整转换139.39秒，
报告峰值RSS约2.17GiB（含7z统计）；股票文件771.89MB、ETF135.92MB，均比原版本缩小超过一半。
2015-01-05亦通过真实全字段比对，完整转换50.73秒。详见
[压缩验证](../../docs/sh-depth-compression-benchmark.md)。正式已发布文件不会自动重写。

## 全历史分批转换与入库

批处理入口为 `quantstone_data.converters.zhongtai_sh_history`（Python 只编排，数据转换仍由
Rust 完成）。按原始日期目录排序，逐月转换，再分别提交股票/ETF目录扫描、审核及移动入库。
默认只打印日期范围；`--run` 才实际执行。示例在正式仓库运行：

```bash
PYTHONPATH=src .venv/bin/python -u -m quantstone_data.converters.zhongtai_sh_history \
  --source /mnt/ntfs_hdd/SHJYS \
  --data-root /home/hhd_data/quantstone-data \
  --work-root /home/hhd_data/quantstone-data/imports/zhongtai_sh_depth_history \
  --converter /home/quantadmin/project/quantstone-data/tools/zhongtai-l2-converter/target/release/zhongtai-l2-converter \
  --workers 2 --run
```

- 可用 `--start YYYY-MM-DD --end YYYY-MM-DD` 限定范围；重跑同一工作目录时复用完整转换结果。
- 已发布日期由 HTTP Catalog 查询判定，并检查正式文件存在/大小；不重写样本，也不直接写数据库。
- 工作目录下按月保存 `converted/`、`stock/`、`etf/`；同盘重命名拆分导入根目录，导入成功移动
  至正式目录并清理空日期目录，不复制数据。额外产生的已覆盖单侧输出保存在 `retained/`。
- 默认剩余空间少于200GiB时停止启动新日期。`--workers 1`（默认）串行，`--workers 2`
  同时转换最多两个日期，`--workers 4`最多四个日期，`--workers 8`最多八个日期，每天仍使用独立Rust子进程及临时目录；不一次排队整月。
  文件锁阻止另一个批处理进程重复处理同一工作目录。续跑允许调整workers。
- 日期转换可并行，月底必须等全部在途日期结束后，股票/ETF依次扫描、审核和发布。
  不并发修改Catalog，不启动额外Web worker；内存与临时空间需求随并行日期数增加。
- 转换数据错误按日记录并继续；审核异常不会自动批准该月清单，保留输出并继续其他月份。
  API异常、空间不足、进程信号异常停止整个批次。最终只有所有原始日期都在两份Catalog中才记为completed。
- `state.json` 保存状态、任务ID、失败日期、最终缺口；`events.jsonl` 为批次事件，
  `logs/YYYYMMDD.log` 为Rust日志。`active_dates`列出已投递尚未收尾的日期，`current_date`
  是最近事件的日期，不再代表唯一在跑日期。管理界面只显示按月的目录导入任务，转换本身不是采集器任务。
- 创建工作目录下的 `STOP` 文件停止投递新日期；正在进行的日期全部完成后暂停，已经提交的导入先结束。
  磁盘空间不足、信号退出等全局错误同样先等待其他在途日期收尾，不强杀它们。
  移除STOP后使用同一命令续跑。取消目录导入任务同样会停止批次，需人工处理取消记录后再继续。
- `.partial` 残留不会自动覆盖或删除；断电时需检查再处理。入库跨文件/数据库崩溃窗口仍遵循
  现有发布器限制，API失败后应检查任务和staging；本工具不假装提供断电后的全自动修复。
- 原始包永久保持只读。处理范围表示磁盘已有日期，不证明所有历史交易日都齐全。

双日并行实测与缓存限制见[并行验证](../../docs/sh-depth-parallel-benchmark.md)。

长期运行可由独立的用户级systemd临时服务托管；它是一次性转换进程，不启动第二个Web worker。
断开SSH/聊天后可继续；服务器重启后需手动续跑。不要在目录导入期间重启Web服务。

全历史版本已补齐2024—2025年出现的520/530/551 ETF代码段，仍排除519、501/LOF、债券等。
这属于品种筛选完整性修复，不修改209列契约；Python参考转换器同步修改并做跨语言验证。

深市旧版使用独立二进制`zhongtai-sz-depth-converter`，不改变沪市格式；见
[深市旧版转换说明](SZ-LEGACY.md)。目前仅进行双日样本验证，未启动深市全历史或正式发布。
