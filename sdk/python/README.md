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
