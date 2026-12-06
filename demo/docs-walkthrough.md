### 可直接在 /docs 页面 "Try it out" 执行的请求序列
PUT  /config
{"max_time_diff": 5}

POST /frames
{"frame_no": "F-B1", "target": "S1", "filter": "B", "midpoint_sec": 100, "qc": "good"}
POST /frames
{"frame_no": "F-V1", "target": "S1", "filter": "V", "midpoint_sec": 102, "qc": "good"}
POST /frames
{"frame_no": "F-B2", "target": "S1", "filter": "B", "midpoint_sec": 100, "qc": "good"}
POST /frames
{"frame_no": "F-V2", "target": "S1", "filter": "V", "midpoint_sec": 120, "qc": "good"}

GET  /candidates
POST /claims
{"frame_b": "F-B1", "frame_v": "F-V1"}

# 迟到补报
POST /frames
{"frame_no": "F-B3", "target": "S1", "filter": "B", "midpoint_sec": 103, "qc": "good"}
GET  /supplement-check?frame_no=F-B3

# 改判废片 -> 自动撤回，搭档帧回池
POST /frames
{"frame_no": "F-B1", "target": "S1", "filter": "B", "midpoint_sec": 100, "qc": "waste"}
GET  /claims?status=withdrawn

# 回池帧重新领用
POST /claims
{"frame_b": "F-B3", "frame_v": "F-V1"}
GET  /status
