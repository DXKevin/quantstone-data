# 中泰深市新旧版盘口离线转换

已支持旧版基础20列/档位50列，以及新版基础32/35/39列与档位55列，统一输出102列。
字段说明见[字段说明](../../src/quantstone_data/converters/zhongtai_sz_depth_schema.json)。这是离线转换器，不是采集器；
正式契约、扫描器、专用审核器及全历史编排已经接入。此前76/101列为验证样本格式。

## 运行

需系统Rust/Cargo、7z；外部排序模式另需GNU sort。无需增加Python包或Rust依赖。

```bash
cargo build --release --manifest-path tools/zhongtai-l2-converter/Cargo.toml
tools/zhongtai-l2-converter/target/release/zhongtai-sz-depth-converter \
  /mnt/ntfs_hdd/SZL2/2014/01/02 20140102 \
  /home/hhd_data/quantstone-data/imports/zhongtai_sz_depth_validation
```

输出根的父目录必须存在。源目录与输出根不能互相包含，原始包只读。
识别SZL2_SNAPSHOT与SZL2_SNAPSHOTDW，允许全天.7z、分卷.7z.001或AM/PM两包；
拒绝全天与AM/PM混用、缺上/下午、分卷编号不连续。历史包使用随盘公开说明的cninfo密码。
新版识别am/pm_hq_snap_spot和am/pm_snap_level_spot，支持.7z或连续分卷；必须上下半日齐全。
基础字段宽度按随盘说明日期确定：20160509起32列，20170512起35列，20240104起39列。
单包混合宽度、未知布局、日期与布局不符均拒绝，不盲目补齐可能损坏的行。review逐包记录宽度。
只处理A股代码000/001/002/003/300/301和ETF代码159；B股、LOF、债券等排除并计入报告，
尚未覆盖其他品种。不要把当前名录当作历史硬过滤。

## 全内存模式（2026-12-17）

在单日命令末尾加`--memory-mib 18432`，即可用18 GiB文本/索引工作区预算进行内存排序。
不生成join.tsv、sorted.tsv或sort临时段，也不启动GNU sort。7z通过管道解压，筛选后的
原始行文本保存在8 MiB连续块里，每行用48字节索引保存键和位置；只排序索引，随后按键
逐组合并，复用相同的字段转换、去重、审核前守恒检查和Parquet写入逻辑。
只有最终Parquet与审计报告落在输出临时目录，全部成功后仍原子改名。

预算包含文本块、索引容量及索引扩容时的保守瞬时余量；不包含7z、Parquet编码和异常审计
等其他开销，因此不是整个进程RSS硬限制。超预算明确失败并保留error.txt，不自动落盘排序
或发布不完整日期。改大预算前先减少并发；重试须先检查并归档失败partial，不覆盖残留。

历史编排支持`--memory-mib 18432 --workers 3`，原外部模式参数仍兼容。启动前以Linux
MemTotal的70%和MemAvailable的80%取较小值检查总预算，另外每worker预留2 GiB；
内存检查不能保证启动后其他进程不增长。单日Rust命令不做全机并发预检，需调用者控制并发。
本机91 GiB下3×18 GiB工作区+3×2 GiB余量=60 GiB，保留约31 GiB系统余量。

报告增加sort_mode、memory_budget_mib、memory_allocated_bytes；内存模式的sort_buffer_mib
不参与执行。已有数据Schema、物理排序、Catalog和SDK接口不变。

## 合并与时间

旧版同日按证券代码、原始生成时间、原始发送时间做严格一对一完整外连接。
新版采用官方PK证券代码+OrigTime；同侧重复时逐字段核对业务内容，另检查两侧代码源、行情类别一致；频道可不同，分别保留并记录警告。
两侧发送/接收/入库时间分别保留，不能要求它们全部相等或拿它们替代官方PK。
共同send_time取基础行的发送时间；depth_only才取档位发送时间，该规则不是取最早/最晚时间。
旧版重复键仍停止。新版同键仅排除发送/接收/入库三个传输字段后，其他原始字段必须逐字相同，
才按输入文件顺序和数值行号保留第一条完整记录；业务冲突仍停止，不做多对多join或最近时间补齐。
review.json记录每侧去重数量、保留/移除来源及传输时间；行数守恒包含去重行，不把不同生成时间合并。
只有基础时match_status=base_only，全部盘口字段null；只有盘口时depth_only，基础字段null；
双侧存在时matched。来源文件及包内1起始行号分别保留；上午下午行号不串接。

生成时间/发送时间统一为Parquet timestamp[us]，保存上海本地墙钟时间，不附UTC标签。
旧发送时间仅秒精度，补零不表示真实毫秒精度。新版生成/发送时间均为完整17位毫秒格式，
生成日期必须等于交易日；新版发送时间可跨日，保留自身完整日历日期并提示。
有效午夜不是旧版无效生成时间0。source_format区分sz_legacy/sz_v5。生成时间0变null，原始时间文本仍保留0。
非法日历日期/时分秒拒绝；旧版数字生成时间异常按文末规则保留为null。
发送时间不会替代生成时间；不能按生成时间去重。
旧价量字段和特殊值原样按契约类型保留，999999.999不擅自清洗；原空队列字符串保留为空字符串，
与“无盘口行”的null区分。十档卖价原来十到一，卖量按XTP更正的一到十；买盘均一到十。
买卖一委托队列原字符串保留，暂不转换为列表。

## 存储、安全和核验

两种模式均完整读取全部包并检查7z退出状态。外部模式将选中行写日期.partial里的临时TSV，
经GNU sort用可配置缓冲（单日默认256 MiB）和单线程排序，临时文件也在该日期目录；
内存模式不写中间文本。两种模式合并阶段最多保留2条关联候选，按批写Arrow。
旧版按symbol、send_time、原始生成时间数值排序；新版按symbol、generated_time排序。
两者都把同一证券的当日记录放在一起；旧版不能假定生成时间随每次字段变化而更新。每个品种每天一份Parquet，ZSTD3、
262144行/组上限及256MiB行组字节阈值。排序缓冲256MiB不是整个进程总RSS硬上限。
必须预留临时文本和排序工作空间；样本所需空间不能直接推算全历史最大值。

只有全包解析、排序、一对一关联、行数守恒都通过才原子改名到YYYYMMDD目录。
失败保留.partial与error.txt供检查，绝不发布完整日期目录；重跑不得覆盖正式输出或残留.partial。
成功后删除临时TSV，输出股票、ETF两个Parquet与review.json；空品种文件仍保留合法Schema。
report中的总行数含其他品种，关联统计只计选中的A股和ETF。

独立核验（不会写正式Catalog）：

```bash
.venv/bin/python scripts/verify_zhongtai_sz_depth.py \
  /home/hhd_data/quantstone-data/imports/zhongtai_sz_depth_validation/20140102 \
  /mnt/ntfs_hdd/SZL2/2014/01/02 \
  --report /home/hhd_data/quantstone-data/imports/zhongtai_sz_depth_validation/20140102/audit.json
```

核验全部输出行的严格排序/键唯一性、双侧关联值、日期时间、缺失侧全空和分类行数守恒；
另按来源行号1及100003的倍数抽取记录，再完整读原始包逐项比较所有业务字段（float64位比较）。
这属于全行结构检查加原始字段抽样，不是所有业务单元格的全量对照，也不验证旧时间业务语义。
研究依据见[深市兼容报告](../../docs/sz-depth-compatibility.md)。

## 新旧字段兼容边界

前76列保留旧版字段位置；新增15列新版业务字段及两侧各5列元数据，共101列。
共有价格、数量、成交与十档字段按含义映射；新版十档为卖价/买价/卖量/买量交错排列。
原旧版闭市标记end_of_day_marker单独保留，不冒充新版trading_phase_code。
旧版没有的25列全部null，新版没有的旧闭市标记为null；32/35列时期缺少的后续业务字段为null。
原始接收/入库时间、频道、代码源和行情类别以字符串保留，不擅自合并两侧信息。
ETF申赎数量允许小数，保存float64；申赎笔数int64。
整数列允许100.000000这种精确整数文本，不经过浮点转型；非零小数、越界直接失败。所有缺失侧业务和元数据保持null。

新版32/35/39列均做完整日关联验证，实际结果见[兼容报告](../../docs/sz-depth-compatibility.md)。
历史验证文件留在原目录；新版101列验证产物使用独立zhongtai_sz_depth_unified_validation目录，
不会原地覆盖旧样本或正式文件。正式契约/审核扫描接入后才能通过发布链路入库。

## 正式导入

两个独立历史数据集为`zhongtai.cn.stock.l2_depth.sz`和`zhongtai.cn.etf.l2_depth.sz`。
主键为trade_date、symbol、record_no；record_no是每个日文件排序后从1连续编号的内部行号，
不是交易所序号，不保证跨整日替换稳定。生成时间无效仍为null，不为满足主键伪造0时间。
契约展示时间为send_time，按生成时间研究时请显式使用generated_time。
正式timestamp使用项目现有微秒存储类型，原始精度仍为秒/毫秒，不增加信息或改变时区。

在创建任务中选择目录导入、深市中泰扫描器、导入股票/ETF深度盘口，源根包含YYYYMMDD子目录。
先扫描审核，所有目标文件ready后执行；同盘推荐move。审核逐批读全行，校验契约、非空、日期、
证券分类、内部序号、业务键严格有序唯一、来源、双侧关联及原始/标准时间一致性。
未匹配侧业务字段必须为空；不填充盘口或改变特殊价格。审核并非重新与全部原始业务值比对。

已验证的101列样本可用`scripts/upgrade_zhongtai_sz_depth_sample.py 源文件 新文件`无损升级，
保留源文件，拒绝覆盖目标；只调整时间物理单位并追加record_no，写完逐批比较所有原列。
升级产物仍须通过正式扫描审核，不允许直接移动到datasets绕过Catalog。

## 全历史批处理

`quantstone_data.converters.zhongtai_sz_history`复用沪市批次的有界投递、STOP、Catalog跳过、
任务认领及按月串行审核发布机制，独立调用深市Rust程序，不启动第二个Web worker。
支持YYYY/MM/DD、YYYY/MMDD、YYYY/YYYYMMDD三种原始路径。重复日期默认拒绝；
显式`--duplicate-source first`选择第一个source，inventory.json保留选定及备用路径，
不自动声称两份原始文件内容相同。失败日期保留.partial与日志，不自动换源或绕过CRC。

```bash
.venv/bin/python -m quantstone_data.converters.zhongtai_sz_history \
  --source /mnt/ntfs_ssd/SZL2 --source /mnt/ntfs_hdd/SZL2 --duplicate-source first \
  --data-root /home/hhd_data/quantstone-data \
  --work-root /home/hhd_data/quantstone-data/imports/zhongtai_sz_depth_history \
  --converter /home/quantadmin/project/quantstone-data/tools/zhongtai-l2-converter/target/release/zhongtai-sz-depth-converter \
  --scratch-root /home/quantadmin/project/quantstone-data/var/cache/zhongtai_sz_depth_history \
  --scratch-min-free-gib 200 --scratch-day-reserve-gib 64 \
  --workers 10 --min-free-gib 300 --run
```

不带`--run`只盘点；范围可用`--start/--end`限制。默认workers=1；支持1/2/4/8/10。本机当前采用10上限，性能观察中，未声称最优；见docs/sz-depth-worker-benchmark.md。
STOP文件放在work-root，等待所有在途日期/已提交导入安全结束；恢复时移走STOP并使用原路径、
API与来源优先顺序。workers允许调整。不要强杀Rust，也不要删除原始压缩包或失败现场。
成功转换报告持久化到reports/YYYYMMDD.json；102列、版本3、报告日期/行数验证后才拆分品种，
正式导入仍需逐批审核全部文件。月底后管理界面可见股票/ETF两个目录导入任务。
全历史范围以原始目录清单为准，最终报告缺口，不保证原始目录本身覆盖所有交易日。


### SSD转换与HDD发布

上述scratch-root需先创建为空目录，且不能包含原始数据目录或正式data-root；使用后由owner.json
绑定当前work-root，恢复时必须使用同一路径，不得删除owner或借用其他批次目录。未传该选项
保持旧HDD流程。配置路径不依赖磁盘设备名；本机选择sdd挂载点下独立quantstone-cache目录。

完整join.tsv、GNU排序分片、sorted.tsv和最终Parquet都在SSD。成功转换后仅将两份Parquet及
报告复制至HDD的converted/.YYYYMMDD.copying，复制并发固定1。写入时计算成品SHA-256，
fsync后回读比较，再完成目录重命名；随后仍由现有HTTP扫描、审核和同盘move发布。
不对原始压缩包或排序中间文件额外计算SHA，不修改Catalog的未计算SHA约定。

SSD保留成品至股票/ETF两侧均有Catalog分区，且正式文件与复制凭据字节摘要一致后才清理。
reports/及transfers/保留审计；其他任务的同日不同内容不会触发清理。复制中断的.copying可由
同一批次重新复制，转换失败.partial仍拒绝自动覆盖；审核失败、磁盘不足保留SSD成品。
已有HDD产物继续复用，切换前应通过STOP等在途日期收尾，不移动正在写入的临时文件。

空间控制：HDD预留min-free-gib并加本次成品体积；SSD每启动一个日期在剩余空间中预留
scratch-day-reserve-gib，并扣除其他在途日期预留，保留scratch-min-free-gib。64GiB是本机初始
每日期容量预算，并非转换器硬配额或所有历史日期峰值保证；遇到更大日期需观察并调整。
全局空间不足时停止投递并等待在途任务收尾；ENOSPC不发布半成品。失败现场须人工复核，
不能靠删除原始包或任意清空cache恢复空间。


### 旧版无效生成时间（2026-12-16）

旧版生成时间为0或1—10位纯数字但无法解析成HHMMSSmmm时，generated_time为null；
base_raw_generated_time/depth_raw_generated_time原样保存。非数字、负数、超10位文本仍拒绝。
发送时间继续严格合法，新版OrigTime及日期校验不放宽。关联和排序仍使用原始数值完整键，
不能以null去重、用发送时间替换生成时间或向前填充；重复关联键仍失败。

转换review.json的inputs按来源文件记录invalid_generated_time=[股票行数,ETF行数]，
invalid_generated_examples最多10条来源行号/代码/原值。这里不包括正常的0占位。
两张输入表的计数不能直接当成合并后行数；正式审核重新统计合并后非零无效时间行，
写入warnings的count和examples，扫描清单、任务审核报告及“数据提示”展示，非阻断错误。
这只改变无法解析的标准时间表示，不改变102列Schema、原始价格/数量或关联语义。

临时盘必须用 `findmnt` / `lsblk` 核对实际设备。服务器 `/mnt/ntfs_ssd` 实际是 USB 机械硬盘；
2026-12-16 已授权改用 `/home/quantadmin/project/quantstone-data/var/cache/zhongtai_sz_depth_history`（NVMe）。
变更已有批次 scratch-root 必须先停服务、备份状态、核查待发布成品并保留中断现场，不能直接改参数。

### 先全历史转换，再审核

在上面的正式命令追加`--defer-review`：所有日期在同一个worker池连续转换，结束后自动按月
审核入库，不在每个月底停转换等待审核。已在执行/待执行的旧导入先恢复收尾，再进入转换阶段。
每日Parquet仍立即复制到HDD；确认两份暂存文件的SHA及持久化凭据后释放NVMe副本。
转换完成但尚未审核的数据不会出现在Catalog。原始压缩包、HDD转换报告和复制凭据保留。
空间不足（HDD保留300GiB、NVMe保留200GiB及每worker预算64GiB）会安全停止；
必须按实际启动参数为准，不保证当前剩余容量一定足够所有年份。失败日期会保留并在最终缺口报告中显示。
切换须先创建work-root/STOP并等原批次退出，移除STOP后用原参数追加此开关续跑。


### 原始字段兼容修复（2026-12-16）

新版发送/接收/入库时间可能晚于交易日，实际失败样本晚1—4天，疑似历史回放，原因不能仅凭文件确定。
发送字段解析自身日期，不强改到交易日；生成日期仍严格等于交易日，官方PK和排序不变。
转换报告cross_day_send_time按输入侧统计，审核报告按合并后行计数（任一侧发送跨日即提示），非阻断。
旧版盘口恰好49列且第48/49列均为字面值0时，补末尾空字符串，恢复50列；其他缺列仍拒绝。
原始压缩包不改，转换报告padded_empty_offer_queue记录按品种修复行数，来源行号不变。
此规则不补价格、数量或非空队列，不改变统一102列Schema。

在线采集不便立即重启审核器时，可在`--defer-review`后加`--review-ready-file /绝对路径/READY`。
转换照常运行，全部转换完成后必须等标记出现才会新建审核；等待期间STOP仍可安全暂停。
就绪标记必须由部署方确认新审核器加载、健康检查通过后创建，不能复用旧标记。

### 2026-12-17：四个异常日期处理

- 新版盘口54列仅在末尾两个计数均为字面值0时恢复空卖方队列至55列，与旧版49→50相同；
  非零计数或其他缺列继续拒绝。
- 同名.7z与.7z.001分卷共存时，先验证分卷连续并完整流式解压两套，逐字节相同才选择单包，
  不同或解压失败仍拒绝；报告记录核验选中的单包，原始文件不删除。
- 2015-09-03为已核实休市日，编排重新完整解压当天两份盘口原始包，均为空才记录
  skipped_dates并排除转换/缺失统计。非空、缺包或损坏仍报错，不泛化为空包自动跳过。
- 2017-06-20全日955组业务相同的重复键采用上述新版确定性去重，保留完整来源审计。


### 固定六路全内存转换

正式使用 `--workers 6 --memory-mib 18432`，配合原 `--scratch-root`。
六个worker动态领取日期，完成一个即接下一个；不再使用共享池或自动降并发。
18 GiB是单日排序工作区上限，按实际输入分配，不预先占满；不以六路上限之和限制启动。
单日超出上限仍记录明确错误，保留.partial，不自动修改后续日期预算或重试。
旧预算池状态续跑时清除，历史memory-retries错误归档保留，审核与成品复制流程不变。


### 自有转换结果的轻量入库

深市历史编排创建目录导入任务时自动传入conversion_report_root（批次工作根）。
保留reports和transfers目录：扫描及发布阶段均核对转换报告、复制凭据、Schema、行数、文件大小和日期统计，
抽查首/中/末行组；不再逐行重复全部业务审核。外部直接导入不传该参数，继续全量审核。
审核清单warnings标记converted_light_review及抽样范围；轻量审核并不等同全量内容检查。


### 2026-12-18 异常日期修复

- 20170707允许跨表频道不同，保持代码+OrigTime唯一关联、双方频道原值与全外连接；
  报告channel_mismatch_rows按股票/ETF记录数量，审核展示警告。同侧去重规则不变。
- 20210211/12/15/16/17、20210405、20210503/04/05、20210614已核实休市，
  仅在目录恰好包含对应证券XML时排除；XML原件及大小、休市证据保留，不要求XML为空。
- 20161031非整数数量与20241008下午基础行情损坏仍阻断，需完整正确原始包，禁止猜值补列。


### 20161031总委托量截断（用户明确决定）

仅该日total_offer_qty和total_bid_qty使用十进制精确向零截断，支持科学计数法。
例1234976.3→1234976、1.23338073E7→12333807；其他整数列/日期不放宽。
review.json的quantity_truncation.counts按[股票, ETF]及[总卖量, 总买量]记录实际处理条数。
原始压缩包不改写，保留来源文件/行号，审核警告提示这项有损处理。


## 302历史股票回补

股票固定前缀包含000、001、002、003、300、301、302；ETF为159。之前遗漏302导致
302132被过滤，需要重转2025-02-17起的受影响日期，不能仅更新审核器就认为旧文件已修复。
每份输入报告新增筛选前prefix_counts（包含排除品种）；selected计数守恒不证明筛选范围完整。
真实2026-03-23补入4860条，原股票12577727条除record_no外逐字段相同，ETF2391581条相同。
全量正式审核通过。该样本验证不等于266日已经全部替换；运行进度见handoff及修复批次state。
