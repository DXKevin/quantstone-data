"""一个日包、一次解压、六个独立契约的联合采集。"""

import json
import shutil
from datetime import date

from ..collection_protocol import CollectionResult, DatasetArtifact
from ..logging_config import log_event

DATASET_IDS = (
    "tb_xxlpd.cn.stock.l2_order.sz", "tb_xxlpd.cn.stock.l2_trade.sz",
    "tb_xxlpd.cn.stock.l2_depth.sz", "tb_xxlpd.cn.stock.l2_depth.sh",
    "tb_xxlpd.cn.etf.l2_depth.sz", "tb_xxlpd.cn.etf.l2_depth.sh",
)


def collect_joint(context, parameters, _fields):
    # 延迟导入兼容两个旧入口，避免注册表的循环导入。
    from .wind_depth import pipeline as depth
    from .wind_depth.schema import ALL_DATASET_IDS
    from .wind_l2_sz import pipeline as ticks

    if context.data_root is None:
        raise RuntimeError("Wind 联合采集缺少数据根目录")
    expected = date.fromisoformat(str(parameters["trade_date"]))
    root = context.data_root / "cache" / "wind_l2_joint"
    archive = root / "archives" / f"{expected:%Y%m}" / f"{expected:%Y%m%d}.7z"
    outputs = {}
    with ticks._PIPELINE_LOCK:
        depth._check_cancel(context)
        ticks.ensure_archive(expected, archive)
        depth._check_cancel(context)
        inventory = {}
        source = depth.extract_quotes(
            archive, root / "extracted", expected, joint=True, inventory=inventory,
        )
        log_event(
            "wind_joint_archive_inventory", job_id=context.job_id, run_id=context.run_id,
            trade_date=expected.isoformat(), quote_prefix_counts=inventory,
        )
        targets = {m: context.staging_dir / f"l2_depth_{m}.parquet" for m in ALL_DATASET_IDS}
        diagnostics = (context.data_root / 'logs' / 'wind_depth_anomalies'
                       / str(context.run_id) / f'{expected:%Y%m%d}.jsonl')
        counts = depth.convert_day(
            source, targets, expected, context=context, diagnostics_path=diagnostics,
            source_archive=archive,
        )
        with diagnostics.open(encoding='utf-8') as stream:
            reasons = [json.loads(line)['reason'] for line in stream]
        for group, target in targets.items():
            dataset_id = ALL_DATASET_IDS[group]
            outputs[dataset_id] = [DatasetArtifact(
                dataset_id, target, {"trade_date": expected.isoformat()}, counts[group]["rows"]
            )]
        for spec in (ticks.ORDER, ticks.TRADE):
            depth._check_cancel(context)
            target = context.staging_dir / spec.output_name
            rows = ticks.convert_extracted_day(source, target, spec, expected, context=context)
            outputs[spec.dataset_id] = [DatasetArtifact(
                spec.dataset_id, target, {"trade_date": expected.isoformat()}, rows
            )]
        depth._check_cancel(context)
        # 任一转换失败或取消，都保留日包及完整解压缓存供重试。
        shutil.rmtree(source)
        archive.unlink(missing_ok=True)
    return CollectionResult(outputs, provenance={
        "source": "wind_baidu_joint", "archive": archive.name, "depth": counts,
        "quote_prefix_counts": inventory,
        "anomalies_path": str(diagnostics),
        "anomalies_count": len(reasons),
        "nullified_fields": reasons.count('int64_overflow'),
        "empty_securities": reasons.count('all_three_files_header_only'),
    })
