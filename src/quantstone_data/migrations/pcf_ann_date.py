"""显式、可核验的 ETF 清单披露日迁移；prepare 在线只读，apply 须停 Web。"""

import argparse
import hashlib
import json
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

DATASETS = tuple(f"tushare.cn.etf.etf_bs_{market}_detail" for market in ("sh", "sz"))


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def connect(database):
    db = sqlite3.connect(database, timeout=60, uri=str(database).startswith("file:"))
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


def snapshot(db, dataset):
    return {
        "dataset": dict(db.execute("SELECT * FROM datasets WHERE id=?", (dataset,)).fetchone()),
        "schemas": [
            dict(r)
            for r in db.execute(
                "SELECT * FROM dataset_schema_versions WHERE dataset_id=? ORDER BY version",
                (dataset,),
            )
        ],
        "partitions": [
            dict(r)
            for r in db.execute(
                "SELECT * FROM catalog_partitions WHERE dataset_id=? ORDER BY partition_key",
                (dataset,),
            )
        ],
        "files": [
            dict(r)
            for r in db.execute(
                "SELECT * FROM catalog_files WHERE dataset_id=? ORDER BY id", (dataset,)
            )
        ],
    }


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    with temporary.open("w") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    fsync_dir(path.parent)


def fsync_dir(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def prepare(database, root, audit):
    """生成独立新文件；旧 Catalog/文件不动，逐分区回读与原始排序切片精确相等。"""
    root, audit = root.resolve(), audit.resolve()
    if (audit / "plan.json").exists():
        raise ValueError("迁移计划已存在，请使用原计划或新的审计目录")
    migration = str(uuid4())
    plan = {"migration": migration, "root": str(root), "datasets": {}}
    with closing(connect(f"file:{database}?mode=ro")) as db:
        for dataset in DATASETS:
            before = snapshot(db, dataset)
            policy = json.loads(before["dataset"]["storage_policy"])
            if (
                policy.get("logical_partition_field") != "trade_date"
                or policy.get("layout") != "daily"
            ):
                raise ValueError(f"{dataset}: 仅迁移旧 trade_date daily 布局")
            current = before["dataset"]["current_schema_version"]
            if (
                next(s for s in before["schemas"] if s["version"] == current)["time_field"]
                != "trade_date"
            ):
                raise ValueError("契约与旧分区口径不一致")
            tables = []
            source_paths = set()
            for part in before["partitions"]:
                path = root / part["file_path"]
                if part["file_path"] in source_paths:
                    raise ValueError("daily 文件被多个分区引用，拒绝重复读取")
                source_paths.add(part["file_path"])
                if digest(path) != part["sha256"]:
                    raise ValueError(f"原文件摘要不一致: {path}")
                table = pq.ParquetFile(path).read()
                if table.num_rows != part["row_count"] or table["ann_date"].null_count:
                    raise ValueError(f"原文件行数或披露日无效: {path}")
                if set(map(str, table["trade_date"].to_pylist())) != {part["partition_key"]}:
                    raise ValueError(f"原交易日分区不一致: {path}")
                tables.append(table)
            outputs = []
            total = sum(t.num_rows for t in tables)
            if tables:
                original = pa.concat_tables(tables).combine_chunks()
                ordered = original.sort_by(
                    [
                        ("ann_date", "ascending"),
                        ("trade_date", "ascending"),
                        ("ts_code", "ascending"),
                    ]
                )
                keys = ordered.select(["trade_date", "ts_code", "ann_date"]).to_pylist()
                if len({tuple(r.values()) for r in keys}) != total:
                    raise ValueError("原数据存在重复主键，拒绝迁移")
                del keys, tables, original
                dates = ordered["ann_date"].to_pylist()
                begin = 0
                while begin < total:
                    end = begin + 1
                    while end < total and dates[end] == dates[begin]:
                        end += 1
                    day = str(dates[begin])
                    block = ordered.slice(begin, end - begin)
                    path = root / "datasets" / dataset / day / f"ann-migration-{migration}.parquet"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    pq.write_table(block, path, compression="zstd")
                    with path.open("rb") as stream:
                        os.fsync(stream.fileno())
                    fsync_dir(path.parent)
                    fsync_dir(path.parent.parent)
                    reread = pq.ParquetFile(path).read()
                    if not block.equals(reread, check_metadata=True):
                        raise ValueError(f"迁移回读字段值不一致: {path}")
                    if pc.count_distinct(reread["ann_date"]).as_py() != 1:
                        raise ValueError("新分区披露日期不唯一")
                    outputs.append(
                        {
                            "partition_key": day,
                            "file_path": str(path.relative_to(root)),
                            "row_count": block.num_rows,
                            "size_bytes": path.stat().st_size,
                            "sha256": digest(path),
                        }
                    )
                    begin = end
            if snapshot(db, dataset) != before:
                raise ValueError("准备期间 Catalog 已变化，请重新准备")
            plan["datasets"][dataset] = {"before": before, "outputs": outputs, "rows": total}
            print(
                json.dumps({"dataset": dataset, "rows": total, "partitions": len(outputs)}),
                flush=True,
            )
    atomic_json(audit / "plan.json", plan)
    return plan


def apply(database, root, audit):
    """停 Web 后调用；两数据集和契约在一个事务切换，旧物理文件原位保留用于恢复。"""
    plan = json.loads((audit / "plan.json").read_text())
    if str(root.resolve()) != plan["root"]:
        raise ValueError("数据根目录与迁移计划不一致")
    if set(plan["datasets"]) != set(DATASETS):
        raise ValueError("迁移计划数据集范围无效")
    # 必须再次核对新文件，损坏/未写完不进入事务。
    for item in plan["datasets"].values():
        for part in item["outputs"]:
            if digest(root / part["file_path"]) != part["sha256"]:
                raise ValueError("新文件摘要不一致，拒绝切换")
    with closing(connect(database)) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            current = [
                json.loads(
                    db.execute("SELECT storage_policy FROM datasets WHERE id=?", (d,)).fetchone()[0]
                ).get("ann_date_migration")
                for d in DATASETS
            ]
            if current == [plan["migration"]] * 2:
                db.rollback()
                return  # commit 后崩溃/重试不重复切换。
            for dataset, item in plan["datasets"].items():
                if snapshot(db, dataset) != item["before"]:
                    raise ValueError("Catalog/契约已变化，拒绝使用过期迁移计划")
                for table in ("collection_jobs", "import_jobs", "maintenance_jobs"):
                    if db.execute(
                        f"SELECT 1 FROM {table} WHERE dataset_id=? AND status IN "
                        "('queued','running','cancelling','scanning','importing') LIMIT 1",
                        (dataset,),
                    ).fetchone():
                        raise ValueError("目标数据集仍有活动任务，禁止迁移")
            # 保存原任务参数，恢复时不必还原全库，也不覆盖其他数据集的更新。
            jobs = [
                dict(row)
                for d in DATASETS
                for row in db.execute(
                    "SELECT id, parameters FROM collection_jobs WHERE dataset_id=?", (d,)
                )
            ]
            atomic_json(audit / "old-job-parameters.json", jobs)
            now = datetime.now(UTC).isoformat()
            for dataset, item in plan["datasets"].items():
                policy = json.loads(item["before"]["dataset"]["storage_policy"])
                policy.update(
                    logical_partition_field="ann_date", ann_date_migration=plan["migration"]
                )
                db.execute("DELETE FROM catalog_partitions WHERE dataset_id=?", (dataset,))
                db.execute("DELETE FROM catalog_files WHERE dataset_id=?", (dataset,))
                for part in item["outputs"]:
                    file_id = db.execute(
                        "INSERT INTO catalog_files "
                        "(dataset_id,path,row_count,size_bytes,sha256,created_at) "
                        "VALUES (?,?,?,?,?,?)",
                        (
                            dataset,
                            part["file_path"],
                            part["row_count"],
                            part["size_bytes"],
                            part["sha256"],
                            now,
                        ),
                    ).lastrowid
                    db.execute(
                        "INSERT INTO catalog_partitions (dataset_id,partition_key,file_path,"
                        "file_id,row_count,size_bytes,sha256,collection_run_id,published_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?)",
                        (
                            dataset,
                            part["partition_key"],
                            part["file_path"],
                            file_id,
                            part["row_count"],
                            part["size_bytes"],
                            part["sha256"],
                            plan["migration"],
                            now,
                        ),
                    )
                db.execute(
                    "UPDATE datasets SET storage_policy=?,updated_at=? WHERE id=?",
                    (json.dumps(policy), now, dataset),
                )
                db.execute(
                    "UPDATE dataset_schema_versions SET time_field='ann_date' "
                    "WHERE dataset_id=? AND version=?",
                    (dataset, item["before"]["dataset"]["current_schema_version"]),
                )
            for job in jobs:
                params = json.loads(job["parameters"])
                params["legacy_partition_field"] = "trade_date"
                db.execute(
                    "UPDATE collection_jobs SET parameters=? WHERE id=?",
                    (json.dumps(params), job["id"]),
                )
            db.commit()
        except BaseException:
            db.rollback()
            raise
    atomic_json(audit / "applied.json", {"migration": plan["migration"], "applied_at": now})


def rollback(database, root, audit):
    """只允许新分区尚未被采集改写时回退；不还原整库、不删除新旧文件。"""
    plan = json.loads((audit / "plan.json").read_text())
    if str(root.resolve()) != plan["root"]:
        raise ValueError("数据根目录不一致")
    for item in plan["datasets"].values():
        for part in item["before"]["partitions"]:
            if digest(root / part["file_path"]) != part["sha256"]:
                raise ValueError("原文件摘要不一致，无法回退")
    with closing(connect(database)) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            for dataset, item in plan["datasets"].items():
                state = snapshot(db, dataset)
                if (
                    json.loads(state["dataset"]["storage_policy"]).get("ann_date_migration")
                    != plan["migration"]
                ):
                    raise ValueError("当前契约不是该迁移结果")
                columns = ("partition_key", "file_path", "row_count", "size_bytes", "sha256")
                actual = [{key: r[key] for key in columns} for r in state["partitions"]]
                if actual != item["outputs"]:
                    raise ValueError("迁移后已有分区更新，拒绝回退以免丢数据")
                for table in ("collection_jobs", "import_jobs", "maintenance_jobs"):
                    if db.execute(
                        f"SELECT 1 FROM {table} WHERE dataset_id=? AND status IN "
                        "('queued','running','cancelling','scanning','importing')",
                        (dataset,),
                    ).fetchone():
                        raise ValueError("存在活动任务，禁止回退")
            for dataset, item in plan["datasets"].items():
                before = item["before"]
                db.execute("DELETE FROM catalog_partitions WHERE dataset_id=?", (dataset,))
                db.execute("DELETE FROM catalog_files WHERE dataset_id=?", (dataset,))
                file_ids = {}
                for old in before["files"]:
                    values = {k: v for k, v in old.items() if k != "id"}
                    file_ids[old["id"]] = insert_record(db, "catalog_files", values)
                for old in before["partitions"]:
                    values = {k: v for k, v in old.items() if k != "id"}
                    values["file_id"] = file_ids.get(old["file_id"])
                    insert_record(db, "catalog_partitions", values)
                db.execute(
                    "UPDATE datasets SET storage_policy=?,updated_at=? WHERE id=?",
                    (before["dataset"]["storage_policy"], before["dataset"]["updated_at"], dataset),
                )
                for schema in before["schemas"]:
                    db.execute(
                        "UPDATE dataset_schema_versions SET time_field=? WHERE id=?",
                        (schema["time_field"], schema["id"]),
                    )
                for job in db.execute(
                    "SELECT id,parameters FROM collection_jobs WHERE dataset_id=?", (dataset,)
                ).fetchall():
                    params = json.loads(job["parameters"])
                    params["legacy_partition_field"] = "ann_date"
                    db.execute(
                        "UPDATE collection_jobs SET parameters=? WHERE id=?",
                        (json.dumps(params), job["id"]),
                    )
            for job in json.loads((audit / "old-job-parameters.json").read_text()):
                db.execute(
                    "UPDATE collection_jobs SET parameters=? WHERE id=?",
                    (job["parameters"], job["id"]),
                )
            db.commit()
        except BaseException:
            db.rollback()
            raise
    atomic_json(audit / "rolled-back.json", {"migration": plan["migration"]})


def insert_record(db, table, values):
    return db.execute(
        f"INSERT INTO {table} ({','.join(values)}) VALUES ({','.join('?' for _ in values)})",
        tuple(values.values()),
    ).lastrowid


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["prepare", "apply", "rollback"])
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--data-root", required=True, type=Path)
    parser.add_argument("--audit-dir", required=True, type=Path)
    parser.add_argument("--web-stopped", action="store_true")
    args = parser.parse_args()
    if args.action in {"apply", "rollback"} and not args.web_stopped:
        parser.error("apply/rollback 必须先停止 Web 服务，并显式传 --web-stopped")
    globals()[args.action](args.database, args.data_root, args.audit_dir)


if __name__ == "__main__":
    main()
