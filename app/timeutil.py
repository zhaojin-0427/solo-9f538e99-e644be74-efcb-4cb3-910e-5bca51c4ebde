"""时间与编号工具。"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone


def now_iso() -> str:
    """返回带时区的 UTC ISO-8601 时间字符串（毫秒精度）。"""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def new_id() -> str:
    return uuid.uuid4().hex


def today_compact() -> str:
    """UTC 日期，如 ``20261204``。"""
    return datetime.now(timezone.utc).strftime("%Y%m%d")


def new_batch_no() -> str:
    """人类可读且几乎不可能冲突的批次号，如 ``B20261204-7F3A9C2D``。"""
    return f"B{today_compact()}-{uuid.uuid4().hex[:8].upper()}"


def new_cert_no(seq_value: int) -> str:
    """签发证书编号，如 ``CERT-20261204-000123``。"""
    return f"CERT-{today_compact()}-{seq_value:06d}"


def new_verification_code() -> str:
    """核验码，如 ``VC-20261204-9F3A7C2E``（教务开出后交给指定单位）。"""
    return f"VC-{today_compact()}-{uuid.uuid4().hex[:8].upper()}"


def new_receipt_no(seq_value: int) -> str:
    """核验回执号，如 ``RCP-20261204-000123``。"""
    return f"RCP-{today_compact()}-{seq_value:06d}"
