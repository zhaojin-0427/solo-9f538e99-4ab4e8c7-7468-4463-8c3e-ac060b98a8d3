"""ORM 数据模型。

金额一律以「分」的整数存储，避免浮点误差。
业务状态用短字符串保存，约束说明见各表注释。
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    DDL,
    ForeignKey,
    Index,
    Integer,
    String,
    event,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# 单据状态
ORDER_REGISTERED = "registered"          # 已登记实收，等付钞条
ORDER_SLIP_ISSUED = "slip_issued"        # 已发唯一付钞条
ORDER_REPORTED = "reported"              # 实付已回报
ORDER_STOP_PENDING = "stop_pending"      # 止兑待核（已领条未回报，先记待核）
ORDER_REFUNDED = "refunded"              # 已出退款单（差额>0）
ORDER_SETTLED = "settled"                # 已结清（差额=0 或 无需退款）

ORDER_STATUSES = {
    ORDER_REGISTERED,
    ORDER_SLIP_ISSUED,
    ORDER_REPORTED,
    ORDER_STOP_PENDING,
    ORDER_REFUNDED,
    ORDER_SETTLED,
}

# 付钞条状态
SLIP_ACTIVE = "active"        # 已领条，等待实付回报
SLIP_REPORTED = "reported"    # 实付已回报
SLIP_REVOKED = "revoked"      # 柜员点清后重办，原条作废

SLIP_STATUSES = {SLIP_ACTIVE, SLIP_REPORTED, SLIP_REVOKED}

# 实付回报来源
SOURCE_PAYER = "payer"        # 付钞员按条回报
SOURCE_TELLER = "teller"      # 柜员点清后代报

# 止兑处理方式（对外/对内取值保持一致）
STOP_PENDING = "pending"      # 先记待核，等回报入账再办退款
STOP_REISSUED = "reissue"     # 柜员点清后重办，原条作废


class ExchangeOrder(Base):
    """换零交接单（一个摊主一笔）。"""

    __tablename__ = "exchange_orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    order_no: Mapped[str] = mapped_column(String(20), unique=True, index=True, nullable=False)
    stall_no: Mapped[str] = mapped_column(String(32), nullable=False)
    collected_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=ORDER_REGISTERED)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )

    slips: Mapped[list["PaymentSlip"]] = relationship(
        back_populates="order", cascade="all, delete-orphan"
    )
    reports: Mapped[list["PaymentReport"]] = relationship(
        back_populates="order", cascade="all, delete-orphan"
    )
    refund: Mapped["RefundSlip | None"] = relationship(
        back_populates="order", cascade="all, delete-orphan", uselist=False
    )

    __table_args__ = (
        CheckConstraint("collected_cents > 0", name="ck_order_collected_positive"),
        CheckConstraint(f"status IN {tuple(sorted(ORDER_STATUSES))}", name="ck_order_status"),
    )


class PaymentSlip(Base):
    """付钞条：每单最多一张「有效」条；重办时旧条作废再开新条。"""

    __tablename__ = "payment_slips"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slip_no: Mapped[str] = mapped_column(String(24), unique=True, index=True, nullable=False)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("exchange_orders.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(12), nullable=False, default=SLIP_ACTIVE)
    issued_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    order: Mapped[ExchangeOrder] = relationship(back_populates="slips")

    # 部分唯一索引（见 app/events 外的 DDL 监听）保证每单仅一张 active 条；
    # 这里保留普通索引用于按单查条。
    __table_args__ = (
        Index("ix_slip_order_status", "order_id", "status"),
        CheckConstraint(f"status IN {tuple(sorted(SLIP_STATUSES))}", name="ck_slip_status"),
    )


class PaymentReport(Base):
    """实付回报记录。

    - 同条同额重报：accepted=1 并复用原回执号（receipt_no 相同）。
    - 改报：accepted=0 退回，不改动既有入账。
    - 一张有效条最多一条 accepted=1 的回报（部分唯一索引保证）。
    """

    __tablename__ = "payment_reports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    receipt_no: Mapped[str] = mapped_column(String(24), unique=True, index=True, nullable=False)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("exchange_orders.id", ondelete="CASCADE"), nullable=False
    )
    slip_id: Mapped[int] = mapped_column(
        ForeignKey("payment_slips.id", ondelete="CASCADE"), nullable=False
    )
    slip_no: Mapped[str] = mapped_column(String(24), nullable=False)
    paid_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    source: Mapped[str] = mapped_column(String(10), nullable=False, default=SOURCE_PAYER)
    accepted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    replayed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    reject_reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    order: Mapped[ExchangeOrder] = relationship(back_populates="reports")

    __table_args__ = (
        CheckConstraint("paid_cents >= 0", name="ck_report_paid_non_negative"),
        CheckConstraint(f"source IN ('{SOURCE_PAYER}', '{SOURCE_TELLER}')", name="ck_report_source"),
        Index("ix_report_order", "order_id"),
    )


class RefundSlip(Base):
    """退款单：止兑核实后按 实收-实付 出，一单最多一张，差额为 0 不出单只结清。"""

    __tablename__ = "refund_slips"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    refund_no: Mapped[str] = mapped_column(String(24), unique=True, index=True, nullable=False)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("exchange_orders.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    collected_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    paid_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    refund_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    order: Mapped[ExchangeOrder] = relationship(back_populates="refund")

    __table_args__ = (
        CheckConstraint("refund_cents >= 0", name="ck_refund_non_negative"),
        CheckConstraint(
            "refund_cents = collected_cents - paid_cents", name="ck_refund_amount_formula"
        ),
    )


class EventLog(Base):
    """操作事件流，所有登记/领条/回报/止兑/退款均留痕，便于审计回放。"""

    __tablename__ = "event_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    order_no: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    detail: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class StopRequest(Base):
    """止兑受理记录：一单只受理一次；重试返回原记录，不多开退款单。"""

    __tablename__ = "stop_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("exchange_orders.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    handling: Mapped[str] = mapped_column(String(12), nullable=False)
    note: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    __table_args__ = (
        CheckConstraint(
            f"handling IN ('{STOP_PENDING}', '{STOP_REISSUED}')", name="ck_stop_handling"
        ),
    )


# SQLite 部分唯一索引：每单最多一张有效付钞条；每张条最多一条被采纳的回报。
# 用 IF NOT EXISTS，create_all 重复执行也安全。
event.listen(
    PaymentSlip.__table__,
    "after_create",
    DDL(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_slip_one_active_per_order "
        "ON payment_slips(order_id) WHERE status = 'active'"
    ),
)
event.listen(
    PaymentReport.__table__,
    "after_create",
    DDL(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_report_one_accepted_per_slip "
        "ON payment_reports(slip_id) WHERE accepted = 1"
    ),
)
