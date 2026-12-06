"""pytest 公共夹具：固定临时 SQLite 库，每个测试前后重建全部表与索引。

注意：app.database 的引擎在模块导入时读取环境变量，因此库路径必须在
任何 app.* 模块被导入之前就设置好（见本文件顶部的 os.environ 赋值）。
"""
from __future__ import annotations

import os
import tempfile

_TMP_DB = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_TMP_DB.close()
os.environ["MARKET_DB_URL"] = f"sqlite:///{_TMP_DB.name}"
os.environ["MARKET_DB_PATH"] = _TMP_DB.name

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.database import Base, engine  # noqa: E402
from app.main import app  # noqa: E402
from app import models as _models  # noqa: E402,F401  注册 ORM 与 DDL 监听


@pytest.fixture()
def client():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)

    with engine.connect() as conn:
        index_names = {
            row[0]
            for row in conn.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
    assert "ux_slip_one_active_per_order" in index_names
    assert "ux_report_one_accepted_per_slip" in index_names

    with TestClient(app) as c:
        yield c

    Base.metadata.drop_all(bind=engine)


def pytest_sessionfinish(session, exitstatus):  # pragma: no cover - 清理临时文件
    try:
        os.unlink(_TMP_DB.name)
    except OSError:
        pass
