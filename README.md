# 培训班结业证签发 API（FastAPI + SQLite + Docker Compose）

让培训班学员在**更换服务窗口**后仍能拿到有效的结业证：两个窗口均可成批登记学员与
证书纸上的**预印纸号**；纸号登记后全局不可复用；每名学员最多一张「待印 / 有效」证书，
冲突整批退回；报印成即签发；窗口停办可撤批——已签发证照继续有效，其余纸号作废；
接替窗口用新纸号逐人办理，无需等旧批清点；撤批先入账后到达的旧纸迟报只记实物结果、
证书仍作废；凭纸号即可直查印成情况与证书状态，撤批期间和进程重启后均可查。

- 技术栈：FastAPI 0.165 · Pydantic v2 · SQLite（WAL）· Uvicorn · Docker Compose
- 交互文档：服务启动后打开 <http://localhost:8000/docs>（另有 `/redoc`、`/openapi.json`）

---

## 1. 快速启动（Docker Compose，推荐交付方式）

```bash
# 在项目根目录（本 README 所在目录）
docker compose up --build
```

启动后：

- 演示入口：<http://localhost:8000/docs>（Swagger UI，可直接逐接口 Try it out）
- 健康检查：<http://localhost:8000/health>
- 首页（流程导航）：<http://localhost:8000/>

数据持久化在命名卷 `cert-issuance-data`（容器内 `/data/certificates.db`），
`docker compose restart` / `down` 后数据与查询结果都在；`docker compose down -v` 才会删库。

容器内置健康检查（`/health`），非 root 用户运行，暴露 8000 端口。

## 2. 本地直接运行（无 Docker 时）

```bash
python3 -m pip install -r requirements.txt
# 可选：指定数据库路径（默认 ./data/certificates.db）
CERT_DB_PATH=./data/certificates.db \
  python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

预置两个窗口：`W01` 第一服务窗口、`W02` 第二服务窗口（启动时幂等播种）。
也可用 `POST /windows` 新建接替窗口（如 `W03`）。

## 3. 一键业务剧本演示（带断言）

服务启动后另开终端：

```bash
bash scripts/demo.sh                      # 默认 http://127.0.0.1:8000
# 或
python3 scripts/demo_flow.py http://127.0.0.1:8000
```

脚本用时间戳+随机后缀生成当次专用纸号/学号，可对同一个库反复运行；它会按真实业务
顺序走完全部关键规则并对 35 个不变量逐条断言，失败即以非零码退出。

也可以直接在 `/docs` 按下面的顺序手工演示：

| 步骤 | 接口 | 预期 |
|---|---|---|
| 1 | `GET /windows` | 看到预置 W01/W02 |
| 2 | `POST /batches`（W01，3 条：张三 `P-...-001`、李四 `P-...-002`、王五 `P-...-003`） | 201，批次 `open`，3 条证书 `pending` |
| 3 | `POST /batches` 复用 `P-...-001` | **409 `BATCH_CONFLICT`**，明细含 `PAPER_ALREADY_REGISTERED`，整批未写入 |
| 4 | `POST /batches` 张三换纸号再登记 | **409**，明细含 `STUDENT_HAS_ACTIVE_CERT` |
| 5 | `POST /papers/P-...-001/print-report` | `report_outcome=issued`，证书变 `issued` 并生成 `CERT-日期-序号` |
| 6 | 再次报送同一纸号 | `already_issued`，幂等，不重复签发 |
| 7 | `POST /batches/{id}/cancel`（原因：第一窗口停办） | 批次 `cancelled`；作废 2、保留已签发 1 |
| 8 | `POST /papers/P-...-002/print-report`（旧纸迟报） | `physical_recorded_only`；`print.reported=true` 但证书仍 `void`、无证书编号 |
| 9 | `POST /batches`（W02，李四 + **新纸号** `P-...-N02`，逐人一条） | 201 → 报印成 → `issued` |
| 10 | `GET /papers/P-...-002` / `P-...-N02` | 对比：旧纸「已报实物但作废」，新纸「有效」 |
| 11 | `GET /papers/{任意纸号}/events`、`GET /ledger` | 可还原 登记→撤批入账→作废→迟报 的流水顺序 |

## 4. 接口一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 中文导航首页 |
| GET | `/health` | 健康检查（含数据库路径） |
| GET | `/stats` | 窗口/批次/证书/报印/迟报/流水计数 |
| GET | `/windows` | 窗口列表（含批次计数） |
| POST | `/windows` | 新建窗口（接替窗口） |
| POST | `/windows/{code}/close` | 窗口停办：关闭窗口并撤销其全部在办批次 |
| POST | `/batches` | **成批登记**（核心）：整批校验，任一冲突 409 且全部不写入 |
| GET | `/batches` | 批次列表（`window_code/status/q/limit/offset`） |
| GET | `/batches/{id}` | 批次详情与全部条目状态 |
| POST | `/batches/{id}/cancel` | **撤批**：已签发保留，待印证书/纸号作废（幂等） |
| POST | `/batches/{id}/print-reports` | 批次内批量报印成（逐条结果，允许部分成功） |
| GET | `/papers/{paper_no}` | **凭纸号直查**：报印情况 + 证书状态 + 批次/窗口/学员 |
| GET | `/papers/{paper_no}/events` | 该纸号完整入账流水（含批次级登记/撤批事件） |
| POST | `/papers/{paper_no}/print-report` | 报送印成：在办即签发；重复幂等；撤批后迟报只记实物 |
| GET | `/students/{student_no}/certificates` | 学员名下全部证书与有效数 |
| GET | `/ledger` | 只追加审计流水（可按批次/纸号/类型过滤） |

统一错误体：`{"error": {"code": "...", "message": "...", "details": [...]}}`，
批次冲突时 `details` 列出**全部**冲突项（纸号重复、学员占用、批内重复、批次号重复等）。

## 5. 数据模型与状态语义

```
windows(code PK, name, status[active|closed], created_at)
batches(id PK, batch_no UNIQUE, window_code FK, status[open|cancelled],
        item_count, note, created_at, cancelled_at, cancel_reason)
certificates(id PK, cert_no UNIQUE NULL, paper_no UNIQUE, raw_paper_no,
        batch_id FK, window_code FK, student_no, student_name,
        status[pending|issued|void], created_at, issued_at, voided_at, void_reason,
        print_reported, print_reported_at, print_report_count, last_print_report_at,
        late_after_void, report_note)
ledger_events(seq AUTOINCREMENT PK, event_id UNIQUE, event_type, batch_id,
        paper_no, student_no, payload JSON, created_at)   -- 只追加
seq(name PK, next_value)                                  -- 证书编号发号
```

证书状态机：

```
登记 ──> pending（待印）
          │  报印成（批次在办）
          ▼
        issued（有效/已签发）── 撤批时原样保留，证照继续使用
          │
          └── 批次撤批（撤批事务先写 batch_cancelled 流水）
                ▼
              void（作废）── 之后收到报印成：只更新 print_* 实物结果
                             （print_reported=1, late_after_void=1），
                             证书保持 void，绝不补签发
```

关键实现取舍：

1. **纸号唯一是数据库硬约束**：`certificates.paper_no UNIQUE`，规范化规则为
   去首尾空格 + 大写（`p-001` 与 `P-0001` 视为同一纸号）。登记前的应用层预检会把
   所有冲突一次性收集返回；即便绕过预检，UNIQUE 约束 + `BEGIN IMMEDIATE` 写事务也会兜底。
2. **整批原子**：`POST /batches` 的全部校验与插入在一个 `BEGIN IMMEDIATE` 事务内，
   任何冲突抛错即 `ROLLBACK`，冲突批次不留任何记录（测试专门验证了同批干净条目也不落库）。
3. **学员唯一有效证**：判定条件 `student_no` 存在 `status IN ('pending','issued')` 的记录；
   `void` 不阻挡重新办理，因此撤批后接替窗口可立即用新纸号为该学员办理。
4. **撤批先入账**：撤批事务内先插入 `batch_cancelled` 流水（含作废/保留纸号清单），
   再把待印证书改为 `void`，与批次状态更新同一事务原子提交。此后任何迟报都必然读到
   已作废状态；流水 `seq` 单调递增，可证明撤批事件早于迟报事件。
5. **迟报只记实物**：`void` 纸号收到报印成时，照常累加 `print_report_count`、
   置 `print_reported=1` 与 `late_after_void=1`，写 `print_reported_late`
   （`payload.applied=false`），但不分配证书号、不改证书状态。
6. **纸号直查不读名单**：`GET /papers/{paper_no}` 走 `paper_no` 唯一索引单行 +
   主键/外键联表，O(1) 级定位，不扫描批次条目；连接按请求新建、SQLite 文件持久化，
   撤批期间与进程重启后均可查。
7. **并发安全**：所有写事务使用 `BEGIN IMMEDIATE` 取写锁，连接设置 `busy_timeout=20s`、
   WAL 模式；测试用 8 线程抢同一纸号、6 线程抢同一学员验证恰有一笔成功。

## 6. 自测

```bash
python3 -m pytest tests/ -q
```

本次交付环境实测：**22 个测试全部通过**（约 1.4s），覆盖健康检查/文档、双窗口登记、
纸号复用（含作废后与大小写归一）、学员占用与整批回滚、批内重复、非法输入 422、
报印签发与幂等、批量部分成功、撤批保留/作废、迟报语义与流水顺序、接替窗口重办、
有效学员阻断重办、窗口停办级联撤批、纸号直查、**跨 TestClient/进程重启持久化**、
并发竞争、统计与流水。

另有对真实 uvicorn 进程的端到端验证：

- `python3 scripts/demo_flow.py` 对运行中的服务连续执行 **2 轮**，每轮 **35 项断言全部通过**
  （第二轮使用新 RUN 标识，证明脚本可重复、库可累积）。
- 重启 uvicorn（同一 SQLite 文件）后核对：6 张证书状态、4 张有效编号
  `CERT-20261204-000001..000004`、2 张作废且 `late_after_void=true`、
  P-002 流水 `[batch_registered, batch_cancelled, certificate_voided, print_reported_late]`
  均完整可查；`/docs`、`/openapi.json`（13 个路径）、`/redoc`、首页均 200。
- `docker-compose.yml` 通过 YAML 解析与关键字段语义校验；`app/*.py` 与演示脚本通过
  语法解析，`scripts/demo.sh` 通过 `bash -n`。

## 7. 待补事项 / 已知限制（如实说明）

1. **本沙箱没有 Docker 运行时**（无 `docker`/`podman` 二进制、无 daemon、无 root），
   因此 `docker compose up --build` 未在本机实际执行；镜像内依赖版本与本机实测通过的
   版本一致（`requirements.txt` 已固定），Compose 文件已做静态校验。**建议在有 Docker
   的环境首次交付时跑一次 `docker compose up --build` 并打开 `/docs` 冒烟**（预期与
   本地 uvicorn 验证结果一致）。
2. 当前 API 为内网培训场景设计，**未加鉴权/多租户**；如需跨网络开放，建议前置网关并
   增加 API Key / 登录与操作人审计字段。
3. 只建模了「报印成」成功路径与撤批后迟报；未实现「打印失败/补打」「旧批实物清点
   差异（盘盈盘亏）」等流程——但撤批后迟报已满足“旧纸迟报只记实物结果”的核心要求。
4. API 时间统一为 UTC ISO-8601（容器设置 `TZ=Asia/Shanghai` 不影响接口时间值）；
   如需本地时间展示，可在前端转换或后续加时区字段。
5. 生产备份建议用 `sqlite3 .backup` 或直接备份挂载卷（WAL 模式下不要只拷 `-wal`）。

## 8. 目录结构

```
/workspace
├── app/
│   ├── __init__.py
│   ├── main.py          # FastAPI 路由、异常处理、 lifespan、/docs 与首页
│   ├── config.py        # 环境变量/路径/状态文案
│   ├── db.py            # SQLite 连接、schema、初始化、写事务
│   ├── schemas.py      # Pydantic 请求模型与校验
│   ├── services.py      # 全部业务规则与事务逻辑
│   ├── serialize.py    # 行→API 视图
│   ├── errors.py        # 业务异常与统一错误体
│   └── timeutil.py      # 时间/编号
├── tests/test_flows.py  # 22 个关键流程/重启/并发测试
├── scripts/demo_flow.py # 带断言的端到端剧本（纯标准库）
├── scripts/demo.sh      # 等健康检查并运行 demo_flow
├── Dockerfile
├── docker-compose.yml
├── .dockerignore
├── requirements.txt
├── pytest.ini
└── README.md
```
