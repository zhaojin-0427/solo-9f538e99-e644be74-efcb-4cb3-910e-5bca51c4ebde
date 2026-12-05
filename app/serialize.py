"""把 sqlite Row 组装成 API 响应字典。"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from . import config


def certificate_view(row: sqlite3.Row) -> dict[str, Any]:
    """单条证书/纸号的完整视图（凭纸号查询与批次明细共用）。"""
    return {
        "paper_no": row["paper_no"],
        "raw_paper_no": row["raw_paper_no"],
        "registered": True,
        "registered_at": row["created_at"],
        "window": {
            "code": row["window_code"],
            "name": row["window_name"] if "window_name" in row.keys() else None,
        },
        "batch": {
            "id": row["batch_id"],
            "batch_no": row["batch_no"] if "batch_no" in row.keys() else None,
            "status": row["batch_status"] if "batch_status" in row.keys() else None,
            "status_label": config.BATCH_STATUS_LABELS.get(
                row["batch_status"] if "batch_status" in row.keys() else "", ""
            )
            or None,
            "cancelled_at": row["batch_cancelled_at"]
            if "batch_cancelled_at" in row.keys()
            else None,
        },
        "print": {
            "reported": bool(row["print_reported"]),
            "reported_at": row["print_reported_at"],
            "report_count": row["print_report_count"],
            "last_reported_at": row["last_print_report_at"],
            "late_after_void": bool(row["late_after_void"]),
            "note": row["report_note"],
        },
        "certificate": {
            "id": row["id"],
            "certificate_no": row["cert_no"],
            "student_no": row["student_no"],
            "student_name": row["student_name"],
            "status": row["status"],
            "status_label": config.CERT_STATUS_LABELS.get(row["status"], row["status"]),
            "issued_at": row["issued_at"],
            "voided_at": row["voided_at"],
            "void_reason": row["void_reason"],
        },
    }


# 凭纸号查询使用的联表 SQL：走 certificates.paper_no 唯一索引，单行直取。
PAPER_VIEW_SQL = """
SELECT c.*,
       w.name  AS window_name,
       b.batch_no AS batch_no,
       b.status AS batch_status,
       b.cancelled_at AS batch_cancelled_at
FROM certificates c
JOIN windows  w ON w.code = c.window_code
JOIN batches b ON b.id  = c.batch_id
WHERE c.paper_no = ?
"""


def paper_not_found_view(normalized: str) -> dict[str, Any]:
    return {
        "paper_no": normalized,
        "registered": False,
        "message": "该纸号尚未登记，系统中没有任何记录",
        "print": None,
        "certificate": None,
        "batch": None,
        "window": None,
    }


def batch_view(conn: sqlite3.Connection, batch_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT b.*, w.name AS window_name
        FROM batches b JOIN windows w ON w.code = b.window_code
        WHERE b.id = ?
        """,
        (batch_id,),
    ).fetchone()
    if row is None:
        return None

    cert_rows = conn.execute(
        f"""
        SELECT c.*, w.name AS window_name,
               b.batch_no AS batch_no,
               b.status AS batch_status,
               b.cancelled_at AS batch_cancelled_at
        FROM certificates c
        JOIN windows  w ON w.code = c.window_code
        JOIN batches b ON b.id  = c.batch_id
        WHERE c.batch_id = ?
        ORDER BY c.rowid
        """,
        (batch_id,),
    ).fetchall()

    items = [certificate_view(r) for r in cert_rows]
    counts = {"pending": 0, "issued": 0, "void": 0}
    for it in items:
        counts[it["certificate"]["status"]] += 1

    return {
        "id": row["id"],
        "batch_no": row["batch_no"],
        "window_code": row["window_code"],
        "window_name": row["window_name"],
        "status": row["status"],
        "status_label": config.BATCH_STATUS_LABELS.get(row["status"], row["status"]),
        "item_count": row["item_count"],
        "note": row["note"],
        "created_at": row["created_at"],
        "cancelled_at": row["cancelled_at"],
        "cancel_reason": row["cancel_reason"],
        "status_counts": counts,
        "items": items,
    }


def window_view(row: sqlite3.Row, counts: dict[str, int] | None = None) -> dict[str, Any]:
    data = {
        "code": row["code"],
        "name": row["name"],
        "status": row["status"],
        "status_label": config.WINDOW_STATUS_LABELS.get(row["status"], row["status"]),
        "created_at": row["created_at"],
    }
    if counts is not None:
        data.update(counts)
    return data


def ledger_event_view(row: sqlite3.Row) -> dict[str, Any]:
    try:
        payload = json.loads(row["payload"]) if row["payload"] else {}
    except json.JSONDecodeError:
        payload = {"_raw": row["payload"]}
    return {
        "seq": row["seq"],
        "event_id": row["event_id"],
        "event_type": row["event_type"],
        "batch_id": row["batch_id"],
        "paper_no": row["paper_no"],
        "student_no": row["student_no"],
        "payload": payload,
        "created_at": row["created_at"],
    }


# ---------------------------------------------------------------------------
# 用人单位 / 核验码 / 核验回执
# ---------------------------------------------------------------------------

def employer_view(row: sqlite3.Row, counts: dict[str, int] | None = None) -> dict[str, Any]:
    data = {
        "code": row["code"],
        "name": row["name"],
        "status": row["status"],
        "status_label": config.EMPLOYER_STATUS_LABELS.get(row["status"], row["status"]),
        "created_at": row["created_at"],
    }
    if counts is not None:
        data.update(counts)
    return data


def receipt_body_view(row: sqlite3.Row) -> dict[str, Any]:
    """回执正文：只列回执号、单位编号、证书编号和签发日（单位拿到的回包内容）。"""
    return {
        "receipt_no": row["receipt_no"],
        "employer_code": row["employer_code"],
        "certificate_no": row["cert_no"],
        "issued_date": row["issued_date"],
    }


def receipt_admin_view(row: sqlite3.Row) -> dict[str, Any]:
    """教务侧回执视图：正文四要素 + 核验码/请求号/入账时间（用于审计核对）。"""
    return {
        **receipt_body_view(row),
        "verification_code": row["vc_code"] if "vc_code" in row.keys() else None,
        "request_no": row["request_no"],
        "created_at": row["created_at"],
    }


def verification_code_view(
    row: sqlite3.Row, receipt: sqlite3.Row | None = None
) -> dict[str, Any]:
    """核验码视图（教务侧）：含指定单位、快照证书信息与回执出具情况。"""
    return {
        "code": row["code"],
        "status": row["status"],
        "status_label": config.VERIFICATION_CODE_STATUS_LABELS.get(
            row["status"], row["status"]
        ),
        "paper_no": row["paper_no"],
        "certificate_no": row["cert_no"],
        "issued_date": row["issued_date"],
        "employer_code": row["employer_code"],
        "employer_name": row["employer_name"] if "employer_name" in row.keys() else None,
        "student_no": row["student_no"],
        "consent_note": row["consent_note"],
        "created_at": row["created_at"],
        "revoked_at": row["revoked_at"],
        "revoke_reason": row["revoke_reason"],
        "receipt": (
            {
                "receipt_no": receipt["receipt_no"],
                "request_no": receipt["request_no"],
                "created_at": receipt["created_at"],
            }
            if receipt is not None
            else None
        ),
    }
