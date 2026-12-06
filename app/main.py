"""FastAPI 入口：建表、异常映射、路由挂载。"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .database import Base, engine
from .routers import router
from .services import BizError

# 导入模型以注册 ORM 与部分唯一索引 DDL
from . import models as _models  # noqa: F401


@asynccontextmanager
async def lifespan(_app: FastAPI):
    Base.metadata.create_all(bind=engine)
    yield


app = FastAPI(
    title="集市换零交接账",
    version="1.0.0",
    description=(
        "两个窗口的换零交接系统：收钞窗口登记实收整钞，付钞窗口凭唯一付钞条交钱并回报实付；"
        "支持止兑（点清重办 / 待核）、按实收-实付出退款单、同条同额重放与改报退回。"
        "金额单位为元，最多两位小数。"
    ),
    lifespan=lifespan,
)


@app.exception_handler(BizError)
async def _biz_error_handler(_request: Request, exc: BizError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.message, "code": exc.code},
    )


@app.get("/health", tags=["系统"], summary="健康检查")
def health() -> dict[str, str]:
    return {"status": "ok"}


app.include_router(router)
