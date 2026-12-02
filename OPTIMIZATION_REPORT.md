# 排程 API 密集补时等效压缩优化 — 改动与实测报告

日期：2026-12-02
范围：`app/scheduler.py` 排程核心及其 API 观测链路、测试、演示与基准脚本。

## 1. 任务目标与结论

提示表排得密时，把补时点从同一对相邻离台/返场提示之间的一条提示挪到另一条提示，
演员的离台/返场秒数可能完全不变，但旧实现仍按“具体提示子集 × 整秒组合”逐一枚举，
导致密集表上后台重复试排、耗时随提示数组合爆炸（实测无解 n=12 已需 58 秒，n=100
旧实现不可完成）。

本次优化把搜索单位从“具体补时提示”改为“对离台/返场秒数有相同作用的等效段”：

- 只要相邻边界（所有换装引用的离台/返场提示）之间的等效段不变，段内增加多少条
  可补时提示都**不增加任何试排次数**；
- 仍严格满足规则：每处按原提示上限加整秒（cap 0–20）、全场最多 3 处、助理在各自
  窗口内连续完成、工作区间互不重叠；
- 目标仍为总补时最少；并列时按
  `(补时点数, 升序提示号, 对应秒数)` 的字典序取最小方案；
- 输出实际补时点、完整 100 条（或任意 n 条）提示时间线、每次换装起止秒；无解给出
  数值化/结构性原因。

**结论**：全部 152 个测试通过（含原 23 个测试原样通过、新增 129 个）；120 组随机
小表与独立全量暴力（含新平局键）逐一对拍一致，25 组随机小表与优化前旧求解器
状态/总量一致；n=100 密集有解/无解均在 **1 ms 量级**（单进程单次 0.48 / 0.76 ms），
与旧实现同场景相比加速约 **5.7k–114k 倍**；`docker compose config` 校验通过，
服务以与镜像相同的 uvicorn 命令启动，`/docs` 返回 200 并完成 dense / dense-bad /
overlap 三个端到端演示。

## 2. 旧实现问题的实测复现

优化前代码原样保留在 `scripts/legacy_scheduler.py`（仅改一行 import 以便 A/B，
服务与测试均不引用）。在本机（Python 3.11.2，容器沙箱，单进程）用同一“单换装
cue1→cueN、每提示 cap=20、预定秒 `i*10`”场景实测旧 `solve`（`scripts/benchmark_scheduler.py legacy`
子进程）：

| 场景 | 提示数 n | 旧求解器耗时 | 结果 |
| --- | ---: | ---: | --- |
| 有解（窗口 990…，需 +10） | 12 | 1.43 s | feasible，cue2=10（正确） |
| 有解 | 20 | 10.55 s | feasible，cue2=10（正确） |
| 无解（缺口 61 > 3×20=60） | 10 | 28.48 s | infeasible |
| 无解 | 12 | 61.51 s | infeasible |

根因是枚举量随 `C(n,≤3) × ∏(cap+1)` 增长。该场景旧枚举在无解路径（无 best 剪枝）
要遍历的具体候选分配数（子集 × 有界整秒向量，不含全零）：

| n | 朴素候选分配数（估算） |
| ---: | ---: |
| 8 | 531,040 |
| 20 | 10,640,400 |
| 50 | 182,036,000 |
| 100 | **1,499,522,000** |

每个候选还要 `O(n)` 重建时间线并最多试 720 个助理顺序，因此 n=100 无解在旧实现下
实际不可完成（本次未强行运行）。

## 3. 新算法：边界等效段压缩 + 精确搜索

实现见 `app/scheduler.py`，关键步骤：

### 3.1 边界与等效段

设所有换装引用的提示下标集合为边界 `B = [b0 < b1 < … < bq]`（≤ 2×换装数 ≤ 12）。
补时 `e_k` 加在提示 k 前，使所有下标 ≥ k 的提示顺延。于是：

- 对任意 `t ≥ 1`，提示下标区间 `(b_{t-1}, b_t]` 内**任意位置**的补时，对全部被引用
  边界时间的作用完全相同：恰好把后缀边界 `b_t,…,b_q` 平移该秒数。称该区间为一个
  **等效段**，段补时总量记 `z_t`。
- `k ≤ b0` 的补时把**所有**边界整体平移（对“同一助理 + 固定顺序”的可行性是不变
  变换，只是整体后移），只增加总补时，最优解必为 0；`k > bq` 的补时不影响任何
  被引用提示，最优解也必为 0。因此搜索只覆盖 `q` 个有效段，段数 ≤ 边界数−1 ≤ 11，
  与段内提示条数无关。

段向量 `z` 唯一决定所有离台/返场秒：边界 `b_t` 的调整秒为
`scheduled[b_t] + Σ_{g=1..t} z_g`。换装 j（离台边界秩 a、返场边界秩 b）的窗口放松量
恰为 `Σ_{t=a+1..b} z_t`。

### 3.2 段容量画像与“点数预算”

每段预计算正上限降序前缀和 `pref[k]`（k≤3）与代价表 `cost_of[amount]`：段内
amount 秒最少需要几个具体提示点，等于满足 `amount ≤ pref[k]` 的最小 k（每点至少
1 秒、不超过对应提示 cap，任意中间整数均可分配）。全局规则
“全场最多 3 处”等价于枚举时约束 `Σ 段最小点数 ≤ 3`。因此段内即使有 99 条 cap=20
的等效提示，也不会产生 99 选 3 的组合爆炸。

### 3.3 有序精确搜索与平局裁决

- 总补时 `T` 从 0 到 `全局最大容量`（= 全场最大的 3 个 cap 之和，API 约束下 ≤60）
  升序；对每个 T 用带剪枝的 DFS 枚举满足 `Σz=T` 且点数代价 ≤3 的段向量。
- 剪枝：后缀容量不足；以及每条换装的必要窗口下界
  `Σ z[a:b] ≥ max(0, duration − 预定窗口)` 在 DFS 前缀上的可行性。
- 每个段向量直接在边界离台/返场秒上跑助理顺序枚举（≤6!，沿用原 `simulate` 语义：
  `start=max(助理空闲, 离台调整秒)`，`end=start+时长`，`end ≤ 返场调整秒`），
  取第一个字典序可行顺序（确定性，与旧行为一致）。
- 第一个出现可行解的 T 即全局最小总补时；该 T 的所有段向量仍全部扫描，每个可行
  效果先**物化**为具体提示方案（每段用最少点数，并按
  “最早可行提示取最小可行整秒”贪心得到字典序最小 `(cue_id, seconds)` 序列），
  再用全局键
  `(T, 点数, ((cue_id, 秒数), …按 cue_id 升序))`
  取最小者。该键即任务规定的“总补时最少 → 补时点数 → 升序提示号与对应秒数”。
- 完备性：任一合法具体方案都映射到一个被枚举的段向量（边界时间相同、其点数不小于
  段最小代价）；每个被选段向量都能物化回合法具体方案并经顺序校验。故返回解为
  全局最优且平局 canonical。

### 3.4 无解说明

无解时分层给出中文原因：

1. **窗口硬上限矛盾**：对每条换装，取其离台→返场区间内 cap 最大的 3 条提示算
   乐观最大扩窗；若 `预定窗口 + 最大扩窗 < 时长`，给出“窗口仅 X 秒 / 最多再补 Y
   秒 / 最长 Z 秒 / 还差 W 秒”的数值说明（覆盖原 `test_cap_blocks_infeasible`
   与密集无解演示）。
2. **点数预算冲突**：若存在窗口下界约束但压缩穷举在 ≤3 点内未得到任何满足窗口的
   段向量（如 4 个互不相邻窗口各需 1 点、或 3 个区间各需 21 秒而单提示上限 20），
   明确说明多窗口各自需要补时/段内需拆分多点导致超过 3 处。
3. **助理重叠冲突**：窗口 individually 足够但顺序无法串行时，保留代表效果的
   `simulate` 中文超时原因（“还差 N 秒赶不上返场提示……”）。
4. 末尾附压缩排查方式说明（等效段数、实际试排效果数）。

### 3.5 API 可观测性

排程结果新增 `search_stats`（随任务持久化到 SQLite 新列 `stats_json`，旧库启动时
自动 `ALTER TABLE` 迁移）：`cue_count / change_count / boundary_cue_count /
equivalence_segments / outer_uniform_cues / tail_no_effect_cues /
effect_vectors_enumerated / window_rejected / order_feasibility_checks /
permutation_trials / max_total_extra_bound / compressed`。`/docs` 的任务响应中可直接
看到“100 条提示 → 1 个等效段 → 仅枚举 1 个效果向量”。

## 4. 改动 / 新增文件

| 文件 | 改动 |
| --- | --- |
| `app/scheduler.py` | 核心重写为等效段压缩精确搜索；保留 `adjusted_times` / `simulate` 签名与返回结构；新增 `SegmentProfile`、段向量枚举（窗口约束剪枝）、边界顺序校验、字典序物化、分层无解原因、`search_stats`。 |
| `app/models.py` | `ScheduleJobOut` 增加可选 `search_stats: dict`。 |
| `app/database.py` | `schedule_jobs` 增加 `stats_json` 列；`init_db` 增加幂等轻量迁移。 |
| `app/worker.py` | 任务载荷持久化 `stats_json`。 |
| `app/main.py` | `_job_to_out` 回填 `search_stats`（兼容旧行）。 |
| `tests/test_scheduler_compression.py` | **新增 128 个测试**：密集等效恒等、密度无关枚举数与耗时回归、密集有解/无解、三组多段场景、显式平局键、120 组随机对拍规格暴力、25 组与旧求解器对拍。 |
| `tests/test_api.py` | 新增 `test_schedule_reports_compression_stats` 端到端测试（100 提示经 API + worker）。 |
| `scripts/demo.sh` | 新增 `dense`、`dense-bad` 场景与紧凑 `summary` 输出；保留 overlap/update/stale。 |
| `scripts/benchmark_scheduler.py` | **新增**密度缩放基准、朴素候选计数、`legacy` 子命令 A/B。 |
| `scripts/legacy_scheduler.py` | **新增（留存基线）**：优化前求解器原样拷贝，仅改 import；服务不引用。 |
| `README.md` | 更新算法说明、字段、演示命令、目录与余项。 |
| `OPTIMIZATION_REPORT.md` | 本报告。 |
| `docker-compose.yml` / `Dockerfile` | 未改启动方式；`docker compose config` 校验通过。 |

## 5. 交付前核对：测试与小表对照

命令（项目 venv，Python 3.11）：

```bash
.venv/bin/python -m pytest tests/ -q
# 结果：152 个用例全部通过（exit 0；进度点 152 个），含原有 23 个用例零修改通过
```

新增差分核对（`tests/test_scheduler_compression.py`）：

- **规格暴力对拍 120 组随机小表**（n=2..7、cap∈{0,1,2,5}、换装 1..3）：独立枚举
  全部具体提示子集与有界整秒分配，按新平局键 `(T,P,((cue_id,sec),…))` 取最优；
  新求解器的状态与键完全一致，且返回区间满足 `exit ≤ start`、`end ≤ return`、
  区间互不重叠。
- **与旧求解器对拍 25 组随机小表**（n=2..7、cap≤10、换装 1..4）：`status` 与
  `total_extra` 全部一致。
- 仓库原有的 `test_matches_exhaustive_reference` 三组参数化小表与独立
  `exhaustive_best` 继续通过。

**“小表 ↔ 密表”对照（任务点名的核对）**：同一排程问题，

- 密表：100 条提示，`scheduled=i*10`、cap 全 20；换装 甲 exit=1 return=100
  duration=1000（预定窗口 990，需 +10）；
- 小表：3 条提示 `[(0,20),(1,20),(990,20)]`，同一换装 exit=1 return=3
  duration=1000（窗口 990，需 +10）。

两者结果完全相同：`status=feasible, total_extra=10, extras=[{"cue_id":2,
"extra_seconds":10}]`；密表完整时间线 100 条（cue2 10→20、cue100 990→1000），
换装 `start=0, end=1000`。这正是“中间多了 97 条等效可补时提示，可达离台/返场秒数
组合没变，试排次数不增加”的直接验证：密表 `search_stats.effect_vectors_enumerated=1`
（旧实现同场景要扫描上千万~十亿级候选）。

## 6. 加密补时点搜索开销实测（最终数据）

运行：`.venv/bin/python scripts/benchmark_scheduler.py --with-legacy`
（新 solver 每场景进程内 3 次取中位；旧 solver 在独立子进程单跑，超时 150s 杀）。

### 6.1 新求解器密度缩放（同一单换装等效段场景）

| 场景 | 提示数 | 等效段 | 枚举效果向量 | 助理顺序试排 | 朴素候选数 | 新耗时中位 | 状态/总补时 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| dense-single-feas | 8 | 1 | 1 | 1 | 531,040 | 0.293 ms | feasible / 10 |
| dense-single-feas | 20 | 1 | 1 | 1 | 10,640,400 | 0.277 ms | feasible / 10 |
| dense-single-feas | 50 | 1 | 1 | 1 | 182,036,000 | 0.386 ms | feasible / 10 |
| dense-single-feas | 100 | 1 | 1 | 1 | 1,499,522,000 | **0.479 ms** | feasible / 10 |
| dense-single-infeas | 8 | 1 | 0* | 0 | 531,040 | 0.514 ms | infeasible |
| dense-single-infeas | 20 | 1 | 0* | 0 | 10,640,400 | 0.550 ms | infeasible |
| dense-single-infeas | 50 | 1 | 0* | 0 | 182,036,000 | 0.612 ms | infeasible |
| dense-single-infeas | 100 | 1 | 0* | 0 | 1,499,522,000 | **0.758 ms** | infeasible |
| 三换装块 d=30（n=96，5 段，各需 +10） | 96 | 5 | 1 | 1 | 1,325,077,120 | 58.4 ms | feasible / 30（3 点各 10） |
| 三换装块 d=30（n=96，各需 +21，点数冲突） | 96 | 5 | 0* | 0 | 1,325,077,120 | 137.7 ms | infeasible |

\* 该计数为通过窗口下界剪枝后实际交付顺序校验的向量数；硬上限/预算冲突下枚举器在
DFS 前缀即剪完，墙钟仍为亚毫秒~百毫秒。多段组场景的耗时主要来自 T=0..最优 T 的
段向量 DFS 骨架与约束检查，与段内提示密度无关（d=30 与 d=50 同输入段画像，
实测均约 138 ms）。

### 6.2 新旧 A/B（完全相同的 dense_single 输入）

| 用例 | 旧求解器 | 新求解器（中位） | 加速比 | 两者结论 |
| --- | ---: | ---: | ---: | --- |
| n=12 有解 | 1,431.5 ms | 0.252 ms | ≈ 5,685× | 均 feasible，total=10，cue2=10 |
| n=20 有解 | 10,552.0 ms | 0.264 ms | ≈ 39,919× | 同上 |
| n=10 无解 | 28,484.2 ms | 0.543 ms | ≈ 52,461× | 均 infeasible |
| n=12 无解 | 61,507.0 ms | 0.538 ms | ≈ 114,399× | 均 infeasible |

机器/环境：容器沙箱、Linux x86_64、Python 3.11.2、依赖装在 `/workspace/.venv`；
未做 CPU 绑定，绝对耗时会随机器变化，但“旧实现随 n 组合爆炸、新实现与 n 解耦”的
结论与量级差距稳定可复现（基准脚本可重跑）。

### 6.3 API 端到端实测（uvicorn + 后台 worker + SQLite）

以与 `Dockerfile` 相同的命令
`.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000` 启动后：

- `GET /` → 200，返回规则常量；`GET /docs` → **HTTP 200**（Swagger UI，标题
  “排练调度 API”）；`GET /openapi.json` 含全部 6 个路径。
- `bash scripts/demo.sh dense`：100 提示 + 1 换装（duration=1000）→ 任务
  `feasible`，`total_extra=10`，`extras=[{cue_id:2,extra_seconds:10}]`，
  assignments `(0,1000)`，`search_stats.effect_vectors_enumerated=1`，
  timeline 长度 100。
- `bash scripts/demo.sh dense-bad`：duration=1051 → `infeasible`，原因首条为
  “窗口仅 990 秒……合计最多再补 60 秒，窗口最长 1050 秒，仍少于所需 1051 秒
  （还差 1 秒）”，并附压缩排查说明。
- `bash scripts/demo.sh overlap`：原两换装撞时场景 → `feasible total=10`，
  extras cue2=10，`permutation=[3,4]`，区间 `(0,30)`、`(30,60)` 不重叠，
  返场 cue3 调整到 60。

## 7. Docker Compose 与 /docs 演示

- `docker-compose.yml` / `Dockerfile` 保持原启动方式（`python:3.11-slim` +
  `uvicorn app.main:app --host 0.0.0.0 --port 8000`，卷 `rehearsal-data:/data`，
  健康检查打 `GET /`）。
- 本作者沙箱内**没有 Docker 守护进程/CLI**（容器内无 `/var/run/docker.sock`，
  且无 root/sudo），因此未能在此执行 `docker compose up --build`。已用下载的
  Docker Compose v2.32.4 客户端执行 `docker compose -f docker-compose.yml config`
  —— **exit 0**，构建上下文、端口 8000、环境变量、命名卷均正确渲染；并在本机用
  与镜像完全相同的 uvicorn 启动命令完成了 `/docs` 与全部 API 演示（见 6.3）。
- 交付环境演示步骤：

  ```bash
  cd /workspace
  docker compose up --build        # 首次构建并启动
  # 浏览器打开 http://localhost:8000/docs
  bash scripts/demo.sh dense       # 另开终端：密集等效场景
  bash scripts/demo.sh dense-bad    # 密集无解场景
  bash scripts/demo.sh overlap      # 原有撞时场景
  ```

  说明：若交付环境复用了旧命名卷中的 SQLite，`init_db` 的 `stats_json` 迁移会
  自动加列，无需手工处理。

## 8. 余项与风险

1. **Docker 实构建未在本沙箱执行**（无守护进程）；Compose 配置与应用启动已分别
   校验/实测，建议交付环境首次 `docker compose up --build` 后跑一遍
   `scripts/demo.sh dense` 冒烟。
2. 基准绝对值来自共享沙箱单次测量（A/B 旧用例为子进程单跑）；引用时应看量级与
   加速比，或在目标机器重跑 `scripts/benchmark_scheduler.py --with-legacy`。
3. 平局键按任务文字实现为 `(总补时, 点数, 升序 (提示号,秒数) 序列)`；旧代码在
   跨子集同总量时依赖枚举顺序的隐式裁决，极端多点同总量方案下两者可能不同，新实现
   以任务写明的规则和独立暴力对拍为准；仓库原有平局测试（单点更早提示号）行为不变。
4. 求解规模仍受业务上限约束（换装 ≤6、点 ≤3、cap ≤20、提示 ≤100）；若未来放宽
   这些上限，段级 DFS 与 6! 顺序枚举需要升级为 CP-SAT/约束规划。
5. Compose 仍为单进程单 worker；多副本需把任务领取改为行锁/队列（原 README 已列）。
6. 工作区 git 索引保留着归档时的“已暂存删除 + 未跟踪新文件”状态；本次只修改/新增
   工作树文件，未执行 git commit（按要求提交需用户明确指示）。
