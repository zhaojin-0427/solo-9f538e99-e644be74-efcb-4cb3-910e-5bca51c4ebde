"""SQLite 连接、建表与初始化。

设计要点
--------
* 所有写事务都使用 ``BEGIN IMMEDIATE`` 串行化，配合 ``busy_timeout``，
  避免两个窗口同时登记同一纸号/同一学员时出现竞态。
* 纸号在 ``certificates.paper_no`` 上有 **UNIQUE** 约束：纸号一经登记，
  无论批次是否撤批、证书是否作废，都永远不能再次登记。
* 凭纸号查询走该唯一索引，直接命中单行，不需要扫描整批名单。
* ``ledger_events`` 是只追加的入账流水，所有关键状态变更（登记、报印成、
  签发、撤批、撤批后迟报）都先/同时写入流水，便于审计与核对顺序。
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Iterator

from . import config

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS windows (
    code       TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'active'
               CHECK (status IN ('active', 'closed')),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS batches (
    id           TEXT PRIMARY KEY,
    batch_no     TEXT NOT NULL UNIQUE,
    window_code  TEXT NOT NULL REFERENCES windows(code),
    status       TEXT NOT NULL DEFAULT 'open'
                 CHECK (status IN ('open', 'cancelled')),
    item_count   INTEGER NOT NULL DEFAULT 0,
    note         TEXT,
    created_at   TEXT NOT NULL,
    cancelled_at TEXT,
    cancel_reason TEXT
);

CREATE INDEX IF NOT EXISTS idx_batches_window ON batches(window_code);
CREATE INDEX IF NOT EXISTS idx_batches_status ON batches(status);
CREATE INDEX IF NOT EXISTS idx_batches_created ON batches(created_at);

-- 每个批次条目对应一条证书记录；paper_no 全局唯一（含已作废纸号）。
CREATE TABLE IF NOT EXISTS certificates (
    id                    TEXT PRIMARY KEY,
    cert_no               TEXT UNIQUE,          -- 签发时生成的证书编号
    paper_no              TEXT NOT NULL UNIQUE,   -- 规范化后的预印纸号（查询键）
    raw_paper_no          TEXT NOT NULL,          -- 登记时提交的原始写法
    batch_id              TEXT NOT NULL REFERENCES batches(id),
    window_code           TEXT NOT NULL REFERENCES windows(code),
    student_no            TEXT NOT NULL,          -- 学员稳定身份键（学号）
    student_name          TEXT NOT NULL,
    status                TEXT NOT NULL DEFAULT 'pending'
                          CHECK (status IN ('pending', 'issued', 'void')),
    created_at            TEXT NOT NULL,          -- 登记入账时间
    issued_at             TEXT,                  -- 报印成并签发的时间
    voided_at             TEXT,                  -- 随撤批作废的时间
    void_reason           TEXT,
    print_reported        INTEGER NOT NULL DEFAULT 0,  -- 是否收到过“印成”报告
    print_reported_at     TEXT,                       -- 首次报印成时间
    print_report_count    INTEGER NOT NULL DEFAULT 0,  -- 报印成次数（含重复/迟报）
    last_print_report_at  TEXT,
    late_after_void       INTEGER NOT NULL DEFAULT 0,  -- 撤批入账后才收到迟报
    report_note           TEXT
);

-- 学员维度的冲突判定索引：每名学员至多一条 pending/issued。
CREATE INDEX IF NOT EXISTS idx_cert_student_active
    ON certificates(student_no, status);
CREATE INDEX IF NOT EXISTS idx_cert_batch ON certificates(batch_id);
CREATE INDEX IF NOT EXISTS idx_cert_window ON certificates(window_code);
CREATE INDEX IF NOT EXISTS idx_cert_status ON certificates(status);

-- 只追加的业务流水（入账记录）。seq 单调递增，可还原事件先后。
CREATE TABLE IF NOT EXISTS ledger_events (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id   TEXT NOT NULL UNIQUE,
    event_type TEXT NOT NULL,
    batch_id   TEXT,
    paper_no   TEXT,
    student_no TEXT,
    payload    TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ledger_batch ON ledger_events(batch_id);
CREATE INDEX IF NOT EXISTS idx_ledger_paper ON ledger_events(paper_no);
CREATE INDEX IF NOT EXISTS idx_ledger_student ON ledger_events(student_no);
CREATE INDEX IF NOT EXISTS idx_ledger_type ON ledger_events(event_type);

-- 发号器（证书编号 / 回执号顺序号）
CREATE TABLE IF NOT EXISTS seq (
    name       TEXT PRIMARY KEY,
    next_value INTEGER NOT NULL
);

-- 用人单位名册（教务维护；单位编号全局唯一，核验时须与开码指定单位一致）
CREATE TABLE IF NOT EXISTS employers (
    code       TEXT PRIMARY KEY,          -- 规范化后的单位编号（去空格+大写）
    name       TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'active'
               CHECK (status IN ('active', 'disabled')),
    created_at TEXT NOT NULL
);

-- 核验码：教务经学员同意后，凭已签发纸号为指定单位开出；可撤回。
-- cert_no / issued_date 在开码时快照，回执内容不依赖后续证书表变化。
CREATE TABLE IF NOT EXISTS verification_codes (
    id            TEXT PRIMARY KEY,
    code          TEXT NOT NULL UNIQUE,     -- 核验码（单位持有）
    paper_no      TEXT NOT NULL,            -- 依据的已签发纸号（规范化）
    cert_no       TEXT NOT NULL,            -- 开码时快照的证书编号
    issued_date   TEXT NOT NULL,            -- 开码时快照的证书签发日（UTC 日期）
    employer_code TEXT NOT NULL REFERENCES employers(code),  -- 指定单位
    student_no    TEXT NOT NULL,
    consent_note  TEXT NOT NULL,            -- 学员同意凭据（开码前必须取得）
    status        TEXT NOT NULL DEFAULT 'active'
                  CHECK (status IN ('active', 'revoked')),
    created_at    TEXT NOT NULL,
    revoked_at    TEXT,
    revoke_reason TEXT
);

CREATE INDEX IF NOT EXISTS idx_vc_employer ON verification_codes(employer_code);
CREATE INDEX IF NOT EXISTS idx_vc_paper ON verification_codes(paper_no);
CREATE INDEX IF NOT EXISTS idx_vc_status ON verification_codes(status);

-- 核验回执：每个核验码最多出具一份（code_id UNIQUE 硬约束 + 立即事务串行化）。
-- 回执一旦入账永不删除：即使随后撤回核验码，原单位按原码+原单位编号+原请求号
-- 重报，仍能取回这份回执（原回执号不变）。
CREATE TABLE IF NOT EXISTS verification_receipts (
    id            TEXT PRIMARY KEY,
    receipt_no    TEXT NOT NULL UNIQUE,     -- 回执号 RCP-日期-序号
    code_id       TEXT NOT NULL UNIQUE REFERENCES verification_codes(id),
    employer_code TEXT NOT NULL,            -- 出具时的单位编号（须与码指定单位一致）
    request_no    TEXT NOT NULL,            -- 单位自编请求号（原样保存，区分大小写）
    cert_no       TEXT NOT NULL,            -- 证书编号（快照）
    issued_date   TEXT NOT NULL,            -- 证书签发日（快照）
    created_at    TEXT NOT NULL             -- 回执入账时间
);

CREATE INDEX IF NOT EXISTS idx_vr_employer ON verification_receipts(employer_code);
"""


def connect() -> sqlite3.Connection:
    """打开一个配置好的 SQLite 连接（autocommit，事务由调用方显式控制）。"""
    path = config.db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=20.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=20000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


@contextmanager
def write_transaction() -> Iterator[sqlite3.Connection]:
    """开启 ``BEGIN IMMEDIATE`` 写事务；异常自动回滚。"""
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def init_db() -> None:
    """建表、建索引并预置窗口/用人单位（幂等，可在启动/重启时反复调用）。"""
    conn = connect()
    try:
        conn.executescript(SCHEMA_SQL)
        for code, name in config.DEFAULT_WINDOWS:
            conn.execute(
                "INSERT OR IGNORE INTO windows(code, name, status, created_at) "
                "VALUES (?, ?, 'active', ?)",
                (code, name, _now_iso()),
            )
        for code, name in config.DEFAULT_EMPLOYERS:
            conn.execute(
                "INSERT OR IGNORE INTO employers(code, name, status, created_at) "
                "VALUES (?, ?, 'active', ?)",
                (code, name, _now_iso()),
            )
        conn.execute(
            "INSERT OR IGNORE INTO seq(name, next_value) VALUES ('cert', 0)"
        )
        conn.execute(
            "INSERT OR IGNORE INTO seq(name, next_value) VALUES ('receipt', 0)"
        )
    finally:
        conn.close()


def _now_iso() -> str:
    # 延迟导入避免循环依赖
    from .timeutil import now_iso

    return now_iso()
