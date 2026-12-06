import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "test_night.db"
    monkeypatch.setenv("DB_PATH", str(db_file))
    # 确保以干净的模块状态读取新的 DB_PATH
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            del sys.modules[name]
    from fastapi.testclient import TestClient

    from app.main import app
    from app import db as db_mod

    db_mod.init_db()
    with TestClient(app) as c:
        yield c
