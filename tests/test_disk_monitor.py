from pathlib import Path

from fastapi.testclient import TestClient

from quantstone_data import disk_monitor as io
from quantstone_data.main import create_app


def test_disk_delta():
    zero = (0,) * 11
    current = (10, 0, 2000, 200, 30, 0, 4000, 120, 1, 1400, 3000)
    assert io.rates(zero, current, 2) == {
        "read": 0.512,
        "write": 1.024,
        "busy": 70,
        "latency": 8,
        "iops": 20,
        "queue": 1.5,
    }
    assert io.rates(current, zero, 1) is None
    assert io.rates(current, current, 1)["latency"] is None
    assert io.rates(zero, current, 5) is None


def test_monitor_window_and_disconnect(monkeypatch, tmp_path):
    clock = [0]
    online = [True]

    def counters(path):
        if path.name == "b" and not online[0]:
            raise OSError
        stats = [0] * 11
        stats[2] = clock[0] * 1000
        stats[9] = clock[0] * (100 if path.name == "a" else 500)
        return path.name, stats, 100, 40

    monkeypatch.setattr(io.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(io, "branches", lambda root: [Path("a"), Path("b")])
    monkeypatch.setattr(io, "counters", counters)
    m = io.DiskMonitor(tmp_path)
    for tick in range(70):
        clock[0] = tick
        m.sample()
    assert len(m.snapshot(1, "")["points"]) == 61
    assert len(m.snapshot(5, "")["points"]) == 70
    assert m.snapshot(1, "")["points"][-1] == [0, 1.024, 0, 50]
    assert m.snapshot(1, "a")["points"][-1] == [0, 0.512, 0, 10]
    online[0] = False
    clock[0] += 1
    m.sample()
    assert not m.snapshot(1, "")["disks"]["b"]["online"]
    assert m.snapshot(1, "")["points"][-1][1] is None
    online[0] = True
    clock[0] += 1
    m.sample()
    assert m.snapshot(1, "b")["disks"]["b"]["metrics"] is None
    clock[0] += 6
    assert m.snapshot(1, "")["timestamp"] is None


def test_unavailable_storage(tmp_path, monkeypatch):
    monkeypatch.setattr(io, "branches", lambda root: [])
    app = create_app(f"sqlite:///{tmp_path / 'test.db'}", tmp_path)
    with TestClient(app) as client:
        response = client.get("/api/v1/overview/storage-io")
        assert response.status_code == 200
        assert response.json()["disks"] == {}
    assert not app.state.disk_monitor.worker.is_alive()
