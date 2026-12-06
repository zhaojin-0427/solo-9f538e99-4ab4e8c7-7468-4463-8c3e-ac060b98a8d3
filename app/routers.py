"""HTTP 路由：收钞窗口、付钞窗口、柜员止兑、查询审计四组接口。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from . import services
from .database import get_session
from .models import SOURCE_PAYER, ExchangeOrder, PaymentReport, PaymentSlip
from .scheduling import KIND_SLIP, KIND_STOP, request_queue
from .schemas import (
    EventOut,
    OrderOut,
    RefundOut,
    RegisterIn,
    ReportIn,
    ReportOut,
    SlipOut,
    StopIn,
    StopOut,
    cents_to_yuan,
)

router = APIRouter()


# ---------- 序列化 ----------

def _slip_out(slip: PaymentSlip | None) -> SlipOut | None:
    if slip is None:
        return None
    return SlipOut(slip_no=slip.slip_no, status=slip.status, issued_at=slip.issued_at)


def _report_out(report: PaymentReport | None) -> ReportOut | None:
    if report is None:
        return None
    return ReportOut(
        receipt_no=report.receipt_no,
        slip_no=report.slip_no,
        paid_yuan=cents_to_yuan(report.paid_cents),
        source=report.source,
        accepted=report.accepted,
        replayed=report.replayed,
        reject_reason=report.reject_reason,
        created_at=report.created_at,
    )


def _refund_out(refund) -> RefundOut | None:
    if refund is None:
        return None
    return RefundOut(
        refund_no=refund.refund_no,
        collected_yuan=cents_to_yuan(refund.collected_cents),
        paid_yuan=cents_to_yuan(refund.paid_cents),
        refund_yuan=cents_to_yuan(refund.refund_cents),
        created_at=refund.created_at,
    )


def _order_out(session: Session, order: ExchangeOrder) -> OrderOut:
    active = services._active_slip(session, order.id)
    accepted = services._order_accepted_report(session, order.id)
    return OrderOut(
        order_no=order.order_no,
        stall_no=order.stall_no,
        collected_yuan=cents_to_yuan(order.collected_cents),
        status=order.status,
        created_at=order.created_at,
        updated_at=order.updated_at,
        active_slip=_slip_out(active),
        accepted_report=_report_out(accepted),
        refund=_refund_out(order.refund),
    )


# ---------- 收钞窗口 ----------

@router.post(
    "/cashier/orders",
    response_model=OrderOut,
    status_code=status.HTTP_201_CREATED,
    tags=["收钞窗口"],
    summary="收钞员登记实收金额，建交接单",
)
def register(payload: RegisterIn, session: Session = Depends(get_session)):
    order = services.register_order(session, payload.stall_no, payload.collected_yuan)
    return _order_out(session, order)


# ---------- 付钞窗口 ----------

@router.post(
    "/payer/slips",
    response_model=SlipOut,
    status_code=status.HTTP_201_CREATED,
    tags=["付钞窗口"],
    summary="付钞员领取本单唯一付钞条（已止兑的单拒绝领条）",
)
def issue_slip(order_no: str, session: Session = Depends(get_session)):
    # 进程内顺序闸：同单若有止兑请求在队，先让止兑办理，本请求随后按
    # 原规则（已受理止兑则 409 stop_accepted，否则正常发条）处理。
    with request_queue.gate(KIND_SLIP, order_no):
        slip = services.issue_slip(session, order_no)
    return _slip_out(slip)


@router.post(
    "/payer/reports",
    response_model=ReportOut,
    status_code=status.HTTP_201_CREATED,
    tags=["付钞窗口"],
    summary="付钞员按条回报实付（可少付或报未付，不得超实收）",
)
def report(payload: ReportIn, session: Session = Depends(get_session)):
    report, replayed = services.report_payment(
        session, payload.slip_no, payload.paid_yuan, source=SOURCE_PAYER
    )
    out = _report_out(report)
    out.replayed = replayed
    return out


# ---------- 柜员窗口：止兑 ----------

@router.post(
    "/teller/stop",
    response_model=StopOut,
    status_code=status.HTTP_201_CREATED,
    tags=["柜员窗口"],
    summary="摊主放弃办止兑：reissue=柜员点清重办 / pending=先记待核，二选一",
)
def stop(payload: StopIn, session: Session = Depends(get_session)):
    # 止兑在顺序闸中始终可办且优先于同单排队中的领条；闸口只排开始顺序，
    # 止兑能否受理仍由 services.request_stop 的原规则决定。
    with request_queue.gate(KIND_STOP, payload.order_no):
        stop_req, refund, replayed = services.request_stop(
            session,
            payload.order_no,
            payload.handling,
            payload.counted_paid_yuan,
            payload.note,
        )
        order = services.get_order_or_404(session, payload.order_no)
    return StopOut(
        order_no=order.order_no,
        status=order.status,
        handling=stop_req.handling,
        note=stop_req.note,
        created_at=stop_req.created_at,
        replayed=replayed,
        refund=_refund_out(refund),
    )


# ---------- 查询 / 审计 ----------

@router.get(
    "/orders",
    response_model=list[OrderOut],
    tags=["查询审计"],
    summary="全部交接单（含状态、有效条、入账回报、退款单）",
)
def list_orders(session: Session = Depends(get_session)):
    return [_order_out(session, o) for o in services.list_orders(session)]


@router.get(
    "/orders/{order_no}",
    response_model=OrderOut,
    tags=["查询审计"],
    summary="按单号查交接单",
)
def get_order(order_no: str, session: Session = Depends(get_session)):
    return _order_out(session, services.get_order_or_404(session, order_no))


@router.get(
    "/reports",
    response_model=list[ReportOut],
    tags=["查询审计"],
    summary="收付回报流水（可按单号过滤，含被退回的改报记录）",
)
def list_reports(order_no: str | None = None, session: Session = Depends(get_session)):
    return [_report_out(r) for r in services.list_reports(session, order_no)]


@router.get(
    "/events",
    response_model=list[EventOut],
    tags=["查询审计"],
    summary="操作事件流（可按单号过滤）",
)
def list_events(order_no: str | None = None, session: Session = Depends(get_session)):
    return services.list_events(session, order_no)
