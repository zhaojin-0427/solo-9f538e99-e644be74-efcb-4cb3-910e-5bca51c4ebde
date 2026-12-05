"""关键业务流程自测。

覆盖：
- 健康检查 / /docs / 预置两个窗口
- 两个窗口成批登记
- 纸号全局唯一（含撤批作废后）
- 学员至多一张待印/有效证；冲突整批退回且不留痕
- 批内重复检测
- 报印成即签发、重复报送幂等
- 撤批保留已签发、作废其余
- 撤批后迟报只记实物结果、证书仍作废
- 接替窗口新纸号逐人办理
- 停办窗口关闭与登记拦截
- 纸号直查、流水、学员视图
- 进程/客户端重启后持久化可查
- 并发登记同一纸号/同一学员的竞争安全
"""

from __future__ import annotations

import sqlite3
import threading

import pytest


# ---------------------------------------------------------------------------
# 基础与文档
# ---------------------------------------------------------------------------

def test_health_docs_and_seed_windows(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"

    r = client.get("/docs")
    assert r.status_code == 200
    assert "swagger" in r.text.lower()

    r = client.get("/openapi.json")
    assert r.status_code == 200
    paths = r.json()["paths"]
    for path in ("/batches", "/papers/{paper_no}", "/batches/{batch_id}/cancel",
                 "/papers/{paper_no}/print-report", "/windows/{code}/close"):
        assert path in paths

    r = client.get("/windows")
    assert r.status_code == 200
    windows = {w["code"]: w for w in r.json()}
    assert set(windows) >= {"W01", "W02"}
    assert windows["W01"]["status"] == "active"
    assert windows["W02"]["status"] == "active"


def test_root_landing(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "结业证" in r.text and "/docs" in r.text


# ---------------------------------------------------------------------------
# 登记与冲突
# ---------------------------------------------------------------------------

def _register(client, window, items, **extra):
    return client.post("/batches", json={"window_code": window, "items": items, **extra})


def test_two_windows_can_each_register_batches(client):
    r1 = _register(client, "W01", [
        {"student_no": "S1", "student_name": "张三", "paper_no": "P-0001"},
        {"student_no": "S2", "student_name": "李四", "paper_no": "P-0002"},
    ])
    assert r1.status_code == 201, r1.text
    b1 = r1.json()
    assert b1["status"] == "open" and b1["item_count"] == 2
    assert b1["status_counts"] == {"pending": 2, "issued": 0, "void": 0}

    r2 = _register(client, "W02", [
        {"student_no": "S3", "student_name": "王五", "paper_no": "P-0003"},
    ])
    assert r2.status_code == 201, r2.text
    assert r2.json()["window_code"] == "W02"

    r = client.get("/batches?limit=100")
    assert r.json()["total"] == 2

    r = client.get(f"/batches/{b1['id']}")
    assert r.status_code == 200
    assert [i["paper_no"] for i in r.json()["items"]] == ["P-0001", "P-0002"]


def test_paper_number_registered_once_never_reusable(client):
    assert _register(client, "W01", [
        {"student_no": "S1", "student_name": "张三", "paper_no": "P-DUP"},
    ]).status_code == 201

    # 换窗口、换学员、换批次号，纸号仍不可用
    r = _register(client, "W02", [
        {"student_no": "S9", "student_name": "赵六", "paper_no": "p-dup"},  # 大小写归一
    ])
    assert r.status_code == 409
    body = r.json()["error"]
    assert body["code"] == "BATCH_CONFLICT"
    codes = [d["code"] for d in body["details"]]
    assert "PAPER_ALREADY_REGISTERED" in codes

    # 整批退回：冲突批次没有落库（只有第一批）
    assert client.get("/batches").json()["total"] == 1


def test_student_at_most_one_active_cert_conflict_rejects_whole_batch(client):
    r = _register(client, "W01", [
        {"student_no": "S1", "student_name": "张三", "paper_no": "P-A"},
    ])
    assert r.status_code == 201
    first_batch = r.json()["id"]

    # 第二批里同时包含：冲突学员 S1（新纸）+ 完全干净的 S2
    # 期望整批 409，且干净条目也不得写入
    r = _register(client, "W02", [
        {"student_no": "S1", "student_name": "张三", "paper_no": "P-B"},
        {"student_no": "S2", "student_name": "李四", "paper_no": "P-CLEAN"},
    ])
    assert r.status_code == 409
    codes = [d["code"] for d in r.json()["error"]["details"]]
    assert "STUDENT_HAS_ACTIVE_CERT" in codes

    # 只有第一批存在；P-CLEAN 未登记
    assert client.get("/batches").json()["total"] == 1
    q = client.get("/papers/P-CLEAN").json()
    assert q["registered"] is False
    # S1 仍只有原来那张待印证
    s = client.get("/students/S1/certificates").json()
    assert s["total"] == 1 and s["active_count"] == 1
    assert s["certificates"][0]["paper_no"] == "P-A"


def test_duplicate_student_and_paper_within_same_batch_rejected(client):
    r = _register(client, "W01", [
        {"student_no": "S1", "student_name": "张三", "paper_no": "P-X"},
        {"student_no": "S1", "student_name": "张三", "paper_no": "P-Y"},
    ])
    assert r.status_code == 409
    codes = [d["code"] for d in r.json()["error"]["details"]]
    assert "STUDENT_DUPLICATE_IN_BATCH" in codes
    assert client.get("/batches").json()["total"] == 0

    r = _register(client, "W01", [
        {"student_no": "S1", "student_name": "张三", "paper_no": "P-Z"},
        {"student_no": "S2", "student_name": "李四", "paper_no": "P-Z"},
    ])
    assert r.status_code == 409
    codes = [d["code"] for d in r.json()["error"]["details"]]
    assert "PAPER_DUPLICATE_IN_BATCH" in codes
    assert client.get("/batches").json()["total"] == 0


def test_unknown_window_and_closed_window(client):
    r = _register(client, "W99", [
        {"student_no": "S1", "student_name": "张三", "paper_no": "P-1"},
    ])
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "WINDOW_NOT_FOUND"

    r = client.post("/windows", json={"code": "W03", "name": "接替窗口"})
    assert r.status_code == 201
    r = client.post("/windows/W03/close", json={"reason": "测试停办"})
    assert r.status_code == 200
    assert r.json()["window"]["status"] == "closed"

    r = _register(client, "W03", [
        {"student_no": "S1", "student_name": "张三", "paper_no": "P-9"},
    ])
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "WINDOW_CLOSED"


def test_create_window_duplicate_code(client):
    assert client.post("/windows", json={"code": "W04", "name": "窗口四"}).status_code == 201
    r = client.post("/windows", json={"code": "w04", "name": "重复"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "WINDOW_EXISTS"


def test_invalid_payload_422(client):
    r = client.post("/batches", json={"window_code": "W01", "items": []})
    assert r.status_code == 422
    r = client.post("/batches", json={"window_code": "W01", "items": [
        {"student_no": "", "student_name": "张三", "paper_no": "P1"}]})
    assert r.status_code == 422
    # 含 URL 路径分隔符的纸号会被拒绝，保证 /papers/{paper_no} 可直查
    r = client.post("/batches", json={"window_code": "W01", "items": [
        {"student_no": "S1", "student_name": "张三", "paper_no": "P/A-1"}]})
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# 报印成 / 签发
# ---------------------------------------------------------------------------

def test_print_report_issues_certificate(client):
    b = _register(client, "W01", [
        {"student_no": "S1", "student_name": "张三", "paper_no": "P-ISSUE"},
    ]).json()

    r = client.post("/papers/P-ISSUE/print-report", json={"note": "出证"})
    assert r.status_code == 200
    body = r.json()
    assert body["report_outcome"] == "issued"
    cert = body["certificate"]
    assert cert["status"] == "issued"
    assert cert["status_label"] == "有效（已签发）"
    assert cert["certificate_no"] and cert["certificate_no"].startswith("CERT-")
    assert cert["issued_at"]

    q = client.get("/papers/P-ISSUE").json()
    assert q["print"]["reported"] is True
    assert q["print"]["reported_at"] is not None
    assert q["print"]["report_count"] == 1
    assert q["certificate"]["certificate_no"] == cert["certificate_no"]

    # 批次计数同步
    detail = client.get(f"/batches/{b['id']}").json()
    assert detail["status_counts"]["issued"] == 1


def test_duplicate_print_report_is_idempotent(client):
    _register(client, "W01", [
        {"student_no": "S1", "student_name": "张三", "paper_no": "P-DUP-PRINT"},
    ])
    first = client.post("/papers/P-DUP-PRINT/print-report").json()
    second = client.post("/papers/P-DUP-PRINT/print-report").json()
    assert second["report_outcome"] == "already_issued"
    assert second["certificate"]["certificate_no"] == first["certificate"]["certificate_no"]
    q = client.get("/papers/P-DUP-PRINT").json()
    assert q["print"]["report_count"] == 2
    assert q["certificate"]["status"] == "issued"


def test_print_report_unknown_paper_404(client):
    r = client.post("/papers/P-NOPE/print-report")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "PAPER_NOT_REGISTERED"


def test_batch_print_reports_partial_results(client):
    b = _register(client, "W01", [
        {"student_no": "S1", "student_name": "张三", "paper_no": "P-B1"},
        {"student_no": "S2", "student_name": "李四", "paper_no": "P-B2"},
    ]).json()
    r = client.post(f"/batches/{b['id']}/print-reports",
                   json={"paper_nos": ["P-B1", "P-MISSING"]})
    assert r.status_code == 200
    body = r.json()
    assert body["succeeded"] == 1 and body["failed"] == 1
    assert body["results"][0]["ok"] is True
    assert body["results"][0]["report_outcome"] == "issued"
    assert body["results"][1]["ok"] is False and body["results"][1]["code"] == "PAPER_NOT_REGISTERED"
    # P-B2 仍待印
    assert client.get("/papers/P-B2").json()["certificate"]["status"] == "pending"


# ---------------------------------------------------------------------------
# 撤批 + 迟报 + 接替窗口（核心剧本）
# ---------------------------------------------------------------------------

def test_cancel_keeps_issued_voids_pending_and_late_report_only_records_physical(client):
    b = _register(client, "W01", [
        {"student_no": "S1", "student_name": "张三", "paper_no": "P-KEEP"},   # 已签发
        {"student_no": "S2", "student_name": "李四", "paper_no": "P-VOID1"},  # 待印
        {"student_no": "S3", "student_name": "王五", "paper_no": "P-VOID2"},  # 待印
    ]).json()

    issued = client.post("/papers/P-KEEP/print-report").json()
    cert_no = issued["certificate"]["certificate_no"]

    # 撤批先入账
    r = client.post(f"/batches/{b['id']}/cancel", json={"reason": "第一窗口停办"})
    assert r.status_code == 200
    cancelled = r.json()
    assert cancelled["status"] == "cancelled"
    assert cancelled["cancel_result"]["voided_count"] == 2
    assert cancelled["cancel_result"]["retained_issued_count"] == 1
    assert cancelled["cancelled_at"] and cancelled["cancel_reason"] == "第一窗口停办"

    # 已签发证照原样可用
    keep = client.get("/papers/P-KEEP").json()
    assert keep["certificate"]["status"] == "issued"
    assert keep["certificate"]["certificate_no"] == cert_no
    assert keep["batch"]["status"] == "cancelled"

    # 撤批幂等
    r2 = client.post(f"/batches/{b['id']}/cancel", json={"reason": "再次撤批"})
    assert r2.status_code == 200
    assert r2.json()["cancel_result"]["already_cancelled"] is True

    # 旧纸迟报印成：只记实物结果
    for p in ("P-VOID1", "P-VOID2"):
        late = client.post(f"/papers/{p}/print-report", json={"note": "迟报"}).json()
        assert late["report_outcome"] == "physical_recorded_only"
        q = client.get(f"/papers/{p}").json()
        assert q["print"]["reported"] is True
        assert q["print"]["report_count"] == 1
        assert q["print"]["late_after_void"] is True
        assert q["certificate"]["status"] == "void"
        assert q["certificate"]["certificate_no"] is None
        assert q["certificate"]["issued_at"] is None
        assert q["certificate"]["voided_at"] is not None

        events = client.get(f"/papers/{p}/events").json()["events"]
        types = [e["event_type"] for e in events]
        assert "batch_registered" in types
        assert "certificate_voided" in types
        assert "print_reported_late" in types
        late_ev = next(e for e in events if e["event_type"] == "print_reported_late")
        assert late_ev["payload"]["applied"] is False

    # 撤批流水存在且排在迟报之前（seq 顺序）
    ledger = client.get(f"/ledger?batch_id={b['id']}").json()["events"]
    types_desc = [e["event_type"] for e in ledger]  # 按 seq DESC
    assert types_desc[0] == "print_reported_late" or "print_reported_late" in types_desc
    seqs = sorted(e["seq"] for e in ledger if e["event_type"] == "batch_cancelled")
    late_seqs = [e["seq"] for e in ledger if e["event_type"] == "print_reported_late"]
    assert seqs[0] < min(late_seqs)


def test_successor_window_re_registers_voided_student_with_new_paper(client):
    # 旧窗口：李四的证待印 → 撤批作废（含迟报）
    b_old = _register(client, "W01", [
        {"student_no": "S2", "student_name": "李四", "paper_no": "P-OLD-LI"},
    ]).json()
    client.post(f"/batches/{b_old['id']}/cancel", json={"reason": "W01 停办"})
    late = client.post("/papers/P-OLD-LI/print-report").json()
    assert late["report_outcome"] == "physical_recorded_only"

    # 作废纸号本身不可再用
    r = _register(client, "W02", [
        {"student_no": "S2", "student_name": "李四", "paper_no": "P-OLD-LI"},
    ])
    assert r.status_code == 409
    assert "PAPER_ALREADY_REGISTERED" in [d["code"] for d in r.json()["error"]["details"]]

    # 接替窗口用新纸号逐人办理
    r = _register(client, "W02", [
        {"student_no": "S2", "student_name": "李四", "paper_no": "P-NEW-LI"},
    ])
    assert r.status_code == 201, r.text
    b_new = r.json()
    assert b_new["window_code"] == "W02" and b_new["status"] == "open"

    issued = client.post("/papers/P-NEW-LI/print-report").json()
    assert issued["report_outcome"] == "issued"
    assert issued["certificate"]["status"] == "issued"

    # 学员维度：旧 void + 新 issued，active_count=1
    s = client.get("/students/S2/certificates").json()
    assert s["total"] == 2 and s["active_count"] == 1
    assert s["active"][0]["paper_no"] == "P-NEW-LI"

    # 旧纸查询仍可查且保持作废+迟报实物
    old = client.get("/papers/P-OLD-LI").json()
    assert old["certificate"]["status"] == "void"
    assert old["print"]["reported"] is True


def test_issued_student_blocks_successor_re_registration(client):
    b = _register(client, "W01", [
        {"student_no": "S1", "student_name": "张三", "paper_no": "P-ZHANG"},
    ]).json()
    client.post("/papers/P-ZHANG/print-report")
    client.post(f"/batches/{b['id']}/cancel", json={"reason": "停办"})

    # 张三的证已签发并保留 → 接替窗口不能再办
    r = _register(client, "W02", [
        {"student_no": "S1", "student_name": "张三", "paper_no": "P-ZHANG-NEW"},
    ])
    assert r.status_code == 409
    codes = [d["code"] for d in r.json()["error"]["details"]]
    assert "STUDENT_HAS_ACTIVE_CERT" in codes


def test_window_close_cancels_all_open_batches(client):
    client.post("/windows", json={"code": "W05", "name": "临时窗口"})
    b1 = _register(client, "W05", [
        {"student_no": "S1", "student_name": "张三", "paper_no": "P-W5-1"},
    ]).json()
    b2 = _register(client, "W05", [
        {"student_no": "S2", "student_name": "李四", "paper_no": "P-W5-2"},
        {"student_no": "S3", "student_name": "王五", "paper_no": "P-W5-3"},
    ]).json()
    # b1 中一张先签发
    client.post("/papers/P-W5-1/print-report")

    r = client.post("/windows/W05/close", json={"reason": "窗口撤销"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["cancelled_batch_count"] == 2
    statuses = {b["id"]: b["status"] for b in body["cancelled_batches"]}
    assert statuses[b1["id"]] == "cancelled" and statuses[b2["id"]] == "cancelled"

    assert client.get("/papers/P-W5-1").json()["certificate"]["status"] == "issued"
    assert client.get("/papers/P-W5-2").json()["certificate"]["status"] == "void"
    assert client.get("/papers/P-W5-3").json()["certificate"]["status"] == "void"

    # 重复关闭幂等
    r2 = client.post("/windows/W05/close")
    assert r2.status_code == 200 and r2.json()["already_closed"] is True


def test_paper_query_does_not_require_batch_roster_and_unknown(client):
    _register(client, "W01", [
        {"student_no": "S1", "student_name": "张三", "paper_no": "P-DIRECT"},
    ])
    q = client.get("/papers/P-DIRECT").json()
    assert q["registered"] is True
    assert q["batch"]["status"] == "open"
    # 直接包含学员与证书状态，无需先取批次名单
    assert q["certificate"]["student_no"] == "S1"
    assert q["certificate"]["status"] == "pending"

    # 查询侧同样做大小写/空格归一
    q2 = client.get("/papers/p-direct").json()
    assert q2["registered"] is True and q2["paper_no"] == "P-DIRECT"

    missing = client.get("/papers/P-NO-SUCH").json()
    assert missing["registered"] is False


# ---------------------------------------------------------------------------
# 重启持久化
# ---------------------------------------------------------------------------

def test_data_survives_client_restart(tmp_path, monkeypatch):
    db_path = tmp_path / "restart.db"
    monkeypatch.setenv("CERT_DB_PATH", str(db_path))

    from fastapi.testclient import TestClient

    from app import db
    from app.main import app

    db.init_db()
    with TestClient(app) as c1:
        b = c1.post("/batches", json={"window_code": "W01", "items": [
            {"student_no": "S1", "student_name": "张三", "paper_no": "P-RESTART"},
        ]}).json()
        c1.post("/papers/P-RESTART/print-report")
        c1.post(f"/batches/{b['id']}/cancel")
        c1.post("/papers/P-RESTART/print-report")  # 重复报送（已签发→幂等）

    # 模拟进程重启：全新 TestClient（等价新进程启动 uvicorn），同一 DB 文件
    with TestClient(app) as c2:
        r = c2.get("/health")
        assert r.status_code == 200 and str(db_path) in r.json()["db_path"]
        q = c2.get("/papers/P-RESTART").json()
        # 该纸号在撤批前已签发，撤批保留有效；重复报送不改变状态
        assert q["certificate"]["status"] == "issued"
        assert q["print"]["reported"] is True
        assert q["print"]["report_count"] == 2
        assert c2.get("/batches").json()["total"] == 1

    # 再走“撤批后迟报”的持久化形态：新建一条待印批次→撤批→迟报，重启后核对
    with TestClient(app) as c3:
        b2 = c3.post("/batches", json={"window_code": "W02", "items": [
            {"student_no": "S2", "student_name": "李四", "paper_no": "P-RESTART-VOID"},
        ]}).json()
        c3.post(f"/batches/{b2['id']}/cancel", json={"reason": "重启前撤批"})
        c3.post("/papers/P-RESTART-VOID/print-report")

    with TestClient(app) as c4:
        q = c4.get("/papers/P-RESTART-VOID").json()
        assert q["certificate"]["status"] == "void"
        assert q["print"]["reported"] is True
        assert q["print"]["late_after_void"] is True
        events = c4.get("/papers/P-RESTART-VOID/events").json()["events"]
        assert any(e["event_type"] == "print_reported_late" for e in events)

    # 直接用 sqlite3 打开文件核对持久化
    conn = sqlite3.connect(str(db_path))
    try:
        n = conn.execute("SELECT COUNT(*) FROM certificates").fetchone()[0]
        assert n == 2
        row = conn.execute(
            "SELECT status, print_reported, late_after_void FROM certificates "
            "WHERE paper_no='P-RESTART-VOID'"
        ).fetchone()
        assert row == ("void", 1, 1)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 并发竞争
# ---------------------------------------------------------------------------

def test_concurrent_same_paper_only_one_registration(api, db_file):
    from app.schemas import BatchCreate

    barrier = threading.Barrier(8)
    outcomes: list[int] = []
    lock = threading.Lock()

    def worker(i: int):
        barrier.wait()
        payload = BatchCreate(window_code="W01", items=[
            {"student_no": f"S{i}", "student_name": f"学员{i}", "paper_no": "P-RACE"},
        ])
        try:
            api.register_batch(payload)
            with lock:
                outcomes.append(1)
        except Exception as exc:  # noqa: BLE001
            with lock:
                outcomes.append(0 if getattr(exc, "code", "") in
                                 ("PAPER_ALREADY_REGISTERED", "BATCH_CONFLICT",
                                  "WINDOW_CLOSED") else -1)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert outcomes.count(1) == 1, outcomes
    assert all(o in (0, 1) for o in outcomes), outcomes

    conn = sqlite3.connect(str(db_file))
    try:
        assert conn.execute("SELECT COUNT(*) FROM certificates WHERE paper_no='P-RACE'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 1
    finally:
        conn.close()


def test_concurrent_same_student_different_papers_only_one_active(api, db_file):
    from app.schemas import BatchCreate

    barrier = threading.Barrier(6)
    successes: list[str] = []
    lock = threading.Lock()

    def worker(i: int):
        barrier.wait()
        payload = BatchCreate(window_code="W02", items=[
            {"student_no": "S-RACE-STU", "student_name": "竞争学员", "paper_no": f"P-RACE-S{i}"},
        ])
        try:
            view = api.register_batch(payload)
            with lock:
                successes.append(view["batch_no"])
        except Exception:
            pass

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert len(successes) == 1, successes
    conn = sqlite3.connect(str(db_file))
    try:
        # 只有一条该学员的 pending/issued 记录
        n = conn.execute(
            "SELECT COUNT(*) FROM certificates WHERE student_no='S-RACE-STU' "
            "AND status IN ('pending','issued')"
        ).fetchone()[0]
        assert n == 1
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 统计与流水
# ---------------------------------------------------------------------------

def test_stats_and_ledger(client):
    b = _register(client, "W01", [
        {"student_no": "S1", "student_name": "张三", "paper_no": "P-ST"},
        {"student_no": "S2", "student_name": "李四", "paper_no": "P-ST2"},
    ]).json()
    client.post("/papers/P-ST/print-report")
    client.post(f"/batches/{b['id']}/cancel")
    client.post("/papers/P-ST2/print-report")  # 迟报

    s = client.get("/stats").json()
    assert s["batches_total"] == 1
    assert s["batches_cancelled"] == 1
    assert s["certificates_issued"] == 1
    assert s["certificates_void"] == 1
    assert s["late_reports_after_void"] == 1
    assert s["ledger_events"] >= 5

    led = client.get("/ledger?event_type=print_reported_late").json()
    assert led["total"] == 1
    assert led["events"][0]["paper_no"] == "P-ST2"
