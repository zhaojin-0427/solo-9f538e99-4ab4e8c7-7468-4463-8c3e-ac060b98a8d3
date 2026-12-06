"""SQLite 引擎与会话管理。

每个事务都以 BEGIN IMMEDIATE 开始：事务一开启即获取数据库级写锁，
并发请求在 busy_timeout 内排队，保证同一单据的「读状态-判断-写入」
整个流程串行执行，不会出现两个请求同时领到付钞条之类的竞态。
"""
from __future__ import annotations

import os

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker

DB_PATH = os.environ.get("MARKET_DB_PATH", "/data/market.db")
DB_URL = os.environ.get("MARKET_DB_URL", f"sqlite:///{DB_PATH}")


class Base(DeclarativeBase):
    pass


engine = create_engine(
    DB_URL,
    connect_args={"check_same_thread": False, "timeout": 30},
    future=True,
)


@event.listens_for(engine, "connect")
def _sqlite_pragmas(dbapi_connection, _connection_record):
    # 关闭 pysqlite 自带的隐式 BEGIN，改由 begin 事件显式控制事务起点。
    dbapi_connection.isolation_level = None
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA busy_timeout=30000")
    cursor.close()


@event.listens_for(engine, "begin")
def _begin_immediate(conn):
    conn.exec_driver_sql("BEGIN IMMEDIATE")


SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)


def get_session():
    """FastAPI 依赖：每请求一个事务，正常结束提交，异常回滚。

    若抛出的是携带留痕对象的 BizError（如改报退回），主事务回滚后另开
    新事务补提留痕，保证拒绝记录可审计。
    """
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception as exc:
        session.rollback()
        audit_objects = getattr(exc, "audit_objects", None)
        if audit_objects:
            audit_session = SessionLocal()
            try:
                audit_session.add_all(audit_objects)
                audit_session.commit()
            finally:
                audit_session.close()
        raise
    finally:
        session.close()
