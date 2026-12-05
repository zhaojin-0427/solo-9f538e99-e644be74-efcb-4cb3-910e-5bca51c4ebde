"""核心业务逻辑：批次登记、报印成签发、撤批、纸号查询、窗口管理。

所有写操作都在 ``db.write_transaction()`` 的 ``BEGIN IMMEDIATE`` 事务内完成，
保证“整批冲突全退”“撤批先入账”“迟报只记实物”等规则在并发与重启下成立。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from . import config, db, serialize, timeutil
from .errors import ConflictError, ForbiddenError, NotFoundError
from .schemas import (
    BatchCreate,
    EmployerCreate,
    VerificationCodeCreate,
    VerificationReceiptSubmit,
    WindowCreate,
)


# ---------------------------------------------------------------------------
# 规范化与小工具
# ---------------------------------------------------------------------------

def norm_paper_no(raw: str) -> str:
    """纸号规范化：去首尾空白、统一大写（预印号通常为字母数字组合）。"""
    return raw.strip().upper()


def norm_window_code(raw: str) -> str:
    return raw.strip().upper()


def norm_employer_code(raw: str) -> str:
    """单位编号规范化：去首尾空白、统一大写（与窗口代码同规则）。"""
    return raw.strip().upper()


def norm_verification_code(raw: str) -> str:
    """核验码规范化：去首尾空白、统一大写。"""
    return raw.strip().upper()


def _add_ledger(
    conn: sqlite3.Connection,
    event_type: str,
    *,
    batch_id: str | None = None,
    paper_no: str | None = None,
    student_no: str | None = None,
    payload: dict[str, Any] | None = None,
) -> None:
    import json

    conn.execute(
        "INSERT INTO ledger_events(event_id, event_type, batch_id, paper_no, student_no, "
        "payload, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            timeutil.new_id(),
            event_type,
            batch_id,
            paper_no,
            student_no,
            json.dumps(payload or {}, ensure_ascii=False),
            timeutil.now_iso(),
        ),
    )


def _next_cert_no(conn: sqlite3.Connection) -> str:
    conn.execute("UPDATE seq SET next_value = next_value + 1 WHERE name = 'cert'")
    value = conn.execute("SELECT next_value FROM seq WHERE name = 'cert'").fetchone()[0]
    return timeutil.new_cert_no(int(value))


# ---------------------------------------------------------------------------
# 窗口
# ---------------------------------------------------------------------------

def list_windows() -> list[dict[str, Any]]:
    conn = db.connect()
    try:
        rows = conn.execute(
            """
            SELECT w.*,
                   (SELECT COUNT(*) FROM batches b WHERE b.window_code = w.code) AS batch_count,
                   (SELECT COUNT(*) FROM batches b
                      WHERE b.window_code = w.code AND b.status = 'open') AS open_batch_count
            FROM windows w
            ORDER BY w.created_at ASC, w.code ASC
            """
        ).fetchall()
        return [
            serialize.window_view(
                r,
                {
                    "batch_count": r["batch_count"],
                    "open_batch_count": r["open_batch_count"],
                },
            )
            for r in rows
        ]
    finally:
        conn.close()


def create_window(payload: WindowCreate) -> dict[str, Any]:
    code = norm_window_code(payload.code)
    name = payload.name.strip()
    ts = timeutil.now_iso()
    with db.write_transaction() as conn:
        exists = conn.execute("SELECT 1 FROM windows WHERE code = ?", (code,)).fetchone()
        if exists:
            raise ConflictError(
                "WINDOW_EXISTS", f"窗口代码 {code} 已存在", [{"code": "WINDOW_EXISTS", "window_code": code}]
            )
        conn.execute(
            "INSERT INTO windows(code, name, status, created_at) VALUES (?, ?, 'active', ?)",
            (code, name, ts),
        )
        _add_ledger(conn, "window_created", payload={"code": code, "name": name})
    return {"code": code, "name": name, "status": "active",
            "status_label": config.WINDOW_STATUS_LABELS["active"], "created_at": ts,
            "batch_count": 0, "open_batch_count": 0}


def close_window(code_raw: str, reason: str | None) -> dict[str, Any]:
    """窗口停办：置为 closed，并撤销其名下所有在办批次。

    已签发证书不受影响；其余待印证书随撤批作废、纸号作废。
    """
    code = norm_window_code(code_raw)
    reason = (reason or f"窗口 {code} 停办").strip()

    with db.write_transaction() as conn:
        win = conn.execute("SELECT * FROM windows WHERE code = ?", (code,)).fetchone()
        if win is None:
            raise NotFoundError("WINDOW_NOT_FOUND", f"窗口 {code} 不存在")
        if win["status"] == "closed":
            already_closed = True
            open_ids = []
        else:
            already_closed = False
            open_rows = conn.execute(
                "SELECT id, batch_no FROM batches WHERE window_code = ? AND status = 'open' "
                "ORDER BY created_at, rowid",
                (code,),
            ).fetchall()
            open_ids = [r["id"] for r in open_rows]
            conn.execute(
                "UPDATE windows SET status = 'closed' WHERE code = ?", (code,)
            )
            _add_ledger(
                conn,
                "window_closed",
                payload={"code": code, "name": win["name"], "reason": reason,
                         "cancelled_batch_ids": open_ids},
            )

    cancelled_batches = [cancel_batch(bid, reason) for bid in open_ids]
    win_view = next((w for w in list_windows() if w["code"] == code), None)
    return {
        "window": win_view,
        "already_closed": already_closed,
        "reason": reason,
        "cancelled_batches": cancelled_batches,
        "cancelled_batch_count": len(cancelled_batches),
    }


# ---------------------------------------------------------------------------
# 批次登记（核心：整批校验、整批退回）
# ---------------------------------------------------------------------------

def register_batch(payload: BatchCreate) -> dict[str, Any]:
    window_code = norm_window_code(payload.window_code)
    note = payload.reason.strip() if payload.reason else None

    # 规范化 + 批内重复检测（先收集，不碰数据库）
    normalized: list[dict[str, str]] = []
    seen_papers: dict[str, int] = {}
    seen_students: dict[str, int] = {}
    conflicts: list[dict[str, Any]] = []

    for idx, item in enumerate(payload.items):
        paper = norm_paper_no(item.paper_no)
        student_no = item.student_no.strip()
        student_name = item.student_name.strip()
        normalized.append(
            {
                "paper_no": paper,
                "raw_paper_no": item.paper_no.strip(),
                "student_no": student_no,
                "student_name": student_name,
            }
        )
        if paper in seen_papers:
            conflicts.append(
                {
                    "code": "PAPER_DUPLICATE_IN_BATCH",
                    "message": f"第 {idx + 1} 条纸号 {paper} 与本批第 {seen_papers[paper] + 1} 条重复",
                    "paper_no": paper,
                    "index": idx,
                }
            )
        else:
            seen_papers[paper] = idx

        if student_no in seen_students:
            conflicts.append(
                {
                    "code": "STUDENT_DUPLICATE_IN_BATCH",
                    "message": f"第 {idx + 1} 条学员 {student_no} 与本批第 "
                               f"{seen_students[student_no] + 1} 条重复",
                    "student_no": student_no,
                    "index": idx,
                }
            )
        else:
            seen_students[student_no] = idx

    batch_no = payload.batch_no.strip() if payload.batch_no else None

    # 全部校验与写入在同一个立即事务里；任何冲突都回滚，整批不留痕迹。
    with db.write_transaction() as conn:
        win = conn.execute("SELECT * FROM windows WHERE code = ?", (window_code,)).fetchone()
        if win is None:
            raise NotFoundError(
                "WINDOW_NOT_FOUND",
                f"窗口 {window_code} 不存在；请先创建窗口或使用预置 W01/W02",
            )
        if win["status"] == "closed":
            raise ConflictError(
                "WINDOW_CLOSED",
                f"窗口 {window_code}（{win['name']}）已停办，不能登记新批次；"
                f"请由接替窗口使用新纸号办理",
                [{"code": "WINDOW_CLOSED", "window_code": window_code}],
            )

        if batch_no is not None:
            dup = conn.execute("SELECT id FROM batches WHERE batch_no = ?", (batch_no,)).fetchone()
            if dup is not None:
                conflicts.append(
                    {
                        "code": "BATCH_NO_EXISTS",
                        "message": f"批次号 {batch_no} 已存在",
                        "batch_no": batch_no,
                    }
                )
        else:
            batch_no = timeutil.new_batch_no()

        # 纸号全局唯一：登记过的纸号（含已撤批作废）一律不得再用
        for paper in seen_papers:
            row = conn.execute(
                """
                SELECT c.paper_no, c.status AS cert_status, c.batch_id,
                       b.batch_no, b.status AS batch_status
                FROM certificates c JOIN batches b ON b.id = c.batch_id
                WHERE c.paper_no = ?
                """,
                (paper,),
            ).fetchone()
            if row is not None:
                conflicts.append(
                    {
                        "code": "PAPER_ALREADY_REGISTERED",
                        "message": (
                            f"纸号 {paper} 已于批次 {row['batch_no']} 登记"
                            f"（证书状态：{config.CERT_STATUS_LABELS[row['cert_status']]}，"
                            f"批次状态：{config.BATCH_STATUS_LABELS[row['batch_status']]}）；"
                            f"纸号一经登记便不能再用"
                        ),
                        "paper_no": paper,
                        "existing": {
                            "batch_no": row["batch_no"],
                            "certificate_status": row["cert_status"],
                            "batch_status": row["batch_status"],
                        },
                    }
                )

        # 每名学员至多一张“待印/有效”的证；作废证不阻挡重新办理
        for student_no in seen_students:
            rows = conn.execute(
                """
                SELECT paper_no, status, batch_id
                FROM certificates
                WHERE student_no = ? AND status IN ('pending', 'issued')
                ORDER BY created_at, rowid
                """,
                (student_no,),
            ).fetchall()
            if rows:
                active = [
                    {
                        "paper_no": r["paper_no"],
                        "certificate_status": r["status"],
                        "status_label": config.CERT_STATUS_LABELS[r["status"]],
                        "batch_id": r["batch_id"],
                    }
                    for r in rows
                ]
                conflicts.append(
                    {
                        "code": "STUDENT_HAS_ACTIVE_CERT",
                        "message": (
                            f"学员 {student_no} 已有 {len(rows)} 张待印/有效证书"
                            f"（纸号 {rows[0]['paper_no']}，"
                            f"{config.CERT_STATUS_LABELS[rows[0]['status']]}）；"
                            f"每名学员最多一张待印或有效的证"
                        ),
                        "student_no": student_no,
                        "active_certificates": active,
                    }
                )

        if conflicts:
            # 抛异常触发 ROLLBACK：本批一条记录都不会留下
            raise ConflictError(
                "BATCH_CONFLICT",
                f"批次登记存在 {len(conflicts)} 项冲突，已整批退回，未写入任何记录",
                conflicts,
            )

        batch_id = timeutil.new_id()
        ts = timeutil.now_iso()
        conn.execute(
            "INSERT INTO batches(id, batch_no, window_code, status, item_count, note, created_at) "
            "VALUES (?, ?, ?, 'open', ?, ?, ?)",
            (batch_id, batch_no, window_code, len(normalized), note, ts),
        )
        for item in normalized:
            conn.execute(
                """
                INSERT INTO certificates(
                    id, cert_no, paper_no, raw_paper_no, batch_id, window_code,
                    student_no, student_name, status, created_at
                ) VALUES (?, NULL, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    timeutil.new_id(),
                    item["paper_no"],
                    item["raw_paper_no"],
                    batch_id,
                    window_code,
                    item["student_no"],
                    item["student_name"],
                    ts,
                ),
            )

        _add_ledger(
            conn,
            "batch_registered",
            batch_id=batch_id,
            payload={
                "batch_no": batch_no,
                "window_code": window_code,
                "item_count": len(normalized),
                "note": note,
                "items": [
                    {"student_no": i["student_no"], "student_name": i["student_name"],
                     "paper_no": i["paper_no"]}
                    for i in normalized
                ],
            },
        )

    return get_batch(batch_id)  # type: ignore[return-value]


def list_batches(
    window_code: str | None = None,
    status: str | None = None,
    q: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    where: list[str] = []
    params: list[Any] = []
    if window_code:
        where.append("b.window_code = ?")
        params.append(norm_window_code(window_code))
    if status:
        if status not in config.BATCH_STATUS_LABELS:
            raise ConflictError("INVALID_STATUS", f"非法批次状态 {status}")
        where.append("b.status = ?")
        params.append(status)
    if q:
        where.append("(b.batch_no LIKE ? OR b.id LIKE ?)")
        params.extend([f"%{q.strip()}%", f"%{q.strip()}%"])
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    conn = db.connect()
    try:
        total = conn.execute(
            f"SELECT COUNT(*) AS n FROM batches b {where_sql}", params
        ).fetchone()["n"]
        rows = conn.execute(
            f"""
            SELECT b.*, w.name AS window_name
            FROM batches b JOIN windows w ON w.code = b.window_code
            {where_sql}
            ORDER BY b.created_at DESC, b.rowid DESC
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        ).fetchall()
        items = []
        for r in rows:
            counts = conn.execute(
                "SELECT status, COUNT(*) AS n FROM certificates WHERE batch_id = ? GROUP BY status",
                (r["id"],),
            ).fetchall()
            status_counts = {"pending": 0, "issued": 0, "void": 0}
            for c in counts:
                status_counts[c["status"]] = c["n"]
            items.append(
                {
                    "id": r["id"],
                    "batch_no": r["batch_no"],
                    "window_code": r["window_code"],
                    "window_name": r["window_name"],
                    "status": r["status"],
                    "status_label": config.BATCH_STATUS_LABELS[r["status"]],
                    "item_count": r["item_count"],
                    "created_at": r["created_at"],
                    "cancelled_at": r["cancelled_at"],
                    "cancel_reason": r["cancel_reason"],
                    "status_counts": status_counts,
                }
            )
        return {"total": total, "limit": limit, "offset": offset, "items": items}
    finally:
        conn.close()


def get_batch(batch_id: str) -> dict[str, Any]:
    conn = db.connect()
    try:
        view = serialize.batch_view(conn, batch_id)
        if view is None:
            raise NotFoundError("BATCH_NOT_FOUND", f"批次 {batch_id} 不存在")
        return view
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 撤批（撤批先入账；已签发保留，其余纸号作废）
# ---------------------------------------------------------------------------

def cancel_batch(batch_id: str, reason: str | None = None) -> dict[str, Any]:
    reason = (reason or "批次撤批").strip() or "批次撤批"

    with db.write_transaction() as conn:
        batch = conn.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
        if batch is None:
            raise NotFoundError("BATCH_NOT_FOUND", f"批次 {batch_id} 不存在")

        if batch["status"] == "cancelled":
            already = True
        else:
            already = False
            certs = conn.execute(
                "SELECT * FROM certificates WHERE batch_id = ? ORDER BY rowid", (batch_id,)
            ).fetchall()

            voided_papers: list[str] = []
            retained_papers: list[str] = []
            for c in certs:
                if c["status"] == "pending":
                    voided_papers.append(c["paper_no"])
                elif c["status"] == "issued":
                    retained_papers.append(c["paper_no"])

            ts = timeutil.now_iso()

            # 撤批流水先写入（入账），再更新状态；同一事务原子提交，
            # 因此任何之后到达的迟报都一定能读到“已撤批/已作废”。
            _add_ledger(
                conn,
                "batch_cancelled",
                batch_id=batch_id,
                payload={
                    "batch_no": batch["batch_no"],
                    "window_code": batch["window_code"],
                    "reason": reason,
                    "voided_papers": voided_papers,
                    "retained_issued_papers": retained_papers,
                    "voided_count": len(voided_papers),
                    "retained_count": len(retained_papers),
                },
            )

            for c in certs:
                if c["status"] == "pending":
                    # 待印证书随撤批作废；纸号同时作废且永不复用
                    conn.execute(
                        "UPDATE certificates SET status = 'void', voided_at = ?, void_reason = ? "
                        "WHERE id = ?",
                        (ts, reason, c["id"]),
                    )
                    _add_ledger(
                        conn,
                        "certificate_voided",
                        batch_id=batch_id,
                        paper_no=c["paper_no"],
                        student_no=c["student_no"],
                        payload={"reason": reason, "paper_no": c["paper_no"]},
                    )
                # issued 的证书原样保留：已签发的证照继续使用

            conn.execute(
                "UPDATE batches SET status = 'cancelled', cancelled_at = ?, cancel_reason = ? "
                "WHERE id = ?",
                (ts, reason, batch_id),
            )

    view = get_batch(batch_id)
    view["cancel_result"] = {
        "already_cancelled": already,
        "reason": reason,
        "voided_count": view["status_counts"]["void"],
        "retained_issued_count": view["status_counts"]["issued"],
    }
    return view


# ---------------------------------------------------------------------------
# 报印成 → 签发；撤批后的迟报只记实物结果
# ---------------------------------------------------------------------------

def report_print(paper_no_raw: str, note: str | None = None) -> dict[str, Any]:
    paper = norm_paper_no(paper_no_raw)
    note = note.strip() if note else None

    with db.write_transaction() as conn:
        cert = conn.execute(
            "SELECT * FROM certificates WHERE paper_no = ?", (paper,)
        ).fetchone()
        if cert is None:
            raise NotFoundError(
                "PAPER_NOT_REGISTERED",
                f"纸号 {paper} 尚未登记，不能报送印成；请先在批次中登记该纸号",
            )

        ts = timeutil.now_iso()
        first_report = not bool(cert["print_reported"])

        # 无论证书处于什么状态，“印成”这个实物结果都先如实记录
        conn.execute(
            "UPDATE certificates SET print_report_count = print_report_count + 1, "
            "last_print_report_at = ?, print_reported = 1, "
            "print_reported_at = COALESCE(print_reported_at, ?), "
            "report_note = COALESCE(?, report_note) WHERE id = ?",
            (ts, ts, note, cert["id"]),
        )

        if cert["status"] == "pending":
            cert_no = _next_cert_no(conn)
            conn.execute(
                "UPDATE certificates SET status = 'issued', cert_no = ?, issued_at = ? "
                "WHERE id = ?",
                (cert_no, ts, cert["id"]),
            )
            _add_ledger(
                conn,
                "print_reported",
                batch_id=cert["batch_id"],
                paper_no=paper,
                student_no=cert["student_no"],
                payload={
                    "applied": True,
                    "first_report": first_report,
                    "certificate_no": cert_no,
                    "note": note,
                },
            )
            _add_ledger(
                conn,
                "certificate_issued",
                batch_id=cert["batch_id"],
                paper_no=paper,
                student_no=cert["student_no"],
                payload={"certificate_no": cert_no, "issued_at": ts},
            )
            outcome = "issued"
            message = "报印成成功，证书已签发（状态：有效）"

        elif cert["status"] == "issued":
            # 重复报送：幂等，不重复签发
            _add_ledger(
                conn,
                "print_reported",
                batch_id=cert["batch_id"],
                paper_no=paper,
                student_no=cert["student_no"],
                payload={"applied": True, "duplicate": True, "note": note},
            )
            outcome = "already_issued"
            message = "该纸号此前已报印成并签发，本次为重复报送，状态不变"

        else:  # status == 'void'：撤批已先入账，迟报只记实物结果
            conn.execute(
                "UPDATE certificates SET late_after_void = 1 WHERE id = ?", (cert["id"],)
            )
            _add_ledger(
                conn,
                "print_reported_late",
                batch_id=cert["batch_id"],
                paper_no=paper,
                student_no=cert["student_no"],
                payload={
                    "applied": False,
                    "physical_result": "printed",
                    "note": note,
                    "message": "撤批先入账后收到旧纸迟报：仅记录实物打印结果，证书仍为作废",
                },
            )
            outcome = "physical_recorded_only"
            message = (
                "该批次已撤批、证书已作废；本次迟报仅记录实物印成结果，"
                "证书状态保持“作废”，不会重新签发"
            )

        row = conn.execute(serialize.PAPER_VIEW_SQL, (paper,)).fetchone()
        view = serialize.certificate_view(row)

    view["report_outcome"] = outcome
    view["message"] = message
    return view


def report_batch_print(
    batch_id: str, paper_nos: list[str], note: str | None = None
) -> dict[str, Any]:
    """批次内批量报印成：逐条处理、逐条返回结果（允许只报部分纸号）。"""
    conn = db.connect()
    try:
        batch = conn.execute("SELECT id, batch_no FROM batches WHERE id = ?", (batch_id,)).fetchone()
    finally:
        conn.close()
    if batch is None:
        raise NotFoundError("BATCH_NOT_FOUND", f"批次 {batch_id} 不存在")

    # 去重并保持顺序
    seen: set[str] = set()
    unique_papers: list[str] = []
    for raw in paper_nos:
        p = norm_paper_no(raw)
        if p and p not in seen:
            seen.add(p)
            unique_papers.append(p)

    results: list[dict[str, Any]] = []
    for p in unique_papers:
        try:
            view = report_print(p, note)
            results.append(
                {
                    "paper_no": p,
                    "ok": True,
                    "report_outcome": view["report_outcome"],
                    "certificate_status": view["certificate"]["status"],
                    "certificate_no": view["certificate"]["certificate_no"],
                    "message": view["message"],
                }
            )
        except NotFoundError as exc:
            results.append(
                {
                    "paper_no": p,
                    "ok": False,
                    "code": exc.code,
                    "message": exc.message,
                }
            )
        except ConflictError as exc:  # 理论上报印成路径不产生冲突，兜底
            results.append(
                {
                    "paper_no": p,
                    "ok": False,
                    "code": exc.code,
                    "message": exc.message,
                }
            )

    ok_count = sum(1 for r in results if r["ok"])
    return {
        "batch_id": batch_id,
        "batch_no": batch["batch_no"],
        "requested": len(unique_papers),
        "succeeded": ok_count,
        "failed": len(results) - ok_count,
        "results": results,
    }


# ---------------------------------------------------------------------------
# 查询：凭纸号直查（不读整批名单）
# ---------------------------------------------------------------------------

def get_paper(paper_no_raw: str) -> dict[str, Any]:
    paper = norm_paper_no(paper_no_raw)
    conn = db.connect()
    try:
        row = conn.execute(serialize.PAPER_VIEW_SQL, (paper,)).fetchone()
        if row is None:
            return serialize.paper_not_found_view(paper)
        return serialize.certificate_view(row)
    finally:
        conn.close()


def get_paper_events(paper_no_raw: str, limit: int = 100) -> dict[str, Any]:
    paper = norm_paper_no(paper_no_raw)
    conn = db.connect()
    try:
        cert = conn.execute(
            "SELECT batch_id FROM certificates WHERE paper_no = ?", (paper,)
        ).fetchone()
        if cert is None:
            raise NotFoundError(
                "PAPER_NOT_REGISTERED", f"纸号 {paper} 尚未登记，无流水可查"
            )
        batch_id = cert["batch_id"]
        # 本纸号的专属事件 + 所属批次的批次级事件（batch_registered /
        # batch_cancelled 等 paper_no 为空的流水）；不含同批其他纸号的事件。
        rows = conn.execute(
            """
            SELECT * FROM ledger_events
            WHERE paper_no = ?
               OR (batch_id = ? AND paper_no IS NULL)
            ORDER BY seq ASC
            LIMIT ?
            """,
            (paper, batch_id, limit),
        ).fetchall()
        return {
            "paper_no": paper,
            "batch_id": batch_id,
            "total": len(rows),
            "events": [serialize.ledger_event_view(r) for r in rows],
        }
    finally:
        conn.close()


def list_student_certificates(student_no_raw: str) -> dict[str, Any]:
    student_no = student_no_raw.strip()
    conn = db.connect()
    try:
        rows = conn.execute(
            f"""
            SELECT c.*, w.name AS window_name,
                   b.batch_no AS batch_no, b.status AS batch_status,
                   b.cancelled_at AS batch_cancelled_at
            FROM certificates c
            JOIN windows w ON w.code = c.window_code
            JOIN batches b ON b.id = c.batch_id
            WHERE c.student_no = ?
            ORDER BY c.created_at ASC, c.rowid ASC
            """,
            (student_no,),
        ).fetchall()
        certs = [serialize.certificate_view(r) for r in rows]
        active = [
            c
            for c in certs
            if c["certificate"]["status"] in ("pending", "issued")
        ]
        return {
            "student_no": student_no,
            "total": len(certs),
            "active_count": len(active),
            "active": [c["certificate"] | {"paper_no": c["paper_no"]} for c in active],
            "certificates": certs,
        }
    finally:
        conn.close()


def list_ledger(
    batch_id: str | None = None,
    paper_no: str | None = None,
    event_type: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    where: list[str] = []
    params: list[Any] = []
    if batch_id:
        where.append("batch_id = ?")
        params.append(batch_id)
    if paper_no:
        where.append("paper_no = ?")
        params.append(norm_paper_no(paper_no))
    if event_type:
        where.append("event_type = ?")
        params.append(event_type)
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    conn = db.connect()
    try:
        total = conn.execute(
            f"SELECT COUNT(*) AS n FROM ledger_events {where_sql}", params
        ).fetchone()["n"]
        rows = conn.execute(
            f"SELECT * FROM ledger_events {where_sql} ORDER BY seq DESC LIMIT ?",
            [*params, limit],
        ).fetchall()
        return {
            "total": total,
            "limit": limit,
            "events": [serialize.ledger_event_view(r) for r in rows],
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 用人单位名册（教务维护）
# ---------------------------------------------------------------------------

def list_employers() -> list[dict[str, Any]]:
    conn = db.connect()
    try:
        rows = conn.execute(
            """
            SELECT e.*,
                   (SELECT COUNT(*) FROM verification_codes vc
                      WHERE vc.employer_code = e.code) AS code_count,
                   (SELECT COUNT(*) FROM verification_receipts vr
                      WHERE vr.employer_code = e.code) AS receipt_count
            FROM employers e
            ORDER BY e.created_at ASC, e.code ASC
            """
        ).fetchall()
        return [
            serialize.employer_view(
                r, {"code_count": r["code_count"], "receipt_count": r["receipt_count"]}
            )
            for r in rows
        ]
    finally:
        conn.close()


def create_employer(payload: EmployerCreate) -> dict[str, Any]:
    code = norm_employer_code(payload.code)
    name = payload.name.strip()
    ts = timeutil.now_iso()
    with db.write_transaction() as conn:
        exists = conn.execute("SELECT 1 FROM employers WHERE code = ?", (code,)).fetchone()
        if exists:
            raise ConflictError(
                "EMPLOYER_EXISTS",
                f"单位编号 {code} 已存在",
                [{"code": "EMPLOYER_EXISTS", "employer_code": code}],
            )
        conn.execute(
            "INSERT INTO employers(code, name, status, created_at) VALUES (?, ?, 'active', ?)",
            (code, name, ts),
        )
        _add_ledger(conn, "employer_created", payload={"code": code, "name": name})
    return {"code": code, "name": name, "status": "active",
            "status_label": config.EMPLOYER_STATUS_LABELS["active"], "created_at": ts,
            "code_count": 0, "receipt_count": 0}


# ---------------------------------------------------------------------------
# 核验码：教务经学员同意后凭已签发纸号为指定单位开码；可撤回
# ---------------------------------------------------------------------------

def _verification_code_row(conn: sqlite3.Connection, code: str) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT vc.*, e.name AS employer_name
        FROM verification_codes vc
        JOIN employers e ON e.code = vc.employer_code
        WHERE vc.code = ?
        """,
        (code,),
    ).fetchone()


def _receipt_row_for_code(conn: sqlite3.Connection, code_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM verification_receipts WHERE code_id = ?", (code_id,)
    ).fetchone()


def issue_verification_code(payload: VerificationCodeCreate) -> dict[str, Any]:
    """教务开核验码：凭已签发纸号 + 指定单位 + 学员同意凭据。"""
    paper = norm_paper_no(payload.paper_no)
    employer = norm_employer_code(payload.employer_code)
    consent = payload.consent_note.strip()
    if not consent:
        raise ConflictError(
            "CONSENT_REQUIRED",
            "开核验码前必须取得学员同意，consent_note 不能为空",
            [{"code": "CONSENT_REQUIRED", "paper_no": paper}],
        )

    with db.write_transaction() as conn:
        emp = conn.execute(
            "SELECT * FROM employers WHERE code = ?", (employer,)
        ).fetchone()
        if emp is None:
            raise NotFoundError(
                "EMPLOYER_NOT_FOUND",
                f"单位编号 {employer} 不在名册中；请先用 POST /employers 登记该单位",
            )
        if emp["status"] != "active":
            raise ConflictError(
                "EMPLOYER_DISABLED",
                f"单位 {employer}（{emp['name']}）已停用，不能为其开核验码",
                [{"code": "EMPLOYER_DISABLED", "employer_code": employer}],
            )

        cert = conn.execute(
            "SELECT * FROM certificates WHERE paper_no = ?", (paper,)
        ).fetchone()
        if cert is None:
            raise NotFoundError(
                "PAPER_NOT_REGISTERED",
                f"纸号 {paper} 尚未登记，不能开核验码",
            )
        if cert["status"] != "issued":
            raise ConflictError(
                "CERT_NOT_ISSUED",
                f"纸号 {paper} 的证书状态为"
                f"“{config.CERT_STATUS_LABELS[cert['status']]}”，"
                f"只有已签发（有效）的证书才能开核验码",
                [
                    {
                        "code": "CERT_NOT_ISSUED",
                        "paper_no": paper,
                        "certificate_status": cert["status"],
                    }
                ],
            )

        # 生成全局唯一核验码（持有写锁，查重后即可安全插入）
        code_str = ""
        for _ in range(5):
            candidate = timeutil.new_verification_code()
            dup = conn.execute(
                "SELECT 1 FROM verification_codes WHERE code = ?", (candidate,)
            ).fetchone()
            if dup is None:
                code_str = candidate
                break
        if not code_str:
            raise ConflictError("CODE_GENERATION_FAILED", "核验码生成失败，请重试")

        issued_date = str(cert["issued_at"])[:10]  # 证书签发日（UTC 日期）
        code_id = timeutil.new_id()
        ts = timeutil.now_iso()
        conn.execute(
            """
            INSERT INTO verification_codes(
                id, code, paper_no, cert_no, issued_date, employer_code,
                student_no, consent_note, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)
            """,
            (
                code_id,
                code_str,
                paper,
                cert["cert_no"],
                issued_date,
                employer,
                cert["student_no"],
                consent,
                ts,
            ),
        )
        _add_ledger(
            conn,
            "verification_code_issued",
            paper_no=paper,
            student_no=cert["student_no"],
            payload={
                "code": code_str,
                "employer_code": employer,
                "employer_name": emp["name"],
                "cert_no": cert["cert_no"],
                "issued_date": issued_date,
                "consent_note": consent,
            },
        )
        row = _verification_code_row(conn, code_str)

    return serialize.verification_code_view(row)


def get_verification_code(code_raw: str) -> dict[str, Any]:
    code = norm_verification_code(code_raw)
    conn = db.connect()
    try:
        row = _verification_code_row(conn, code)
        if row is None:
            raise NotFoundError(
                "VERIFICATION_CODE_NOT_FOUND", f"核验码 {code} 不存在"
            )
        receipt = _receipt_row_for_code(conn, row["id"])
        return serialize.verification_code_view(row, receipt)
    finally:
        conn.close()


def list_verification_codes(
    employer_code: str | None = None,
    status: str | None = None,
    paper_no: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    where: list[str] = []
    params: list[Any] = []
    if employer_code:
        where.append("vc.employer_code = ?")
        params.append(norm_employer_code(employer_code))
    if status:
        if status not in config.VERIFICATION_CODE_STATUS_LABELS:
            raise ConflictError("INVALID_STATUS", f"非法核验码状态 {status}")
        where.append("vc.status = ?")
        params.append(status)
    if paper_no:
        where.append("vc.paper_no = ?")
        params.append(norm_paper_no(paper_no))
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    conn = db.connect()
    try:
        total = conn.execute(
            f"SELECT COUNT(*) AS n FROM verification_codes vc {where_sql}", params
        ).fetchone()["n"]
        rows = conn.execute(
            f"""
            SELECT vc.*, e.name AS employer_name
            FROM verification_codes vc
            JOIN employers e ON e.code = vc.employer_code
            {where_sql}
            ORDER BY vc.created_at DESC, vc.rowid DESC
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        ).fetchall()
        items = []
        for r in rows:
            receipt = _receipt_row_for_code(conn, r["id"])
            items.append(serialize.verification_code_view(r, receipt))
        return {"total": total, "limit": limit, "offset": offset, "items": items}
    finally:
        conn.close()


def revoke_verification_code(code_raw: str, reason: str | None = None) -> dict[str, Any]:
    """教务撤回核验码：撤回先入账（流水先于状态变更），同事务原子提交。

    撤回只停止“新出具”：已入账的回执不删除，原单位按原码+原单位编号+
    原请求号重报仍能取回原回执。
    """
    code = norm_verification_code(code_raw)
    reason = (reason or "教务撤回核验码").strip() or "教务撤回核验码"

    with db.write_transaction() as conn:
        vc = _verification_code_row(conn, code)
        if vc is None:
            raise NotFoundError(
                "VERIFICATION_CODE_NOT_FOUND", f"核验码 {code} 不存在"
            )
        receipt = _receipt_row_for_code(conn, vc["id"])

        if vc["status"] == "revoked":
            already = True
        else:
            already = False
            ts = timeutil.now_iso()
            # 撤回先入账：先写 verification_code_revoked 流水，再改状态；
            # 同一事务提交后，任何后续核验请求都必然读到 revoked。
            _add_ledger(
                conn,
                "verification_code_revoked",
                paper_no=vc["paper_no"],
                student_no=vc["student_no"],
                payload={
                    "code": code,
                    "employer_code": vc["employer_code"],
                    "reason": reason,
                    "receipt_already_issued": receipt is not None,
                    "receipt_no": receipt["receipt_no"] if receipt else None,
                },
            )
            conn.execute(
                "UPDATE verification_codes SET status = 'revoked', revoked_at = ?, "
                "revoke_reason = ? WHERE id = ?",
                (ts, reason, vc["id"]),
            )

    view = get_verification_code(code)
    view["revoke_result"] = {
        "already_revoked": already,
        "reason": reason,
        "receipt_already_issued": view["receipt"] is not None,
        "receipt_no": view["receipt"]["receipt_no"] if view["receipt"] else None,
        "message": (
            "已撤回。该码此前已出具回执：原单位按原码+原单位编号+原请求号重报，"
            "仍可取回原回执；新请求一律不再出具。"
            if view["receipt"]
            else "已撤回。该码尚未出具回执，此后任何核验请求都不会再出具。"
        ),
    }
    return view


# ---------------------------------------------------------------------------
# 核验回执：单位提交 核验码+单位编号+自编请求号 → 出具/取回回执
# ---------------------------------------------------------------------------

def _next_receipt_no(conn: sqlite3.Connection) -> str:
    conn.execute("UPDATE seq SET next_value = next_value + 1 WHERE name = 'receipt'")
    value = conn.execute("SELECT next_value FROM seq WHERE name = 'receipt'").fetchone()[0]
    return timeutil.new_receipt_no(int(value))


def submit_verification(payload: VerificationReceiptSubmit) -> dict[str, Any]:
    """单位核验入口（幂等）。

    规则：
    1. 码不存在 → 404；单位编号与开码指定单位不符 → 403（换单位取不到）。
    2. 该码已出具回执：
       - 原单（同单位+同请求号）重报 → 返回原回执（撤回前后都一样）；
       - 换请求号 → 409（取不到已出具的回执）。
    3. 该码未出具回执：已撤回 → 409 停止出具；否则出具新回执。
       每码最多一份回执：``verification_receipts.code_id UNIQUE`` 硬约束 +
       ``BEGIN IMMEDIATE`` 串行化，并发下也只有一笔能入账。
    """
    code = norm_verification_code(payload.code)
    employer = norm_employer_code(payload.employer_code)
    request_no = payload.request_no.strip()

    with db.write_transaction() as conn:
        vc = _verification_code_row(conn, code)
        if vc is None:
            raise NotFoundError(
                "VERIFICATION_CODE_NOT_FOUND",
                f"核验码 {code} 不存在；请核对码面或联系教务开码",
            )
        if vc["employer_code"] != employer:
            # 换单位取不到（包括该码已出具的回执）
            raise ForbiddenError(
                "EMPLOYER_MISMATCH",
                f"核验码 {code} 是指定开给其他单位的，单位 {employer} 不能使用",
                [{"code": "EMPLOYER_MISMATCH", "employer_code": employer}],
            )

        receipt = _receipt_row_for_code(conn, vc["id"])
        if receipt is not None:
            if receipt["employer_code"] == employer and receipt["request_no"] == request_no:
                # 原单重报/补领：无论码是否已撤回，都返回原回执、原回执号
                result = "existing"
                message = (
                    "该请求此前已出具回执，本次按原码+原单位编号+原请求号重报，"
                    "返回原回执（回执号不变）"
                )
            else:
                # 换请求号取不到已出具的回执
                raise ConflictError(
                    "REQUEST_NO_MISMATCH",
                    f"核验码 {code} 已出具过回执，但请求号不符；"
                    f"请按原请求号重报取回原回执，或联系教务另开新码",
                    [
                        {
                            "code": "REQUEST_NO_MISMATCH",
                            "verification_code": code,
                            "employer_code": employer,
                        }
                    ],
                )
        else:
            if vc["status"] == "revoked":
                # 撤回先入账：此后到达的核验请求一律不再出具
                raise ConflictError(
                    "CODE_REVOKED",
                    f"核验码 {code} 已被教务撤回（{vc['revoke_reason'] or '未填原因'}），"
                    f"且撤回前未出具过回执；如需核验请联系教务另开新码",
                    [
                        {
                            "code": "CODE_REVOKED",
                            "verification_code": code,
                            "revoked_at": vc["revoked_at"],
                        }
                    ],
                )

            receipt_no = _next_receipt_no(conn)
            ts = timeutil.now_iso()
            try:
                conn.execute(
                    """
                    INSERT INTO verification_receipts(
                        id, receipt_no, code_id, employer_code, request_no,
                        cert_no, issued_date, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        timeutil.new_id(),
                        receipt_no,
                        vc["id"],
                        employer,
                        request_no,
                        vc["cert_no"],
                        vc["issued_date"],
                        ts,
                    ),
                )
            except sqlite3.IntegrityError:
                # 兜底：极端情况下另一事务已先入账（UNIQUE(code_id)）。
                # BEGIN IMMEDIATE 串行化下不会走到这里；走到则按既有回执处理。
                receipt = _receipt_row_for_code(conn, vc["id"])
                if receipt is not None and receipt["request_no"] == request_no:
                    result = "existing"
                    message = "该请求已出具回执，返回原回执（回执号不变）"
                    body = serialize.receipt_body_view(receipt)
                    return {"result": result, "receipt": body, "message": message}
                raise ConflictError(
                    "REQUEST_NO_MISMATCH",
                    f"核验码 {code} 已出具过回执，但请求号不符；"
                    f"请按原请求号重报取回原回执，或联系教务另开新码",
                    [{"code": "REQUEST_NO_MISMATCH", "verification_code": code}],
                )

            _add_ledger(
                conn,
                "verification_receipt_issued",
                paper_no=vc["paper_no"],
                student_no=vc["student_no"],
                payload={
                    "code": code,
                    "receipt_no": receipt_no,
                    "employer_code": employer,
                    "request_no": request_no,
                    "cert_no": vc["cert_no"],
                    "issued_date": vc["issued_date"],
                },
            )
            receipt = _receipt_row_for_code(conn, vc["id"])
            result = "issued"
            message = "核验通过，回执已出具（每码仅此一份；请妥善保存回执号）"

    return {
        "result": result,
        "receipt": serialize.receipt_body_view(receipt),
        "message": message,
    }


def list_verification_receipts(
    employer_code: str | None = None,
    code: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """教务侧回执台账（审计用）；单位取回执请走 POST /verification-receipts。"""
    where: list[str] = []
    params: list[Any] = []
    if employer_code:
        where.append("vr.employer_code = ?")
        params.append(norm_employer_code(employer_code))
    if code:
        where.append("vc.code = ?")
        params.append(norm_verification_code(code))
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    conn = db.connect()
    try:
        total = conn.execute(
            f"SELECT COUNT(*) AS n FROM verification_receipts vr "
            f"JOIN verification_codes vc ON vc.id = vr.code_id {where_sql}",
            params,
        ).fetchone()["n"]
        rows = conn.execute(
            f"""
            SELECT vr.*, vc.code AS vc_code
            FROM verification_receipts vr
            JOIN verification_codes vc ON vc.id = vr.code_id
            {where_sql}
            ORDER BY vr.created_at DESC, vr.rowid DESC
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        ).fetchall()
        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "items": [serialize.receipt_admin_view(r) for r in rows],
        }
    finally:
        conn.close()


def stats() -> dict[str, Any]:
    conn = db.connect()
    try:
        def scalar(sql: str, params: tuple[Any, ...] = ()) -> int:
            return int(conn.execute(sql, params).fetchone()[0])

        return {
            "windows_total": scalar("SELECT COUNT(*) FROM windows"),
            "windows_active": scalar("SELECT COUNT(*) FROM windows WHERE status='active'"),
            "windows_closed": scalar("SELECT COUNT(*) FROM windows WHERE status='closed'"),
            "batches_total": scalar("SELECT COUNT(*) FROM batches"),
            "batches_open": scalar("SELECT COUNT(*) FROM batches WHERE status='open'"),
            "batches_cancelled": scalar("SELECT COUNT(*) FROM batches WHERE status='cancelled'"),
            "certificates_total": scalar("SELECT COUNT(*) FROM certificates"),
            "certificates_pending": scalar(
                "SELECT COUNT(*) FROM certificates WHERE status='pending'"
            ),
            "certificates_issued": scalar(
                "SELECT COUNT(*) FROM certificates WHERE status='issued'"
            ),
            "certificates_void": scalar(
                "SELECT COUNT(*) FROM certificates WHERE status='void'"
            ),
            "papers_print_reported": scalar(
                "SELECT COUNT(*) FROM certificates WHERE print_reported=1"
            ),
            "late_reports_after_void": scalar(
                "SELECT COUNT(*) FROM certificates WHERE late_after_void=1"
            ),
            "employers_total": scalar("SELECT COUNT(*) FROM employers"),
            "verification_codes_total": scalar("SELECT COUNT(*) FROM verification_codes"),
            "verification_codes_active": scalar(
                "SELECT COUNT(*) FROM verification_codes WHERE status='active'"
            ),
            "verification_codes_revoked": scalar(
                "SELECT COUNT(*) FROM verification_codes WHERE status='revoked'"
            ),
            "verification_receipts_total": scalar(
                "SELECT COUNT(*) FROM verification_receipts"
            ),
            "ledger_events": scalar("SELECT COUNT(*) FROM ledger_events"),
        }
    finally:
        conn.close()
