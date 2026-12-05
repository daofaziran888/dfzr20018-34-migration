# 中药材种植溯源管理平台

种植户、质检员和采购商协作管理中药材从种源选育、田间管理、采收加工到流通溯源的全链条数据，确保每批药材可追溯至具体地块与农事操作。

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
| 种源管理 | `seed_source` | 种源档案 | 品种名称、种源产地、供应单位 |
| 地块台账 | `plot` | 种植地块 | 地块编号、面积亩数、土壤类型 |
| 农事记录 | `cultivation` | 农事台账 | 操作类型、操作日期、使用农资 |
| 农药施用 | `pesticide` | 施药记录 | 农药名称、稀释倍数、施用面积 |
| 施肥管理 | `fertilizer` | 施肥记录 | 肥料名称、施用量、施用方式 |
| 灌溉排涝 | `irrigation` | 灌溉记录 | 灌溉方式、用水量、灌溉时段 |
| 生长观测 | `growth` | 观测记录 | 观测日期、株高厘米、叶片数 |
| 采收记录 | `harvest` | 采收批次 | 采收日期、采收部位、鲜重公斤 |
| 产地加工 | `processing` | 加工记录 | 加工方法、加工日期、成品名称 |
| 质量检测 | `quality_test` | 检测报告 | 检测项目、检测标准、检测结果 |
| 仓储管理 | `warehouse` | 入库记录 | 批次编号、入库数量、仓储条件 |
| 溯源码 | `trace_code` | 溯源码 | 溯源码号、关联批次、生成日期 |
| 认证管理 | `certification` | 认证档案 | 认证类型、认证机构、发证日期 |
| 采购订单 | `purchase` | 订单 | 采购商、药材品种、订购数量 |
| 出库发运 | `shipment` | 发运单 | 发运批次、承运单位、发运日期 |
| 退货处理 | `return_order` | 退货单 | 退货原因、退货数量、申请日期 |
| 行情监测 | `price_trend` | 行情数据 | 药材品种、市场报价、报价日期 |
| 产量年报 | `annual_output` | 年报统计 | 统计年度、总产量公斤、平均亩产 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 仓批编号迁移过渡（JK-12 同号场景）

旧约定用仓储「登记编号」文本关联采购，合作库同号会重复。种子数据内置了完整切换场景：

- 仓储 `#4` 东库 `BATCH-EAST-JK12`（旧登记号 `JK-12`，原采购明确要东库旧单，已确认 500kg）；
- 仓储 `#5` 西库 `BATCH-WEST-JK12`（2026-12-03 近日补录的同号货，300kg，独立实体）；
- 采购 `#4` `PURC-JK12-EAST-01` 为先前已确认的东库旧单，保留 `原登记文本=JK-12` 与 `货物快照`，
  核定指向稳定实体 `BATCH-EAST-JK12`，由过渡凭据 `TC-JK12-EAST-0001` 承接 120kg 已承诺提货；
- 采购 `#5` `PURC-JK12-DRAFT-05` 是切换期间只填裸 `JK-12` 的在途草稿。

领域逻辑集中在 `backend/app/services/migration.py`，路由在 `backend/app/routers/migration.py`
（先于通用资源路由注册），前端控制台为侧边栏「仓批迁移」（路由 `/migration`，
`frontend/src/views/MigrationConsole.vue`）。核心不变量：

1. **唯一可辨才自动迁移**：旧文本只命中一个仓批时按 `unique_number` 核定到实际实体；
   命中多个且无库别/凭据/既有指向依据时，创建冻结候选快照的「消歧请求」，**绝不默认第一条**。
2. **凭据仓库作用域**：过渡凭据绑定 `旧文本 + 稳定仓批实体 + 库别`；西库不得借用东库凭据
   （跨用返回 409 `credential_scope_violation`）；采购下达消费凭据并写台账，支持幂等键重放。
3. **改号不改写历史**：`更正登记号` 只更新仓储文本与变更史；已确认订单的原登记文本、
   当时货物快照、稳定核定指向，以及未消歧请求的冻结候选分别保留。
4. **同单重提不多占货**：下达在单事务内完成「解析→快照→核定→占用→消费凭据→审计」；
   相同幂等键或同一已核发订单重放返回 `deduplicated=true`，不重复占用/消费。
5. **无法辨认可从原草稿继续**：消歧请求核定候选后可 `continue_issue` 直接续办关联草稿；
   每次解析/改号/消费/核发都在审计事件中记录当次具体实体与依据，支持历史部署回查。

主要接口（请求体兼容中英文键名）：

| 方法与路径 | 作用 |
| --- | --- |
| `GET/POST /api/migration/mode` | 切换引用模式 `legacy`/`dual`/`new` |
| `GET /api/migration/overview` | 模式、计数、同号组、凭据、开放请求、最近事件 |
| `GET /api/migration/resolve?reference=JK-12` | 只解析不落库（预览） |
| `POST /api/migration/resolve` | 解析并在歧义时创建/复用消歧请求、写审计 |
| `GET /api/migration/batches` | 仓批实体与同号分组、凭据绑定 |
| `GET/POST /api/migration/credentials`、`GET/POST .../{id}/consume` | 过渡凭据列表/签发/消费 |
| `GET /api/migration/requests`、`GET .../{id}`、`POST .../{id}/resolve`、`POST .../{id}/cancel` | 消歧请求与核定（可 `continue_issue` 续草稿） |
| `POST /api/migration/warehouse/{id}/correct-number`（别名 `/api/warehouse/{id}/correct-registration`） | 更正登记号并留痕 |
| `POST /api/migration/submissions` | 新旧入口统一提交（`action=draft/submit/issue`，支持 `order_id` 或内联 `draft`、`idempotency_key`） |
| `POST /api/migration/purchase/{id}/submit|issue|withdraw` | 已有采购单的迁移感知提交/下达/撤回 |
| `GET /api/migration/orders/{id}/reference` | 订单旧约定参考档案（原文本/快照/指向/事件） |
| `GET /api/migration/events`（别名 `/api/migration/audit`、`/api/warehouse/migration-events`） | 审计台账 |

通用 `POST /api/purchase` 与 `POST /api/purchase/{id}/actions`（`提交确认`/`下达订单`/`撤回记录`）
也已接入同一迁移引擎：裸同号下达会返回 `ok:false` 并提示消歧请求编号，订单保留草稿。

