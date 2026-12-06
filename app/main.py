"""单晚交片服务（FastAPI）。

业务流程：
1. 观测员按帧号上报目标、滤镜(B/V)、曝光中点秒数、质检结果，允许迟到补报与改判；
2. 测光组先看候选单（未领用好片按最大时差上限凑出的最多帧对）；
3. 凭两个帧号领用，入账时再次原子校验配对规则与未领用状态；
4. 补片时可调 /supplement-check 与已领用帧对照；
5. 一帧改判废片即自动撤回所在帧对，另一帧若仍合格自动回到候选池；
6. 全部状态落 SQLite，重启后可查可办。
"""
from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Query

from app import db
from app.pairing import build_candidates, is_pair_eligible
from app.schemas import (
    ClaimIn,
    ClaimOut,
    ConfigIn,
    ConfigOut,
    FrameOut,
    FrameReport,
    FrameReportResult,
    PairCandidate,
    SupplementMatch,
    SupplementResult,
    StatusOut,
)


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="单晚交片接口：变星 B/V 双色帧配对与领用",
    version="1.0.0",
    lifespan=lifespan,
    description=(
        "观测员按帧号上报 B、V 两色曝光与质检；同一目标两色好片在曝光中点时差不超过上限时"
        "才可配对。候选单用未领用帧凑最多帧对，测光组凭两帧号领用；改判废片自动撤回帧对，"
        "另一帧回到候选池。SQLite 持久化，重启后可查可办。"
    ),
)


# ---------- 工具 ----------

def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


def _get_config(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute("SELECT max_time_diff, updated_at FROM config WHERE id = 1").fetchone()
    return _row_to_dict(row) if row else None


def _require_config(conn: sqlite3.Connection) -> dict[str, Any]:
    cfg = _get_config(conn)
    if cfg is None:
        raise HTTPException(status_code=409, detail="尚未设定最大时差，请先调用 PUT /config")
    return cfg


def _withdraw_claim(conn: sqlite3.Connection, claim_id: int, reason: str) -> dict[str, Any]:
    """把一条领用记录置为 withdrawn，并释放两帧的占用。"""
    row = conn.execute(
        "UPDATE claims SET status = 'withdrawn', withdraw_reason = ?, withdrawn_at = ? "
        "WHERE id = ? AND status = 'active' RETURNING *",
        (reason, db.utcnow(), claim_id),
    ).fetchone()
    if row is None:  # 已撤回，幂式返回当前记录
        row = conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone()
    else:
        conn.execute(
            "UPDATE frames SET active_claim_id = NULL, updated_at = ? "
            "WHERE active_claim_id = ?",
            (db.utcnow(), claim_id),
        )
    return _row_to_dict(row)


def _pool_frames(conn: sqlite3.Connection, target: str | None = None) -> list[dict[str, Any]]:
    """读取候选池（好片且未领用）。

    指定目标时在 SQL 层过滤，只把该目标的帧取进内存；排序由数据库完成，
    保证同一已提交状态下读到的序列固定。
    """
    sql = (
        "SELECT frame_no, target, filter, midpoint_sec, qc, active_claim_id "
        "FROM frames WHERE qc = 'good' AND active_claim_id IS NULL"
    )
    params: list[Any] = []
    if target is not None:
        sql += " AND target = ?"
        params.append(target)
    sql += " ORDER BY target, filter, midpoint_sec, frame_no"
    rows = conn.execute(sql, params).fetchall()
    return [_row_to_dict(r) for r in rows]


# ---------- 健康检查 / 全局状态 ----------

@app.get("/health", tags=["0. 运维"], summary="健康检查")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/status", tags=["0. 运维"], summary="全局状态（重启后可查可办）")
def status() -> StatusOut:
    # 统计、时差上限、候选池在同一个只读事务（同一已提交快照）内读取；
    # 事务结束（连接关闭）后才在内存里求解，求解期间不占用任何数据库事务。
    with db.read_tx() as conn:
        cfg = _get_config(conn)
        frame_stats = conn.execute(
            "SELECT "
            " COUNT(*) AS frames_total,"
            " SUM(CASE WHEN qc = 'good' THEN 1 ELSE 0 END) AS frames_good,"
            " SUM(CASE WHEN qc = 'waste' THEN 1 ELSE 0 END) AS frames_waste,"
            " SUM(CASE WHEN qc = 'good' AND active_claim_id IS NULL THEN 1 ELSE 0 END) AS frames_in_pool,"
            " SUM(CASE WHEN active_claim_id IS NOT NULL THEN 1 ELSE 0 END) AS frames_claimed "
            "FROM frames"
        ).fetchone()
        claim_stats = conn.execute(
            "SELECT "
            " SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END) AS claims_active,"
            " SUM(CASE WHEN status = 'withdrawn' THEN 1 ELSE 0 END) AS claims_withdrawn "
            "FROM claims"
        ).fetchone()
        pool = _pool_frames(conn) if cfg else []
        max_diff = cfg["max_time_diff"] if cfg else None
    candidates = build_candidates(pool, max_diff) if cfg else []
    s = _row_to_dict(frame_stats)
    cs = _row_to_dict(claim_stats)
    return StatusOut(
        config=ConfigOut(**cfg) if cfg else None,
        frames_total=s["frames_total"],
        frames_good=s["frames_good"] or 0,
        frames_waste=s["frames_waste"] or 0,
        frames_in_pool=s["frames_in_pool"] or 0,
        frames_claimed=s["frames_claimed"] or 0,
        claims_active=cs["claims_active"] or 0,
        claims_withdrawn=cs["claims_withdrawn"] or 0,
        candidate_pairs=candidates,
    )


# ---------- 最大时差配置 ----------

@app.get("/config", tags=["1. 配置"], response_model=ConfigOut, summary="查询最大时差上限")
def get_config() -> ConfigOut:
    with db.read_tx() as conn:
        cfg = _get_config(conn)
    if cfg is None:
        raise HTTPException(status_code=404, detail="尚未设定最大时差")
    return ConfigOut(**cfg)


@app.put("/config", tags=["1. 配置"], response_model=ConfigOut, summary="设定/修改最大时差上限（秒）")
def put_config(payload: ConfigIn) -> ConfigOut:
    with db.write_tx() as conn:
        conn.execute(
            "INSERT INTO config (id, max_time_diff, updated_at) VALUES (1, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET max_time_diff = excluded.max_time_diff, "
            "updated_at = excluded.updated_at",
            (payload.max_time_diff, db.utcnow()),
        )
        cfg = _get_config(conn)
    return ConfigOut(**cfg)


# ---------- 帧上报（迟到补报 / 改判） ----------

@app.post(
    "/frames",
    tags=["2. 交片"],
    response_model=FrameReportResult,
    status_code=201,
    summary="上报/补报/改判一帧",
)
def report_frame(payload: FrameReport) -> FrameReportResult:
    withdrawn: list[dict[str, Any]] = []
    with db.write_tx() as conn:
        existing = conn.execute(
            "SELECT * FROM frames WHERE frame_no = ?", (payload.frame_no,)
        ).fetchone()

        if existing is None:
            # 新帧：迟到补报与正常上报走同一路径
            conn.execute(
                "INSERT INTO frames (frame_no, target, filter, midpoint_sec, qc, "
                " active_claim_id, version, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, NULL, 1, ?, ?)",
                (
                    payload.frame_no,
                    payload.target,
                    payload.filter_,
                    payload.midpoint_sec,
                    payload.qc,
                    db.utcnow(),
                    db.utcnow(),
                ),
            )
            inserted = True
        else:
            ex = _row_to_dict(existing)
            # 已领用帧只允许改判质检结果；目标/滤镜/中点属于配对要素，需先撤回领用
            if ex["active_claim_id"] is not None and (
                ex["target"] != payload.target
                or ex["filter"] != payload.filter_
                or ex["midpoint_sec"] != payload.midpoint_sec
            ):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"帧 {payload.frame_no} 已被领用(claim {ex['active_claim_id']})，"
                        "不能修改目标/滤镜/曝光中点；请先处理该领用（如改判废片撤回）"
                    ),
                )
            conn.execute(
                "UPDATE frames SET target = ?, filter = ?, midpoint_sec = ?, qc = ?, "
                " version = version + 1, updated_at = ? WHERE frame_no = ?",
                (
                    payload.target,
                    payload.filter_,
                    payload.midpoint_sec,
                    payload.qc,
                    db.utcnow(),
                    payload.frame_no,
                ),
            )
            inserted = False
            # 改判废片：撤回所在帧对，另一帧若仍合格随 active_claim_id 置空自动回池
            if payload.qc == "waste" and ex["active_claim_id"] is not None:
                withdrawn.append(
                    _withdraw_claim(
                        conn,
                        ex["active_claim_id"],
                        f"帧 {payload.frame_no} 改判废片，自动撤回",
                    )
                )

        row = conn.execute("SELECT * FROM frames WHERE frame_no = ?", (payload.frame_no,)).fetchone()
        frame = _row_to_dict(row)

    return FrameReportResult(
        frame=FrameOut(**frame),
        inserted=inserted,
        withdrawn_claims=[ClaimOut(**w) for w in withdrawn],
    )


@app.get("/frames", tags=["2. 交片"], response_model=list[FrameOut], summary="查询帧列表（可按目标/滤镜/质检过滤）")
def list_frames(
    target: str | None = Query(None),
    filter_name: str | None = Query(None, alias="filter", pattern="^(B|V)$"),
    qc: str | None = Query(None, pattern="^(good|waste)$"),
) -> list[FrameOut]:
    sql = "SELECT * FROM frames WHERE 1=1"
    params: list[Any] = []
    if target is not None:
        sql += " AND target = ?"
        params.append(target)
    if filter_name is not None:
        sql += " AND filter = ?"
        params.append(filter_name)
    if qc is not None:
        sql += " AND qc = ?"
        params.append(qc)
    sql += " ORDER BY frame_no"
    with db.read_tx() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [FrameOut(**_row_to_dict(r)) for r in rows]


@app.get("/frames/{frame_no}", tags=["2. 交片"], response_model=FrameOut, summary="按帧号查帧")
def get_frame(frame_no: str) -> FrameOut:
    with db.read_tx() as conn:
        row = conn.execute("SELECT * FROM frames WHERE frame_no = ?", (frame_no,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"帧 {frame_no} 不存在")
    return FrameOut(**_row_to_dict(row))


# ---------- 候选单 ----------

@app.get(
    "/candidates",
    tags=["3. 候选单"],
    response_model=list[PairCandidate],
    summary="候选单：未领用好片凑出的最多帧对（一帧只出现在一对）",
)
def candidates(target: str | None = Query(None, description="可选，只看某个目标")) -> list[PairCandidate]:
    # 指定目标时由 SQL 只取该目标的候选帧；读事务在求解前结束，
    # 求解期间领用/改判的写入不被阻塞，入账后的新查询自然读到新状态。
    with db.read_tx() as conn:
        cfg = _require_config(conn)
        pool = _pool_frames(conn, target)
        max_diff = cfg["max_time_diff"]
    return build_candidates(pool, max_diff)


# ---------- 领用 ----------

@app.post(
    "/claims",
    tags=["4. 领用"],
    response_model=ClaimOut,
    status_code=201,
    summary="测光组凭 B/V 两个帧号领用（入账时原子复核配对规则）",
)
def create_claim(payload: ClaimIn) -> ClaimOut:
    if payload.frame_b == payload.frame_v:
        raise HTTPException(status_code=422, detail="两个帧号不能相同")
    with db.write_tx() as conn:
        cfg = _require_config(conn)
        row_b = conn.execute("SELECT * FROM frames WHERE frame_no = ?", (payload.frame_b,)).fetchone()
        row_v = conn.execute("SELECT * FROM frames WHERE frame_no = ?", (payload.frame_v,)).fetchone()
        if row_b is None or row_v is None:
            missing = [
                no for no, r in ((payload.frame_b, row_b), (payload.frame_v, row_v)) if r is None
            ]
            raise HTTPException(status_code=404, detail=f"帧不存在：{', '.join(missing)}")
        fb, fv = _row_to_dict(row_b), _row_to_dict(row_v)
        ok, reason = is_pair_eligible(fb, fv, cfg["max_time_diff"])
        if not ok:
            raise HTTPException(status_code=409, detail=reason)

        diff = abs(fb["midpoint_sec"] - fv["midpoint_sec"])
        cur = conn.execute(
            "INSERT INTO claims (frame_b, frame_v, target, midpoint_b, midpoint_v, "
            " time_diff, status, withdraw_reason, created_at, withdrawn_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'active', NULL, ?, NULL)",
            (
                fb["frame_no"],
                fv["frame_no"],
                fb["target"],
                fb["midpoint_sec"],
                fv["midpoint_sec"],
                diff,
                db.utcnow(),
            ),
        )
        claim_id = cur.lastrowid
        conn.execute(
            "UPDATE frames SET active_claim_id = ?, updated_at = ? WHERE frame_no IN (?, ?)",
            (claim_id, db.utcnow(), fb["frame_no"], fv["frame_no"]),
        )
        claim = conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone()
    return ClaimOut(**_row_to_dict(claim))


@app.get("/claims", tags=["4. 领用"], response_model=list[ClaimOut], summary="领用/撤回流水")
def list_claims(
    status: str | None = Query(None, pattern="^(active|withdrawn)$"),
) -> list[ClaimOut]:
    sql = "SELECT * FROM claims"
    params: list[Any] = []
    if status is not None:
        sql += " WHERE status = ?"
        params.append(status)
    sql += " ORDER BY id"
    with db.read_tx() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [ClaimOut(**_row_to_dict(r)) for r in rows]


@app.get("/claims/{claim_id}", tags=["4. 领用"], response_model=ClaimOut, summary="按 ID 查领用记录")
def get_claim(claim_id: int) -> ClaimOut:
    with db.read_tx() as conn:
        row = conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"领用记录 {claim_id} 不存在")
    return ClaimOut(**_row_to_dict(row))


# ---------- 补片对照 ----------

@app.get(
    "/supplement-check",
    tags=["5. 补片"],
    response_model=SupplementResult,
    summary="补片对照：给定帧可与哪些已领用帧按规则配对（供补片决策）",
)
def supplement_check(frame_no: str = Query(..., description="补报帧的帧号")) -> SupplementResult:
    with db.read_tx() as conn:
        cfg = _get_config(conn)
        row = conn.execute("SELECT * FROM frames WHERE frame_no = ?", (frame_no,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail=f"帧 {frame_no} 不存在")
        frame = _row_to_dict(row)
        if cfg is None:
            return SupplementResult(frame=FrameOut(**frame), rule=None, matches=[])

        other_filter = "V" if frame["filter"] == "B" else "B"
        rows = conn.execute(
            "SELECT f.* FROM frames f JOIN claims c ON f.active_claim_id = c.id "
            "WHERE c.status = 'active' AND f.filter = ? AND f.qc = 'good'",
            (other_filter,),
        ).fetchall()
        limit = cfg["max_time_diff"]
        matches: list[SupplementMatch] = []
        for r in rows:
            other = _row_to_dict(r)
            if other["target"] != frame["target"]:
                continue
            diff = abs(frame["midpoint_sec"] - other["midpoint_sec"])
            if diff <= limit:
                matches.append(
                    SupplementMatch(
                        frame_no=other["frame_no"],
                        target=other["target"],
                        filter_=other["filter"],
                        midpoint_sec=other["midpoint_sec"],
                        time_diff=diff,
                    )
                )
    matches.sort(key=lambda m: (m.time_diff, m.frame_no))
    return SupplementResult(
        frame=FrameOut(**frame),
        rule=ConfigOut(**cfg),
        matches=matches,
    )
