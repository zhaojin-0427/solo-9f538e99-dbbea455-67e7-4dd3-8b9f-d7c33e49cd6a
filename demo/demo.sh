#!/usr/bin/env bash
# 单晚交片接口演示脚本：依赖 curl，服务默认 http://127.0.0.1:8000
# 用法: ./demo/demo.sh [BASE_URL]
set -euo pipefail
BASE="${1:-http://127.0.0.1:8000}"

j() { python3 -m json.tool 2>/dev/null || cat; }

echo "== 1. 健康检查"; curl -s "$BASE/health"; echo
echo "== 2. 设定最大时差 5 秒"
curl -s -X PUT "$BASE/config" -H 'content-type: application/json' -d '{"max_time_diff":5}' | j; echo

post_frame() {
  curl -s -X POST "$BASE/frames" -H 'content-type: application/json' \
    -d "{\"frame_no\":\"$1\",\"target\":\"$2\",\"filter\":\"$3\",\"midpoint_sec\":$4,\"qc\":\"$5\"}"
}
echo "== 3. 上报 S1 目标 4 帧（F-V2 与 B 时差超限）"
post_frame F-B1 S1 B 100 good | j; echo
post_frame F-V1 S1 V 102 good  >/dev/null
post_frame F-B2 S1 B 100 good  >/dev/null
post_frame F-V2 S1 V 120 good  >/dev/null

echo "== 4. 候选单（最多帧对，一帧只出现一次）"
curl -s "$BASE/candidates" | j; echo

echo "== 5. 超限领用被拒（409）"
curl -s -X POST "$BASE/claims" -H 'content-type: application/json' \
  -d '{"frame_b":"F-B1","frame_v":"F-V2"}'; echo

echo "== 6. 正常领用 F-B1 + F-V1"
curl -s -X POST "$BASE/claims" -H 'content-type: application/json' \
  -d '{"frame_b":"F-B1","frame_v":"F-V1"}' | j; echo

echo "== 7. 迟到补报 F-B3，并做补片对照"
post_frame F-B3 S1 B 103 good >/dev/null
curl -s "$BASE/supplement-check?frame_no=F-B3" | j; echo

echo "== 8. F-B1 改判废片：自动撤回，F-V1 回候选池"
post_frame F-B1 S1 B 100 waste | j; echo

echo "== 9. 用补报帧 F-B3 与回池的 F-V1 重新领用"
curl -s -X POST "$BASE/claims" -H 'content-type: application/json' \
  -d '{"frame_b":"F-B3","frame_v":"F-V1"}' | j; echo

echo "== 10. 全局状态"
curl -s "$BASE/status" | j
