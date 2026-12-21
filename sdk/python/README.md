# QuantStone SDK for Python

独立 Python 客户端项目，通过 QuantStone Data HTTP API 读取数据，不依赖服务器安装包。

```bash
python -m pip install -e sdk/python
```

```python
from quantstone_sdk import QuantStoneClient

qs = QuantStoneClient("http://127.0.0.1:5173/api/v1")
print(qs.datasets())
print(qs.coverage("tushare.cn.stock.daily"))

table = qs.read(
    "tushare.cn.stock.daily",
    start="2026-11-01",
    end="2026-11-24",
    ts_code="000001.SZ",
)
```

支持 `datasets`、`contracts`、`describe`、`coverage`、`read`、`read_pandas` 和 `download`。分区数据必须提供
日期范围或至少一个主键条件；快照数据允许完整读取。字符串主键过滤支持 `*`/`?` 通配符。


## 0.2.0：日内时间范围

```python
table = qs.read(
    "zhongtai.cn.stock.l2_depth.sz",
    start="2026-03-23", end="2026-03-23", symbol="302132",
    time_field="generated_time",
    time_start="2026-03-23T09:30:00",
    time_end="2026-03-23T09:31:00",
)
```

`read_pandas`、`download`接受相同参数。timestamp边界可传Python datetime或ISO文本，
必须是无时区交易所本地时间；整数编码时间传int或十进制文本，例如逐笔event_time的
93000000代表09:30:00.000。沪市中泰snapshot_time则是YYYYMMDDHHMMSS，不要混用编码。
不指定time_field时使用契约time_field；若契约仅指向trade_date，必须显式选时间字段。
范围含time_start、不含time_end，允许只给一端；null时间不匹配。日期条件与时间条件取交集，
日期start/end仍是包含两端，整数时钟范围对所选各日期分别生效。跨午夜需拆两次请求。

筛选在服务端Parquet读取阶段执行，减少下载数据量；实际磁盘裁剪效果取决于行组统计及排序。
结果不保证跨文件全局时间排序。此升级不包含回放缓存或前端进度条；read仍将所选结果载入内存。
服务端必须同步升级；分区下载仍要求日期或主键条件，建议始终指定日期和证券。

在项目根目录更新：`python -m pip install --upgrade ./sdk/python`。
其他项目使用的解释器/虚拟环境也需分别安装；此版本未发布到PyPI。服务地址请显式传入，
例如`http://服务器IP:5173/api/v1`（旧默认8000保持不变）。

## 0.3.0：多证券筛选与字段选择

```python
table = qs.read(
    "zhongtai.cn.stock.l2_depth.sz",
    start="2026-03-23", end="2026-03-23",
    filters={"symbol": ["302132", "000001"]},
    columns=["symbol", "generated_time", "last_px"],
    time_field="generated_time",
    time_start="2026-03-23T09:30:00",
    time_end="2026-03-23T09:31:00",
)
```

- `read`、`read_pandas`、`download`均支持；也可以直接传`symbol=["302132", "000001"]`。
  现有`symbol="302132"`调用不变。实际字段和代码格式以`describe()`的契约为准。
- 同一主键字段的列表按IN（任一值匹配），多个字段之间AND；仍只支持主键筛选。
  列表只能包含精确值；字符串通配符继续使用单值参数，例如`symbol="00000?"`。
- `columns`省略返回所有列；提供时按列表顺序返回，允许不包含主键、分区及时间筛选字段。
  空列表、重复列、未知列会报错，不会悄悄退回全表；证券空列表也会报错。
- `filters`字典与同名关键字筛选不能同时使用。新增`columns`、`filters`为SDK保留参数名。
- HTTP接口通过重复查询参数传递，例如`symbol=302132&symbol=000001&columns=symbol&columns=last_px`；
  不使用逗号分隔，也不把Python列表转成字符串。`/rows`及`/download`语义一致，CSV同样支持。
- 服务端将IN谓词和列投影传给Parquet读取器；通配符会额外读取筛选列，处理后只返回所选列。
  减少网络传输和解码量，实际磁盘I/O收益仍取决于行组统计和排序；不是全日结果在客户端裁剪。

先升级服务端，再在调用项目自己的Python环境安装`./sdk/python`或0.3.0 wheel。
本轮不增加直接本地文件读取，也不改变存储格式或回放缓存。

## 0.4.0：本机直接读取

```python
qs = QuantStoneClient(
    "http://127.0.0.1:5173/api/v1",
    mode="local",
    local_data_root="/home/hhd_data/quantstone-data",
)
table = qs.read(
    "zhongtai.cn.stock.l2_depth.sz",
    start="2026-03-23", end="2026-03-23",
    symbol=["302132", "000001"],
    columns=["symbol", "generated_time", "last_px"],
    time_field="generated_time",
    time_start="2026-03-23T09:30:00", time_end="2026-03-23T09:31:00",
)
```

默认仍是`mode="http"`。local模式同样支持read/read_pandas/download；先调用API取得Catalog当前
有效分区清单，再直接读取本机Parquet，API只传元数据，不生成或传输数据导出文件。
不直接读取SQLite，也不扫描datasets目录。服务端和SDK必须都升级0.4.0。

`local_data_root`必须指向与服务端相同的数据根目录，并有读取权限；另一台机器自己的同名空目录
不能使用。读取失败会明确报错，不自动回退HTTP。API仍需要运行，用于获取、续期和释放读取清单。

服务端在数据根的`.local_reads/<租约ID>/`创建同盘硬链接，不复制Parquet内容；因此已开始的读取
不受之后修复/合并/原路径删除影响。不能原地修改已发布文件，发布操作必须继续使用原子替换。
如果数据文件在其他文件系统且无法硬链接，会拒绝本地模式，不退化为整文件拷贝。

SDK在每个文件开始前续期10分钟，文件打开后使用同一个句柄直到读完；正常/异常结束均尝试释放。
进程崩溃或释放请求失败时，服务端每分钟清理过期链接，服务重启也保留未过期租约。
若两文件间超过10分钟且租约已过期，读取失败，调用方需重新发起，不返回混合版本或部分结果。
存在有效租约时永久删除数据集会被阻止，释放或过期后可重新审查删除。

本地read仍将筛选结果装入内存；本地download读取后写出Parquet/CSV，也不是流式全历史导出。
本轮不包含查询缓存或分批回放接口。节省的是导出序列化、HTTP传输和再次解码；原始文件读取、
过滤和解压仍存在，小查询不保证比HTTP快。
