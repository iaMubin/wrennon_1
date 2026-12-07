"""Agent review queue for customer return requests (approval is not a refund)."""

from __future__ import annotations

import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.auth.access import require_permission
from app.db.models import Agent, AuditLog
from app.db.session import get_db
from app.db.store_models import StoreOrder, StoreReturnRequest

router = APIRouter(prefix="/api/agent/store/returns", tags=["store returns"])


class ReturnReviewIn(BaseModel):
    status: Literal["approved", "rejected"]


def _serialize(row: StoreReturnRequest, order: StoreOrder | None) -> dict:
    return {
        "return_id": row.return_id, "order_id": row.order_id, "status": row.status,
        "reason": row.reason, "customer_email": order.email if order else None,
        "created_at": row.created_at.isoformat(), "reviewed_by": row.reviewed_by,
        "reviewed_at": row.reviewed_at.isoformat() if row.reviewed_at else None,
    }


@router.get("")
def list_return_requests(
    status: str | None = Query(default=None, pattern="^(pending|approved|rejected)$"),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db), agent: Agent = Depends(require_permission("manage_store_returns")),
):
    query = db.query(StoreReturnRequest)
    if status:
        query = query.filter(StoreReturnRequest.status == status)
    rows = query.order_by(StoreReturnRequest.created_at.desc()).limit(limit).all()
    orders = {o.order_id: o for o in db.query(StoreOrder).filter(StoreOrder.order_id.in_([r.order_id for r in rows])).all()} if rows else {}
    return {"return_requests": [_serialize(row, orders[row.order_id]) for row in rows if row.order_id in orders]}


@router.patch("/{return_id}")
def review_return_request(
    return_id: str, payload: ReturnReviewIn,
    db: Session = Depends(get_db), agent: Agent = Depends(require_permission("manage_store_returns")),
):
    row = db.query(StoreReturnRequest).filter_by(return_id=return_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Return request not found")
    if row.status != "pending":
        raise HTTPException(status_code=409, detail=f"A {row.status} request cannot be reviewed again")
    row.status = payload.status
    if payload.status == "rejected":
        row.active_order_id = None
    row.reviewed_by = agent.username
    row.reviewed_at = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    db.add(AuditLog(actor_username=agent.username, action=f"store_return_{payload.status}", target_username=row.return_id,
                    details=f"order={row.order_id}"))
    db.commit()
    order = db.query(StoreOrder).filter_by(order_id=row.order_id).first()
    return _serialize(row, order)
