# 值班写入工单与覆盖统计演练（FastAPI + 双 SQLite）

值班员在 `/docs` 按**班组**和**设备号闭区间**签发写入工单，凭单号交回；批写
（登记/更正/撤销）凭覆盖统计放行。主库与副本是**两个独立的 SQLite 文件**；
副本只能手动按提交顺序回放，覆盖、读索引与进度在同一事务落盘；资格查询按额度
从副本快照或本次主库快照读取。设备号段为 `1～1048576`，**含未登记设备**。

## 1. 运行

### 本地

```bash
pip install -r requirements.txt
uvicorn app.main:app --reload
# 打开 http://127.0.0.1:8000/docs 可交互试跑全部接口
```

数据库文件默认在 `./data/` 下，可用环境变量覆盖：`DATA_DIR` / `PRIMARY_DB` /
`REPLICA_DB`。

### Docker Compose

```bash
docker compose up --build
# 数据保存在命名卷 workorder-data 中，容器重启不丢（沿用旧卷）
```

## 2. 领域规则

- **签发**：`POST /tickets/issue` 按班组 + 设备闭区间签发写入工单，返回工单号
  （`ticket_no`）与提交号（`seq`）。号段限 `1～1048576`，含未登记设备。
- **交回**：`POST /tickets/return` 凭单号交回，可带班组号校验。**重复交回幂等**：
  不占提交号、不改覆盖统计、不影响其他单，返回 `already_returned=true`。
- **批写**：`POST /maintenance/batch` 批量登记/更正/撤销，可带班组号。
  - **覆盖单须全归提交班组才放行，异组重叠处停写**；
  - **无工单照常写**：本组无有效覆盖、也没有他组覆盖时直接放行；
  - 一旦有设备被拦，**列出全部被拦设备，整批不写日志、不发提交号**（响应
    `seq=0`、`written_count=0`，`blocked` 给出每台的原因/拦截班组/探查条数）。
- **共用提交序列**：签发、有效交回、批写三类写操作共用 `commit_seq`，按实际
  提交顺序生效并返回提交号；重复交回不消耗提交号。
- **隔离性**：
  - 签发/交回**不扫描设备、不碰变更日志或其他工单**，各最多改动 **84 条**
    覆盖统计（物理 DELETE/INSERT 行数，超限整笔回滚）；
  - 批写和查资格**不读工单明细**（不读 `tickets` 表），每台设备最多探查
    **42 条**覆盖统计。

## 3. 数据模型

主库（`primary.sqlite3`）：

| 表 | 作用 |
| --- | --- |
| `commit_seq` | 签发/有效交回/批写共用的单调提交号 |
| `ticket_seq` | 工单号单调计数器（与提交号独立） |
| `tickets` | 工单登记行：单号、班组、闭区间、交回标记/交回提交号 |
| `coverage` | 覆盖统计：按班组维护互不重叠的规范段，段内为有效工单数 |
| `main_state` | 当前生效设备状态（撤销即删行） |
| `change_log` | 批写的逐设备变更（register/correct/revoke，含新旧状态、班组） |
| `commit_events` | 统一回放流：每个提交一条或多条事件（issue/return/batch） |

副本（`replica.sqlite3`）：

| 表 | 作用 |
| --- | --- |
| `coverage_replica` | 回放得到的覆盖统计段（主库 `coverage` 的镜像） |
| `read_index` | 回放得到的设备读索引：有效状态或 `is_revoked=1` 撤销标记 |
| `replica_progress` | 最近一次**完整落盘**的提交号（重启/失败接续点） |
| `replica_fault` | 故障注入设置（演练用） |

覆盖统计以「班组 + 互不重叠规范段」保存，相邻且计数相同的段自动合并；段内
`ticket_count` 是该班组在该闭区间内持有的有效工单数。

## 4. 接口（均在 /docs 可见）

### 工单

- `POST /tickets/issue`：签发，返回 `seq`、`ticket_no` 与本次 `coverage_touched`。
- `POST /tickets/return`：交回；单号不存在 404，班组不符 409，重复交回 200 幂等。

### 批写

- `POST /maintenance/batch`：整批单事务。成功返回递增 `seq` 与全体/本班组的
  实读写计数；被拦时 `seq=0` 且 `blocked` 列全全部被拦设备。
  - `register` 只能用于未登记设备且必须带 `new_status`；
  - `correct` / `revoke` 只能用于已登记设备；同批设备号不可重复；
  - 状态取值：`maintenance` / `overhaul` / `in_service`。

### 资格查询 `POST /query`

请求：班组号、1～32 个不重复设备号、`min_commit`、`main_read_cap`（状态探查
上限）、`coverage_read_cap`（覆盖探查上限）。

- **副本达到/超过 `min_commit`**：资格读副本覆盖、状态读读索引，
  `served_from=replica_snapshot`，`used_seq` 为副本快照提交号。
- **副本落后**：查询**不等待、不推进副本**，读**本次主库快照**，
  `served_from=primary_snapshot`，`used_seq` 为主库快照提交号。
- 每台设备返回 `eligible` 与原因：`own_valid_ticket`（本组有效覆盖）/
  `foreign_coverage`（他组覆盖，带 `blocking_team_id`）/ `no_valid_ticket`，
  以及该提交点上的 `registered`/`status` 和该设备的覆盖探查条数 `probes`。
- 任一额度不足：整批 HTTP 400（`quota_exceeded`），不返回部分结果，错误体带
  两项实读数与上限。主库最新提交号小于 `min_commit`：HTTP 409。

### 副本回放（手动）

- `POST /replica/advance`：按提交顺序回放，每个提交一个事务（覆盖变更 +
  读索引变更 + 进度推进一起落盘），返回本次应用的提交号列表。
- `GET /replica/status`：主/副本提交号、待回放提交、故障设置。
- `POST /replica/fault` / `DELETE /replica/fault`：注入/清除回放故障（在指定
  提交的事务开启前中断，进度不变，清除后再推进即接续）。
- `GET /coverage?source=primary|replica&team_id=`：查看覆盖统计段（演练辅助，
  不计任何读取限额）。

CLI 形式（可模拟进程级崩溃）：

```bash
python -m scripts.replay --max-commits 5
python -m scripts.replay --crash-at 3   # seq3 落盘后 os._exit，模拟 kill -9
python -m scripts.replay --status
```

## 5. 读取计量规则

| 读取动作 | 计入 |
| --- | --- |
| 覆盖统计探查（跨组一次查询，实读行；未命中按 1 次） | `coverage_reads` |
| 状态表/读索引探查（含未命中、撤销标记） | `main_reads` |
| 批写的实际写入（每设备一条状态变更 + 一条日志） | `total_writes` / `team_writes` |

- 全体与各班组分别计条，**未命中也计**，响应返回实读数。
- 批写/查资格每台设备覆盖探查硬上限 **42 条**；签发/交回覆盖改动硬上限 **84 条**。
- 资格查询的择源（副本达标读副本、落后读主库快照）与状态限额沿用旧规则，
  覆盖探查**另计**。

## 6. 失败与重启语义

- 回放按提交顺序进行；每个提交的覆盖变更、读索引变更与 `replica_progress` 在
  同一事务，崩溃时未提交事务整体回滚，已提交内容不丢，重启后从 `last_seq+1`
  接续，不会重复回放。
- 故障注入在目标提交事务开启前抛错，故障提交及之后提交本次都不应用；清除
  故障后再次 `advance` 即从断点继续。
- 沿用旧卷：数据落在 Docker 命名卷/`DATA_DIR`，容器或进程重启后从最后完整
  提交接续。

## 7. 并发与快照

- SQLite 开启 WAL，读写不互相阻塞；进程内连接共享，用一把 RLock 把端点级
  数据库操作串行化，避免请求线程在同一连接上交错事务。
- 每次 `/query` 在主库、副本上各开一个 `BEGIN DEFERRED` 只读事务，整批设备
  固定在查询开始时的同一快照上，读完即提交释放；查询途中到达的新提交不影响
  本批结果。

## 8. 测试与演练

```bash
pytest tests/ -q          # 43 个测试：工单/覆盖段运算/批写拦截/查询/回放/崩溃接续/并发
python scripts/demo.py    # 对运行中的服务跑完整端到端脚本
```

测试覆盖：

- 签发/交回的提交序列与工单号、覆盖段切分/合并的随机属性不变量、84 条上限回滚
- 异组重叠整批拦截（不写日志、不发提交号、列出全部被拦设备）、无工单照常写、
  重复交回幂等不影响其他单
- 两种查询读源结果一致、精确计量（未命中也计）、额度整批报错、落后不推进副本
- 手动按序回放、故障中断/清除接续、重开副本文件后续接、CLI `os._exit` 崩溃接续
- HTTP 层 200/400/404/409/422 行为与混合并发自洽

## 9. 已知缺项（演练范围外）

- 单进程内共享 SQLite 连接，靠 `busy_timeout` + 短事务处理并发；没有做多实例
  部署、写领导者选举或网络协议的复制。
- 没有认证鉴权、分页（查询设备数上限 32）与审计查询接口。
- 故障注入是演练开关（持久化在副本文件里），生产形态应移除。
- 副本数据源是同机主库文件的 `commit_events` 回放流，而非跨节点传输。
