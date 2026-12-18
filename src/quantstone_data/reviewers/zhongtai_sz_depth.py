"""深市兼容盘口逐批审核；不依赖统计信息，不填充或纠正源值。"""

from datetime import date
from functools import partial

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from ..field_types import arrow_type
from ..reviewer_types import ReviewContext, ReviewerDefinition, ReviewReport


def _all(value, rule):
    if value.null_count or pc.all(value).as_py() is False:
        raise ValueError(rule)


def _time(raw, day, modern, generated):
    pattern = r"^[0-9]{17}$" if modern else (r"^[0-9]{1,10}$" if generated
                                                       else r"^[0-9]{1,6}$")
    _all(pc.match_substring_regex(raw, pattern), "原始时间格式错误")
    epoch = (day - date(1970, 1, 1)).days * 86400000
    n = raw.cast(pa.int64())
    if modern:
        if generated:
            _all(pc.equal(pc.divide(n, 1000000000), int(day.strftime("%Y%m%d"))),
                 "原始时间日期错误")
        else:
            dates = pc.utf8_slice_codeunits(raw, 0, 8)
            for value in pc.unique(dates).to_pylist():
                date.fromisoformat(value)  # 日历合法性，不能将2月30日等归一化。
            epoch = pc.strptime(dates, format="%Y%m%d", unit="ms").cast(pa.int64())
        n = pc.subtract(n, pc.multiply(pc.divide(n, 1000000000), 1000000000))
    elif not generated:
        n = pc.multiply(n, 1000)
    h = pc.divide(n, 10000000)
    m = pc.subtract(pc.divide(n, 100000), pc.multiply(h, 100))
    sec_ms = pc.subtract(n, pc.multiply(pc.divide(n, 100000), 100000))
    valid = pc.and_(pc.and_(pc.greater_equal(n, 0), pc.less(h, 24)),
                    pc.and_(pc.less(m, 60), pc.less(sec_ms, 60000)))
    if modern or not generated:
        _all(valid, "原始时间时分秒错误")
    result = pc.add(epoch, pc.add(pc.multiply(h, 3600000), pc.add(pc.multiply(m, 60000), sec_ms)))
    result = pc.multiply(result, 1000).cast(pa.timestamp("us"))
    if generated and not modern:
        return pc.if_else(pc.and_(valid, pc.not_equal(n, 0)), result, None)
    return result


def _review(context: ReviewContext, dataset_id: str) -> ReviewReport:
    count = 0
    invalid_count = 0
    invalid_examples = []
    channel_mismatch_count = 0
    cross_day_count = 0
    cross_day_examples = []
    try:
        reader = pq.ParquetFile(context.artifact_path)
        count = reader.metadata.num_rows
        expected = pa.schema(
            [pa.field(f.name, arrow_type(f.data_type), f.nullable) for f in context.schema.fields]
        )
        if reader.schema_arrow != expected:
            raise ValueError("字段顺序、类型或可空性与契约不一致")
        if count == 0:
            raise ValueError("分区不能为空")
        prior = None
        seen = 0
        day = context.expected_partition
        for batch in reader.iter_batches(batch_size=65536):
            a = dict(zip(batch.schema.names, batch.columns, strict=True))
            if day is None:
                day = a["trade_date"][0].as_py()
            if day is None:
                raise ValueError("交易日期为空")
            modern = day >= date(2016, 5, 9)
            for f in expected:
                if not f.nullable and a[f.name].null_count:
                    raise ValueError(f"必填字段为空：{f.name}")
                if pa.types.is_floating(f.type):
                    _all(pc.fill_null(pc.is_finite(a[f.name]), True), f"非有限数值：{f.name}")
            _all(pc.equal(a["trade_date"], pa.scalar(day)), "分区日期不一致")
            _all(pc.equal(a["source_format"], "sz_v5" if modern else "sz_legacy"), "来源版本错误")
            pattern = (
                r"^159[0-9]{3}$"
                if ".etf." in dataset_id
                else r"^(000|001|002|003|300|301|302)[0-9]{3}$"
            )
            _all(pc.match_substring_regex(a["symbol"], pattern), "证券分类错误")
            _all(
                pc.equal(a["record_no"], pa.array(range(seen + 1, seen + batch.num_rows + 1))),
                "内部记录序号不连续或重复",
            )
            _all(
                pc.is_in(
                    a["match_status"], value_set=pa.array(["matched", "base_only", "depth_only"])
                ),
                "关联状态错误",
            )
            for side, missing_status, indices in (
                ("base", "depth_only", list(range(14, 30)) + list(range(76, 96))),
                ("depth", "base_only", list(range(30, 76)) + list(range(96, 101))),
            ):
                missing = pc.equal(a["match_status"], missing_status)
                for suffix in (
                    "source_file",
                    "source_row_no",
                    "raw_generated_time",
                    "raw_send_time",
                ):
                    _all(
                        pc.equal(pc.is_null(a[f"{side}_{suffix}"]), missing), "来源与关联状态不一致"
                    )
                present = pc.invert(missing)
                _all(pc.greater(pc.filter(a[f"{side}_source_row_no"], present), 0), "来源行号错误")
                for i in indices:
                    col = pc.filter(batch.column(i), missing)
                    if col.null_count != len(col):
                        raise ValueError(f"缺失侧字段必须为空：{batch.schema.names[i]}")
                for generated in (False, True):
                    raw = pc.filter(
                        a[f"{side}_raw_{'generated' if generated else 'send'}_time"], present
                    )
                    _time(raw, day, modern, generated)
            both = pc.equal(a["match_status"], "matched")
            if modern:
                channel_mismatch_count += pc.sum(pc.not_equal(
                    pc.filter(a["base_channel_no"], both),
                    pc.filter(a["depth_channel_no"], both),
                )).as_py() or 0
            shared = ["raw_generated_time"] + (
                ["security_id_source", "md_stream_id"]
                if modern
                else ["raw_send_time"]
            )
            for suffix in shared:
                left, right = (pc.filter(a[f"{side}_{suffix}"], both) for side in ("base", "depth"))
                if suffix.startswith("raw_"):
                    left, right = left.cast(pa.int64()), right.cast(pa.int64())
                _all(pc.equal(left, right), "两侧关联键或元数据不一致")
            raw_gen = pc.coalesce(a["base_raw_generated_time"], a["depth_raw_generated_time"])
            raw_send = pc.coalesce(a["base_raw_send_time"], a["depth_raw_send_time"])
            for name, raw, generated in [
                ("generated_time", raw_gen, True),
                ("send_time", raw_send, False),
            ]:
                target = _time(raw, day, modern, generated)
                if not a[name].equals(target):
                    raise ValueError(f"标准时间与原始时间不一致：{name}")
            if modern:
                cross_day = pc.or_(
                    pc.fill_null(pc.not_equal(
                        pc.utf8_slice_codeunits(a["base_raw_send_time"], 0, 8),
                                              day.strftime("%Y%m%d")), False),
                    pc.fill_null(pc.not_equal(
                        pc.utf8_slice_codeunits(a["depth_raw_send_time"], 0, 8),
                                              day.strftime("%Y%m%d")), False))
                cross_day_count += pc.sum(cross_day.cast(pa.int64())).as_py() or 0
                if len(cross_day_examples) < 10:
                    rows = batch.select(["symbol", "base_raw_send_time", "depth_raw_send_time"])
                    cross_day_examples.extend(rows.filter(cross_day).slice(
                        0, 10 - len(cross_day_examples)).to_pylist())
            if not modern:
                invalid = pc.and_(pc.is_null(a["generated_time"]),
                                  pc.not_equal(raw_gen.cast(pa.int64()), 0))
                invalid_count += pc.sum(invalid.cast(pa.int64())).as_py() or 0
                if len(invalid_examples) < 10:
                    codes = pc.filter(a["symbol"], invalid).slice(0, 10 - len(invalid_examples))
                    values = pc.filter(raw_gen, invalid).slice(0, len(codes))
                    invalid_examples.extend({"symbol":code, "raw":value}
                                            for code, value in zip(codes.to_pylist(),
                                                                   values.to_pylist(), strict=True))
                for i in range(76, 101):
                    if batch.column(i).null_count != batch.num_rows:
                        raise ValueError("旧版新增字段必须为空")
            elif a["end_of_day_marker"].null_count != batch.num_rows:
                raise ValueError("旧闭市标记不得由新交易阶段推断")
            # 有序唯一键同时校验批次边界；只取三个窄列，不保留全文件键集合。
            keys = zip(
                a["symbol"].to_pylist(),
                (raw_gen if modern else raw_send).cast(pa.int64()).to_pylist(),
                raw_gen.cast(pa.int64()).to_pylist(),
                strict=True,
            )
            for key in keys:
                if prior is not None and key <= prior:
                    raise ValueError("业务关联键重复或排序错误")
                prior = key
            seen += batch.num_rows
        warnings = ({"rule": "invalid_generated_time", "count": invalid_count,
                     "message": f"{invalid_count}行原始生成时间非法，已保留原值，"
                                "标准生成时间记为null；"
                                "关联仍使用原始完整键。",
                     "examples": invalid_examples},) if invalid_count else ()
        if channel_mismatch_count:
            warnings += ({"rule": "channel_mismatch", "count": channel_mismatch_count,
                          "message": "两侧频道不同，原值分别保留；按证券代码和生成时间关联。"},)
        if cross_day_count:
            warnings += ({"rule": "cross_day_send_time", "count": cross_day_count,
                          "message": f"{cross_day_count}行发送日期与交易日不同，完整保留原始日期；"
                                     "归属和关联仍以交易日及生成时间为准。",
                          "examples": cross_day_examples},)
        return ReviewReport(dataset_id, True, count, (), warnings)
    except (ValueError, OSError, pa.ArrowException) as exc:
        return ReviewReport(dataset_id, False, count, ({"rule": "sz_depth", "message": str(exc)},))


REVIEWERS = tuple(
    ReviewerDefinition(dataset_id=dataset_id, function=partial(_review, dataset_id=dataset_id))
    for dataset_id in ("zhongtai.cn.stock.l2_depth.sz", "zhongtai.cn.etf.l2_depth.sz")
)
