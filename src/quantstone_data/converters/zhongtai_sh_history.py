"""独立历史批处理：Rust 转换，按月通过已有 HTTP 审核/移动入库。"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import subprocess
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import UTC, date, datetime
from itertools import groupby
from pathlib import Path
from urllib.request import Request, urlopen

KINDS = ("stock", "etf")
ACTIVE = {"created", "scanning", "importing"}


def dataset_id(kind: str) -> str:
    return f"zhongtai.cn.{kind}.l2_depth.sh"


def iso(day: str) -> str:
    return date.fromisoformat(day).isoformat()


def atomic_json(path: Path, value: dict | list) -> None:
    temporary = path.with_suffix(".tmp")
    with temporary.open("w") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def inventory(source: Path, start: str, end: str) -> list[Path]:
    result = []
    for year in sorted(source.iterdir()):
        if not year.is_dir() or len(year.name) != 4 or not year.name.isdigit():
            continue
        for day in sorted(year.iterdir()):
            if not day.is_dir() or len(day.name) != 8 or not day.name.isdigit():
                continue
            key = iso(day.name)  # 错误日期目录不得默默跳过。
            if day.name[:4] != year.name:
                raise ValueError(f"年份与目录日期不一致：{day}")
            if start <= key <= end:
                result.append(day)
    if not result:
        raise ValueError("指定范围内没有原始日期目录")
    return result


class API:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def call(self, path: str, payload: dict | None = None):
        request = Request(
            self.base + path,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={"Content-Type": "application/json"},
        )
        # POST 失败后停止，由重启时认领服务端已有任务解决不确定结果，不能盲重试。
        with urlopen(request, timeout=120) as response:
            return json.load(response)


class Batch:
    scanner_key = "zhongtai_l2_sh"

    def dataset_id(self, kind: str) -> str:
        return dataset_id(kind)

    def converter_command(self, source, converted):
        return [str(self.args.converter), str(source), str(converted)]

    def validate_completed(self, completed, day):
        pass

    def finish_completed(self, completed, day):
        completed.rmdir()

    def __init__(self, args, api=None):
        self.args = args
        self.state_lock = threading.RLock()
        self.root = args.work_root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.api = api or API(args.api_url)
        self.state_path = self.root / "state.json"
        self.state = (
            json.loads(self.state_path.read_text()) if self.state_path.exists()
            else {"jobs": {}, "failures": {}}
        )
        config = {"source": str(args.source.resolve()), "api": args.api_url,
                  "data_root": str(args.data_root.resolve()), "converter": str(args.converter)}
        if self.state.get("config", config) != config:
            raise ValueError("续跑配置与原批次不一致，请使用原路径/API/转换器")
        self.state["config"] = config

    def save(self, event: str, **details):
        with self.state_lock:
            self._save(event, **details)

    def _save(self, event: str, **details):
        now = datetime.now(UTC).isoformat()
        self.state.update(status=event, updated_at=now, **details)
        atomic_json(self.state_path, self.state)
        record = {"time": now, "event": event, **details}
        with (self.root / "events.jsonl").open("a") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        print(json.dumps(record, ensure_ascii=False), flush=True)

    def check_stop(self):
        if (self.root / "STOP").exists():
            self.save("paused")
            raise InterruptedError("发现 STOP，已在安全边界暂停")

    def published(self, kind: str) -> set[str]:
        entries = self.api.call(f"/catalog/partitions?dataset_id={self.dataset_id(kind)}")
        for entry in entries:
            path = (self.args.data_root / entry["file_path"]).resolve()
            if not path.is_relative_to(self.args.data_root.resolve()) or not path.is_file():
                raise RuntimeError(f"Catalog 文件缺失或越界：{path}")
            if path.stat().st_size != entry["size_bytes"]:
                raise RuntimeError(f"Catalog 文件体积不一致：{path}")
        return {entry["partition_key"] for entry in entries}

    def prepare_day(self, source: Path, published: dict[str, set[str]]):
        day = source.name
        month = self.root / day[:6]
        converted = month / "converted"
        files = {k: month / k / day / f"l2_depth_{k}.parquet" for k in KINDS}
        needed = [k for k in KINDS if iso(day) not in published[k] and not files[k].is_file()]
        if not needed:
            return
        converted.mkdir(parents=True, exist_ok=True)
        completed = converted / day
        if not completed.exists():
            if (converted / f".{day}.partial").exists():
                raise ValueError("存在中断的 .partial，请人工检查后再重试")
            free = shutil.disk_usage(self.root).free
            if free < self.args.min_free_gib * 1024**3:
                raise RuntimeError("剩余空间低于保留阈值，停止批次")
            self.save("converting", current_date=iso(day), free_bytes=free)
            logs = self.root / "logs"
            logs.mkdir(exist_ok=True)
            with (logs / f"{day}.log").open("a") as stream:
                result = subprocess.run(
                    self.converter_command(source, converted),
                    stdout=stream, stderr=subprocess.STDOUT, check=False,
                )
            if result.returncode:
                if result.returncode < 0:
                    raise RuntimeError(f"转换进程被信号终止：{result.returncode}")
                raise ValueError(f"转换失败（退出码{result.returncode}），见 logs/{day}.log")
        self.validate_completed(completed, day)
        for kind in KINDS:
            output = completed / files[kind].name
            if not output.exists():
                if kind in needed:
                    raise ValueError(f"完整日期目录缺少 {output.name}")
                continue
            target = files[kind]
            if kind not in needed:
                # 一侧已入库或已待导入时，保留本次额外输出，不替换任何既有文件。
                target = month / "retained" / day / output.name
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                raise ValueError(f"拒绝覆盖已有输出：{target}")
            output.rename(target)
        self.finish_completed(completed, day)
        self.save("converted", current_date=iso(day))

    def wait_job(self, job: dict, *, execute: bool) -> dict:
        submitted = False
        started = time.monotonic()
        while True:
            status = job["status"]
            if status in {"cancelled", "cancelling"}:
                raise InterruptedError(f"导入被取消，停止批次：{job['id']}")
            if status == "review_ready" and execute and not submitted:
                manifest = self.api.call(f"/import-jobs/{job['id']}/manifest")
                entries = manifest["files"]
                if any(e["status"] not in {"ready", "duplicate"} for e in entries):
                    self.save("review_failed", import_job=job["id"])
                    return job
                if not any(e["status"] == "ready" for e in entries):
                    raise RuntimeError("待导入任务没有 ready 文件")
                self.check_stop()
                self.api.call(f"/import-jobs/{job['id']}/execute", {})
                submitted = True
            elif status not in ACTIVE and not (submitted and status == "review_ready"):
                return job
            if time.monotonic() - started > 6 * 3600:
                raise RuntimeError(f"导入等待超过6小时：{job['id']}")
            time.sleep(self.args.poll_seconds)
            job = self.api.call(f"/import-jobs/{job['id']}")

    def recover_jobs(self, month: str, kind: str):
        root = str(self.root / month / kind)
        # POST 成功但客户端没保存 ID 时，仍能通过唯一批次目录找回任务。
        jobs = self.api.call(f"/import-jobs?dataset_id={self.dataset_id(kind)}&limit=500")
        for job in reversed(jobs):
            if job["parameters"].get("source_root") != root:
                continue
            if job["status"] in ACTIVE | {"review_ready", "cancelling", "cancelled"}:
                result = self.wait_job(job, execute=True)
                if result["status"] == "review_ready":
                    raise RuntimeError(f"已有审核异常清单，请先处理：{job['id']}")

    def import_review_parameters(self) -> dict:
        return {}

    def import_month(self, month: str, kind: str):
        root = self.root / month / kind
        if not root.exists():
            return
        published = self.published(kind)
        for day in sorted(root.iterdir()):
            if not day.is_dir():
                continue
            if not any(day.iterdir()):
                day.rmdir()
            elif iso(day.name) in published:
                # 例如其他任务已发布同日；留存待导入副本，避免重新覆盖。
                retained = self.root / month / "retained" / kind / day.name
                retained.parent.mkdir(parents=True, exist_ok=True)
                if retained.exists():
                    raise RuntimeError(f"留存目录已存在：{retained}")
                day.rename(retained)
        dates = sorted(d.name for d in root.iterdir() if d.is_dir())
        if not dates:
            return
        self.check_stop()
        job = self.api.call("/import-jobs", {
            "dataset_id": self.dataset_id(kind), "scanner_key": self.scanner_key,
            "operation": f"import_{kind}_depth", "purpose": "repair",
            "source_root": str(root), "transfer_mode": "move",
            **self.import_review_parameters(),
            "start_date": iso(dates[0]), "end_date": iso(dates[-1]),
        })
        self.state["jobs"].setdefault(f"{month}/{kind}", []).append(job["id"])
        self.save("importing", month=month, kind=kind, import_job=job["id"],
                  collection_job=job["collection_job_id"])
        result = self.wait_job(job, execute=True)
        published = self.published(kind)
        missing = [d for d in dates if iso(d) not in published]
        key = f"{month}/{kind}"
        if result["status"] != "succeeded" or missing:
            self.state["failures"][key] = {"job": job["id"], "missing": missing,
                                           "error": result.get("error"),
                                           "status": result["status"]}
            self.save("import_failed", month=month, kind=kind)
        else:
            self.state["failures"].pop(key, None)
            for d in dates:
                directory = root / d
                if directory.exists() and not any(directory.iterdir()):
                    directory.rmdir()
            self.save("imported", month=month, kind=kind, partitions=len(dates))

    def run(self, days: list[Path]):
        self.save("running", total_dates=len(days), first=iso(days[0].name),
                  last=iso(days[-1].name), workers=self.args.workers, active_dates=[])
        for month, group in groupby(days, key=lambda p: p.name[:6]):
            self.check_stop()
            for kind in KINDS:
                self.recover_jobs(month, kind)
            published = {k: self.published(k) for k in KINDS}
            self.prepare_month(list(group), published)
            for kind in KINDS:
                self.import_month(month, kind)
        published = {k: self.published(k) for k in KINDS}
        missing = {k: [iso(p.name) for p in days if iso(p.name) not in published[k]] for k in KINDS}
        self.save("finished_with_gaps" if any(missing.values()) else "completed", missing=missing)

    def prepare_month(self, days: list[Path], published: dict[str, set[str]]):
        # 只投递有空闲槽位的日期；STOP/全局错误后等待已启动日期完成，不强杀Rust。
        sources = iter(days)
        pending = {}
        fatal = None
        stopping = False
        previous_view = None
        with ThreadPoolExecutor(max_workers=self.args.workers) as pool:
            while True:
                if (self.root / "STOP").exists():
                    stopping = True
                if not stopping and fatal is None:
                    while len(pending) < self.args.workers:
                        if (self.root / "STOP").exists():
                            stopping = True
                            break
                        source = next(sources, None)
                        if source is None:
                            break
                        pending[pool.submit(self.prepare_day, source, published)] = source
                view = ("draining" if stopping or fatal else "converting",
                        sorted(iso(p.name) for p in pending.values()))
                if view != previous_view:
                    self.save(view[0], active_dates=view[1])
                    previous_view = view
                if not pending:
                    break
                done, _ = wait(pending, timeout=1, return_when=FIRST_COMPLETED)
                for future in done:
                    source = pending.pop(future)
                    with self.state_lock:
                        try:
                            future.result()
                            self.state["failures"].pop(source.name, None)
                        except ValueError as error:
                            self.state["failures"][source.name] = str(error)
                            self.save("conversion_failed", current_date=iso(source.name),
                                      error=str(error))
                        except Exception as error:
                            fatal = fatal or error
                            self.state["failures"][source.name] = str(error)
                            self.save("conversion_stopped", current_date=iso(source.name),
                                      error=str(error))
                        self.save("day_checked", current_date=iso(source.name))
        if fatal is not None:
            raise fatal
        if stopping:
            raise InterruptedError("发现 STOP，所有已启动日期完成后暂停")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--work-root", type=Path, required=True)
    parser.add_argument("--converter", type=Path, required=True)
    parser.add_argument("--api-url", default="http://127.0.0.1:5173/api/v1")
    parser.add_argument("--start", default="1900-01-01")
    parser.add_argument("--end", default="2099-12-31")
    parser.add_argument("--min-free-gib", type=int, default=200)
    parser.add_argument("--poll-seconds", type=float, default=5)
    parser.add_argument("--workers", type=int, choices=(1, 2, 4, 6, 8), default=1,
                        help="同时转换的日期数；默认1，多日并行需先确认磁盘/内存余量")
    parser.add_argument("--run", action="store_true", help="实际转换并审核入库；默认只列日期")
    args = parser.parse_args()
    args.source = args.source.resolve()
    args.data_root = args.data_root.resolve()
    args.converter = args.converter.resolve()
    args.work_root = args.work_root.resolve()
    if not args.work_root.is_relative_to(args.data_root / "imports"):
        parser.error("工作目录必须位于数据根 imports 下")
    if args.work_root.is_relative_to(args.source) or args.source.is_relative_to(args.work_root):
        parser.error("工作目录与原始目录不能包含彼此")
    if args.min_free_gib < 1 or args.poll_seconds <= 0:
        parser.error("空间阈值和轮询间隔必须大于零")
    days = inventory(args.source, iso(args.start), iso(args.end))
    if not args.run:
        print(json.dumps({"dates": len(days), "first": days[0].name, "last": days[-1].name}))
        return
    batch = Batch(args)
    with (batch.root / "batch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        atomic_json(batch.root / "inventory.json", [str(p) for p in days])
        try:
            batch.run(days)
        except InterruptedError:
            batch.save("paused")
        except Exception as error:
            batch.save("stopped", error=str(error))
            raise


if __name__ == "__main__":
    main()
