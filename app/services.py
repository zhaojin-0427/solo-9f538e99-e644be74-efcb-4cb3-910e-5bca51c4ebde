"""核心业务逻辑：批次登记、报印成签发、撤批、纸号查询、窗口管理。

所有写操作都在 ``db.write_transaction()`` 的 ``BEGIN IMMEDIATE`` 事务内完成，
保证“整批冲突全退”“撤批先入账”“迟报只记实物”等规则在并发与重启下成立。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from . import config, db, serialize, timeutil
from .errors import ConflictError, NotFoundError
from .schemas import BatchCreate, WindowCreate


# ---------------------------------------------------------------------------
# 规范化与小工具
# ---------------------------------------------------------------------------

def norm_paper_no(raw: str) -> str:
    """纸号规范化：去首尾空白、统一大写（预印号通常为字母数字组合）。"""
    return raw.strip().upper()


def norm_window_code(raw: str) -> str:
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
            "ledger_events": scalar("SELECT COUNT(*) FROM ledger_events"),
        }
    finally:
        conn.close()
