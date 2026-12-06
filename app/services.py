"""集市换零交接账核心业务逻辑。

窗口分工：
  收钞窗口 —— register_order：登记实收整钞金额，建交接单。
  付钞窗口 —— issue_slip：付钞员领本单唯一付钞条；report_payment：按条回报实付。

规则要点：
  - 实付不得超过实收；实付为 0 即报未付。
  - 止兑先受理的单不能再领付钞条。
  - 已领条未回报时止兑二选一：
      handling=reissue 柜员点清后代报入账、原条作废，立即出退款单；
      handling=pending 先记待核，等实付回报入账后自动出退款单。
  - 退款 = 实收 - 实付；差额为 0 不出退款单，直接结清。
  - 同条同额重报沿用原回执；改报退回（留痕不入账）。
  - 止兑重试返回原受理记录，不会多开退款单。
"""
from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import models
from .models import (
    ORDER_REFUNDED,
    ORDER_REGISTERED,
    ORDER_REPORTED,
    ORDER_SETTLED,
    ORDER_SLIP_ISSUED,
    ORDER_STOP_PENDING,
    SLIP_ACTIVE,
    SLIP_REPORTED,
    SLIP_REVOKED,
    SOURCE_PAYER,
    SOURCE_TELLER,
    STOP_PENDING,
    STOP_REISSUED,
    ExchangeOrder,
    EventLog,
    PaymentReport,
    PaymentSlip,
    RefundSlip,
    StopRequest,
)
from .schemas import cents_to_yuan, yuan_to_cents


class BizError(Exception):
    """业务规则冲突，HTTP 层统一映射为 409（金额超限类由调用方抛 422 语义错误）。

    audit_objects：随异常携带的留痕对象；请求依赖回滚主事务后，会在新事务中
    补提这些对象，保证「改报退回」之类的拒绝记录也能入库可查。
    """

    def __init__(
        self,
        message: str,
        code: str = "biz_conflict",
        status_code: int = 409,
        audit_objects: list | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code
        self.audit_objects = audit_objects or []


# ---------- 编号 ----------

def _order_no(oid: int) -> str:
    return f"ORD{oid:08d}"


def _slip_no(slip_id: int) -> str:
    return f"SLP{slip_id:010d}"


def _receipt_no(rid: int) -> str:
    return f"RCP{rid:010d}"


def _refund_no(rid: int) -> str:
    return f"RFD{rid:010d}"


# ---------- 事件 ----------

def _log(session: Session, order_no: str | None, event_type: str, detail: str) -> None:
    session.add(EventLog(order_no=order_no, event_type=event_type, detail=detail[:500]))


# ---------- 查询辅助 ----------

def get_order_or_404(session: Session, order_no: str) -> ExchangeOrder:
    order = session.scalar(select(ExchangeOrder).where(ExchangeOrder.order_no == order_no))
    if order is None:
        raise BizError(f"交接单 {order_no} 不存在", code="not_found", status_code=404)
    return order


def _active_slip(session: Session, order_id: int) -> PaymentSlip | None:
    return session.scalar(
        select(PaymentSlip).where(
            PaymentSlip.order_id == order_id, PaymentSlip.status == SLIP_ACTIVE
        )
    )


def _accepted_report(session: Session, slip_id: int) -> PaymentReport | None:
    return session.scalar(
        select(PaymentReport).where(
            PaymentReport.slip_id == slip_id, PaymentReport.accepted.is_(True)
        )
    )


def _order_accepted_report(session: Session, order_id: int) -> PaymentReport | None:
    """取本单已入账回报（可能挂在已作废的条上）。"""
    return session.scalar(
        select(PaymentReport)
        .where(PaymentReport.order_id == order_id, PaymentReport.accepted.is_(True))
        .order_by(PaymentReport.id.desc())
    )


def _get_stop(session: Session, order_id: int) -> StopRequest | None:
    return session.scalar(select(StopRequest).where(StopRequest.order_id == order_id))


# ---------- 收钞窗口 ----------

def register_order(session: Session, stall_no: str, collected_yuan: Decimal) -> ExchangeOrder:
    collected = yuan_to_cents(collected_yuan)
    order = ExchangeOrder(
        stall_no=stall_no,
        collected_cents=collected,
        status=ORDER_REGISTERED,
        order_no="",
    )
    session.add(order)
    session.flush()  # 取自增 id
    order.order_no = _order_no(order.id)
    _log(
        session,
        order.order_no,
        "order.registered",
        f"收钞员登记 摊位={stall_no} 实收={cents_to_yuan(collected)}元",
    )
    return order


# ---------- 付钞窗口：领条 ----------

def issue_slip(session: Session, order_no: str) -> PaymentSlip:
    order = get_order_or_404(session, order_no)

    if _get_stop(session, order.id) is not None:
        raise BizError(
            f"单据 {order_no} 已受理止兑，不能再领取付钞条",
            code="stop_accepted",
        )
    if order.status in (ORDER_REFUNDED, ORDER_SETTLED):
        raise BizError(f"单据 {order_no} 已结束（{order.status}），不能再领条")
    if _active_slip(session, order.id) is not None:
        raise BizError(f"单据 {order_no} 已存在有效付钞条，每单仅限一张")

    slip = PaymentSlip(order_id=order.id, status=SLIP_ACTIVE, slip_no="")
    session.add(slip)
    try:
        session.flush()
    except IntegrityError:
        session.rollback()
        raise BizError(f"单据 {order_no} 已存在有效付钞条，每单仅限一张")
    slip.slip_no = _slip_no(slip.id)
    order.status = ORDER_SLIP_ISSUED
    _log(session, order.order_no, "slip.issued", f"付钞员领取付钞条 {slip.slip_no}")
    return slip


# ---------- 付钞窗口：实付回报 ----------

def report_payment(
    session: Session,
    slip_no: str,
    paid_yuan: Decimal,
    source: str = SOURCE_PAYER,
) -> tuple[PaymentReport, bool]:
    """返回 (回报记录, 是否重放沿用原回执)。"""
    slip = session.scalar(select(PaymentSlip).where(PaymentSlip.slip_no == slip_no))
    if slip is None:
        raise BizError(f"付钞条 {slip_no} 不存在", code="not_found", status_code=404)
    order = slip.order
    paid = yuan_to_cents(paid_yuan)

    if slip.status == SLIP_REVOKED:
        raise BizError(
            f"付钞条 {slip_no} 已作废（柜员点清重办），不能再回报",
            code="slip_revoked",
        )

    existing = _accepted_report(session, slip.id)
    if existing is not None:
        if existing.paid_cents == paid:
            # 同条同额重报：沿用原回执，不重复入账。
            _log(
                session,
                order.order_no,
                "report.replayed",
                f"付钞条 {slip_no} 同额重报 {cents_to_yuan(paid)}元，沿用回执 {existing.receipt_no}",
            )
            return existing, True
        # 改报：留痕退回，不动原入账。留痕对象随 BizError 携带，由请求依赖
        # 在主事务回滚后的新事务里补提入库（见 app/database.get_session）。
        rejected = PaymentReport(
            receipt_no=f"REJ-{uuid4().hex[:12].upper()}",
            order_id=order.id,
            slip_id=slip.id,
            slip_no=slip.slip_no,
            paid_cents=paid,
            source=source,
            accepted=False,
            reject_reason=(
                f"改报被退回：本条已入账 {cents_to_yuan(existing.paid_cents)}元，"
                f"回执 {existing.receipt_no} 不可改"
            ),
        )
        reject_event = EventLog(
            order_no=order.order_no,
            event_type="report.rejected",
            detail=(
                f"付钞条 {slip_no} 改报 {cents_to_yuan(paid)}元 被退回，"
                f"原回执 {existing.receipt_no}"
            ),
        )
        raise BizError(
            rejected.reject_reason or "改报被退回",
            code="report_rejected",
            audit_objects=[rejected, reject_event],
        )

    if paid > order.collected_cents:
        raise BizError(
            f"实付 {cents_to_yuan(paid)}元 超过实收 {cents_to_yuan(order.collected_cents)}元",
            code="overpay",
            status_code=422,
        )

    report = PaymentReport(
        receipt_no="",
        order_id=order.id,
        slip_id=slip.id,
        slip_no=slip.slip_no,
        paid_cents=paid,
        source=source,
        accepted=True,
    )
    session.add(report)
    try:
        session.flush()
    except IntegrityError:
        session.rollback()
        raise BizError(f"付钞条 {slip_no} 已有入账回报，请勿重复提交")
    report.receipt_no = _receipt_no(report.id)
    slip.status = SLIP_REPORTED

    stop = _get_stop(session, order.id)
    if stop is not None and stop.handling == STOP_PENDING:
        # 待核单等到回报：核实金额后办退款/结清。
        _settle(session, order, report, stop)
    else:
        order.status = ORDER_REPORTED
    _log(
        session,
        order.order_no,
        "report.accepted",
        f"付钞条 {slip_no} 实付回报入账 {cents_to_yuan(paid)}元"
        + ("（报未付）" if paid == 0 else "")
        + f"，回执 {report.receipt_no}",
    )
    return report, False


# ---------- 止兑 ----------

def request_stop(
    session: Session,
    order_no: str,
    handling: str,
    counted_paid_yuan: Decimal | None,
    note: str | None,
) -> tuple[StopRequest, RefundSlip | None, bool]:
    """返回 (止兑记录, 退款单或None, 是否重放原受理)。"""
    order = get_order_or_404(session, order_no)

    existing_stop = _get_stop(session, order.id)
    if existing_stop is not None:
        # 已受理过止兑：同方式重试原封返回；换方式则明确拒绝，
        # 避免撞 stop_requests 唯一约束冒出 500。
        if existing_stop.handling != handling:
            raise BizError(
                f"单据 {order_no} 已按 {existing_stop.handling} 方式受理止兑，"
                "不能改用另一种方式；如需变更请走人工核查",
                code="stop_handling_conflict",
            )
        # 止兑重试：原封不动返回，不重开退款单。
        _log(session, order.order_no, "stop.replayed", "止兑重试，沿用原受理记录")
        return existing_stop, order.refund, True

    if order.status in (ORDER_REFUNDED, ORDER_SETTLED):
        raise BizError(f"单据 {order_no} 已结束，无需止兑")

    if handling == STOP_REISSUED:
        if counted_paid_yuan is None:
            raise BizError(
                "handling=reissue 必须提供柜员点清金额 counted_paid_yuan",
                code="bad_request",
                status_code=422,
            )
        counted = yuan_to_cents(counted_paid_yuan)
        if counted > order.collected_cents:
            raise BizError(
                f"点清金额 {cents_to_yuan(counted)}元 超过实收 "
                f"{cents_to_yuan(order.collected_cents)}元",
                code="overpay",
                status_code=422,
            )

        stop = StopRequest(order_id=order.id, handling=STOP_REISSUED, note=note)
        session.add(stop)
        session.flush()
        _log(
            session,
            order.order_no,
            "stop.reissue_accepted",
            f"受理止兑（柜员点清重办）点清实付={cents_to_yuan(counted)}元",
        )

        slip = _active_slip(session, order.id)
        prior_report = _order_accepted_report(session, order.id)

        if slip is not None:
            # 情形一：已领条但未回报 → 原条作废，柜员点清金额代报入账。
            slip.status = SLIP_REVOKED
            slip.revoked_at = models.utcnow()
            report = PaymentReport(
                receipt_no="",
                order_id=order.id,
                slip_id=slip.id,
                slip_no=slip.slip_no,
                paid_cents=counted,
                source=SOURCE_TELLER,
                accepted=True,
            )
            session.add(report)
            session.flush()
            report.receipt_no = _receipt_no(report.id)
            _log(
                session,
                order.order_no,
                "slip.revoked",
                f"柜员点清，原付钞条 {slip.slip_no} 作废，代报入账回执 {report.receipt_no}",
            )
        elif prior_report is not None:
            # 情形二：实付已回报入账 → 回报即核实依据，点清金额必须与入账一致。
            if prior_report.paid_cents != counted:
                raise BizError(
                    f"点清金额 {cents_to_yuan(counted)}元 与已入账实付 "
                    f"{cents_to_yuan(prior_report.paid_cents)}元 不一致；"
                    "已入账回报不可改，如有出入请走人工核查",
                    code="count_mismatch",
                    status_code=422,
                )
            report = prior_report
            _log(
                session,
                order.order_no,
                "stop.verified_with_report",
                f"点清金额与入账回报一致（回执 {report.receipt_no}），直接核实结算",
            )
        else:
            # 情形三：从未领条 → 建 revoked 占位条，按点清金额（通常为 0）代报。
            report = PaymentReport(
                receipt_no="",
                order_id=order.id,
                slip_id=_placeholder_slip_id(session, order),
                slip_no="-",
                paid_cents=counted,
                source=SOURCE_TELLER,
                accepted=True,
            )
            session.add(report)
            session.flush()
            report.receipt_no = _receipt_no(report.id)
            _log(
                session,
                order.order_no,
                "report.teller_accepted",
                f"未领条止兑，柜员代报 {cents_to_yuan(counted)}元，回执 {report.receipt_no}",
            )

        refund = _settle(session, order, report, stop)
        return stop, refund, False

    # handling == pending：先记待核
    stop = StopRequest(order_id=order.id, handling=STOP_PENDING, note=note)
    session.add(stop)
    session.flush()
    order.status = ORDER_STOP_PENDING
    _log(
        session,
        order.order_no,
        "stop.pending_accepted",
        "受理止兑（待核），等实付回报入账后再办退款",
    )
    return stop, None, False


def _placeholder_slip_id(session: Session, order: ExchangeOrder) -> int:
    """未领条直接止兑时，为满足外键建一条 revoked 占位条。"""
    slip = PaymentSlip(order_id=order.id, status=SLIP_REVOKED, slip_no="")
    session.add(slip)
    session.flush()
    slip.slip_no = _slip_no(slip.id)
    slip.revoked_at = models.utcnow()
    return slip.id


def _settle(
    session: Session,
    order: ExchangeOrder,
    report: PaymentReport,
    stop: StopRequest,
) -> RefundSlip | None:
    """金额核实后结算：差额>0 出退款单；差额=0 直接结清。已有退款单则原样返回。"""
    if order.refund is not None:
        return order.refund

    diff = order.collected_cents - report.paid_cents
    if diff > 0:
        refund = RefundSlip(
            refund_no="",
            order_id=order.id,
            collected_cents=order.collected_cents,
            paid_cents=report.paid_cents,
            refund_cents=diff,
        )
        session.add(refund)
        session.flush()
        refund.refund_no = _refund_no(refund.id)
        order.status = ORDER_REFUNDED
        _log(
            session,
            order.order_no,
            "refund.issued",
            f"出退款单 {refund.refund_no} 实收 {cents_to_yuan(order.collected_cents)}"
            f"-实付 {cents_to_yuan(report.paid_cents)}=退 {cents_to_yuan(diff)}元",
        )
        return refund

    order.status = ORDER_SETTLED
    _log(
        session,
        order.order_no,
        "order.settled",
        f"实收=实付={cents_to_yuan(order.collected_cents)}元，差额为零，结清",
    )
    return None


# ---------- 查询 ----------

def list_orders(session: Session) -> list[ExchangeOrder]:
    return list(session.scalars(select(ExchangeOrder).order_by(ExchangeOrder.id)))


def list_events(session: Session, order_no: str | None) -> list[EventLog]:
    stmt = select(EventLog).order_by(EventLog.id)
    if order_no:
        stmt = stmt.where(EventLog.order_no == order_no)
    return list(session.scalars(stmt))


def list_reports(session: Session, order_no: str | None) -> list[PaymentReport]:
    stmt = select(PaymentReport).order_by(PaymentReport.id)
    if order_no:
        order = session.scalar(
            select(ExchangeOrder).where(ExchangeOrder.order_no == order_no)
        )
        if order is None:
            raise BizError(f"交接单 {order_no} 不存在", code="not_found", status_code=404)
        stmt = stmt.where(PaymentReport.order_id == order.id)
    return list(session.scalars(stmt))
