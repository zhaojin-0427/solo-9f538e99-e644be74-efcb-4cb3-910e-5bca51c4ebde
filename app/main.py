"""FastAPI 应用：培训班结业证签发 API。

启动（本地）：
    CERT_DB_PATH=./data/certificates.db python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
容器：
    docker compose up --build
然后打开 http://localhost:8000/docs 进行交互式演示。
"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import Body, FastAPI, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse

from . import __version__, config, db, services
from .errors import ApiError
from .schemas import (
    BatchCreate,
    BatchPrintReportRequest,
    CancelRequest,
    EmployerCreate,
    PrintReportRequest,
    VerificationCodeCreate,
    VerificationCodeRevokeRequest,
    VerificationReceiptSubmit,
    WindowCloseRequest,
    WindowCreate,
)

API_DESCRIPTION = """
## 业务背景

培训班在多个服务窗口办理结业证。证书纸上印有**预印纸号**，学员凭纸号在窗口报“印成”后即签发。
窗口停办时可**撤批**：已签发的证照继续有效，其余纸号作废；接替窗口可用**新纸号逐人办理**，
无需等待旧批清点。撤批入账后到达的旧纸迟报，只记录实物打印结果，证书仍为作废。

## 关键规则

1. **纸号全局唯一**：一经登记（含撤批作废）永不可再用。
2. **学员唯一有效证**：每名学员最多一张 `pending`（待印）或 `issued`（有效）证书；
   冲突时**整批退回**，不写入任何记录。
3. **报印成即签发**：在办批次中对纸号报送印成，证书立即转为 `issued` 并生成证书编号。
4. **撤批语义**：批次撤销后，已签发证书保留有效；待印证书与纸号转为 `void`。
5. **迟报语义**：撤批先入账，之后旧纸报印成只记 `print.reported=true` 的实物结果，
   证书状态保持 `void`。
6. **纸号直查**：`GET /papers/{paper_no}` 走唯一索引单行查询，不依赖批次名单，
   撤批期间与进程重启后均可查（SQLite 持久化）。

## 结业核验（用人单位入职材料）

教务**经学员同意**后，凭**已签发**的纸号为**指定单位**开**核验码**（可撤回）；
单位提交 **核验码 + 单位编号 + 自编请求号** 换取**核验回执**：

1. 回执正文只列 **回执号、单位编号、证书编号、签发日** 四项。
2. **每码最多出具一份回执**（数据库 `UNIQUE(code_id)` 硬约束 + 立即事务，并发也一样）。
3. **撤回先入账**：撤回一旦提交，该码未出具过的，此后一律不再出具。
4. **已入账回执不受撤回影响**：单位按 **原码 + 原单位编号 + 原请求号** 重报，
   即使随后已撤回，仍返回 **原回执、原回执号**（原单补领，无需再开码）。
5. **换单位或换请求号都取不到** 已出具的回执；需要新回执时请教务 **另开新码再办**。

## 推荐演示顺序

`GET /windows` → `POST /batches`（W01 成批登记）→
`POST /papers/{paper_no}/print-report`（报印成签发）→
`POST /batches/{id}/cancel`（撤批）→
`POST /papers/{old_paper}/print-report`（迟报只记实物）→
`POST /batches`（W02 用新纸号为作废学员逐人办理）→
`GET /papers/{paper_no}`（核对状态）→
`POST /verification-codes`（教务开核验码）→
`POST /verification-receipts`（单位核验领回执）→
`POST /verification-codes/{code}/revoke`（教务撤回）→
原单重报 `POST /verification-receipts`（仍取回原回执）。
"""


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 启动即建表并预置 W01/W02；重启安全（幂等）
    db.init_db()
    yield


app = FastAPI(
    title="培训班结业证签发 API",
    version=__version__,
    description=API_DESCRIPTION,
    lifespan=lifespan,
    contact={"name": "培训教务系统"},
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(ApiError)
async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": {
                "code": exc.code,
                "message": exc.message,
                "details": exc.details,
            }
        },
    )


LANDING_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>培训班结业证签发 API</title>
<style>
body{font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;margin:0;background:#f5f7fa;color:#1f2937}
.wrap{max-width:860px;margin:0 auto;padding:48px 24px}
h1{font-size:28px;margin:0 0 8px}
.sub{color:#6b7280;margin-bottom:32px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:16px}
a.card{display:block;background:#fff;border:1px solid #e5e7eb;border-radius:12px;padding:20px;text-decoration:none;color:inherit;box-shadow:0 1px 2px rgba(0,0,0,.04)}
a.card:hover{border-color:#2563eb;box-shadow:0 6px 18px rgba(37,99,235,.12)}
.card b{display:block;font-size:17px;margin-bottom:6px;color:#2563eb}
.card span{font-size:13px;color:#6b7280;line-height:1.6}
.flow{margin-top:36px;background:#fff;border:1px solid #e5e7eb;border-radius:12px;padding:24px 28px}
.flow h2{font-size:18px;margin:0 0 12px}
ol{margin:0;padding-left:22px;line-height:2;text-color:#374151}
code{background:#eef2ff;padding:2px 6px;border-radius:4px;font-size:13px}
</style></head>
<body><div class="wrap">
<h1>培训班结业证签发 API</h1>
<div class="sub">FastAPI + SQLite · 两个窗口成批登记 · 纸号全局唯一 · 撤批与迟报语义</div>
<div class="cards">
<a class="card" href="/docs"><b>Swagger 交互文档 /docs</b><span>在浏览器中直接展开接口、填写参数并执行完整业务演示（推荐入口）</span></a>
<a class="card" href="/redoc"><b>ReDoc 文档 /redoc</b><span>只读的结构化接口说明书</span></a>
<a class="card" href="/openapi.json"><b>OpenAPI 描述</b><span>机器可读的接口契约 JSON</span></a>
<a class="card" href="/health"><b>健康检查 /health</b><span>确认服务与 SQLite 已就绪</span></a>
</div>
<div class="flow"><h2>关键流程速览</h2><ol>
<li><code>GET /windows</code> 查看预置的 W01 第一窗口、W02 第二窗口</li>
<li><code>POST /batches</code> 窗口成批登记学员与预印纸号（冲突整批退回）</li>
<li><code>POST /papers/{paper_no}/print-report</code> 报印成 → 立即签发</li>
<li><code>POST /batches/{id}/cancel</code> 撤批：已签发保留，其余纸号作废</li>
<li><code>POST /papers/{old_paper}/print-report</code> 旧纸迟报：只记实物结果，证书仍作废</li>
<li><code>POST /batches</code> 接替窗口用新纸号为作废学员逐人办理</li>
<li><code>GET /papers/{paper_no}</code> 凭纸号核对报印情况与证书状态（重启后仍可查）</li>
<li><code>POST /verification-codes</code> 教务经学员同意后，凭已签发纸号为指定单位开核验码</li>
<li><code>POST /verification-receipts</code> 单位提交 核验码+单位编号+自编请求号 → 出具回执（仅回执号/单位编号/证书编号/签发日）</li>
<li><code>POST /verification-codes/{code}/revoke</code> 教务撤回核验码：此后不再出具新回执</li>
<li>单位按原码+原单位编号+原请求号重报 → 即使已撤回仍取回原回执、原回执号</li>
</ol></div>
</div></body></html>"""


@app.get("/", include_in_schema=False)
def landing() -> HTMLResponse:
    return HTMLResponse(LANDING_HTML)


@app.get("/health", tags=["运维"], summary="健康检查")
def health() -> dict:
    return {
        "status": "ok",
        "service": "certificate-issuance-api",
        "version": __version__,
        "db_path": str(config.db_path()),
    }


@app.get("/stats", tags=["运维"], summary="全局计数与状态概览")
def stats() -> dict:
    return services.stats()


# ---------------------------------------------------------------------------
# 窗口
# ---------------------------------------------------------------------------

@app.get("/windows", tags=["窗口"], summary="列出全部服务窗口（含批次计数）")
def list_windows() -> list[dict]:
    return services.list_windows()


@app.post("/windows", tags=["窗口"], status_code=201, summary="新建服务窗口（如接替窗口）")
def create_window(payload: WindowCreate) -> dict:
    return services.create_window(payload)


@app.post(
    "/windows/{code}/close",
    tags=["窗口"],
    summary="窗口停办：关闭窗口并撤销其所有在办批次",
)
def close_window(code: str, payload: WindowCloseRequest | None = Body(default=None)) -> dict:
    return services.close_window(code, payload.reason if payload else None)


# ---------------------------------------------------------------------------
# 批次登记与管理
# ---------------------------------------------------------------------------

@app.post(
    "/batches",
    tags=["批次登记"],
    status_code=201,
    summary="成批登记学员与预印纸号（任一冲突整批退回）",
)
def create_batch(payload: BatchCreate) -> dict:
    return services.register_batch(payload)


@app.get("/batches", tags=["批次登记"], summary="批次列表（可按窗口/状态/批次号过滤）")
def list_batches(
    window_code: str | None = Query(default=None, description="按窗口代码过滤"),
    status: str | None = Query(default=None, description="open / cancelled"),
    q: str | None = Query(default=None, description="批次号或批次 ID 模糊匹配"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict:
    return services.list_batches(window_code, status, q, limit, offset)


@app.get("/batches/{batch_id}", tags=["批次登记"], summary="批次详情（含全部条目与证书状态）")
def get_batch(batch_id: str) -> dict:
    return services.get_batch(batch_id)


@app.post(
    "/batches/{batch_id}/cancel",
    tags=["批次撤批"],
    summary="撤批：已签发证照保留有效，其余待印证书与纸号作废",
)
def cancel_batch(batch_id: str, payload: CancelRequest | None = Body(default=None)) -> dict:
    return services.cancel_batch(batch_id, payload.reason if payload else None)


@app.post(
    "/batches/{batch_id}/print-reports",
    tags=["报印成/签发"],
    summary="批次内批量报送印成（逐条返回结果，可只报部分纸号）",
)
def batch_print_reports(batch_id: str, payload: BatchPrintReportRequest) -> dict:
    return services.report_batch_print(batch_id, payload.paper_nos, payload.note)


# ---------------------------------------------------------------------------
# 纸号查询与报印成
# ---------------------------------------------------------------------------

@app.get(
    "/papers/{paper_no}",
    tags=["纸号查询"],
    summary="凭纸号直查：是否已报印成 + 证书状态（唯一索引单行查询）",
)
def get_paper(paper_no: str) -> dict:
    return services.get_paper(paper_no)


@app.get(
    "/papers/{paper_no}/events",
    tags=["纸号查询"],
    summary="按纸号查看完整入账流水（登记/报印/签发/作废/迟报）",
)
def get_paper_events(paper_no: str, limit: int = Query(default=100, ge=1, le=500)) -> dict:
    return services.get_paper_events(paper_no, limit)


@app.post(
    "/papers/{paper_no}/print-report",
    tags=["报印成/签发"],
    summary="报送某纸号印成：在办即签发；撤批后迟报仅记实物结果",
)
def print_report(paper_no: str, payload: PrintReportRequest | None = Body(default=None)) -> dict:
    return services.report_print(paper_no, payload.note if payload else None)


# ---------------------------------------------------------------------------
# 学员与流水
# ---------------------------------------------------------------------------

@app.get(
    "/students/{student_no}/certificates",
    tags=["学员"],
    summary="查询某学员名下全部证书（可核对“至多一张待印/有效”）",
)
def student_certificates(student_no: str) -> dict:
    return services.list_student_certificates(student_no)


@app.get("/ledger", tags=["审计流水"], summary="查询只追加的业务入账流水")
def ledger(
    batch_id: str | None = Query(default=None),
    paper_no: str | None = Query(default=None),
    event_type: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
) -> dict:
    return services.list_ledger(batch_id, paper_no, event_type, limit)


# ---------------------------------------------------------------------------
# 用人单位名册（教务维护）
# ---------------------------------------------------------------------------

@app.get("/employers", tags=["用人单位"], summary="用人单位名册（含开码/回执计数）")
def list_employers() -> list[dict]:
    return services.list_employers()


@app.post("/employers", tags=["用人单位"], status_code=201, summary="登记用人单位（单位编号全局唯一）")
def create_employer(payload: EmployerCreate) -> dict:
    return services.create_employer(payload)


# ---------------------------------------------------------------------------
# 核验码（教务开码 / 撤回）
# ---------------------------------------------------------------------------

@app.post(
    "/verification-codes",
    tags=["核验码（教务）"],
    status_code=201,
    summary="开核验码：经学员同意后，凭已签发纸号为指定单位开出",
)
def create_verification_code(payload: VerificationCodeCreate) -> dict:
    return services.issue_verification_code(payload)


@app.get(
    "/verification-codes",
    tags=["核验码（教务）"],
    summary="核验码列表（可按单位/状态/纸号过滤）",
)
def list_verification_codes(
    employer_code: str | None = Query(default=None, description="按单位编号过滤"),
    status: str | None = Query(default=None, description="active / revoked"),
    paper_no: str | None = Query(default=None, description="按纸号过滤"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict:
    return services.list_verification_codes(employer_code, status, paper_no, limit, offset)


@app.get(
    "/verification-codes/{code}",
    tags=["核验码（教务）"],
    summary="核验码详情（含指定单位、快照证书信息与回执出具情况）",
)
def get_verification_code(code: str) -> dict:
    return services.get_verification_code(code)


@app.post(
    "/verification-codes/{code}/revoke",
    tags=["核验码（教务）"],
    summary="撤回核验码：撤回先入账，此后不再出具新回执（已出具的仍可按原单取回）",
)
def revoke_verification_code(
    code: str, payload: VerificationCodeRevokeRequest | None = Body(default=None)
) -> dict:
    return services.revoke_verification_code(code, payload.reason if payload else None)


# ---------------------------------------------------------------------------
# 核验回执（单位提交核验 / 原单补领）
# ---------------------------------------------------------------------------

@app.post(
    "/verification-receipts",
    tags=["核验回执（单位）"],
    summary="单位核验：提交 核验码+单位编号+自编请求号 → 出具回执；原单重报取回原回执",
)
def submit_verification(payload: VerificationReceiptSubmit, response: Response) -> dict:
    result = services.submit_verification(payload)
    if result["result"] == "issued":
        response.status_code = 201
    return result


@app.get(
    "/verification-receipts",
    tags=["核验码（教务）"],
    summary="回执台账（教务审计用；单位取回执请用 POST）",
)
def list_verification_receipts(
    employer_code: str | None = Query(default=None, description="按单位编号过滤"),
    code: str | None = Query(default=None, description="按核验码过滤"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict:
    return services.list_verification_receipts(employer_code, code, limit, offset)
