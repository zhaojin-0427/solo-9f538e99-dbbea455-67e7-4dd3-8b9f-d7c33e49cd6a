# 单晚交片接口（变星 B/V 双色帧配对与领用）

观测员边收片边给测光组交变星的 B、V 两色曝光。本服务用 FastAPI 实现单晚交片：
按帧号上报目标、滤镜、曝光中点秒数与质检结果，支持迟到补报与改判；同一目标的两色
好片在曝光中点时差不超过上限时才可配对；候选单用**尚未领用**的帧凑出**数量最多**的
帧对（一帧只出现在一对里）；测光组凭两个帧号领用，入账时原子复核配对规则；一帧改判
废片自动撤回所在帧对，另一帧若仍合格自动回到候选池。SQLite 持久化，重启后可查可办。

## 一、启动（Docker Compose）

```bash
docker compose up --build
# 接口文档（Swagger UI，可直接 Try it out 演示）
open http://localhost:8000/docs
# 健康检查
curl http://localhost:8000/health
```

SQLite 数据落在命名卷 `night-data`（容器内 `/data/night.db`，WAL 模式），
`docker compose down` 不会删数据；`docker compose down -v` 才会清空。

本地裸跑（不用 Docker）：

```bash
pip install -r requirements.txt
DB_PATH=./night.db uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 二、配对规则

1. 两帧必须同一 `target`，且一帧 `filter=B`、一帧 `filter=V`；
2. 两帧 `qc` 均为 `good`（好片）；
3. `|midpoint_sec(B) - midpoint_sec(V)| <= max_time_diff`（上限由 `PUT /config` 设定，秒）；
4. 两帧均未被领用（`active_claim_id IS NULL`）。

候选单对每个目标分别求**最大二分图匹配**（Kuhn 算法），保证全局帧对数量最多且一帧
不会出现在两对中；输出按帧号排序，结果确定。

## 三、接口一览（共 9 个路径）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| GET | `/status` | 全局统计 + 当前候选单（重启后可查可办） |
| GET/PUT | `/config` | 查询 / 设定最大时差上限（秒） |
| POST | `/frames` | 上报一帧；同帧号重发即补报/改判（幂等 upsert） |
| GET | `/frames`、`/frames/{frame_no}` | 查帧列表/详情，可按 target、filter、qc 过滤 |
| GET | `/candidates` | 候选单：未领用好片凑出的最多帧对（可按 target 过滤） |
| POST | `/claims` | 凭 `frame_b`、`frame_v` 领用，入账时原子复核全部规则 |
| GET | `/claims`、`/claims/{id}` | 领用/撤回流水，可按 status 过滤 |
| GET | `/supplement-check?frame_no=` | 补片对照：该帧可与哪些**已领用**帧按规则配对 |

### 关键行为约定

- **迟到补报**：帧随时可上报，与顺序无关；上报后立即进入候选池计算。
- **改判**：同帧号再次 `POST /frames` 即改判，`version` 递增。
  - 好片改废片且该帧在有效领用中 → 自动把该领用置为 `withdrawn`（记录原因与时间），
    两帧占用释放；搭档帧若仍是好片，自动回到候选池。
  - 已领用帧的目标/滤镜/曝光中点属于配对要素，禁止直接修改（返回 409），
    需先通过改判废片撤回领用；质检结果与同内容重报不受限。
- **领用原子性**：`POST /claims` 在单个 `BEGIN IMMEDIATE` 写事务内重新读取两帧并复核
  规则与未领用状态，并发请求下不会出现一帧被两对领用（并发自测 400 个请求仅 20 个成功、
  其余 409，无重复占用）。
- **错误码**：参数问题 422；帧/记录不存在 404；规则冲突（未配置时差、跨目标、时差超限、
  已领用、废片等）409。

## 四、快速演示

`/docs` 页面的逐步请求序列见 [`demo/docs-walkthrough.md`](demo/docs-walkthrough.md)；
命令行版：

```bash
./demo/demo.sh http://localhost:8000
```

## 五、自测

```bash
pip install -r requirements.txt httpx pytest
pytest -q
```

`tests/` 共 10 个用例，覆盖：配置校验、最大匹配候选单、领用全冲突路径、改判撤回与
搭档帧回池、迟到补报与反复改判、已领用帧要素锁定、补片对照、400 请求并发无重复领用、
以及**真实杀掉 uvicorn 进程后用同一 SQLite 文件重启**的持久化与继续办公验证。

## 六、目录结构

```
app/
  db.py        # SQLite 连接、schema、读写事务（写事务 BEGIN IMMEDIATE + 进程锁）
  schemas.py   # Pydantic 模型（filter 字段用 filter_ + alias 避免与基类方法冲突）
  pairing.py   # 最大二分图匹配与入账前配对校验
  main.py      # FastAPI 路由
tests/         # pytest 端到端 + 并发 + 重启持久化
demo/          # /docs 演示步骤与 curl 脚本
Dockerfile
docker-compose.yml
```

## 七、待补事项 / 设计取舍

- 本环境未提供 Docker daemon，镜像未在此实际构建；Dockerfile 与 compose 已通过 YAML/
  内容校验，部署机执行 `docker compose up --build` 即可。
- 服务按单晚单实例设计：uvicorn 单 worker + SQLite 写锁满足并发领用；若未来多实例
  水平扩展，需换用 Postgres 等支持行锁的库。
- 帧号按字符串处理（兼容字母+数字命名）；曝光中点为当晚相对秒，浮点比较。
- 撤回目前仅由“好片改废片”自动触发；如需人工撤回接口可在 `claims` 上再加一个
  `POST /claims/{id}/withdraw`（底层 `_withdraw_claim` 已具备复用条件）。
- 暂无鉴权/多夜隔离，定位为观测值班内网工具；如需多晚可加 `night_id` 维度。
