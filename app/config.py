"""运行配置。

数据库路径通过环境变量 ``CERT_DB_PATH`` 覆盖：
- 本地直接运行时默认放在项目根目录 ``data/certificates.db``；
- Docker Compose 中由镜像/编排设置为 ``/data/certificates.db``（挂载卷）。
"""

from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

#: 启动时预置的两个服务窗口（“两个窗口”）
DEFAULT_WINDOWS: tuple[tuple[str, str], ...] = (
    ("W01", "第一服务窗口"),
    ("W02", "第二服务窗口"),
)

#: 启动时预置的两个用人单位（演示用；单位编号全局唯一）
DEFAULT_EMPLOYERS: tuple[tuple[str, str], ...] = (
    ("E001", "示例用人单位·甲"),
    ("E002", "示例用人单位·乙"),
)

#: 单个批次最多登记的条目数
MAX_ITEMS_PER_BATCH = 500

#: 各证书状态的中文文案
CERT_STATUS_LABELS = {
    "pending": "待印",
    "issued": "有效（已签发）",
    "void": "作废",
}

BATCH_STATUS_LABELS = {
    "open": "在办",
    "cancelled": "已撤批",
}

WINDOW_STATUS_LABELS = {
    "active": "启用",
    "closed": "停办",
}

EMPLOYER_STATUS_LABELS = {
    "active": "在用",
    "disabled": "停用",
}

VERIFICATION_CODE_STATUS_LABELS = {
    "active": "有效（可核验）",
    "revoked": "已撤回",
}


def db_path() -> Path:
    """返回当前应使用的 SQLite 数据库文件路径（每次调用都读取环境变量）。"""
    raw = os.environ.get("CERT_DB_PATH", "").strip()
    if raw:
        return Path(raw)
    return PROJECT_ROOT / "data" / "certificates.db"
