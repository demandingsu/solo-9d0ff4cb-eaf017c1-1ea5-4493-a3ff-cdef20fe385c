# 排练调度 API（Rehearsal Scheduler）

剧团只有一名服装助理。本服务根据舞台提示（cue）的预定秒数与各次换装（试穿）的
整秒时长，算出**总补时最少**的安排：在最多三个提示前加整秒补时（每处上限可单独
配置，最大 20 秒），补时顺延该提示及其后所有提示；返回每次换装在统一时间轴上的
起止秒，保证助理的工作区间互不重叠且都在返场提示之前完成。排不出时给出原因。

## 规则与建模

- 提示 `cue`：预定秒数 `scheduled_second`（非负整数）+ 该提示前补时上限
  `extra_cap`（0–20 的整数，0 表示该提示前不可补时）。
- 补时：最多选 **3 个**提示，每个加 **0..cap 的整秒**。提示 k 前加 x 秒后，
  提示 k 及之后每个提示的时间点都后移 x 秒（累计）。
- 换装 `change`（最多 6 条）：登记离台提示号 `exit_cue`、返场提示号
  `return_cue`（return > exit）、试穿时长 `duration_seconds`（正整数秒）。
- 助理在 `exit_cue` 的调整后时间点开始该次换装，必须在 `return_cue` 的调整后
  时间点之前完成；同一时刻只能做一次换装，因此各换装区间 `[start, end)`
  互不重叠。助理可按任意顺序服务各次换装（每个换装不早于其离台点开始）。
- 优化目标：总补时秒数最少；同总量下确定性平局裁决，键为
  `(总补时, 补时点数, 按提示号升序的 (提示号, 秒数) 序列)`，取字典序最小方案。
- **密集提示等效压缩**：只有被换装引用的离台/返场提示（边界）的调整秒数影响排程。
  相邻两个边界之间的所有提示属于同一个“等效段”——补时点在段内移动不会改变任何
  演员的离台/返场秒数。求解器在段级枚举段补时总量（按各段上限前缀和计算最少点数，
  全场点数预算 3），枚举规模只取决于边界段数（≤ 2×换装数−1）与 60 秒总上限，
  **不随段内密集提示数量增长**；命中最优效果后再物化出字典序最小的具体提示点位。
  任务结果中的 `search_stats` 给出等效段数、实际枚举的效果向量数、试排顺序数等。
- 排程期间允许继续 PATCH 试穿时长：数据带版本号，任务结果发出前若版本已变，
  自动按最新数据重算；结果发出之后数据再变，GET 会把该任务标记为 `stale`
  并提示重新排程。

## 技术栈

- FastAPI + Pydantic v2，SQLite（WAL 模式，单文件，位于 `/data/rehearsal.db`）
- 后台单 worker 线程串行处理排程任务（`pending → running → feasible/infeasible`）
- 排程核心为**边界等效段压缩的精确搜索**：把所有换装引用的离台/返场提示作为边界，
  相邻边界间的密集提示合并为等效段；按总补时 0..60 升序枚举段级向量（点数预算 ≤3、
  窗口下界约束剪枝），每个效果用最多 6! 种助理顺序验证；首个有解总量即全局最小，
  同总量枚举全部段向量并按显式平局键选 canonical 方案，再物化具体提示点位。
  单元测试中带独立的暴力参照实现交叉验证（含 120 组随机小表对拍规格平局键、
  25 组与优化前旧求解器对拍）。
- 性能基准与 A/B 实测：`scripts/benchmark_scheduler.py`
  （`--with-legacy` 会在子进程中运行 `scripts/legacy_scheduler.py` 留存的优化前穷举）。

## 启动（Docker Compose）

```bash
docker compose up --build
# API:      http://localhost:8000
# Swagger:  http://localhost:8000/docs   （可直接在页面上演示全部接口）
# ReDoc:    http://localhost:8000/redoc
```

数据保存在命名卷 `rehearsal-data` 中。想演示“排程进行中改时长”，可把
`docker-compose.yml` 里的 `REHEARSAL_JOB_DELAY` 调大（例如 `"1"`，单位秒），
它会给每个排程任务加人工延迟，生产保持 `0`。

## 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| PUT | `/api/cues` | 整套替换提示（提示号按顺序 1..n），含 0–20 上限校验 |
| GET | `/api/cues` | 查看提示 |
| POST | `/api/changes` | 登记换装（最多 6 条，校验提示号与 return>exit） |
| GET | `/api/changes` | 查看换装 |
| PATCH | `/api/changes/{id}` | 更新试穿时长（整秒），排程期间照常可用 |
| DELETE | `/api/changes/{id}` | 删除换装 |
| POST | `/api/schedules` | 提交排程（202，返回任务 id，后台计算） |
| GET | `/api/schedules/{id}` | 取排程结果与 `stale`/重排提示 |
| GET | `/api/schedules` | 任务列表 |

排程结果字段：

- `total_extra`：总补时秒数；`extras`：每个补时点（提示号 + 秒数）
- `timeline`：每个提示的预定秒、补时秒、调整后秒
- `assignments`：每次换装的 `start_second` / `end_second`（统一时间轴，互不重叠）
- `permutation`：助理服务顺序（换装 id 序列）
- `search_stats`：压缩搜索观测（边界数、等效段数、枚举效果向量数、试排顺序数等）
- `status=infeasible` 时 `reasons` 给出排不出的中文说明（窗口上限矛盾 / 点数预算冲突 / 助理重叠）

## 本地开发与测试（无 Docker 时）

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
REHEARSAL_DB=/tmp/rehearsal.db pytest
```

手动实测脚本（先 `docker compose up`，或本地起 uvicorn）：

```bash
scripts/demo.sh overlap   # 两次换装撞时 → 最小补时与不重叠起止秒
scripts/demo.sh dense     # 100 条密集等效提示有解 → 同一答案、search_stats 仅枚举 1 个效果向量
scripts/demo.sh dense-bad  # 100 条密集提示无解（缺口 61 > 3×20）→ 数值化原因
scripts/demo.sh update     # 排程进行中 PATCH 时长 → 按新时长出结果（需 JOB_DELAY>0）
scripts/demo.sh stale     # 结果发出后改时长 → stale 标记 + 重新排程
```

密集场景也可直接在 <http://localhost:8000/docs> 的 Swagger 页面上依次调用
`PUT /api/cues`（100 条 `scheduled_second=i*10, extra_cap=20`）、
`POST /api/changes`（exit_cue=1, return_cue=100, duration_seconds=1000）、
`POST /api/schedules` 并轮询 `GET /api/schedules/{id}` 查看完整时间线与
`search_stats`。优化前后的搜索开销对照见
[`OPTIMIZATION_REPORT.md`](./OPTIMIZATION_REPORT.md)。

## 目录

```
app/
  main.py        FastAPI 路由与校验
  scheduler.py   补时/换装调度核心（边界等效段压缩 + 精确平局裁决）
  worker.py      后台排程 worker，发出前版本复查
  database.py    SQLite 建表、版本号、CRUD 与轻量迁移
  models.py      Pydantic 模型与常量
tests/           152 个测试（含暴力参照、随机对拍、密集等效性能回归、并发更新端到端）
scripts/demo.sh                五类规定场景的手动实测脚本
scripts/benchmark_scheduler.py 密度缩放基准 + 新旧求解器 A/B
scripts/legacy_scheduler.py    优化前穷举求解器（仅用于 A/B 基准，服务不引用）
OPTIMIZATION_REPORT.md         本次优化的改动、实测结果与余项
```

## 已知约束 / 余项

- Compose 以单进程单 worker 线程运行；若横向扩多进程，需把任务领取改成
  行级锁/队列（当前多进程会重复领取同一任务）。
- 搜索规模由“最多 3 个补时点、最多 6 次换装（720 个顺序）、每处上限 20 秒
  （总补时 ≤60）”和边界段数（≤11）共同界定；密集提示已通过等效段合并与提示数
  解耦，常规/极端密度下均为毫秒至百毫秒级。若放宽换装数或补时点上限，
  需要改为约束规划/CP-SAT 求解器。
- 时间均为相对开场的整数秒轴，不处理时钟时区问题。
- 本优化的实测在无 Docker 守护进程的作者沙箱中完成：`docker compose config`
  已校验通过，服务用与镜像相同的 `uvicorn app.main:app` 命令本地启动并验证
  `/docs`（HTTP 200）与全部演示场景；`docker compose up --build` 的完整镜像
  构建需在装有 Docker 的交付环境执行（Dockerfile/Compose 未改动启动方式）。
