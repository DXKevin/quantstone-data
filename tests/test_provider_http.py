import io
import json
import threading

from quantstone_data import provider_http


def test_same_provider_allows_only_one_active_request(monkeypatch) -> None:
    state_lock = threading.Lock()
    first_entered = threading.Event()
    second_entered = threading.Event()
    release_first = threading.Event()
    active = 0
    maximum = 0

    def fake_urlopen(_request, timeout):
        nonlocal active, maximum
        assert timeout == 60
        with state_lock:
            active += 1
            maximum = max(maximum, active)
            is_first = not first_entered.is_set()
            if is_first:
                first_entered.set()
            else:
                second_entered.set()
        if is_first:
            assert release_first.wait(timeout=2)
        with state_lock:
            active -= 1
        return io.BytesIO(json.dumps({"code": 0, "data": {}}).encode())

    monkeypatch.setattr(provider_http, "urlopen", fake_urlopen)
    results: list[dict] = []
    first = threading.Thread(
        target=lambda: results.append(provider_http.post_json("demo", "http://demo", {}))
    )
    second = threading.Thread(
        target=lambda: results.append(provider_http.post_json("demo", "http://demo", {}))
    )
    first.start()
    assert first_entered.wait(timeout=2)
    second.start()
    assert not second_entered.wait(timeout=0.1)
    release_first.set()
    first.join(timeout=2)
    second.join(timeout=2)

    assert not first.is_alive()
    assert not second.is_alive()
    assert maximum == 1
    assert len(results) == 2


def test_tushare_two_apis_overlap_but_same_api_waits(monkeypatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    entered = {name: threading.Event() for name in ("a", "b", "c")}
    release = threading.Event()
    repeated = threading.Event()
    seen: set[str] = set()
    lock = threading.Lock()

    def fake_urlopen(request, timeout):
        name = json.loads(request.data)["api_name"]
        with lock:
            if name in seen:
                repeated.set()
            seen.add(name)
        entered[name].set()
        assert release.wait(5)
        return io.BytesIO(b'{"code": 0}')

    monkeypatch.setattr(provider_http, "urlopen", fake_urlopen)

    def call(name):
        return provider_http.post_json("tushare", "http://demo", {"api_name": name})

    with ThreadPoolExecutor(max_workers=4) as pool:
        try:
            futures = [pool.submit(call, "a")]
            assert entered["a"].wait(2)
            futures.append(pool.submit(call, "a"))
            assert not repeated.wait(0.1)
            futures.append(pool.submit(call, "b"))
            assert entered["b"].wait(2)
            futures.append(pool.submit(call, "c"))
            assert not entered["c"].wait(0.1)
        finally:
            release.set()
        assert all(future.result(timeout=2) == {"code": 0} for future in futures)
    assert repeated.is_set()
    assert entered["c"].is_set()


def test_tushare_locks_cover_response_read(monkeypatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    reading = threading.Event()
    release = threading.Event()
    second_entered = threading.Event()

    class SlowResponse(io.BytesIO):
        def read(self, *args):
            reading.set()
            assert release.wait(5)
            return super().read(*args)

    def fake_urlopen(request, timeout):
        if reading.is_set():
            second_entered.set()
            return io.BytesIO(b'{}')
        return SlowResponse(b'{}')

    monkeypatch.setattr(provider_http, "urlopen", fake_urlopen)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            first = pool.submit(provider_http.post_json, "tushare", "http://demo",
                                {"api_name": "read_test"})
            assert reading.wait(2)
            second = pool.submit(provider_http.post_json, "tushare", "http://demo",
                                 {"api_name": "read_test"})
            assert not second_entered.wait(0.1)
        finally:
            release.set()
        assert first.result(timeout=2) == second.result(timeout=2) == {}


def test_tushare_releases_gates_after_errors(monkeypatch) -> None:
    import pytest

    responses = iter([OSError("connection failed"), io.BytesIO(b'bad json'),
                      io.BytesIO(b'{}')])

    def fake_urlopen(request, timeout):
        response = next(responses)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(provider_http, "urlopen", fake_urlopen)
    for error in (OSError, json.JSONDecodeError):
        with pytest.raises(error):
            provider_http.post_json("tushare", "http://demo", {"api_name": "error_test"})
        # 非阻塞检查，回归时不会因漏释放而挂住整个测试进程。
        gate = provider_http._tushare_api_gates["error_test"]
        assert gate.acquire(blocking=False)
        gate.release()
        provider_gate = provider_http._gate_for("tushare")
        assert provider_gate.acquire(blocking=False)
        assert provider_gate.acquire(blocking=False)
        provider_gate.release()
        provider_gate.release()
    assert provider_http.post_json("tushare", "http://demo", {"api_name": "error_test"}) == {}


def test_tushare_requires_api_name(monkeypatch) -> None:
    import pytest

    def unexpected_request(*args, **kwargs):
        raise AssertionError("invalid request must not reach network")

    monkeypatch.setattr(provider_http, "urlopen", unexpected_request)
    for payload in ({}, {"api_name": ""}, {"api_name": None}):
        with pytest.raises(ValueError, match="api_name"):
            provider_http.post_json("tushare", "http://demo", payload)
