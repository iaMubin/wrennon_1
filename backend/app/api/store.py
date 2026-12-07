"""
Public storefront API (mounted at /api/store).

- GET  /api/store/products[?category=]      catalog with live per-size stock
- GET  /api/store/products/{product_id}
- POST /api/store/orders                    checkout (server-side prices, atomic stock)
- GET  /api/store/orders/{order_id}?email=  order tracking (email must match)
"""

from __future__ import annotations

from typing import List, Optional
import hashlib

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.db.session import get_db
from app.limiter import limiter
from app.services import customer_auth as auth
from app.services import ratelimit
from app.services import store_actions as actions_svc
from app.services import store_context as ctx_svc
from app.services import store_demo as demo
from app.services import store_proactive as proactive
from app.services import store_service as svc

router = APIRouter(tags=["store"])

_EMAIL = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"


class OrderItemIn(BaseModel):
    product_id: str = Field(min_length=1, max_length=32)
    size: str = Field(min_length=1, max_length=16)
    quantity: int = Field(ge=1, le=svc.MAX_QTY)


class OrderIn(BaseModel):
    email: str = Field(pattern=_EMAIL, max_length=254)
    name: str = Field(min_length=1, max_length=200)
    phone: Optional[str] = Field(default=None, max_length=40)
    address: str = Field(min_length=1, max_length=300)
    city: str = Field(min_length=1, max_length=120)
    zip: str = Field(min_length=1, max_length=32)
    country: Optional[str] = Field(default=None, max_length=80)
    items: List[OrderItemIn] = Field(min_length=1, max_length=svc.MAX_LINES)


@router.get("/products")
def list_products(category: Optional[str] = Query(default=None, max_length=32), db: Session = Depends(get_db)):
    return {"products": svc.list_products(db, category)}


@router.get("/products/{product_id}")
def get_product(product_id: str, db: Session = Depends(get_db)):
    product = svc.get_product(db, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    return product


@router.post("/orders", status_code=201)
@limiter.limit("10/minute")
def create_order(request: Request, background_tasks: BackgroundTasks, payload: OrderIn, db: Session = Depends(get_db), authorization: Optional[str] = Header(default=None)):
    signed_in = auth.customer_email_from_header(authorization)  # a signed-in customer always orders as themselves
    order_email = signed_in or payload.email
    try:
        order = svc.create_order(
            db, email=order_email, name=payload.name, address=payload.address, city=payload.city,
            zip_code=payload.zip, phone=payload.phone, country=payload.country,
            items=[i.model_dump() for i in payload.items],
        )
    except svc.StoreError as e:
        status = 409 if e.code in ("out_of_stock", "busy") else 422
        raise HTTPException(status_code=status, detail={"code": e.code, "message": str(e)})
    try:
        from app.db.tenancy import DEFAULT_TENANT_ID
        from app.services.crm_attribution import attribute_order_to_crm
        from app.services.webhooks import deliver_webhook_delivery

        attr = attribute_order_to_crm(
            db,
            DEFAULT_TENANT_ID,
            external_order_id=str(order.order_id),
            amount=float(getattr(order, "total", 0.0) or 0.0),
            currency=str(getattr(order, "currency", "USD") or "USD"),
            email=order_email,
            phone=payload.phone,
        )
        db.commit()
        for did in attr.get("delivery_ids") or []:
            background_tasks.add_task(deliver_webhook_delivery, did, DEFAULT_TENANT_ID)
    except Exception as exc:
        db.rollback()
        from app.logger import logger
        logger.debug("CRM checkout attribution skipped for order %s: %s", getattr(order, "order_id", "?"), exc)
    return svc.order_to_dict(order, include_email=True)


# Order ids are sequential (1001, 1002, ...), so "order id + email" is the only secret. Without
# a failure budget anyone who knows a victim's email can walk the id space and read their name,
# address and phone. Only FAILED lookups are counted; the same generic 404 is returned either way.
_TRACK_WINDOW = 3600
_TRACK_LIMITS = {"ip": 20, "email": 6, "order": 15}


def _h(v: str) -> str:
    return hashlib.sha256(v.strip().lower().encode()).hexdigest()[:24]


@router.get("/orders/{order_id}")
@limiter.limit("30/minute")
async def track_order(request: Request, response: Response, order_id: str, email: str = Query(min_length=3, max_length=254),
                      db: Session = Depends(get_db)):
    ip = request.client.host if request.client else "unknown"
    keys = {"ip": f"trk_fail:i:{ip}", "email": f"trk_fail:e:{_h(email)}", "order": f"trk_fail:o:{_h(order_id)}"}
    for name, key in keys.items():
        if await ratelimit.peek(key) >= _TRACK_LIMITS[name]:
            raise HTTPException(status_code=429, detail="Too many attempts. Please try again later.")
    order = await run_in_threadpool(svc.get_order, db, order_id, email)
    if not order:  # same answer for "no such order" and "wrong email"
        for key in keys.values():
            await ratelimit.hit(key, _TRACK_WINDOW)
        raise HTTPException(status_code=404, detail="Order not found")
    response.headers["Cache-Control"] = "no-store"   # the body contains name/address/phone
    return svc.order_to_dict(order, include_email=True)


# ----------------------------------------------------------- customer accounts
class RegisterIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    email: str = Field(pattern=_EMAIL, max_length=254)
    password: str = Field(min_length=8, max_length=128)


class LoginIn(BaseModel):
    email: str = Field(pattern=_EMAIL, max_length=254)
    password: str = Field(min_length=1, max_length=128)


class ReturnRequestIn(BaseModel):
    reason: str = Field(min_length=3, max_length=1000)


def _return_dict(r) -> dict:
    return {
        "return_id": r.return_id, "order_id": r.order_id, "reason": r.reason,
        "status": r.status, "created_at": r.created_at.isoformat(),
        "reviewed_at": r.reviewed_at.isoformat() if r.reviewed_at else None,
    }


@router.post("/orders/{order_id}/returns", status_code=201)
@limiter.limit("5/minute")
def request_order_return(
    request: Request,
    order_id: str,
    payload: ReturnRequestIn,
    authorization: Optional[str] = Header(default=None),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    db: Session = Depends(get_db),
):
    """Request a return review for a delivered order. This endpoint never issues a refund."""
    import datetime
    import re
    import uuid
    from sqlalchemy.exc import IntegrityError
    from app.config import settings
    from app.db.store_models import StoreOrder, StoreOrderEvent, StoreReturnRequest

    email = auth.customer_email_from_header(authorization)
    if not email:
        raise HTTPException(status_code=401, detail="Please sign in.")
    if not idempotency_key or not re.fullmatch(r"[A-Za-z0-9._:-]{8,128}", idempotency_key):
        raise HTTPException(status_code=400, detail="A valid Idempotency-Key header is required.")
    customer = svc.customer_by_email(db, email)
    if not customer:
        raise HTTPException(status_code=401, detail="Please sign in.")
    existing_key = db.query(StoreReturnRequest).filter_by(idempotency_key=idempotency_key).first()
    if existing_key:
        if existing_key.customer_id != customer.id:
            raise HTTPException(status_code=409, detail="Idempotency key already used")
        return _return_dict(existing_key)

    order = db.query(StoreOrder).filter_by(order_id=order_id, customer_id=customer.id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.status.lower() != "delivered":
        raise HTTPException(status_code=409, detail="Only delivered orders can be returned.")
    delivered = db.query(StoreOrderEvent).filter_by(order_id=order.order_id, status="delivered").order_by(StoreOrderEvent.occurred_at.desc()).first()
    delivered_at = delivered.occurred_at if delivered else order.updated_at
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    if delivered_at and delivered_at > now:
        raise HTTPException(status_code=409, detail="Order delivery date is invalid.")
    if not delivered_at or now - delivered_at > datetime.timedelta(days=settings.store_return_window_days):
        raise HTTPException(status_code=409, detail="The return window has expired.")
    active = db.query(StoreReturnRequest).filter(
        StoreReturnRequest.order_id == order.order_id,
        StoreReturnRequest.status.in_(["pending", "approved"]),
    ).first()
    if active:
        raise HTTPException(status_code=409, detail={"code": "return_already_open", "return_id": active.return_id})

    ret = StoreReturnRequest(
        return_id="RET-" + uuid.uuid4().hex[:12].upper(), order_id=order.order_id, active_order_id=order.order_id,
        customer_id=customer.id, idempotency_key=idempotency_key, reason=payload.reason.strip(), status="pending",
    )
    db.add(ret)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        prior = db.query(StoreReturnRequest).filter_by(idempotency_key=idempotency_key).first()
        if prior and prior.customer_id == customer.id:
            return _return_dict(prior)
        raise HTTPException(status_code=409, detail="A return request already exists for this order.") from None
    db.refresh(ret)
    return _return_dict(ret)


@router.get("/returns")
@limiter.limit("30/minute")
def my_return_requests(request: Request, db: Session = Depends(get_db), authorization: Optional[str] = Header(default=None)):
    from app.db.store_models import StoreReturnRequest
    email = auth.customer_email_from_header(authorization)
    if not email:
        raise HTTPException(status_code=401, detail="Please sign in.")
    customer = svc.customer_by_email(db, email)
    if not customer:
        raise HTTPException(status_code=401, detail="Please sign in.")
    rows = db.query(StoreReturnRequest).filter_by(customer_id=customer.id).order_by(StoreReturnRequest.created_at.desc()).limit(50).all()
    return {"return_requests": [_return_dict(r) for r in rows]}


def _session_payload(c) -> dict:
    return {"token": auth.issue_customer_token(c.email, c.name), "customer": {"name": c.name, "email": c.email}}


@router.post("/auth/register", status_code=201)
@limiter.limit("5/minute")
def register(request: Request, payload: RegisterIn, db: Session = Depends(get_db)):
    try:
        c = svc.register_customer(db, name=payload.name, email=payload.email, password_hash=auth.hash_pw(payload.password))
    except svc.StoreError as e:
        raise HTTPException(status_code=409, detail={"code": e.code, "message": str(e)})
    return _session_payload(c)


# Credential-stuffing / brute-force budget. The 10/min per-IP slowapi limit alone lets a botnet (or a
# patient attacker) guess one account's password indefinitely; failures are therefore also counted per
# account and per IP over a longer window. Only FAILED logins consume budget.
_LOGIN_WINDOW = 900
_LOGIN_LIMITS = {"email": 8, "ip": 30}


@router.post("/auth/login")
@limiter.limit("10/minute")
async def login(request: Request, payload: LoginIn, db: Session = Depends(get_db)):
    ip = request.client.host if request.client else "unknown"
    keys = {"email": f"cust_login_fail:e:{_h(payload.email)}", "ip": f"cust_login_fail:i:{ip}"}
    for name, key in keys.items():
        if await ratelimit.peek(key) >= _LOGIN_LIMITS[name]:
            raise HTTPException(status_code=429, detail={"code": "too_many_attempts", "message": "Too many attempts. Please try again later."})
    c = await run_in_threadpool(svc.customer_by_email, db, payload.email)
    ok = await run_in_threadpool(auth.check_pw, payload.password, c.password_hash if c else None)
    if not ok:  # same answer for "no account" and "wrong password"
        for key in keys.values():
            await ratelimit.hit(key, _LOGIN_WINDOW)
        raise HTTPException(status_code=401, detail={"code": "bad_credentials", "message": "Incorrect email or password."})
    await ratelimit.clear(keys["email"])
    await run_in_threadpool(svc.mark_login, db, c)
    return _session_payload(c)


@router.get("/auth/me")
@limiter.limit("60/minute")
def me(request: Request, db: Session = Depends(get_db), authorization: Optional[str] = Header(default=None)):
    email = auth.customer_email_from_header(authorization)
    c = svc.customer_by_email(db, email) if email else None
    if not c:
        raise HTTPException(status_code=401, detail="Please sign in.")
    return {"customer": svc.customer_profile(db, c), "orders": [svc.order_to_dict(o, include_address=True) for o in svc.orders_for_email(db, c.email)]}


# --------------------------------------------------------- chatbot page context
class ContextLine(BaseModel):
    product_id: str = Field(max_length=32)
    size: str = Field(max_length=16)
    quantity: int = Field(ge=1, le=svc.MAX_QTY)


class ContextIn(BaseModel):
    session_id: str = Field(min_length=8, max_length=64)
    page: str = Field(max_length=16)
    category: Optional[str] = Field(default=None, max_length=32)
    product_id: Optional[str] = Field(default=None, max_length=32)
    size: Optional[str] = Field(default=None, max_length=16)
    cart: List[ContextLine] = Field(default_factory=list, max_length=svc.MAX_LINES)


@router.post("/context")
@limiter.limit("120/minute")
def set_context(request: Request, payload: ContextIn, db: Session = Depends(get_db),
                x_chat_token: Optional[str] = Header(default=None)):
    """The storefront tells the chatbot what the visitor is looking at. Only the owner of the chat session (proved by its
    signed session token) can set it, and only identifiers are accepted (see services/store_context.py)."""
    from app.auth.security import decode_session_token
    if not x_chat_token or decode_session_token(x_chat_token) != payload.session_id:
        raise HTTPException(status_code=401, detail="Invalid chat session")
    ctx_svc.save_context(db, payload.session_id, payload.model_dump())
    return {"ok": True}


@router.get("/actions")
@limiter.limit("180/minute")
async def pending_actions(request: Request, session_id: str = Query(min_length=8, max_length=64), db: Session = Depends(get_db),
                    x_chat_token: Optional[str] = Header(default=None)):
    """Things the chatbot asked this page to do (add to bag, open a page). Delivered once, to the session's owner only."""
    from app.auth.security import decode_session_token
    if not x_chat_token or decode_session_token(x_chat_token) != session_id:
        raise HTTPException(status_code=401, detail="Invalid chat session")
    try:
        await proactive.deliver_pending(session_id)   # order updates the assistant wants to tell this customer
    except Exception:  # a failed courtesy message must never break the page's polling  # nosec B110
        pass
    return {"actions": actions_svc.pop_actions(db, session_id)}


class NudgeIn(BaseModel):
    session_id: str = Field(min_length=8, max_length=64)
    kind: str = Field(max_length=24)


@router.post("/nudge")
@limiter.limit("30/minute")
async def nudge(request: Request, payload: NudgeIn, x_chat_token: Optional[str] = Header(default=None)):
    """The page noticed the visitor hesitating; ask the assistant to speak first. Only the chat's owner can ask, the message is
    written server-side from the database, and it is rate-limited (see services/store_proactive.py)."""
    from app.auth.security import decode_session_token
    if not x_chat_token or decode_session_token(x_chat_token) != payload.session_id:
        raise HTTPException(status_code=401, detail="Invalid chat session")
    return await proactive.send_nudge(payload.session_id, payload.kind)


@router.post("/orders/{order_id}/cancel")
@limiter.limit("10/minute")
async def cancel_my_order(request: Request, order_id: str, db: Session = Depends(get_db), authorization: Optional[str] = Header(default=None)):
    """A signed-in customer cancels their own order (only while it is still 'processing')."""
    email = auth.customer_email_from_header(authorization)
    if not email:
        raise HTTPException(status_code=401, detail="Please sign in.")
    try:
        order = svc.cancel_order(db, order_id, email=email)
    except svc.StoreError as e:
        raise HTTPException(status_code=404 if e.code == "not_found" else 409, detail={"code": e.code, "message": str(e)})
    result = svc.order_to_dict(order, include_email=True)
    try:   # an open chat (and the agent looking at it) hears about it straight away
        await proactive.announce_to_customer(email, f"I can see you just cancelled order #{order.order_id} from your account. It's done: the payment is voided and the items are back in stock. Anything else I can help with?")
    except Exception:  # nosec B110
        pass
    return result


class LinkIn(BaseModel):
    session_id: str = Field(min_length=8, max_length=64)


@router.post("/chat/link")
@limiter.limit("30/minute")
async def link_chat(request: Request, payload: LinkIn, authorization: Optional[str] = Header(default=None),
                    x_chat_token: Optional[str] = Header(default=None)):
    """A customer signs in while a chat is already running: attach the account to THAT conversation instead of starting a new one.
    Needs both proofs: the customer's login token and the chat's own session token."""
    from app.auth.security import decode_session_token
    email = auth.customer_email_from_header(authorization)
    if not email:
        raise HTTPException(status_code=401, detail="Please sign in.")
    if not x_chat_token or decode_session_token(x_chat_token) != payload.session_id:
        raise HTTPException(status_code=401, detail="Invalid chat session")
    result = await proactive.link_session(payload.session_id, email)
    if result == "conflict":   # this conversation already belongs to somebody else: the page starts a fresh one
        raise HTTPException(status_code=409, detail={"code": "chat_belongs_to_another_customer", "message": "This chat belongs to another account."})
    return {"linked": True, "first_time": result == "linked"}


# ------------------------------------------------------------- presenter controls (only with STORE_DEMO_MODE=1)
def _demo_only():
    if not demo.enabled():
        raise HTTPException(status_code=404, detail="Not found")


class DemoLoginIn(BaseModel):
    email: str = Field(pattern=_EMAIL, max_length=254)


class DemoOrderIn(BaseModel):
    action: str = Field(max_length=16)


class DemoStockIn(BaseModel):
    preset: str = Field(max_length=32)


@router.get("/demo/status")
def demo_status():
    return {"enabled": True, "customers": demo.customers()} if demo.enabled() else {"enabled": False}


@router.post("/demo/login")
@limiter.limit("30/minute")
def demo_login(request: Request, payload: DemoLoginIn, db: Session = Depends(get_db)):
    _demo_only()
    c = svc.customer_by_email(db, payload.email) if payload.email.lower() in demo.DEMO_EMAILS else None
    if not c:
        raise HTTPException(status_code=404, detail="Not found")
    svc.mark_login(db, c)
    return _session_payload(c)


@router.post("/demo/order")
@limiter.limit("60/minute")
def demo_order(request: Request, payload: DemoOrderIn, db: Session = Depends(get_db), authorization: Optional[str] = Header(default=None)):
    _demo_only()
    email = auth.customer_email_from_header(authorization)
    if not email:
        raise HTTPException(status_code=401, detail="Sign in first.")
    try:
        return demo.new_test_order(db, email) if payload.action == "new" else demo.order_action(db, email, payload.action)
    except svc.StoreError as e:
        raise HTTPException(status_code=409, detail={"code": e.code, "message": str(e)})


@router.post("/demo/stock")
@limiter.limit("60/minute")
def demo_stock(request: Request, payload: DemoStockIn, db: Session = Depends(get_db)):
    _demo_only()
    try:
        return {"message": demo.stock_preset(db, payload.preset)}
    except svc.StoreError as e:
        raise HTTPException(status_code=422, detail={"code": e.code, "message": str(e)})


@router.post("/demo/reset")
@limiter.limit("10/minute")
def demo_reset(request: Request, db: Session = Depends(get_db)):
    _demo_only()
    return demo.reset(db, chats=False)
