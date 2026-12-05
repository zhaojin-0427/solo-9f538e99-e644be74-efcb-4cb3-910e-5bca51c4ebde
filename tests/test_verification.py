"""结业核验（核验码 / 核验回执）关键流程自测。

覆盖：
- 用人单位名册（预置 + 新建 + 编号唯一）
- 开核验码前置校验：纸号已登记、证书已签发、单位在册、学员同意凭据非空
- 单位核验出具回执：正文仅 回执号/单位编号/证书编号/签发日
- 每码最多一份回执（含并发：不同请求号抢同一码恰有一笔入账）
- 撤回先入账：先撤回再核验一律不再出具
- 出具后撤回：原码+原单位编号+原请求号重报仍取回原回执、原回执号
- 换单位 / 换请求号都取不到已出具的回执
- 断线后撤回 + 原库重启重报仍可取回（持久化）
- 开新码再办：同一纸号可再开新码、出具新回执
"""

from __future__ import annotations

import sqlite3
import threading

import pytest


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------

def _register_and_issue(client, paper_no: str, student_no: str = "S-VC-1") -> str:
    """登记并签发一张纸，返回证书编号。"""
    r = client.post("/batches", json={
        "window_code": "W01",
        "items": [{"student_no": student_no, "student_name": "张三", "paper_no": paper_no}],
    })
    assert r.status_code == 201, r.text
    r = client.post(f"/papers/{paper_no}/print-report")
    assert r.status_code == 200 and r.json()["report_outcome"] == "issued"
    return r.json()["certificate"]["certificate_no"]


def _issue_code(client, paper_no: str, employer: str = "E001",
                consent: str = "学员张三 2026-12-05 书面同意") -> dict:
    r = client.post("/verification-codes", json={
        "paper_no": paper_no, "employer_code": employer, "consent_note": consent,
    })
    assert r.status_code == 201, r.text
    return r.json()


def _submit(client, code: str, employer: str = "E001", request_no: str = "REQ-1"):
    return client.post("/verification-receipts", json={
        "code": code, "employer_code": employer, "request_no": request_no,
    })


# ---------------------------------------------------------------------------
# 名册与开码前置校验
# ---------------------------------------------------------------------------

def test_employer_registry_seed_create_and_unique(client):
    r = client.get("/employers")
    assert r.status_code == 200
    employers = {e["code"]: e for e in r.json()}
    assert {"E001", "E002"} <= set(employers)

    r = client.post("/employers", json={"code": "e100", "name": "某科技有限公司"})
    assert r.status_code == 201
    assert r.json()["code"] == "E100"  # 规范化大写

    r = client.post("/employers", json={"code": "E100", "name": "重复登记"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "EMPLOYER_EXISTS"


def test_issue_code_requires_issued_cert_and_known_employer_and_consent(client):
    # 纸号未登记
    r = client.post("/verification-codes", json={
        "paper_no": "P-NOPE", "employer_code": "E001", "consent_note": "已同意",
    })
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "PAPER_NOT_REGISTERED"

    # 证书仍待印（未签发）
    client.post("/batches", json={
        "window_code": "W01",
        "items": [{"student_no": "S-PEND", "student_name": "李四", "paper_no": "P-PENDING"}],
    })
    r = client.post("/verification-codes", json={
        "paper_no": "P-PENDING", "employer_code": "E001", "consent_note": "已同意",
    })
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "CERT_NOT_ISSUED"

    # 证书已作废：撤批后同样不可开码
    b = client.post("/batches", json={
        "window_code": "W01",
        "items": [{"student_no": "S-VOID", "student_name": "王五", "paper_no": "P-VOIDED"}],
    }).json()
    client.post(f"/batches/{b['id']}/cancel")
    r = client.post("/verification-codes", json={
        "paper_no": "P-VOIDED", "employer_code": "E001", "consent_note": "已同意",
    })
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "CERT_NOT_ISSUED"

    # 单位不在名册
    _register_and_issue(client, "P-ISSUED-1")
    r = client.post("/verification-codes", json={
        "paper_no": "P-ISSUED-1", "employer_code": "E999", "consent_note": "已同意",
    })
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "EMPLOYER_NOT_FOUND"

    # 缺学员同意凭据 → 422
    r = client.post("/verification-codes", json={
        "paper_no": "P-ISSUED-1", "employer_code": "E001",
    })
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# 出具回执与回执正文
# ---------------------------------------------------------------------------

def test_verify_issues_receipt_with_exact_four_fields(client):
    cert_no = _register_and_issue(client, "P-VC-OK")
    vc = _issue_code(client, "P-VC-OK")
    assert vc["status"] == "active"
    assert vc["certificate_no"] == cert_no
    assert vc["employer_code"] == "E001"
    assert vc["receipt"] is None

    r = _submit(client, vc["code"], "E001", "REQ-0001")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["result"] == "issued"
    receipt = body["receipt"]
    # 回执只列：回执号、单位编号、证书编号、签发日
    assert set(receipt.keys()) == {"receipt_no", "employer_code",
                                   "certificate_no", "issued_date"}
    assert receipt["receipt_no"].startswith("RCP-")
    assert receipt["employer_code"] == "E001"
    assert receipt["certificate_no"] == cert_no
    paper = client.get("/papers/P-VC-OK").json()
    assert receipt["issued_date"] == paper["certificate"]["issued_at"][:10]

    # 码详情里可见回执已出具
    detail = client.get(f"/verification-codes/{vc['code']}").json()
    assert detail["receipt"]["receipt_no"] == receipt["receipt_no"]


def test_resubmit_original_triple_returns_original_receipt_before_revoke(client):
    _register_and_issue(client, "P-VC-IDEM")
    vc = _issue_code(client, "P-VC-IDEM")

    first = _submit(client, vc["code"], "E001", "REQ-77").json()
    assert first["result"] == "issued"

    # 撤回前原单重报：返回原回执、原回执号，不重复出具
    again = _submit(client, vc["code"], "E001", "REQ-77")
    assert again.status_code == 200
    assert again.json()["result"] == "existing"
    assert again.json()["receipt"] == first["receipt"]

    admin = client.get(f"/verification-receipts?code={vc['code']}").json()
    assert admin["total"] == 1


def test_wrong_employer_or_request_no_cannot_get_receipt(client):
    _register_and_issue(client, "P-VC-SEC")
    vc = _issue_code(client, "P-VC-SEC", "E001")
    _submit(client, vc["code"], "E001", "REQ-1")

    # 换单位：取不到（403）
    r = _submit(client, vc["code"], "E002", "REQ-1")
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "EMPLOYER_MISMATCH"

    # 换请求号：取不到（409）
    r = _submit(client, vc["code"], "E001", "REQ-2")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "REQUEST_NO_MISMATCH"

    # 两种失败都不产生新回执
    admin = client.get(f"/verification-receipts?code={vc['code']}").json()
    assert admin["total"] == 1

    # 未知核验码
    r = _submit(client, "VC-NOPE", "E001", "REQ-1")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "VERIFICATION_CODE_NOT_FOUND"


# ---------------------------------------------------------------------------
# 撤回语义
# ---------------------------------------------------------------------------

def test_revoke_first_stops_issuance(client):
    _register_and_issue(client, "P-VC-REV1")
    vc = _issue_code(client, "P-VC-REV1")

    r = client.post(f"/verification-codes/{vc['code']}/revoke",
                    json={"reason": "学员撤回授权"})
    assert r.status_code == 200
    assert r.json()["status"] == "revoked"
    assert r.json()["revoke_result"]["receipt_already_issued"] is False

    # 撤回先入账：此后核验一律不再出具
    r = _submit(client, vc["code"], "E001", "REQ-1")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "CODE_REVOKED"

    admin = client.get(f"/verification-receipts?code={vc['code']}").json()
    assert admin["total"] == 0

    # 撤回幂等
    r = client.post(f"/verification-codes/{vc['code']}/revoke",
                    json={"reason": "再次撤回"})
    assert r.status_code == 200
    assert r.json()["revoke_result"]["already_revoked"] is True


def test_receipt_issued_then_revoked_original_triple_still_works(client):
    _register_and_issue(client, "P-VC-REV2")
    vc = _issue_code(client, "P-VC-REV2")
    first = _submit(client, vc["code"], "E001", "REQ-9").json()
    receipt_no = first["receipt"]["receipt_no"]

    r = client.post(f"/verification-codes/{vc['code']}/revoke",
                    json={"reason": "教务撤回（演示）"})
    assert r.status_code == 200
    assert r.json()["revoke_result"]["receipt_already_issued"] is True
    assert r.json()["revoke_result"]["receipt_no"] == receipt_no

    # 撤回后：原码+原单位编号+原请求号重报 → 仍取回原回执、原回执号
    r = _submit(client, vc["code"], "E001", "REQ-9")
    assert r.status_code == 200
    assert r.json()["result"] == "existing"
    assert r.json()["receipt"]["receipt_no"] == receipt_no

    # 撤回后：换请求号取不到（不是 CODE_REVOKED，而是 REQUEST_NO_MISMATCH）
    r = _submit(client, vc["code"], "E001", "REQ-10")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "REQUEST_NO_MISMATCH"

    # 台账仍只有一份回执
    admin = client.get(f"/verification-receipts?code={vc['code']}").json()
    assert admin["total"] == 1


def test_new_code_after_revoke_can_verify_again(client):
    """开新码再办：同一纸号撤回后可再开新码，单位用新码核验出具新回执。"""
    cert_no = _register_and_issue(client, "P-VC-NEW")
    vc1 = _issue_code(client, "P-VC-NEW")
    client.post(f"/verification-codes/{vc1['code']}/revoke")

    vc2 = _issue_code(client, "P-VC-NEW", consent="学员再次书面同意（补开新码）")
    assert vc2["code"] != vc1["code"]
    r = _submit(client, vc2["code"], "E001", "REQ-NEW-1")
    assert r.status_code == 201
    assert r.json()["receipt"]["certificate_no"] == cert_no

    # 同一纸号可存在多份回执（每码一份）
    admin = client.get("/verification-receipts?employer_code=E001").json()
    assert admin["total"] == 1  # 只有新码出具过


# ---------------------------------------------------------------------------
# 并发：每码最多一份回执
# ---------------------------------------------------------------------------

def test_concurrent_same_code_different_requests_exactly_one_receipt(api, db_file, client):
    _register_and_issue(client, "P-VC-RACE")
    vc = _issue_code(client, "P-VC-RACE")

    from app.schemas import VerificationReceiptSubmit

    barrier = threading.Barrier(8)
    outcomes: list[tuple[str, str]] = []
    lock = threading.Lock()

    def worker(i: int):
        barrier.wait()
        payload = VerificationReceiptSubmit(
            code=vc["code"], employer_code="E001", request_no=f"REQ-RACE-{i}"
        )
        try:
            res = api.submit_verification(payload)
            with lock:
                outcomes.append((res["result"], res["receipt"]["receipt_no"]))
        except Exception as exc:  # noqa: BLE001
            with lock:
                outcomes.append(("error", getattr(exc, "code", "?")))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    issued = [o for o in outcomes if o[0] == "issued"]
    errors = [o for o in outcomes if o[0] == "error"]
    assert len(issued) == 1, outcomes                      # 恰有一笔出具
    assert len(errors) == 7, outcomes
    assert all(code == "REQUEST_NO_MISMATCH" for _, code in errors), outcomes

    conn = sqlite3.connect(str(db_file))
    try:
        n = conn.execute("SELECT COUNT(*) FROM verification_receipts").fetchone()[0]
        assert n == 1
    finally:
        conn.close()


def test_concurrent_same_request_all_get_same_receipt(api, db_file, client):
    _register_and_issue(client, "P-VC-RACE2")
    vc = _issue_code(client, "P-VC-RACE2")

    from app.schemas import VerificationReceiptSubmit

    barrier = threading.Barrier(6)
    receipts: list[str] = []
    lock = threading.Lock()

    def worker():
        barrier.wait()
        payload = VerificationReceiptSubmit(
            code=vc["code"], employer_code="E001", request_no="REQ-SAME"
        )
        res = api.submit_verification(payload)
        with lock:
            receipts.append(res["receipt"]["receipt_no"])

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert len(receipts) == 6
    assert len(set(receipts)) == 1  # 同一回执号，未重复出具

    conn = sqlite3.connect(str(db_file))
    try:
        n = conn.execute("SELECT COUNT(*) FROM verification_receipts").fetchone()[0]
        assert n == 1
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 断线 + 撤回 + 原库重启重报（持久化）
# ---------------------------------------------------------------------------

def test_receipt_survives_disconnect_revoke_and_restart(tmp_path, monkeypatch):
    db_path = tmp_path / "vc-restart.db"
    monkeypatch.setenv("CERT_DB_PATH", str(db_path))

    from fastapi.testclient import TestClient

    from app import db
    from app.main import app

    db.init_db()
    with TestClient(app) as c1:
        c1.post("/batches", json={
            "window_code": "W01",
            "items": [{"student_no": "S-RST", "student_name": "张三", "paper_no": "P-VC-RST"}],
        })
        c1.post("/papers/P-VC-RST/print-report")
        vc = c1.post("/verification-codes", json={
            "paper_no": "P-VC-RST", "employer_code": "E001",
            "consent_note": "学员书面同意",
        }).json()

        # 单位核验：回执入账（模拟回包未送达——单位随后按原单重报）
        r = c1.post("/verification-receipts", json={
            "code": vc["code"], "employer_code": "E001", "request_no": "REQ-RST-1",
        })
        assert r.status_code == 201
        receipt_no = r.json()["receipt"]["receipt_no"]

        # 随后教务撤回该码
        rv = c1.post(f"/verification-codes/{vc['code']}/revoke",
                     json={"reason": "学员撤回授权"})
        assert rv.status_code == 200

    # 进程重启（同一 SQLite 文件，等价 docker compose restart 用原卷）
    with TestClient(app) as c2:
        # 原码+原单位编号+原请求号重报 → 仍取回原回执、原回执号
        r = c2.post("/verification-receipts", json={
            "code": vc["code"], "employer_code": "E001", "request_no": "REQ-RST-1",
        })
        assert r.status_code == 200
        assert r.json()["result"] == "existing"
        assert r.json()["receipt"]["receipt_no"] == receipt_no

        # 换请求号取不到
        r = c2.post("/verification-receipts", json={
            "code": vc["code"], "employer_code": "E001", "request_no": "REQ-RST-2",
        })
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "REQUEST_NO_MISMATCH"

        # 换单位取不到
        r = c2.post("/verification-receipts", json={
            "code": vc["code"], "employer_code": "E002", "request_no": "REQ-RST-1",
        })
        assert r.status_code == 403

    # 直接核对库文件：回执只有一份，码已撤回
    conn = sqlite3.connect(str(db_path))
    try:
        assert conn.execute("SELECT COUNT(*) FROM verification_receipts").fetchone()[0] == 1
        row = conn.execute(
            "SELECT status FROM verification_codes WHERE code = ?", (vc["code"],)
        ).fetchone()
        assert row == ("revoked",)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 台账 / 流水 / 统计
# ---------------------------------------------------------------------------

def test_code_list_ledger_and_stats(client):
    cert_no = _register_and_issue(client, "P-VC-LED")
    vc = _issue_code(client, "P-VC-LED")
    _submit(client, vc["code"], "E001", "REQ-L-1")
    client.post(f"/verification-codes/{vc['code']}/revoke", json={"reason": "演示"})

    lst = client.get("/verification-codes?employer_code=E001&status=revoked").json()
    assert lst["total"] == 1
    item = lst["items"][0]
    assert item["code"] == vc["code"]
    assert item["receipt"]["receipt_no"].startswith("RCP-")

    # 流水：开码 → 出回执 → 撤回，顺序可查
    events = client.get("/ledger?paper_no=P-VC-LED").json()["events"]
    types = [e["event_type"] for e in events]
    assert "verification_code_issued" in types
    assert "verification_receipt_issued" in types
    assert "verification_code_revoked" in types
    seq_of = {}
    for e in client.get("/ledger?paper_no=P-VC-LED&limit=100").json()["events"]:
        seq_of.setdefault(e["event_type"], e["seq"])
    assert seq_of["verification_code_issued"] < seq_of["verification_receipt_issued"]
    assert seq_of["verification_receipt_issued"] < seq_of["verification_code_revoked"]

    s = client.get("/stats").json()
    assert s["verification_codes_total"] == 1
    assert s["verification_codes_revoked"] == 1
    assert s["verification_receipts_total"] == 1
    assert s["employers_total"] >= 2
