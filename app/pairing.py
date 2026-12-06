"""候选配对算法。

规则：
- 同一目标、一帧 B 一帧 V、两帧均为好片且未被领用；
- 曝光中点时差绝对值 <= 最大时差上限；
- 一帧最多出现在一对中；
- 目标：凑出数量最多的帧对（每目标内的最大二分图匹配）。

实现说明（大规模候选池优化）：
- 边按 ``|midpoint 时差| <= 上限`` 定义，按中点排序后每个 B 的邻居在 V 序列上
  是连续区间（凸二分图），可用双指针贪心求最大匹配，无需保存邻接表：
  额外内存只有两侧的排序列表与已匹配标记，随帧数线性增长。
- 排序键统一为 ``(midpoint_sec, frame_no)``，同一输入必然得到同一份结果，
  不依赖数据库返回顺序。
"""
from __future__ import annotations

from typing import Sequence

from app.schemas import PairCandidate

# 两侧统一的确定性排序键：先按曝光中点，再按帧号打破并列
_SORT_KEY = "midpoint_sec", "frame_no"


def _match_target(
    target: str,
    b_frames: list[dict],
    v_frames: list[dict],
    max_time_diff: float,
) -> list[PairCandidate]:
    """单目标最大匹配（双指针贪心，O(n log n) 时间、O(n) 额外内存）。

    B、V 各自按 (中点, 帧号) 排序后，推进最靠前的 B：
    - 当前 V 早于 B 且时差超限 -> 该 V 对后续更晚的 B 更不可能配上，跳过；
    - 当前 V 在时差窗口内 -> 立即配对。这是安全的交换：最靠前的 B 选窗口内
      最早的 V，不会降低其余 B 的可配机会，故贪心结果为最大基数匹配。
    """
    b_sorted = sorted(b_frames, key=lambda f: (f["midpoint_sec"], f["frame_no"]))
    v_sorted = sorted(v_frames, key=lambda f: (f["midpoint_sec"], f["frame_no"]))
    v_used = [False] * len(v_sorted)  # 每帧一个标记，内存随帧数线性

    pairs: list[PairCandidate] = []
    vi = 0
    n_v = len(v_sorted)
    for b in b_sorted:
        # 跳过已被前面 B 占用的 V
        while vi < n_v and v_used[vi]:
            vi += 1
        # 跳过对当前（及后续更晚的）B 都太早的 V
        while vi < n_v and v_sorted[vi]["midpoint_sec"] < b["midpoint_sec"] - max_time_diff:
            vi += 1
        if vi >= n_v:
            break
        v = v_sorted[vi]
        if v["midpoint_sec"] <= b["midpoint_sec"] + max_time_diff:
            v_used[vi] = True
            pairs.append(
                PairCandidate(
                    target=target,
                    frame_b=b["frame_no"],
                    frame_v=v["frame_no"],
                    midpoint_b=b["midpoint_sec"],
                    midpoint_v=v["midpoint_sec"],
                    time_diff=abs(b["midpoint_sec"] - v["midpoint_sec"]),
                )
            )
            vi += 1

    # 稳定输出顺序：按目标、B 帧、V 帧（沿用原回包排序）
    pairs.sort(key=lambda p: (p.target, p.frame_b, p.frame_v))
    return pairs


def build_candidates(pool_frames: Sequence[dict], max_time_diff: float) -> list[PairCandidate]:
    """对候选池帧（好片且未领用）求全局最多帧对。

    目标之间互不相邻，逐目标独立求最大匹配；额外内存只与池内帧数线性相关，
    不保存任何 B×V 的邻接结构。
    """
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
