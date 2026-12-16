# 中泰深市旧版盘口离线转换

当前只支持2016-05-09前的旧版基础20列、档位50列，输出76列，字段说明见
[sz-legacy-schema.json](sz-legacy-schema.json)。这是离线转换器，不是采集器，尚未创建或发布
正式深市盘口数据集。新版两表接入与全历史编排尚未实现。

## 运行

需系统Rust/Cargo、7z、GNU sort；无需增加Python包或Rust依赖。

```bash
cargo build --release --manifest-path tools/zhongtai-l2-converter/Cargo.toml
tools/zhongtai-l2-converter/target/release/zhongtai-sz-depth-converter \
  /mnt/ntfs_hdd/SZL2/2014/01/02 20140102 \
  /home/hhd_data/quantstone-data/imports/zhongtai_sz_depth_validation
```

输出根的父目录必须存在。源目录与输出根不能互相包含，原始包只读。
识别SZL2_SNAPSHOT与SZL2_SNAPSHOTDW，允许全天.7z、分卷.7z.001或AM/PM两包；
拒绝全天与AM/PM混用、缺上/下午、分卷编号不连续。历史包使用随盘公开说明的cninfo密码。
只处理A股代码000/001/002/003/300/301和ETF代码159；B股、LOF、债券等排除并计入报告，
尚未覆盖其他品种。不要把当前名录当作历史硬过滤。

## 合并与时间

同日按证券代码、原始生成时间、原始发送时间做严格一对一完整外连接。
相同键重复（即使内容相同）也停止，不取首/末条，不做多对多join或最近时间补齐。
只有基础时match_status=base_only，全部盘口字段null；只有盘口时depth_only，基础字段null；
双侧存在时matched。来源文件及包内1起始行号分别保留；上午下午行号不串接。

生成时间/发送时间统一为Parquet timestamp[ms]，保存上海本地墙钟时间，不附UTC标签。
旧发送时间仅秒精度，补零不表示真实毫秒精度。生成时间0变null，原始时间文本仍保留0。
其他非法时间拒绝，发送时间不会替代生成时间；不能按生成时间去重。
旧价量字段和特殊值原样按契约类型保留，999999.999不擅自清洗；原空队列字符串保留为空字符串，
与“无盘口行”的null区分。十档卖价原来十到一，卖量按XTP更正的一到十；买盘均一到十。
买卖一委托队列原字符串保留，暂不转换为列表。

## 存储、安全和核验

Rust流式读取全部包，并检查7z退出状态。选中行写日期.partial里的临时TSV，经GNU sort用
256MiB排序缓冲和单线程排序，临时文件也在该日期目录；随后最多保留2条关联候选，按批写Arrow。
输出按symbol、send_time、原始生成时间数值排序。每个品种每天一份Parquet，ZSTD3、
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
