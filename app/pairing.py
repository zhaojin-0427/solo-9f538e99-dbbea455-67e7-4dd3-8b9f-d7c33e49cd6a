"""候选配对算法。

规则：
- 同一目标、一帧 B 一帧 V、两帧均为好片且未被领用；
- 曝光中点时差绝对值 <= 最大时差上限；
- 一帧最多出现在一对中；
- 目标：凑出数量最多的帧对（每目标内的最大二分图匹配，Kuhn 算法）。
"""
from __future__ import annotations

import sys
from typing import Sequence

from app.schemas import PairCandidate

# 单晚帧数有限，但显式放宽递归上限，避免极端数据下 Kuhn 深递归报错。
sys.setrecursionlimit(max(10000, sys.getrecursionlimit()))


def _match_target(
    target: str,
    b_frames: list[dict],
    v_frames: list[dict],
    max_time_diff: float,
) -> list[PairCandidate]:
    # 邻接表：按帧号排序保证结果确定，不依赖数据库返回顺序
    b_frames = sorted(b_frames, key=lambda f: f["frame_no"])
    v_frames = sorted(v_frames, key=lambda f: f["frame_no"])
    v_by_no = {f["frame_no"]: f for f in v_frames}

    adj: dict[str, list[str]] = {}
    for b in b_frames:
        adj[b["frame_no"]] = [
            v["frame_no"]
            for v in v_frames
            if abs(b["midpoint_sec"] - v["midpoint_sec"]) <= max_time_diff
        ]

    match_v: dict[str, str] = {}  # V 帧号 -> 匹配的 B 帧号

    def augment(b_no: str, seen: set[str]) -> bool:
        for v_no in adj[b_no]:
            if v_no in seen:
                continue
            seen.add(v_no)
            if v_no not in match_v or augment(match_v[v_no], seen):
                match_v[v_no] = b_no
                return True
        return False

    for b in b_frames:
        augment(b["frame_no"], set())

    pairs: list[PairCandidate] = []
    for v_no, b_no in match_v.items():
        b = next(f for f in b_frames if f["frame_no"] == b_no)
        v = v_by_no[v_no]
        pairs.append(
            PairCandidate(
                target=target,
                frame_b=b_no,
                frame_v=v_no,
                midpoint_b=b["midpoint_sec"],
                midpoint_v=v["midpoint_sec"],
                time_diff=abs(b["midpoint_sec"] - v["midpoint_sec"]),
            )
        )
    # 稳定输出顺序：按目标、B 帧、V 帧
    pairs.sort(key=lambda p: (p.target, p.frame_b, p.frame_v))
    return pairs


def build_candidates(pool_frames: Sequence[dict], max_time_diff: float) -> list[PairCandidate]:
    """对候选池帧（好片且未领用）求全局最多帧对。"""
    grouped: dict[str, dict[str, list[dict]]] = {}
    for f in pool_frames:
        grouped.setdefault(f["target"], {"B": [], "V": []})[f["filter"]].append(f)

    result: list[PairCandidate] = []
    for target in sorted(grouped):
        result.extend(
            _match_target(
                target,
                grouped[target]["B"],
                grouped[target]["V"],
                max_time_diff,
            )
        )
    return result


def is_pair_eligible(
    frame_b: dict,
    frame_v: dict,
    max_time_diff: float,
) -> tuple[bool, str | None]:
    """入账前校验两帧当前是否仍符合配对规则。返回 (是否合格, 原因)。"""
    if frame_b["filter"] != "B" or frame_v["filter"] != "V":
        return False, "帧的滤镜顺序错误：frame_b 必须是 B 滤镜，frame_v 必须是 V 滤镜"
    if frame_b["target"] != frame_v["target"]:
        return False, "两帧不属于同一目标"
    if frame_b["qc"] != "good" or frame_v["qc"] != "good":
        return False, "两帧都必须是好片(good)"
    if frame_b["active_claim_id"] is not None or frame_v["active_claim_id"] is not None:
        return False, "存在已被领用的帧"
    diff = abs(frame_b["midpoint_sec"] - frame_v["midpoint_sec"])
    if diff > max_time_diff:
        return False, f"曝光中点时差 {diff:g}s 超过上限 {max_time_diff:g}s"
    return True, None
