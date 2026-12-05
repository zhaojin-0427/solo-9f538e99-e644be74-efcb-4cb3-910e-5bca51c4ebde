# 培训班结业证签发 API（FastAPI + SQLite + Docker Compose）

让培训班学员在**更换服务窗口**后仍能拿到有效的结业证：两个窗口均可成批登记学员与
证书纸上的**预印纸号**；纸号登记后全局不可复用；每名学员最多一张「待印 / 有效」证书，
冲突整批退回；报印成即签发；窗口停办可撤批——已签发证照继续有效，其余纸号作废；
接替窗口用新纸号逐人办理，无需等旧批清点；撤批先入账后到达的旧纸迟报只记实物结果、
证书仍作废；凭纸号即可直查印成情况与证书状态，撤批期间和进程重启后均可查。

**结业核验（用人单位入职材料）**：教务**经学员同意**后，凭**已签发**的纸号为**指定单位**
开**核验码**（可撤回）；单位提交 **核验码 + 单位编号 + 自编请求号** 换取**核验回执**，
回执正文只列 **回执号、单位编号、证书编号、签发日**。**每码最多出具一份回执**
（数据库硬约束，并发也一样）；**撤回先入账**即停止出具；已入账的回执不受撤回影响——
单位按 **原码 + 原单位编号 + 原请求号** 重报（即使随后已撤回、服务已重启）仍取回
**原回执、原回执号**；**换单位或换请求号都取不到**；需要新回执时请教务**另开新码再办**。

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
另预置两个演示用人单位：`E001`、`E002`；实际单位用 `POST /employers` 登记。

## 3. 一键业务剧本演示（带断言）

服务启动后另开终端：

```bash
bash scripts/demo.sh                      # 默认 http://127.0.0.1:8000
# 或
python3 scripts/demo_flow.py http://127.0.0.1:8000
```

核验域的三条验收场景（并发同码、先撤回再核验、断线+撤回+原库重启重报）可用
验收脚本对运行中的服务实测：

```bash
python3 scripts/acceptance_verify.py phase1     # 服务运行中执行
docker compose restart                          # 或杀掉 uvicorn 后用同一 CERT_DB_PATH 重启
python3 scripts/acceptance_verify.py phase2     # 重启后执行（沿用 phase1 落库的状态）
```

脚本用时间戳+随机后缀生成当次专用纸号/学号/单位编号/请求号，可对同一个库反复运行；
它会按真实业务顺序走完全部关键规则并对 50 个不变量逐条断言，失败即以非零码退出。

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
| 12 | `POST /employers`（登记单位，如 `E100`） | 201，单位编号唯一 |
| 13 | `POST /verification-codes`（纸号 `P-...-001` + 单位 `E100` + 学员同意凭据） | 201，得到核验码 `VC-...`（快照证书编号与签发日） |
| 14 | `POST /verification-receipts`（码 + `E100` + 自编请求号 `REQ-1`） | **201**，回执仅 回执号/单位编号/证书编号/签发日 四项 |
| 15 | 原样重报步骤 14 | **200** `existing`，原回执、原回执号 |
| 16 | 同码换请求号 / 换单位 `E002` 重报 | **409 `REQUEST_NO_MISMATCH`** / **403 `EMPLOYER_MISMATCH`**，均取不到 |
| 17 | `POST /verification-codes/{code}/revoke` 后再原样重报步骤 14 | 仍 **200** 原回执号（已入账回执不受撤回影响） |
| 18 | 另开新码立即撤回，再提交核验 | **409 `CODE_REVOKED`**，撤回先入账即停止出具 |
| 19 | 教务对同一纸号**另开新码**，单位用新码+新请求号核验 | **201** 新回执（开新码再办） |
| 20 | `GET /verification-receipts?employer_code=E100`、`GET /verification-codes/{code}` | 教务台账与码详情（含回执出具情况） |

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
| GET | `/employers` | 用人单位名册（含开码/回执计数） |
| POST | `/employers` | 登记用人单位（单位编号全局唯一） |
| POST | `/verification-codes` | **教务开核验码**：经学员同意后凭已签发纸号为指定单位开出 |
| GET | `/verification-codes` | 核验码列表（`employer_code/status/paper_no/limit/offset`） |
| GET | `/verification-codes/{code}` | 核验码详情（指定单位、快照证书信息、回执出具情况） |
| POST | `/verification-codes/{code}/revoke` | **教务撤回**：撤回先入账，此后不再出具新回执（幂等） |
| POST | `/verification-receipts` | **单位核验**：码+单位编号+自编请求号 → 出具回执；原单重报取回原回执 |
| GET | `/verification-receipts` | 回执台账（教务审计；单位取回执请用 POST） |

统一错误体：`{"error": {"code": "...", "message": "...", "details": [...]}}`，
批次冲突时 `details` 列出**全部**冲突项（纸号重复、学员占用、批内重复、批次号重复等）。

核验相关错误码：`CERT_NOT_ISSUED`（证书未签发/已作废，不可开码）、
`EMPLOYER_NOT_FOUND`（单位不在名册）、`VERIFICATION_CODE_NOT_FOUND`、
`EMPLOYER_MISMATCH`（403，换单位取不到）、`REQUEST_NO_MISMATCH`（409，换请求号取不到）、
`CODE_REVOKED`（409，撤回先入账后不再出具）、`EMPLOYER_EXISTS`。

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
employers(code PK, name, status[active|disabled], created_at)
verification_codes(id PK, code UNIQUE, paper_no, cert_no, issued_date,   -- 开码时快照
        employer_code FK, student_no, consent_note,
        status[active|revoked], created_at, revoked_at, revoke_reason)
verification_receipts(id PK, receipt_no UNIQUE, code_id UNIQUE FK,      -- 每码最多一份
        employer_code, request_no, cert_no, issued_date, created_at)
ledger_events(seq AUTOINCREMENT PK, event_id UNIQUE, event_type, batch_id,
        paper_no, student_no, payload JSON, created_at)   -- 只追加
seq(name PK, next_value)                                  -- 证书编号/回执号发号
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
   WAL 模式；测试用 8 线程抢同一纸号、6 线程抢同一学员、10 线程抢同一核验码，
   均验证恰有一笔成功。
8. **每码最多一份回执**：`verification_receipts.code_id` 有 **UNIQUE** 硬约束，
   出具回执的「查已有 → 未出具且未撤回 → 插入」全过程在同一个 `BEGIN IMMEDIATE`
   事务内串行执行，并发下也只有一笔能入账；`UNIQUE` 约束兜底（命中时按既有回执处理）。
9. **撤回先入账**：撤回事务内先插入 `verification_code_revoked` 流水、再改码状态，
   同一事务原子提交；此后到达的核验请求必然读到 `revoked`，未出具过的一律
   `CODE_REVOKED` 停止出具。
10. **已入账回执不受撤回影响**：回执行永不删除、永不改号。核验时先按码查已有回执——
    命中且「单位编号+请求号」与原单一致即返回原回执（撤回前后、进程重启后都一样）；
    命中但请求号不符 → `REQUEST_NO_MISMATCH`；单位编号与开码指定单位不符 →
    `EMPLOYER_MISMATCH`，两种情形都拿不到回执正文。
11. **回执内容快照**：证书编号与签发日在开码时快照进 `verification_codes`，
    出具时原样拷入回执；回执正文只含 回执号/单位编号/证书编号/签发日 四项，
    不依赖后续证书表变化，重启后内容稳定。

## 6. 自测

```bash
python3 -m pytest tests/ -q
```

本次交付环境实测：**34 个测试全部通过**（约 2.4s），覆盖健康检查/文档、双窗口登记、
纸号复用（含作废后与大小写归一）、学员占用与整批回滚、批内重复、非法输入 422、
报印签发与幂等、批量部分成功、撤批保留/作废、迟报语义与流水顺序、接替窗口重办、
有效学员阻断重办、窗口停办级联撤批、纸号直查、**跨 TestClient/进程重启持久化**、
并发竞争、统计与流水；以及核验域：单位名册、开码前置校验（未签发/已作废/未知单位/
缺同意凭据）、回执正文四要素、原单重报幂等、换单位/换请求号取不到、先撤回再核验、
出具后撤回原单仍可取、开新码再办、**10 线程同码并发恰一份回执**、同请求号并发同号、
**断线+撤回+原库重启重报**、台账/流水/统计。

另有对真实 uvicorn 进程的端到端验证：

- `python3 scripts/demo_flow.py` 对运行中的服务连续执行 **2 轮**，每轮 **50 项断言全部通过**
  （第二轮使用新 RUN 标识，证明脚本可重复、库可累积）。
- `python3 scripts/acceptance_verify.py phase1` → 重启进程（同一 SQLite 文件）→
  `phase2`：实测 **两笔不同请求同时用一码**（10 线程：恰 1 笔 201、9 笔
  `REQUEST_NO_MISMATCH`、台账 1 份；同请求号 6 线程全部同一回执号）、
  **先撤回再核验**（`CODE_REVOKED`、台账 0）、**出具后断线再撤回并用原库重启重报**
  （200 原回执号、正文仍四项、换请求号/换单位仍取不到、台账不增）。
- 重启 uvicorn（同一 SQLite 文件）后核对：既有证书/批次/流水完整可查；
  `/docs`、`/openapi.json`（18 个路径）、`/redoc`、首页均 200。
- `docker-compose.yml` 通过 YAML 解析与关键字段语义校验；`app/*.py` 与演示脚本通过
  语法解析，`scripts/demo.sh` 通过 `bash -n`。

## 7. 待补事项 / 已知限制（如实说明）

1. **本沙箱没有 Docker 运行时**（无 `docker`/`podman` 二进制、无 daemon、无 root），
   因此 `docker compose up --build` 未在本机实际执行；镜像内依赖版本与本机实测通过的
   版本一致（`requirements.txt` 已固定），Compose 文件已做静态校验。**建议在有 Docker
   的环境首次交付时跑一次 `docker compose up --build` 并打开 `/docs` 冒烟**（预期与
   本地 uvicorn 验证结果一致）。
2. 当前 API 为内网培训场景设计，**未加鉴权/多租户**：核验码本身即「持有即凭证」的
   明文口令，单位接口（`POST /verification-receipts`）与教务接口（开码/撤回/台账）
   未做角色区分；如需跨网络开放，建议前置网关并增加 API Key / 登录与操作人审计字段，
   教务与单位分角色授权。
3. 只建模了「报印成」成功路径与撤批后迟报；未实现「打印失败/补打」「旧批实物清点
   差异（盘盈盘亏）」等流程——但撤批后迟报已满足“旧纸迟报只记实物结果”的核心要求。
4. 核验域暂未建模「单位停用后其未用核验码批量作废」「回执正文下载/打印件」
   「请求号大小写归一」等增强；当前请求号**原样保存、区分大小写**，单位重报需严格
   按原请求号提交。
5. API 时间统一为 UTC ISO-8601（容器设置 `TZ=Asia/Shanghai` 不影响接口时间值）；
   回执「签发日」取证书签发时间的 UTC 日期；如需本地时间展示，可在前端转换或后续
   加时区字段。
6. 生产备份建议用 `sqlite3 .backup` 或直接备份挂载卷（WAL 模式下不要只拷 `-wal`）。

## 8. 目录结构

```
/workspace
├── app/
│   ├── __init__.py
│   ├── main.py          # FastAPI 路由、异常处理、 lifespan、/docs 与首页
│   ├── config.py        # 环境变量/路径/状态文案/预置窗口与单位
│   ├── db.py            # SQLite 连接、schema（含核验码/回执表）、初始化、写事务
│   ├── schemas.py      # Pydantic 请求模型与校验
│   ├── services.py      # 全部业务规则与事务逻辑（签发域 + 核验域）
│   ├── serialize.py    # 行→API 视图（回执正文严格四项）
│   ├── errors.py        # 业务异常与统一错误体
│   └── timeutil.py      # 时间/编号（证书号、核验码、回执号）
├── tests/test_flows.py        # 22 个签发域关键流程/重启/并发测试
├── tests/test_verification.py # 12 个核验域流程/并发/重启测试
├── scripts/demo_flow.py       # 带断言的端到端剧本（纯标准库，50 项断言）
├── scripts/acceptance_verify.py # 三场景验收实测（并发同码/先撤回/断线重启重报）
├── scripts/demo.sh            # 等健康检查并运行 demo_flow
├── Dockerfile
├── docker-compose.yml
├── .dockerignore
├── requirements.txt
├── pytest.ini
└── README.md
```
