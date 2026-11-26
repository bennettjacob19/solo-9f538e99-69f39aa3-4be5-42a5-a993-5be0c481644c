# IPv4 组播硬件表演练台（Flask + SQLite + Docker Compose）

交换机硬件组播表快满了。这是一个供值班员**本地演练“试装新 IPv4 组播配置”**的网页：

1. 提交**监听表**：组地址、接收端口、指定源 `(S,G)` 或任意源 `(*,G)`；
2. 提交**回放流量**：源、组、帧数；
3. 填两项上限：**硬件表项条数**、**回放 CPU 帧总数**；
4. 后端自动求一份正确且同时守住两项上限的硬件配置并“模拟发布”；
5. 无解或模拟发布失败时**报错并继续使用 SQLite 中已发布的整份配置**；
6. 网页可查看已装规则、跑整轮回放、并对**任意源和组**试发一帧，显示实际出端口、
   硬件还是 CPU 转发、以及回放的 **CPU 帧总数**。
7. **回放页「CPU 队列演练」**：选两份已发布配置，填换版拍 / 队列容量 / CPU 每拍帧数，
   导入 `{到达拍, 源, 组, 帧数}` JSON，演练组播突发在哪一段**溢出丢帧**、
   **换版前积压在换版后从哪些新端口发出**；凭**报告号 + 端口 + 起止拍（含两端）**
   查询该口实发帧（按转发拍）、全局溢出丢帧（按到达拍）和止拍出队后的积压。
   2 万批、拍号与单批帧数到 10¹² 仍按事件/批量计算，查询不重跑、不扫窗外逐批结果，
   报告落 SQLite，重启/再发布后仍可查。

> 关键硬件约束：一条表项只能指定 **0～2 个出端口**（0 个即硬件丢弃），否则动作只能是
> “交 CPU”。因此需要发往 **3 个端口**的组无法被单条硬件表项正确编码，必须走 CPU。

---

## 1. 快速开始

### 方式 A：Docker Compose（推荐）

```bash
docker compose up --build
# 主入口 http://localhost:8000（可用环境变量 WEB_PORT 改宿主机端口）
# 若还想用传统 Flask 的宿主机 5000 端口，取消 compose.yaml 中对应映射的注释。
```

- SQLite 数据保存在命名卷 `drill-data` 的 `/data/drill.db`，重启不丢已发布版本；
- 自带 `HEALTHCHECK`（`GET /healthz`）；
- 可选环境变量：`WEB_PORT`、`FLASK_HOST_PORT`、`PUBLISH_DELAY`（默认 0.6s，模拟换版窗口）、
  `PUBLISH_FAIL_RATE`（默认 0）。

### 方式 B：本地 Python（3.10+）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python wsgi.py                 # http://127.0.0.1:8000 （线程模式）
# 或：gunicorn -w 1 --threads 8 -b 0.0.0.0:8000 wsgi:app
```

首次启动若 SQLite 中没有已发布配置，会自动播种一份示例 v1（其中含需要发往
`1,2,3` 三个端口的组 `239.10.2.2`）。

### 跑测试与冒烟实测

```bash
python -m unittest discover -s tests -v   # 53 个测试（含 CPU 队列演练 17 个）
python scripts/smoke.py http://127.0.0.1:8000   # 零依赖端到端冒烟（含队列演练）
```

---

## 2. 值班员操作路径（对应验收动作）

1. 打开 <http://localhost:8000/>，表单已预填“三端口组”示例；也可点顶部示例按钮：
   **三端口组 / 混合 S,G/\*,G / 无解场景 / 下发失败**。
2. 点“求解配置，守得住两项上限即发布”：
   - 成功 → 跳到新版本详情，SQLite 新增一条 `published`；
   - 无解（422）或模拟发布失败（502）→ 红色报错并明确提示
     “继续使用 SQLite 中已发布的配置”，顶部活动版本不变。
3. 打开 **已装规则**：查看 `(*,G)` / `(S,G)` 匹配方式与出端口或 `cpu` 动作，
   以及求解器的分组决策。
4. 打开 **回放 / 试发**：
   - “开始整轮回放”：每条流显示命中的硬件匹配、转发方式、实际端口、监听要求端口、
     是否完全一致；顶部卡片给出**回放 CPU 帧总数**与上限对比；
   - “试发一帧”：源、组可任意填写（包括监听表和回放里都不存在的地址），
     返回实际出端口、硬件/CPU 路径与一致性结论。
5. **版本记录**：`published / no_solution / publish_failed / invalid_rules`
   全部留痕；只有最新的 `published` 是活动配置。

### 验收：试跑需发往三个端口的组播帧

全新库的活动 v1 中，监听表有 `(*,239.10.2.2) -> {1,2,3}`，且没有对应硬件表项。
对一个**任意的、未列出的源**试发：

```bash
curl -s -X POST localhost:8000/api/send -H 'Content-Type: application/json' \
  -d '{"source":"198.51.100.66","group":"239.10.2.2"}'
```

实测返回（节选自真实运行）：

```json
{"frame": {
  "source": "198.51.100.66", "group": "239.10.2.2",
  "via": "cpu", "cpu_reason": "miss",
  "hw_match": null, "listening_match": "*,G",
  "actual_ports": ["1", "2", "3"],
  "required_ports": ["1", "2", "3"],
  "correct": true},
 "version": 1, "ok": true}
```

该版本整轮回放的真实汇总：

```text
total_frames=1000  hardware_frames=700  cpu_frames=300  all_correct=True
 10.10.0.11 -> 239.10.1.1 n=120 via=hardware hw=S,G actual=['3','4']   ok
 10.10.0.77 -> 239.10.1.1 n=80  via=hardware hw=*,G actual=['1','2']   ok
 10.10.0.99 -> 239.10.1.1 n=500 via=hardware hw=*,G actual=['1','2']   ok
 10.10.0.21 -> 239.10.2.2 n=300 via=cpu      actual=['1','2','3']      ok
```

`239.10.2.2` 的 300 帧是唯一的 CPU 流量，恰好等于 CPU 上限 300。

---

## 3. 转发与正确性模型

匹配优先级在硬件表和监听表中一致：**精确 `(S,G)` 优先于 `(*,G)`**。

对帧 `(S,G)`：

1. 命中硬件 `(S,G)` → 执行其动作；否则命中硬件 `(*,G)` → 执行其动作；
2. 硬件动作是端口集 `P`（`0 ≤ |P| ≤ 2`）→ 实际端口即 `P`，标记**硬件转发**；
3. 硬件动作是 `cpu`，或硬件未命中 → **交 CPU**（分别记录 `hw_action` / `miss`），
   CPU 查监听表（同样 `(S,G)` 优先）得到端口集合并转发；监听表无项时为空集（丢弃）；
4. 正确性判据是**集合完全相等**：`actual_ports == required_ports`（与顺序无关）。

回放中同一 `(S,G)` 流内每一帧决策相同，因此
`cpu_frames = Σ 帧数 × (该流是否走 CPU)`，即按帧数加权，而不是 punt 流的条数。

### “回放未列出的源也照此处理”

- 试发表单/`POST /api/send` 允许任意合法 IPv4 源与组；
- 求解器保证配置对**所有 IPv4 源**正确，而不只是回放里出现的源。原因是转发行为只会对
  “精确监听源 / 精确硬件源”发生分化，其余所有源共享同一条通用路径。
  `app/dataplane.py:audit_all_sources` 对每个组枚举这些精确源，再加一个保证未被使用的
  “通用源”探针；单测 `test_audit_*` 与每次成功求解后的内置断言都会执行该审计。

---

## 4. 求解器：怎样算“有配法”

代码：`app/solver.py`。目标：在 `表项数 ≤ H`、`回放 CPU 帧 ≤ C` 下找到正确配置；
因为“硬件表快满了”，在可行解中**优先最少表项，再最小化 CPU 帧**。

对每个组 `G`，记 `D` 为 `(*,G)` 监听端口集（无则 `∅`），`R(S)` 为源 `S` 实际要求的端口集。
所有有意义的正确配置都被两类策略覆盖：

- **S（只装 `(S,G)`）**：任何 `|R(S)| ≤ 2` 的源可用 1 条 `(S,G)` 端口表项 offload，
  其余源未命中交 CPU（天然正确）。每条表项成本都是 1，所以装 `k` 条时最优是选
  回放权重最大的 `k` 个源，得到每 `k` 一个候选。
- **H（`(*,G)` 聚合）**：仅当 `|D| ≤ 2` 时可装 `(*,G)→D`；所有满足 `R(S) ≠ D` 的
  精确监听源**必须**补更精确的 `(S,G)` 表项，否则会被聚合项错误转发：
  `|R(S)| ≤ 2` 装端口项，`|R(S)| > 2`（如三端口源）只能装 `cpu` 项。
  该策略的表项数与 CPU 数都是定值。

每组候选先按 `(entries, cpu)` 做 Pareto 剪枝，再用一个以“已用硬件表项数”为键的 DP
跨组组合；超过 `H` 或中途 CPU 已超过 `C` 的状态直接剪除。DP 非空即“有配法”，
取满足 CPU 上限的最小表项数。无解时给出可操作诊断，例如：

```text
不存在同时满足两项上限的配置： 即使硬件表项不限量，最少仍有 5000 帧必须由 CPU 转发
（接收端口超过 2 个的组无法编码进单条硬件表项），高于 CPU 上限 100。
```

混合示例（`H=4, C=700`）求出的 4 条规则，完整演示了两级匹配与重端口例外：

```text
*,G  *           239.1.1.1  ports ['1','2']     # 聚合，默认源硬件转发
S,G  10.1.1.1    239.1.1.1  ports ['3','4']     # 更精确，优先
S,G  10.1.1.2    239.1.1.1  cpu []              # 要求 3 端口，只能 punt
*,G  *           239.1.1.2  ports ['5','6']
```

实测回放：`total=15700 hardware=15000 cpu=700 all_correct=True`。

---

## 5. 发布、回滚与“换版期间仍可回放”

- SQLite 只有 `revisions` 与 `replay_runs` 两张表；活动配置 =
  `status='published'` 中 `id` 最大的一行，整份配置以 JSON 存于一行。
- 提交流程（`app/services.py:DrillService.submit_drill`）：
  校验 → 求解（或校验 API 传入的手工规则）→ 调 `Publisher.push()` 模拟下发 →
  成功才写新的 `published` 行。
- `simulate_fail=true`（页面复选框 / JSON 字段，或 `PUBLISH_FAIL_RATE>0`）时，
  推送抛 `PublishError`，后端写一条 `publish_failed` 审计行，**不产生新的 published**，
  活动版本原样保留；无解写 `no_solution`，同样不动活动版本。
- 发布由进程内 `publish_lock` 串行化（容器固定 `gunicorn -w 1 --threads 8`）。
- **回放不拿发布锁**：`run_replay()` 在开始时只读一次最新 published 行，之后整轮
  （所有流）都用这份内存中的完整快照计算，并把所用 `revision_id/version` 写入
  `replay_runs`。因此换版进行中回放仍可服务，且不会混用新旧两份规则。

实测时序（发布人为加 1.2s 延迟，在 t+0.5s 发起回放）：

```text
mid-switch replay at t+0.5s: -> rev=#4 v2 cpu_frames=700   # 仍是换版前整份快照
publish done               : -> rev=#5 v3 entries=0 cpu=120
replay after switch        : -> rev=#5 v3 cpu_frames=120
```

另有确定性并发测试 `tests/test_concurrency.py`：用事件把发布卡在设备推送阶段，
断言期间 `/api/replay`、`/api/send` 都在 2s 内返回且仍用修订 #1，放行后 v2 才生效。

---

## 6. CPU 队列演练：换版、突发丢帧与积压去向

入口：**回放 / 试发** 页中部的「CPU 队列演练」面板（锚点 `/replay#cpu-queue`）。

### 6.1 值班员操作

1. 在表单里选**两份已发布配置**（起点 A、换版后 B；也可选同一版）；
2. 填三个正整数：**换版拍 K**、**队列容量（帧）**、**CPU 每拍处理帧数**；
3. 粘贴批次 JSON 或选择 `.json` 文件导入。批次为数组，每项
   `{"tick": 到达拍, "source": 源IP, "group": 组IP, "frames": 帧数}`
   （也接受 `arrival_tick/src/g/frame_count` 等常见别名）；
4. 提交后生成唯一**报告号 #id** 并跳到报告；报告含总量卡片、逐批结果前 50 行；
5. 在查询条填**端口、起拍、止拍**（两端都计入），得到：
   - **该口实发帧**，按**转发拍**落窗（硬件=到达拍直发；CPU=实际出队拍）；
   - **全局溢出丢帧**，按**到达拍**落窗（与端口无关）；
   - **末拍（止拍）出队后的积压**。

### 6.2 计时与排队语义（与实现一一对应）

- 演练从 A 开始；**第 K 拍开头**切到 B，因此第 K 拍的到达硬件决策与出队监听都用 B；
- 批次按拍号稳定排序：拍间按时间、**同拍严格保持 JSON 录入顺序**收帧；
- 到达帧先查**到达拍所属配置**的硬件表：命中端口动作（0～2 口）立即直发并按到达拍计该口；
  `cpu` 动作或未命中则进一条全局 FIFO 队列；
- 入队采用**尾丢**：空余 `free = 容量 - 当前队长`，本批接受 `min(n, free)`，
  其余 `n - accepted` 记为该到达拍的全局溢出丢帧；
- **每拍收完该拍全部批次后再出队**，每拍最多 `rate` 帧，跨段 FIFO；
  出队帧按**出队拍所属配置的监听表**解析端口（无监听项即空集丢弃，但仍让出队列）。
  因此换版前入队的积压，会在换版后按**新**监听表转发到新端口。

### 6.3 大规模为什么不慢、查询为什么不重跑

代码：`app/queue_drill.py`。复杂度只随**批数 B**（目标 2 万）增长：

- 不逐拍循环：相邻到达拍之间的空拍用 `下一到达拍 - 当前拍` 一次跳过；
- 不逐帧循环：每个相同 `(S,G)` 的 FIFO 段用 `divmod(段长, rate)` 拆成
  「若干个每拍 `rate` 帧的等速区间 + 一个零头点」，单次 O(1)；
- 换版拍作为 epoch 边界，跨 K 的段最多被切一次，保证 K 前后端口表不混用；
- 产出物除逐批结果外，还有一份**压缩查询索引**：到达/接受/丢弃的拍点前缀和，
  以及每端口 / 出队总量的分段常值速率曲线（差分事件 + 前缀积分）。
  端口窗口计数 = 两次 `bisect` 的前缀积分相减，积压 = 接受到 T 的前缀 −
  出队曲线到 T 的积分，均为 **O(log B)**，不重跑演练、不读取/扫描 `detail_json`
  里的逐批结果（存储层有只读 `index_json` 的投影和进程内 LRU）。

报告写在新表 `queue_drill_reports`（参数/汇总/查询索引/逐批明细各一列 JSON），
与 `revisions` 通过不可变修订号关联；后续发布会新增修订而不改旧行，重启后表由
`CREATE TABLE IF NOT EXISTS` 自动补齐并从 `/data/drill.db` 读出原报告。
报告号只在 `INSERT ... COMMIT` 成功后取自 `lastrowid`；写入异常时接口返回
`500 write_failed`，响应体不含 `report_id/id`，即**写失败不发报告号**。

### 6.4 HTTP 接口（规范路径 + 常见别名）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/queue-drills` | 建报告；body 含两份修订号（或内联 config）、三个正整数、`batches` |
| GET | `/api/queue-drills` | 最近报告列表 |
| GET | `/api/queue-drills/<id>` | 报告元信息与逐批结果 |
| GET/POST | `/api/queue-drills/<id>/query`、`/api/queue-drills/query` | 窗口查询：`port/start_tick/end_tick`（别名 `start/end`、`report_id`） |
| POST | `/queue-drills`（`multipart` 可带 `.json` 文件） | 页面表单建报告（PRG 跳 `/replay?report=<id>#cpu-queue`） |
| GET/POST | `/queue-drills/query` | 表单查询，302 回回放页渲染 |

同时注册了 `/api/queue-drill(s)`、`/api/queue_drill(s)`、`/api/cpu-queue(-drill)(s)`、
`/api/cpu-drill(s)`、`/api/queue/query|run`、`/api/replay/queue-drill` 等别名，
并有一个仅对含 queue/cpu/report 特征的未匹配 `/api/...` 生效的兜底分发。
查询响应同时给出 `port_sent_frames/sent/sent_frames/...`、
`overflow_dropped_frames/dropped/overflow_drops/...`、
`backlog_after_end_tick/backlog/queue_backlog/...` 等同值键。

### 6.5 换版时仍有积压的实测样例

两份配置：A 中 `(*,239.77.0.1)→{1,2,3}`，B 中同组 `→{7,8,9}`（三端口组只能走 CPU）；
`K=3, 容量=10, rate=4`；批次
`t1: 5 + 8（同拍录入顺序），t2: 3`。手算/接口实测一致：

```text
t1 收 5 再收 8：队列 5 -> 10（第二批只进 5，尾丢 3），出队 4（旧口 1/2/3 各 4）
t2 收 3 -> 9，出队 4（1+3，旧口各 +4，累计各 8）；止拍 2 积压=5   ← 换版前夜仍有积压
t3 换 B，出队 4（2+2，新口 7/8/9 各 4）
t4 出队最后 1（新口各 +1），排空
查询：port=1 [0,2] sent=8；port=7 [3,3] sent=4；port=7 [3,4] sent=5
      全局溢出 [1,1]=3；backlog 止拍 1/2/3/4 = 6/5/1/0
```

---

## 7. HTTP / JSON API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/healthz` | 健康检查，返回活动修订 id |
| GET | `/` `/rules` `/replay` `/revisions` `/revisions/<id>` | 服务端渲染页面 |
| POST | `/drills` `/replay/run` `/send` | 表单提交（PRG/直接渲染错误） |
| GET | `/api/config?revision_id=` | 活动（或指定已发布）整份快照 |
| POST | `/api/drills` | 求解并发布；body 可带 `"simulate_fail": true`，也可带手工 `"rules"` |
| POST | `/api/replay` | `{}` 用快照自带流量；也可 `{"flows":[...]}` 临时回放 |
| POST | `/api/send` | `{"source","group","revision_id"?}` 试发一帧 |
| POST | `/api/evaluate` | 无状态评估任意 listening/rules/flows（含全源审计） |
| POST | `/api/queue-drills` | CPU 队列演练并落报告（两份已发布配置 + K/容量/速率 + 批次） |
| GET/POST | `/api/queue-drills/<id>/query`、`/api/queue-drills/query` | 报告号 + 端口 + 起止拍窗口查询（不重跑） |
| GET | `/api/queue-drills` `/api/queue-drills/<id>` | 报告列表 / 报告与逐批结果 |
| GET | `/api/revisions` `/api/examples` | 审计列表 / 内置示例 |

状态码约定：成功 `200/201`；输入错误 `400 invalid_input`；
无解 `409 no_solution`；模拟发布失败 `502 publish_failed`；手工规则非法 `422 invalid_rules`。
错误响应都带 `active_revision_id`，便于调用方确认兜底版本。

---

## 8. 目录结构

```text
workspace/
├── app/
│   ├── __init__.py        # Flask 工厂、SQLite/服务装配、首启播种
│   ├── netutils.py        # IPv4/组播/端口解析与结构化校验
│   ├── model.py           # payload 规范化、逐行错误收集
│   ├── dataplane.py       # 两级匹配、单帧转发、回放统计、全源审计
│   ├── queue_drill.py     # CPU 队列演练：事件/批量 FIFO 仿真 + 压缩窗口索引
│   ├── cpu_queue.py       # 同一引擎的备用导入名（re-export）
│   ├── solver.py          # 分组策略 + 硬件预算 DP
│   ├── storage.py         # SQLite（revisions / replay_runs / queue_drill_reports）
│   ├── publisher.py       # 模拟设备下发（延迟 + 失败注入）
│   ├── services.py        # 求解/发布事务、快照回放、队列报告与查询
│   ├── examples.py        # 四个演示场景 + 种子
│   ├── routes.py          # 页面与 JSON API（含队列演练路由/别名）
│   ├── templates/         # Jinja 页面（replay.html 内含 CPU 队列演练面板）
│   └── static/            # style.css / app.js / favicon
├── scripts/smoke.py       # 零依赖端到端冒烟（含队列演练检查）
├── tests/                 # 53 个 unittest（数据面/求解器/API/Web/并发/队列演练）
├── Dockerfile
├── compose.yaml
├── requirements.txt
└── wsgi.py
```

---

## 9. 实测与核对结论

- `python3 -m unittest discover -s tests`：**53/53 通过**（原 36 个 +
  `tests/test_queue_drill.py` 17 个），新增覆盖：手算样例、起止拍含两端、
  尾丢与同拍顺序、换版后旧积压走新端口、逐拍积压、10¹² 巨型数不逐拍循环、
  **520 组随机用例与逐帧/逐拍朴素 oracle 完全一致**（300+800 纯 CPU、400 含硬件规则）、
  API/别名、Web 表单、校验、写失败无报告号、重启可查、2 万批规模与查询耗时。
- **规模实测（本机 test client + SQLite 临时库）**：20 000 批、拍号间隔到 ~10¹²、
  每批 10¹² 帧，`rate=1, capacity=10¹⁸`（排空拍到 2×10¹⁶）建报告+落库约 **0.7 s**；
  窗口查询首次约百毫秒级（主要是解析 7.6 MB 索引 JSON），之后走进程内索引缓存，
  50 次查询合计 < 3 s；正确性不变量（到达=入队=转发=2×10¹⁶、最终积压 0）通过。
- 用与镜像相同的启动表达式 `gunicorn -w 1 --threads 8 -b 0.0.0.0:8000 wsgi:app`
  （本机实跑端口 8765）启动真实服务，`scripts/smoke.py` **23/23 PASS**，其中包括
  队列演练的旧口 8 帧、换版拍新口 4 帧、止拍 2 积压 5、排空积压 0、到达拍溢出 3、
  以及 10¹² 拍/帧精确查询；`curl` 核对 `/replay?report=1` 服务端渲染 200 且默认窗口卡片正常。
- 已用真实 HTTP 调用核对：三端口任意源试发走 CPU 且端口恰为 `[1,2,3]`；
  种子回放 CPU 总数 300；无解 409 与发布失败 502 后活动版本均不变；
  换版窗口内回放继续使用旧整份快照。
- `compose.yaml` 已通过 YAML 解析与字段核对（端口 `${WEB_PORT:-8000}:8000`、
  命名卷 `drill-data:/data`、healthcheck、单 worker 多线程启动）；新表对旧库
  `CREATE TABLE IF NOT EXISTS` 自动补齐，Dockerfile `COPY app ./app` 已含新模块。
- `git status` 中初始提交为空归档，以上均为本次新增/改动，可用 `git diff`/`git status` 核对。

### 余项 / 边界（如实说明）

1. **本沙箱内没有 docker / podman CLI 与守护进程**，因此
   `docker compose up --build` 没能在这里真正执行；已用同一 gunicorn 启动表达式
   在本机起真实 HTTP 服务并跑通扩展后的冒烟，compose/YAML 与 healthcheck 做了静态核对。
   镜像构建与 compose 拉起建议在有 Docker 的环境最终确认一次。
2. “发布到交换机”仍是**模拟动作**（延迟 + 显式/随机失败注入），没有对接真实
   gNMI/NETCONF/SDK；对接时只需替换 `app/publisher.py:Publisher.push`，
   并把“成功后再写 published”的事务边界后移到设备确认之后。
3. CPU 队列建模为**全局单 FIFO**（需求所述“交 CPU 的帧先进先出”），未建模多 CPU 核/
   多队列/优先级/时延抖动；容量按帧计，不按字节。端口以字符串标识，未建模
   VLAN/隧道/成员口层级；未做鉴权与多值班员权限——定位是**本地演练页**。
4. 批次 JSON 校验域：到达拍/换版拍 ≤ 10¹²、单批帧数 ≤ 10¹²、容量/速率/查询拍 ≤ 10¹⁸，
   批数未设硬上限（设计目标 2 万批，已实测）；若未来单报告端口/批次远超此规模，
   可把每端口曲线从 JSON 再下沉为 SQL 区间表以降低首查解析成本。
5. DP 规模按演练数据量设计（输入上限 500 行）；若未来单组精确源/流数量很大，
   可把“top-k + DP”进一步换成按组的背包或增量求解。
