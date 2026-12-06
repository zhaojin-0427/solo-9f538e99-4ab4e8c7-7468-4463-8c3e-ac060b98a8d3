"""请求/响应模型。金额对外用「元」两位小数（字符串或正数），内部转整数分。"""
from __future__ import annotations

from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

from pydantic import BaseModel, Field, field_validator

# 业务允许的最大金额（分），纯属防御性上限
MAX_CENTS = 100_000_000


def yuan_to_cents(value: Decimal) -> int:
    cents = (value * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return int(cents)


class RegisterIn(BaseModel):
    stall_no: str = Field(min_length=1, max_length=32, description="摊位号")
    collected_yuan: Decimal = Field(gt=0, description="收钞员登记的实收金额（元）")

    @field_validator("collected_yuan")
    @classmethod
    def _check_precision(cls, v: Decimal) -> Decimal:
        if -v.as_tuple().exponent > 2:
            raise ValueError("金额最多两位小数")
        cents = yuan_to_cents(v)
        if cents > MAX_CENTS:
            raise ValueError("金额超出上限")
        return v


class ReportIn(BaseModel):
    slip_no: str = Field(min_length=1, max_length=24, description="付钞条号")
    paid_yuan: Decimal = Field(ge=0, description="实付金额（元），0 表示报未付")

    @field_validator("paid_yuan")
    @classmethod
    def _check_precision(cls, v: Decimal) -> Decimal:
        if -v.as_tuple().exponent > 2:
            raise ValueError("金额最多两位小数")
        if yuan_to_cents(v) > MAX_CENTS:
            raise ValueError("金额超出上限")
        return v


class TellerReissueIn(BaseModel):
    order_no: str = Field(min_length=1, max_length=20)
    counted_paid_yuan: Decimal = Field(ge=0, description="柜员点清的已付金额（元），0=分文未付")

    @field_validator("counted_paid_yuan")
    @classmethod
    def _check_precision(cls, v: Decimal) -> Decimal:
        if -v.as_tuple().exponent > 2:
            raise ValueError("金额最多两位小数")
        return v


class StopIn(BaseModel):
    order_no: str = Field(min_length=1, max_length=20)
    handling: str = Field(description="pending=先记待核；reissue=柜员点清后重办")
    counted_paid_yuan: Decimal | None = Field(
        default=None, ge=0, description="handling=reissue 时必填，柜员点清金额（元）"
    )
    note: str | None = Field(default=None, max_length=200)

    @field_validator("handling")
    @classmethod
    def _check_handling(cls, v: str) -> str:
        if v not in ("pending", "reissue"):
            raise ValueError("handling 只能是 pending 或 reissue")
        return v

    @field_validator("counted_paid_yuan")
    @classmethod
    def _check_precision(cls, v: Decimal | None) -> Decimal | None:
        if v is not None and -v.as_tuple().exponent > 2:
            raise ValueError("金额最多两位小数")
        return v


class SlipOut(BaseModel):
    slip_no: str
    status: str
    issued_at: datetime


class ReportOut(BaseModel):
    receipt_no: str
    slip_no: str
    paid_yuan: str
    source: str
    accepted: bool
    replayed: bool
    reject_reason: str | None = None
    created_at: datetime


class RefundOut(BaseModel):
    refund_no: str
    collected_yuan: str
    paid_yuan: str
    refund_yuan: str
    created_at: datetime


class OrderOut(BaseModel):
    order_no: str
    stall_no: str
    collected_yuan: str
    status: str
    created_at: datetime
    updated_at: datetime
    active_slip: SlipOut | None = None
    accepted_report: ReportOut | None = None
    refund: RefundOut | None = None


class StopOut(BaseModel):
    order_no: str
    status: str
    handling: str
    note: str | None = None
    created_at: datetime
    replayed: bool = False
    refund: RefundOut | None = None


class EventOut(BaseModel):
    id: int
    order_no: str | None
    event_type: str
    detail: str
    created_at: datetime


def cents_to_yuan(cents: int) -> str:
    return f"{cents / 100:.2f}"
