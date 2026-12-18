"""自有深市转换产物：报告、复制凭据、页脚与抽样检查，不重复全量业务审核。"""

import json
from datetime import date
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from ..field_types import arrow_type
from ..reviewer_types import ReviewContext, ReviewReport


def review_converted(context: ReviewContext, dataset_id: str, source: Path,
                     report_root: Path, data_root: Path) -> ReviewReport:
    count = 0
    try:
        kinds = {f"zhongtai.cn.{k}.l2_depth.sz": k for k in ("stock", "etf")}
        if dataset_id not in kinds or context.expected_partition is None:
            raise ValueError("转换报告轻量审核仅支持中泰深市股票/ETF盘口日分区")
        kind = kinds[dataset_id]
        day = context.expected_partition.strftime("%Y%m%d")
        root = report_root.resolve()
        if not root.is_relative_to((data_root / "imports").resolve()):
            raise ValueError("转换报告目录必须位于数据根imports下")
        filename = f"l2_depth_{kind}.parquet"
        if source.resolve() != root / day[:6] / kind / day / filename:
            raise ValueError("转换报告目录与源文件不匹配")
        report = json.loads((root / "reports" / f"{day}.json").read_text())
        receipt = json.loads((root / "transfers" / f"{day}.json").read_text())
        if (report.get("trade_date") != day or report.get("schema_version") != 3
                or report.get("kinds") != ["stock", "etf"] or receipt.get("date") != day):
            raise ValueError("转换报告日期、版本或品种不匹配")
        if context.artifact_path.stat().st_size != receipt["files"][filename]["size"]:
            raise ValueError("文件大小与已校验复制凭据不一致")
        reader = pq.ParquetFile(context.artifact_path)
        expected = pa.schema([pa.field(f.name, arrow_type(f.data_type), f.nullable)
                              for f in context.schema.fields])
        if reader.schema_arrow != expected:
            raise ValueError("字段顺序、类型或可空性与契约不一致")
        count = reader.metadata.num_rows
        if count <= 0 or count != report["output_rows"][["stock", "etf"].index(kind)]:
            raise ValueError("行数与转换报告不一致或分区为空")
        # 页脚检查覆盖每个行组，但不读取所有数据页。
        date_index = reader.schema_arrow.get_field_index("trade_date")
        for i in range(reader.num_row_groups):
            stats = reader.metadata.row_group(i).column(date_index).statistics
            if (stats is None or not stats.has_min_max or stats.null_count != 0
                    or stats.min != context.expected_partition or stats.max != stats.min):
                raise ValueError("行组日期统计与目标分区不一致")
        groups = sorted({0, reader.num_row_groups // 2, reader.num_row_groups - 1})
        sampled = 0
        for i in groups:
            # 各取首/中/末行组的首/中/末行，最多9行；只解码三个行组。
            table = reader.read_row_group(i)
            indices = sorted({0, table.num_rows // 2, table.num_rows - 1})
            rows = table.take(pa.array(indices, type=pa.int64()))
            sampled += rows.num_rows
            for f in expected:
                col = rows[f.name]
                if not f.nullable and col.null_count:
                    raise ValueError(f"抽样必填字段为空：{f.name}")
                if pa.types.is_floating(f.type) and not pc.all(
                    pc.fill_null(pc.is_finite(col), True)
                ).as_py():
                    raise ValueError(f"抽样非有限数值：{f.name}")
            if rows["trade_date"].to_pylist() != [context.expected_partition] * rows.num_rows:
                raise ValueError("抽样交易日期不一致")
            pattern = (r"^159[0-9]{3}$" if kind == "etf"
                       else r"^(000|001|002|003|300|301|302)[0-9]{3}$")
            if not pc.all(pc.match_substring_regex(rows["symbol"], pattern)).as_py():
                raise ValueError("抽样证券分类错误")
            fmt = "sz_v5" if context.expected_partition >= date(2016, 5, 9) else "sz_legacy"
            if rows["source_format"].to_pylist() != [fmt] * rows.num_rows:
                raise ValueError("抽样来源版本错误")
        warnings = [{
            "rule": "converted_light_review",
            "message": "自有转换报告+复制凭据+页脚+抽样核验，非全量审核",
            "sample_rows": sampled, "sample_row_groups": groups,
        }]
        mismatches = report.get("channel_mismatch_rows", [0, 0])[["stock", "etf"].index(kind)]
        if mismatches:
            warnings.append({"rule": "channel_mismatch", "count": mismatches,
                             "message": "转换报告记录两侧频道不同；原值分别保留。"})
        truncation = report.get("quantity_truncation", {})
        changed = truncation.get("counts", [[0, 0], [0, 0]])[["stock", "etf"].index(kind)]
        if any(changed):
            warnings.append({"rule": "quantity_truncation", "fields": truncation["fields"],
                             "counts": changed,
                             "message": "20161031两项总委托量按用户决定向零截断小数。"})
        return ReviewReport(dataset_id, True, count, (), tuple(warnings))
    except (ValueError, OSError, KeyError, IndexError, TypeError, pa.ArrowException) as exc:
        return ReviewReport(dataset_id, False, count,
                            ({"rule": "converted_light_review", "message": str(exc)},))
