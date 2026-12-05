"""pytest 公共夹具：每个测试使用独立的临时 SQLite 文件。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture
def db_file(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "certificates-test.db"
    monkeypatch.setenv("CERT_DB_PATH", str(path))
    from app import db

    db.init_db()  # 建表 + 预置窗口；service 层直调的测试也依赖它
    return path


@pytest.fixture
def client(db_file):
    # 延迟导入，确保环境变量已设置
    from fastapi.testclient import TestClient

    from app import db
    from app.main import app

    db.init_db()
    with TestClient(app) as tc:
        yield tc


@pytest.fixture
def api():
    """直接返回 service 层模块，便于并发测试。"""
    from app import services

    return services
