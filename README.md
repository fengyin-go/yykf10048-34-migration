# 租约调度网关

接收执行请求，按任务类型分配带过期时间的租约并核对抗体回执与超时回收。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 接收端点 | `endpoint` | 接收端点 | 端点地址、协议类型、认证方式 |
| 租约分配 | `lease` | 租约 | 租约编号、任务类型、分配时间 |
| 回执核验 | `callback` | 回执 | 回执编号、关联租约、回执状态 |
| 超时回收 | `timeout` | 超时回收 | 租约编号、超时时长、回收时间 |
| 队列管理 | `queue` | 队列 | 队列名称、最大长度、当前积压 |
| 重试策略 | `retry` | 重试策略 | 策略名称、最大次数、退避间隔 |
| 流量控制 | `throttle` | 流量控制 | 控制名称、窗口时长、请求上限 |
| 执行器状态 | `worker` | 执行器 | 执行器编号、运行状态、当前任务 |
| 路由规则 | `routing` | 路由规则 | 规则名称、匹配条件、目标队列 |
| 审计日志 | `audit` | 审计日志 | 事件时间、事件类型、租约编号 |
| 黑名单 | `blacklist` | 黑名单 | 来源标识、封禁原因、封禁时间 |
| 配额配置 | `quota` | 配额 | 配额名称、周期类型、最大调用 |
| 定时任务 | `schedule` | 定时任务 | 任务名称、cron表达式、上次执行 |
| 依赖检查 | `dependency` | 依赖检查 | 检查名称、前置任务、超时阈值 |
| 优雅停服 | `drain` | 优雅停服 | 停服时间、排空窗口、未完成任务 |
| 告警规则 | `alert` | 告警规则 | 规则名称、监控指标、告警阈值 |
| 检查点 | `checkpoint` | 检查点 | 检查点名称、快照时间、恢复位置 |
| 死信队列 | `deadletter` | 死信 | 死信编号、原始队列、失败原因 |
| 命名空间 | `namespace` | 命名空间 | 空间名称、隔离级别、资源限制 |
| 熔断规则 | `circuit` | 熔断规则 | 规则名称、失败阈值、半开探测 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 租约/死信 SQLite v2（带租约轮次）

旧结构把整模块 JSON 塞进 `modules` 表；v2 把租约与死信拆成结构化表，代码在 `app/v2/`。

### 表结构（`app/v2/schema.py`）

| 表 | 作用 |
| --- | --- |
| `lease_v2` | 租约带 `lease_round` 轮次，业务唯一键 `(lease_no, lease_round)`，同编号撤回后重分配轮次 +1 |
| `deadletter_v2` | 死信保留原编号（`deadletter_no` 唯一），用 `lease_no` 关联原租约编号，旧租约撤回后仍可凭原编号查回 |
| `handoff_evidence` | 交接依据版本表；同一租约轮次至多一份 `status='active'`，旧版 `superseded`，读者只认 active |
| `lease_events` | 事件台账，`request_id` 唯一幂等键，记录实际受理（`accepted=1`）或明确未受理（`accepted=0`） |
| `lease_dispositions` | 租约处置清单，接管结果按 `(lease_no, lease_round)` 回写 |
| `migration_batches` / `migration_items` | 迁移批次与逐条进度，中断重跑同批次跳过已完成条目 |

### 关键保证

- **原编号兼容**：旧租约/死信迁移后原编号一一对应，`GET /api/v2/deadletters/{原编号}` 可直接查回。
- **中断幂等**：迁移逐条登记 `migration_items`，中断后重跑同一批次旧死信仍只有一条。
- **撤回幂等**：`POST /api/v2/leases/{lease_no}/revoke` 携带 `request_id`；旧版响应迟到、相同请求再到新版时重放首次结果，不产生第二笔死信；租约不存在则返回 `accepted=false` 的明确未受理结论。
- **接管回写**：`POST /api/v2/deadletters/{ref}/takeover` 必须凭同一版 active 交接依据，成功后死信置「已接管」并回写 `lease_dispositions`。
- **切换对账**：`POST /api/v2/migration/reconcile` 补迁旧进程在切换窗口内迟到写入旧 `modules` 表的记录，且只补一次。

### 主要接口（前缀 `/api/v2`）

- `GET/POST /migration`、`POST /migration/reconcile`
- `GET /leases`、`GET /leases/{lease_no}`、`POST /leases/{lease_no}/revoke`、`POST /leases/{lease_no}/rounds`
- `GET /deadletters`、`GET /deadletters/{ref}`、`POST /deadletters/{ref}/takeover`
- `GET /evidence/{lease_no}`、`GET /events`、`GET /events/{request_id}`、`GET /dispositions`

### 历史库与验收

- 构造含 3 条旧租约 + 1 条旧死信的 v1 历史库：`python scripts/build_history_db.py <db 路径>`
- 用历史库启动：`WORKBENCH_DB=<db 路径> ./run.sh`，启动时自动迁移。
- 验收测试：`pytest tests/test_v2_migration.py`（旧模块测试 `tests/test_business.py` 不受影响）。
