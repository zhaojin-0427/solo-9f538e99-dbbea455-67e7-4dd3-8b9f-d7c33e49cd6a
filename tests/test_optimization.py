"""优化项自测：线性内存匹配、目标过滤下推、读事务在求解前结束、快照一致与确定性。

复用 tests/test_api.py 的 client fixture（同进程 TestClient + 临时 DB）。
"""
from __future__ import annotations

import gc
import sys
import tracemalloc

import pytest

from tests.test_api import _frame  # noqa: E402


def _bulk_frames(per_side: int, targets: list[str], step: float = 1.0):
    """每个目标造 per_side 个 B、per_side 个 V，中点等间隔，均为好片。"""
    out = []
    for t in targets:
        for i in range(per_side):
            out.append(_frame(f"{t}-B{i:06d}", t, "B", i * step))
            out.append(_frame(f"{t}-V{i:06d}", t, "V", i * step + 0.1))
    return out


def _setup(client, frames, limit=10.0):
    assert client.put("/config", json={"max_time_diff": limit}).status_code == 200
    for f in frames:
        r = client.post("/frames", json=f)
        assert r.status_code == 201, r.text


# ---------- 算法：最大匹配 + 一帧一次 + 确定性 ----------

def test_dense_matching_is_maximal_and_frame_used_once(client):
    _setup(client, _bulk_frames(300, ["T1"]))
    pairs = client.get("/candidates").json()
    assert len(pairs) == 300  # 每侧 300 帧，全部可配 -> 300 对
    used: set[str] = set()
    for p in pairs:
        assert p["target"] == "T1"
        assert p["time_diff"] <= 10
        assert p["frame_b"] not in used and p["frame_v"] not in used
        used.update((p["frame_b"], p["frame_v"]))
    assert len(used) == 600


def test_dense_matching_deterministic_across_calls(client):
    _setup(client, _bulk_frames(200, ["T1", "T2"]))
    first = client.get("/candidates").json()
    second = client.get("/candidates").json()
    assert first == second  # 同一份输入固定结果
    # 指定目标只返回该目标
    only_t2 = client.get("/candidates", params={"target": "T2"}).json()
    assert only_t2 and all(p["target"] == "T2" for p in only_t2)
    assert only_t2 == [p for p in first if p["target"] == "T2"]


def test_tie_break_is_deterministic(client):
    # 同中点并列帧：固定按 (中点, 帧号) 配，结果可复现
    client.put("/config", json={"max_time_diff": 5})
    for f in [
        _frame("Bz", "T", "B", 100),
        _frame("Ba", "T", "B", 100),
        _frame("Va", "T", "V", 100),
        _frame("Vz", "T", "V", 100),
    ]:
        client.post("/frames", json=f)
    r1 = client.get("/candidates").json()
    r2 = client.get("/candidates").json()
    assert r1 == r2
    assert {(p["frame_b"], p["frame_v"]) for p in r1} == {("Ba", "Va"), ("Bz", "Vz")}


# ---------- 额外内存随帧数线性 ----------

def test_solver_extra_memory_linear(client):
    def peak_for(per_side: int) -> int:
        _setup(client, _bulk_frames(per_side, ["M"]), limit=1e9)
        gc.collect()
        tracemalloc.start()
        pairs = client.get("/candidates").json()
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        assert len(pairs) == per_side
        return peak

    # 清空上一轮数据：每个用例独立 DB（client fixture 用 tmp_path），这里同一 client 内
    # 分两次规模测量，线性结论看比值即可
    p200 = peak_for(200)
    p400 = peak_for(400)
    # 400 侧（800 帧）相对 200 侧（400 帧）：线性算法峰值约 2 倍；
    # 给固定开销留余量，上界 2.6 倍可稳定拦住 O(n^2)（会接近 4 倍且绝对值巨大）
    assert p400 < p200 * 2.6, p400 / p200


# ---------- 指定目标时 SQL 只取该目标 ----------

def test_target_filter_pushed_down_to_sql(client, monkeypatch):
    _setup(client, _bulk_frames(50, ["T1", "T2", "T3"]))
    # 复用 fixture 已加载、且路由函数实际引用的同一模块对象（不能重导，否则补丁打在新副本上）
    from app import db as db_mod

    queries: list[str] = []

    class TracingConnection:
        """委托给真实 sqlite 连接，仅记录 execute 的 SQL 文本。"""

        def __init__(self, real):
            self._real = real

        def execute(self, sql, *a, **k):
            queries.append(str(sql))
            return self._real.execute(sql, *a, **k)

        def __enter__(self):
            self._real.__enter__()
            return self

        def __exit__(self, *exc):
            return self._real.__exit__(*exc)

        def __getattr__(self, item):
            return getattr(self._real, item)

    real_get_connection = db_mod.get_connection
    monkeypatch.setattr(
        db_mod,
        "get_connection",
        lambda *a, **k: TracingConnection(real_get_connection(*a, **k)),
    )

    r = client.get("/candidates", params={"target": "T2"})
    assert r.status_code == 200
    pool_queries = [q for q in queries if "FROM frames" in q and "active_claim_id IS NULL" in q]
    assert pool_queries, queries
    assert all("target = ?" in q for q in pool_queries)  # 下推到 SQL，而非全表取回再过滤
    # 反例：不带 target 时 SQL 不含 target 谓词
    queries.clear()
    assert client.get("/candidates").status_code == 200
    pool_queries = [q for q in queries if "FROM frames" in q and "active_claim_id IS NULL" in q]
    assert all("target = ?" not in q for q in pool_queries)


# ---------- 读事务必须在求解前结束 ----------

def test_read_transaction_closed_before_solving(client, monkeypatch):
    _setup(client, _bulk_frames(100, ["T1"]))
    from app import db as db_mod
    import app.main as main_mod
    from contextlib import contextmanager

    events: list[str] = []
    real_read_tx = db_mod.read_tx
    real_build = main_mod.build_candidates

    @contextmanager
    def spy_read_tx():
        cm = real_read_tx()
        events.append("read_tx:enter")
        try:
            conn = cm.__enter__()
        except Exception:
            raise
        try:
            yield conn
        finally:
            cm.__exit__(None, None, None)
            events.append("read_tx:exit")

    monkeypatch.setattr(db_mod, "read_tx", spy_read_tx)

    def spy_build(pool, max_diff):
        events.append("solve:start")
        assert events.count("read_tx:enter") == events.count("read_tx:exit"), (
            "求解开始时读事务仍未结束"
        )
        return real_build(pool, max_diff)

    monkeypatch.setattr(main_mod, "build_candidates", spy_build)

    assert client.get("/candidates").status_code == 200
    assert client.get("/status").status_code == 200
    # 每个请求都遵循：进入读事务 -> 退出读事务 -> 求解
    assert events == [
        "read_tx:enter",
        "read_tx:exit",
        "solve:start",
        "read_tx:enter",
        "read_tx:exit",
        "solve:start",
    ]


# ---------- /status 的统计、上限、候选单同一快照 ----------

def test_status_snapshot_consistency(client):
    _setup(client, _bulk_frames(40, ["T1"]))
    st = client.get("/status").json()
    pairs = st["candidate_pairs"]
    # 候选单里出现的帧必然仍是“池内好片”，统计与候选单取自同一状态
    flat = {x for p in pairs for x in (p["frame_b"], p["frame_v"])}
    assert len(flat) == 2 * len(pairs)
    assert st["frames_in_pool"] >= len(flat)
    assert st["config"] and st["config"]["max_time_diff"] == 10
    # 全部可配：池内 80 帧恰好凑成 40 对
    assert len(pairs) == 40
    assert st["frames_in_pool"] == 80 and st["frames_claimed"] == 0
    # 领用一对后再看：统计与候选单同步变化，仍互相吻合
    client.post("/claims", json={"frame_b": "T1-B000000", "frame_v": "T1-V000000"})
    st2 = client.get("/status").json()
    flat2 = {x for p in st2["candidate_pairs"] for x in (p["frame_b"], p["frame_v"])}
    assert "T1-B000000" not in flat2 and "T1-V000000" not in flat2
    assert st2["frames_claimed"] == 2 and st2["claims_active"] == 1
    assert st2["frames_in_pool"] == 78
    assert len(flat2) == len(st2["candidate_pairs"]) * 2


def test_status_includes_candidates_without_config(client):
    # 未配置时差：不报错，config 为 None、候选单为空（沿用原行为）
    st = client.get("/status").json()
    assert st["config"] is None and st["candidate_pairs"] == []
