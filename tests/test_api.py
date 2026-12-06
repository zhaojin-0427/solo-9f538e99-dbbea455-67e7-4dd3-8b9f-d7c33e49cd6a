"""端到端自测：通过 FastAPI TestClient 覆盖交片、候选、领用、撤回、补片与重启持久化。"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "test_night.db"
    monkeypatch.setenv("DB_PATH", str(db_file))
    # 确保以干净的模块状态读取新的 DB_PATH
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            del sys.modules[name]
    from fastapi.testclient import TestClient

    from app.main import app
    from app import db as db_mod

    db_mod.init_db()
    with TestClient(app) as c:
        yield c


def _frame(no, target, flt, mid, qc="good"):
    return {
        "frame_no": no,
        "target": target,
        "filter": flt,
        "midpoint_sec": mid,
        "qc": qc,
    }


def _setup_pool(client):
    # 上限 10s
    r = client.put("/config", json={"max_time_diff": 10})
    assert r.status_code == 200
    # 目标 X：两个 B、两个 V，B1/B2 与 V1/V2 时差都在限内，最多配 2 对
    for f in [
        _frame("B1", "X", "B", 100),
        _frame("B2", "X", "B", 104),
        _frame("V1", "X", "V", 102),
        _frame("V2", "X", "V", 108),
        # 目标 Y：时差超限，配不上
        _frame("BY", "Y", "B", 200),
        _frame("VY", "Y", "V", 250),
        # 废片不进池
        _frame("BW", "Z", "B", 300, "waste"),
        _frame("VW", "Z", "V", 301),
    ]:
        r = client.post("/frames", json=f)
        assert r.status_code == 201, r.text
        assert r.json()["inserted"] is True


def test_health_and_config(client):
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/config").status_code == 404
    r = client.put("/config", json={"max_time_diff": 10})
    assert r.status_code == 200
    assert client.get("/config").json()["max_time_diff"] == 10
    # 时差不能为负
    assert client.put("/config", json={"max_time_diff": -1}).status_code == 422


def test_candidates_max_matching(client):
    _setup_pool(client)
    pairs = client.get("/candidates").json()
    x_pairs = [p for p in pairs if p["target"] == "X"]
    assert len(x_pairs) == 2  # 最大匹配，两对
    used = set()
    for p in x_pairs:
        assert p["time_diff"] <= 10
        assert p["frame_b"] not in used and p["frame_v"] not in used
        used.update([p["frame_b"], p["frame_v"]])
    # Y 时差 50s 超限，无配对；Z 有废片，无配对
    assert all(p["target"] == "X" for p in pairs)


def test_claim_happy_path_and_conflicts(client):
    _setup_pool(client)
    # 未配置时不可领用（这里已配置）；先测不存在的帧
    r = client.post("/claims", json={"frame_b": "NOPE", "frame_v": "V1"})
    assert r.status_code == 404
    # 滤镜反了
    r = client.post("/claims", json={"frame_b": "V1", "frame_v": "B1"})
    assert r.status_code == 409
    # 跨目标
    r = client.post("/claims", json={"frame_b": "BY", "frame_v": "V1"})
    assert r.status_code == 409
    # 时差超限
    r = client.post("/claims", json={"frame_b": "BY", "frame_v": "VY"})
    assert r.status_code == 409 and "时差" in r.json()["detail"]
    # 正常领用
    r = client.post("/claims", json={"frame_b": "B1", "frame_v": "V1"})
    assert r.status_code == 201, r.text
    claim = r.json()
    assert claim["status"] == "active"
    assert claim["time_diff"] == 2
    # 重复领用任一帧 -> 409
    r = client.post("/claims", json={"frame_b": "B1", "frame_v": "V2"})
    assert r.status_code == 409 and "已被领用" in r.json()["detail"]
    r = client.post("/claims", json={"frame_b": "B2", "frame_v": "V1"})
    assert r.status_code == 409
    # 候选单不再包含已领用帧
    pairs = client.get("/candidates").json()
    flat = {x for p in pairs for x in (p["frame_b"], p["frame_v"])}
    assert "B1" not in flat and "V1" not in flat
    # 状态统计
    st = client.get("/status").json()
    assert st["claims_active"] == 1
    assert st["frames_claimed"] == 2


def test_waste_revision_withdraws_and_returns_partner(client):
    _setup_pool(client)
    claim = client.post("/claims", json={"frame_b": "B1", "frame_v": "V1"}).json()
    # B1 改判废片
    r = client.post("/frames", json=_frame("B1", "X", "B", 100, "waste"))
    assert r.status_code == 201
    body = r.json()
    assert body["inserted"] is False
    assert len(body["withdrawn_claims"]) == 1
    wd = body["withdrawn_claims"][0]
    assert wd["id"] == claim["id"] and wd["status"] == "withdrawn"
    # 领用记录可查
    got = client.get(f"/claims/{claim['id']}").json()
    assert got["status"] == "withdrawn" and got["withdrawn_at"]
    # V1 仍合格 -> 回到候选池，可与 B2 配对
    v1 = client.get("/frames/V1").json()
    assert v1["qc"] == "good" and v1["active_claim_id"] is None
    pairs = client.get("/candidates").json()
    flat = {x for p in pairs for x in (p["frame_b"], p["frame_v"])}
    assert "V1" in flat and "B1" not in flat
    # 撤回的帧对不能再凭旧帧号领用（B1 已废）
    r = client.post("/claims", json={"frame_b": "B1", "frame_v": "V1"})
    assert r.status_code == 409
    # V1 可被重新领用
    r = client.post("/claims", json={"frame_b": "B2", "frame_v": "V1"})
    assert r.status_code == 201
    st = client.get("/status").json()
    assert st["claims_active"] == 1 and st["claims_withdrawn"] == 1


def test_late_report_and_re_revision(client):
    client.put("/config", json={"max_time_diff": 10})
    # 先到 V，B 迟到补报
    assert client.post("/frames", json=_frame("V9", "T", "V", 500)).status_code == 201
    assert client.get("/candidates").json() == []
    assert client.post("/frames", json=_frame("B9", "T", "B", 505)).status_code == 201
    pairs = client.get("/candidates").json()
    assert len(pairs) == 1 and pairs[0]["frame_b"] == "B9"
    # 废片改回好片（未领用帧允许来回改判）
    client.post("/frames", json=_frame("B9", "T", "B", 505, "waste"))
    assert client.get("/candidates").json() == []
    client.post("/frames", json=_frame("B9", "T", "B", 505, "good"))
    assert len(client.get("/candidates").json()) == 1


def test_claimed_frame_core_fields_locked(client):
    _setup_pool(client)
    client.post("/claims", json={"frame_b": "B1", "frame_v": "V1"})
    # 已领用帧改中点 -> 409
    r = client.post("/frames", json=_frame("B1", "X", "B", 999))
    assert r.status_code == 409
    # 同内容重报（幂等）-> 允许
    r = client.post("/frames", json=_frame("B1", "X", "B", 100))
    assert r.status_code == 201 and r.json()["frame"]["active_claim_id"] == 1


def test_supplement_check(client):
    _setup_pool(client)
    client.post("/claims", json={"frame_b": "B1", "frame_v": "V1"})
    # 补一个 B 帧，看能和哪些已领用 V 对照
    r = client.get("/supplement-check", params={"frame_no": "B2"})
    assert r.status_code == 200
    matches = r.json()["matches"]
    assert [m["frame_no"] for m in matches] == ["V1"]
    assert matches[0]["time_diff"] == 2
    # 超限的对照帧不出现
    r = client.get("/supplement-check", params={"frame_no": "BY"})
    assert r.json()["matches"] == []
    # 不存在的帧
    assert client.get("/supplement-check", params={"frame_no": "X"}).status_code == 404


def test_candidates_requires_config(client):
    assert client.get("/candidates").status_code == 409
    assert client.post("/claims", json={"frame_b": "a", "frame_v": "b"}).status_code == 409


def test_persistence_across_restart(tmp_path):
    """真实重启：起一个 uvicorn 子进程写数据，杀掉后再起一个验证可查可办。"""
    db_file = tmp_path / "persist.db"
    port = _free_port()
    env = dict(os.environ, DB_PATH=str(db_file))
    venv_python = sys.executable
    with _server(venv_python, port, env):
        import httpx

        base = f"http://127.0.0.1:{port}"
        client = httpx.Client(base_url=base, timeout=10)
        client.put("/config", json={"max_time_diff": 10})
        client.post("/frames", json=_frame("PB", "P", "B", 10))
        client.post("/frames", json=_frame("PV", "P", "V", 12))
        claim = client.post("/claims", json={"frame_b": "PB", "frame_v": "PV"}).json()
        assert claim["status"] == "active"
        client.close()
    # 进程已退出；用同一 DB 再起一个
    port2 = _free_port()
    with _server(venv_python, port2, env):
        import httpx

        client = httpx.Client(base_url=f"http://127.0.0.1:{port2}", timeout=10)
        assert client.get("/config").json()["max_time_diff"] == 10
        assert client.get("/frames/PB").json()["active_claim_id"] == claim["id"]
        assert client.get(f"/claims/{claim['id']}").json()["status"] == "active"
        # 可继续办公：改判废片 -> 撤回 -> 另一帧回池 -> 重新领用
        client.post("/frames", json=_frame("PB", "P", "B", 10, "waste"))
        assert client.get(f"/claims/{claim['id']}").json()["status"] == "withdrawn"
        client.post("/frames", json=_frame("PB2", "P", "B", 11))
        r = client.post("/claims", json={"frame_b": "PB2", "frame_v": "PV"})
        assert r.status_code == 201
        client.close()


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _server:
    def __init__(self, python_bin, port, env):
        self.proc = subprocess.Popen(
            [
                python_bin,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--workers",
                "1",
            ],
            cwd=Path(__file__).resolve().parents[1],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        self.port = port

    def __enter__(self):
        import httpx

        deadline = time.time() + 20
        while time.time() < deadline:
            if self.proc.poll() is not None:
                out = self.proc.stdout.read().decode() if self.proc.stdout else ""
                raise RuntimeError(f"uvicorn exited early:\n{out}")
            try:
                if httpx.get(f"http://127.0.0.1:{self.port}/health", timeout=1).status_code == 200:
                    return self
            except Exception:
                time.sleep(0.3)
        raise RuntimeError("server did not become ready")

    def __exit__(self, *exc):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
