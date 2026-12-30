"""采样数据根目录所在 mergerfs 的物理磁盘，不扫描业务文件。"""

import os
import threading
import time
from collections import deque
from pathlib import Path

from fastapi import APIRouter, Request

router = APIRouter(prefix="/overview", tags=["overview"])


def branches(root: Path) -> list[Path]:
    mount = next(path for path in (root, *root.parents) if path.is_mount())
    raw = os.getxattr(mount / ".mergerfs", "user.mergerfs.branches").decode()
    return [Path(part.split("=")[0]).parent for part in raw.split(":") if part]


def counters(mount: Path):
    # 分支目录位于独立挂载点下；掉盘时不能回退到系统盘。
    if not mount.is_mount():
        raise OSError("未挂载")
    dev = mount.stat().st_dev
    block = Path(f"/sys/dev/block/{os.major(dev)}:{os.minor(dev)}").resolve(strict=True)
    if (block / "partition").exists():
        block = block.parent
    stats = tuple(map(int, (block / "stat").read_text().split()))
    if len(stats) < 11:
        raise ValueError("磁盘统计不完整")
    fs = os.statvfs(mount)
    return block.name, stats, fs.f_blocks * fs.f_frsize, fs.f_bavail * fs.f_frsize


def rates(before, after, seconds):
    # Linux 块设备统计的扇区单位固定为 512 字节，耗时为毫秒。
    if seconds <= 0 or seconds > 3:
        return None
    delta = [after[i] - before[i] for i in (0, 2, 3, 4, 6, 7, 9, 10)]
    if min(delta) < 0:
        return None
    reads, incoming, read_ms, writes, outgoing, write_ms, busy, queue = delta
    count = reads + writes
    return {
        "read": round(incoming * 512 / seconds / 1e6, 3),
        "write": round(outgoing * 512 / seconds / 1e6, 3),
        "busy": min(100, round(busy / seconds / 10, 1)),
        "iops": round(count / seconds, 1),
        "latency": round((read_ms + write_ms) / count, 2) if count else None,
        "queue": round(queue / seconds / 1000, 2),
    }


class DiskMonitor:
    def __init__(self, root: Path):
        self.root = root
        self.stop = threading.Event()
        self.worker = threading.Thread(target=self._run, name="disk-monitor", daemon=True)
        self.lock = threading.Lock()
        self.history = deque(maxlen=1801)
        self.previous = {}
        self.mounts = []

    def _run(self):
        while not self.stop.is_set():
            started = time.monotonic()
            self.sample()
            self.stop.wait(max(0.1, 1 - (time.monotonic() - started)))

    def sample(self):
        try:
            self.mounts = branches(self.root)
            available = bool(self.mounts)
        except (OSError, ValueError, StopIteration, AttributeError):
            available = False
        now = time.monotonic()
        current = {}
        devices = set()
        disks = {}
        for mount in self.mounts:
            entry = {"online": False, "metrics": None}
            disks[mount.name] = entry
            if not available:
                continue
            try:
                device, stats, total, free = counters(mount)
            except (OSError, ValueError):
                continue
            if device in devices:
                continue
            devices.add(device)
            entry.update(online=True, device=device, total=total, free=free)
            current[mount] = (device, stats, now)
            prior = self.previous.get(mount)
            if prior and prior[0] == device:
                entry["metrics"] = rates(prior[1], stats, now - prior[2])
        self.previous = current
        with self.lock:
            self.history.append((now, time.time(), disks))

    def snapshot(self, minutes, disk):
        now = time.monotonic()
        with self.lock:
            history = list(self.history)
        if not history or now - history[-1][0] > 4:
            return {"disks": {}, "points": [], "timestamp": None}
        _, timestamp, disks = history[-1]
        points = []
        for tick, _, items in history:
            age = round(now - tick, 1)
            if age > minutes * 60:
                continue
            selected = [disk] if disk else disks
            metrics = [items.get(key, {}).get("metrics") for key in selected]
            if not metrics or not all(metrics):
                points.append([age, None, None, None])
                continue
            points.append(
                [
                    age,
                    round(sum(m["read"] for m in metrics), 3),
                    round(sum(m["write"] for m in metrics), 3),
                    max(m["busy"] for m in metrics),
                ]
            )
        return {"disks": disks, "points": points, "timestamp": timestamp}


@router.get("/storage-io")
def storage_io(request: Request, minutes: int = 1, disk: str = ""):
    return request.app.state.disk_monitor.snapshot(minutes if minutes in (1, 5, 30) else 1, disk)
