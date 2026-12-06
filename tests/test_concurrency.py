"""并发领用压测：对真实 uvicorn 进程发 HTTP，多线程同时抢同一批帧。

每帧只能被领用一次（BEGIN IMMEDIATE + 进程内写锁保证原子性）。
"""
from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from tests.test_api import _free_port, _server  # noqa: E402


@pytest.fixture()
def http_server(tmp_path):
    db_file = tmp_path / "conc.db"
    port = _free_port()
    env = dict(os.environ, DB_PATH=str(db_file))
    with _server(sys_executable(), port, env):
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=15) as c:
            yield c


def sys_executable() -> str:
    import sys

    return sys.executable


def test_concurrent_claims_no_double_booking(http_server):
    client = http_server
    assert client.put("/config", json={"max_time_diff": 100}).status_code == 200
    n = 20
    for i in range(n):
        rb = client.post("/frames", json={"frame_no": f"B{i}", "target": "T", "filter": "B", "midpoint_sec": i, "qc": "good"})
        rv = client.post("/frames", json={"frame_no": f"V{i}", "target": "T", "filter": "V", "midpoint_sec": i + 0.5, "qc": "good"})
        assert rb.status_code == 201 and rv.status_code == 201, (rb.text, rv.text)

    # 每个 B 帧尝试与所有 V 帧配对，制造 400 个并发冲突请求
    attempts = [(b, v) for b in range(n) for v in range(n)]
    codes: list[int] = []
    lock = threading.Lock()

    def worker(pair):
        b, v = pair
        r = client.post("/claims", json={"frame_b": f"B{b}", "frame_v": f"V{v}"})
        with lock:
            codes.append(r.status_code)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(worker, attempts))

    success = sum(1 for code in codes if code == 201)
    # 20 个 B、20 个 V，最多成功 20 对；其余全部 409，没有 5xx
    assert success == n
    assert all(code in (201, 409) for code in codes)

    active = client.get("/claims", params={"status": "active"}).json()
    assert len(active) == n
    bs = [c["frame_b"] for c in active]
    vs = [c["frame_v"] for c in active]
    assert len(set(bs)) == n and len(set(vs)) == n  # 无帧重复出现

    st = client.get("/status").json()
    assert st["frames_claimed"] == 2 * n
    assert st["frames_in_pool"] == 0
