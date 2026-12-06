"""真实 uvicorn 进程压测：密集配对的 HTTP 表现，以及求解进行中并发领用/改判。

读事务在求解前结束，因此求解期间写入不被阻塞；写入提交后的新查询读到新状态。
"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import httpx

from tests.test_api import _frame, _free_port, _server  # noqa: E402

import os
import sys

import pytest


@pytest.fixture()
def http_server(tmp_path):
    db_file = tmp_path / "dense.db"
    port = _free_port()
    env = dict(os.environ, DB_PATH=str(db_file))
    with _server(sys.executable, port, env):
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30) as c:
            yield c


def test_dense_pairing_over_http(http_server):
    client = http_server
    assert client.put("/config", json={"max_time_diff": 100}).status_code == 200
    n = 400  # 单目标 800 帧
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(
            lambda i: client.post("/frames", json=_frame(f"B{i:06d}", "T", "B", i)).raise_for_status(),
            range(n),
        ))
        list(pool.map(
            lambda i: client.post("/frames", json=_frame(f"V{i:06d}", "T", "V", i + 0.1)).raise_for_status(),
            range(n),
        ))

    pairs = client.get("/candidates").json()
    assert len(pairs) == n
    used: set[str] = set()
    for p in pairs:
        assert p["time_diff"] <= 100
        assert p["frame_b"] not in used and p["frame_v"] not in used
        used.update((p["frame_b"], p["frame_v"]))

    # 目标下推：只取一个不存在的目标时为空，存在的目标仍只含该目标
    assert client.get("/candidates", params={"target": "NOPE"}).json() == []
    # /status 的统计与候选单同源
    st = client.get("/status").json()
    assert st["frames_in_pool"] == 2 * n
    assert len(st["candidate_pairs"]) == n
    # 重复查询结果固定
    assert client.get("/candidates").json() == pairs


def test_revisions_during_solving_do_not_block_and_new_reads_see_new_state(http_server):
    client = http_server
    assert client.put("/config", json={"max_time_diff": 1000}).status_code == 200
    n = 300
    for i in range(n):
        client.post("/frames", json=_frame(f"B{i:06d}", "T", "B", i))
        client.post("/frames", json=_frame(f"V{i:06d}", "T", "V", i + 0.2))

    errors: list[Exception] = []
    barrier = threading.Barrier(2)

    def reader():
        try:
            barrier.wait()
            # 连续求解，期间另一线程在写
            for _ in range(10):
                r = client.get("/candidates")
                assert r.status_code == 200
                pairs = r.json()
                # 结构不变量：任何返回的候选对都合法且一帧只出现一次
                seen: set[str] = set()
                for p in pairs:
                    assert p["time_diff"] <= 1000
                    assert p["frame_b"] not in seen and p["frame_v"] not in seen
                    seen.update((p["frame_b"], p["frame_v"]))
                client.get("/status").raise_for_status()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def writer():
        try:
            barrier.wait()
            # 与读并发：领用 + 改判废片（触发自动撤回）交替
            for i in range(0, 60, 2):
                cr = client.post("/claims", json={"frame_b": f"B{i:06d}", "frame_v": f"V{i:06d}"})
                assert cr.status_code == 201, cr.text
                wr = client.post(
                    "/frames",
                    json=_frame(f"B{i:06d}", "T", "B", i, "waste"),
                )
                assert wr.status_code == 201, wr.text
                assert wr.json()["withdrawn_claims"][0]["status"] == "withdrawn"
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [pool.submit(reader), pool.submit(writer)]
        for f in futs:
            f.result()
    assert not errors, errors

    # 写入全部入账后的新查询取新状态
    st = client.get("/status").json()
    assert st["claims_withdrawn"] == 30
    # 30 个 B 已废；搭档 V 全部回池，仍可与剩余好 B 配满
    wasted_b = {f"B{i:06d}" for i in range(0, 60, 2)}
    pairs = client.get("/candidates").json()
    flat = {x for p in pairs for x in (p["frame_b"], p["frame_v"])}
    assert wasted_b.isdisjoint(flat)
    assert len(pairs) == n - 30  # 270 个好 B，配 270 对
    # 回池的 V 帧重新出现在候选单
    assert "V000000" in flat
