import hmac
import json
import logging
import os
import uuid
import httpx
from fastapi import FastAPI, HTTPException, Query, Depends, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field, ConfigDict
from datetime import datetime, timedelta, timezone
from jose import JWTError, jwt
from enum import Enum
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from pwdlib import PasswordHash
from dotenv import load_dotenv
from sqlalchemy.orm import Session
from sqlalchemy import func
from contextlib import asynccontextmanager
from fastapi.staticfiles import StaticFiles

from app.database import Base, engine, get_db
from app import models

load_dotenv()
logger = logging.getLogger(__name__)
password_hash = PasswordHash.recommended()

# --- SECURITY: secret key and admin credentials come from the environment ---
SECRET_KEY = os.getenv("JWT_SECRET_KEY")
if not SECRET_KEY:
    raise RuntimeError(
        "JWT_SECRET_KEY is not set. Add it to your .env file, e.g. "
        "JWT_SECRET_KEY=$(python -c \"import secrets; print(secrets.token_hex(32))\")"
    )

# Payments silently 401 against Paystack if this is missing, which looks like
# "checkout is broken" with no obvious cause — so fail loudly at startup
# instead, the same way we do for JWT_SECRET_KEY.
PAYSTACK_SECRET_KEY = os.getenv("PAYSTACK_SECRET_KEY")
if not PAYSTACK_SECRET_KEY:
    raise RuntimeError(
        "PAYSTACK_SECRET_KEY is not set. Add your Paystack secret key "
        "(sk_test_... or sk_live_...) to your .env file."
    )
PAYSTACK_WEBHOOK_MAX_BYTES = 64 * 1024

# Set this to your real deployed URL (e.g. https://pharmahub.onrender.com) once
# you have one. If unset, we fall back to request.base_url, which is only
# reliable if your host forwards the original scheme/host correctly — behind
# most PaaS proxies it isn't, and Paystack ends up redirecting shoppers to a
# broken internal URL after payment. Setting this explicitly avoids that.
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL")

# Frontend origins allowed to call this API. Only matters if you deploy the
# frontend on a different domain than the API — same-origin deployments (the
# default here, via the /frontend static mount) don't need this at all.
ALLOWED_ORIGINS = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o.strip()]

ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 30

# One shared scheme: both admins and customers authenticate through /login,
# and the token's "role" claim (checked in get_current_admin/get_current_customer)
# is what actually gates access — not which scheme was used.
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="login")

# Only used to seed the very first admin row on first run. After that, admins
# live in the database (see the Admin model + lifespan seeding below), and
# more can be created via POST /admin/admins.
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD")

# PharmaHub currently sells over-the-counter medicines only (no prescription
# workflow). VAT and a flat delivery fee are applied at checkout.
TAX_RATE = 0.075  # 7.5% VAT
DELIVERY_FEE = 1500.0  # flat delivery fee, in Naira
LOW_STOCK_THRESHOLD = 10

# The number (with country code, no "+" or spaces) that the "Chat with a
# Pharmacist" button opens on WhatsApp. Replace with your real support line.
WHATSAPP_NUMBER = os.getenv("WHATSAPP_NUMBER", "2348000000000")

# Seed data used only to populate an empty database on first run.
# OTC (over-the-counter) medicines only — no prescription required.
SEED_MEDICINES = [
    {"name": "Paracetamol", "price": 500, "description": "Pain and fever relief",
     "stock": 100, "category": "Pain Relief",
     "image_url": "https://picsum.photos/seed/paracetamol/400/300"},
    {"name": "Cetirizine", "price": 200, "description": "Allergy relief",
     "stock": 75, "category": "Allergy",
     "image_url": "https://picsum.photos/seed/cetirizine/400/300"},
    {"name": "Ibuprofen", "price": 400, "description": "Pain and inflammation relief",
     "stock": 60, "category": "Pain Relief",
     "image_url": "https://picsum.photos/seed/ibuprofen/400/300"},
    {"name": "Vitamin C", "price": 800, "description": "Immune support supplement",
     "stock": 90, "category": "Vitamins",
     "image_url": "https://picsum.photos/seed/vitaminc/400/300"},
    {"name": "Oral Rehydration Salts", "price": 350, "description": "Rehydration for diarrhea and fluid loss",
     "stock": 120, "category": "First Aid",
     "image_url": "https://picsum.photos/seed/ors/400/300"},
    {"name": "Cough Syrup", "price": 900, "description": "Relief from cough and throat irritation",
     "stock": 45, "category": "Cold & Flu",
     "image_url": "https://picsum.photos/seed/coughsyrup/400/300"},
]


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Creates tables if they don't exist yet. For schema changes later, switch
    # to Alembic migrations instead of relying on create_all.
    Base.metadata.create_all(bind=engine)

    db = next(get_db())
    try:
        if db.query(models.Medicine).count() == 0:
            db.add_all(models.Medicine(**m) for m in SEED_MEDICINES)
            db.commit()

        if db.query(models.Admin).count() == 0:
            if ADMIN_USERNAME and ADMIN_PASSWORD:
                db.add(models.Admin(
                    username=ADMIN_USERNAME,
                    password=password_hash.hash(ADMIN_PASSWORD),
                ))
                db.commit()
            else:
                print(
                    "WARNING: no admin account exists yet and ADMIN_USERNAME/"
                    "ADMIN_PASSWORD are not set. Set them in .env to seed the "
                    "first admin on next startup."
                )
    finally:
        db.close()

    yield


app = FastAPI(title="PharmaHub API", lifespan=lifespan)

if ALLOWED_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=ALLOWED_ORIGINS,
        allow_credentials=False,  # we use Bearer tokens, not cookies
        allow_methods=["*"],
        allow_headers=["*"],
    )

# Mounted under /frontend (not "/") so this catch-all can't shadow the API
# routes declared below it — see the "/" redirect just below for why visiting
# the bare domain still lands on the site instead of the {"message": ...} JSON.
app.mount("/frontend", StaticFiles(directory="frontend", html=True), name="frontend")


# ---------------------------------------------------------------------------
# Pydantic schemas
# ---------------------------------------------------------------------------

class AdminCreate(BaseModel):
    username: str = Field(min_length=1, max_length=50)
    password: str = Field(min_length=8)


class Medicine(BaseModel):
    name: str = Field(min_length=1, max_length=50)
    price: float = Field(gt=0)
    description: str = Field(max_length=200)
    stock: int = Field(ge=0)
    category: str = Field(min_length=1, max_length=50)
    image_url: str | None = Field(default=None, max_length=500)


class MedicineUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=50)
    price: float | None = Field(default=None, gt=0)
    description: str | None = Field(default=None, max_length=200)
    stock: int | None = Field(default=None, ge=0)
    category: str | None = Field(default=None, min_length=1, max_length=50)
    image_url: str | None = Field(default=None, max_length=500)


class MedicineResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    price: float
    description: str
    stock: int
    category: str
    image_url: str | None = None


class CartItem(BaseModel):
    medicine_id: int
    quantity: int = Field(gt=0)


class CartUpdate(BaseModel):
    quantity: int = Field(gt=0)


class PaymentStatus(str, Enum):
    PENDING = "Pending"
    PAID = "Paid"
    FAILED = "Failed"
    REFUNDED = "Refunded"


class OrderItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    medicine_id: int
    name: str
    quantity: int
    price: float
    total_price: float


class Order(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    customer_username: str
    items: list[OrderItem]
    subtotal: float
    tax_amount: float
    delivery_fee: float
    total_price: float
    delivery_address: str
    status: str
    payment_status: PaymentStatus = PaymentStatus.PENDING
    payment_reference: str | None = None
    created_at: datetime


class CheckoutRequest(BaseModel):
    delivery_address: str = Field(min_length=5, max_length=255)


class PeriodStats(BaseModel):
    orders: int
    revenue: float


class LowStockMedicine(BaseModel):
    id: int
    name: str
    stock: int
    category: str


class BestSellingMedicine(BaseModel):
    id: int
    name: str
    quantity_sold: int
    revenue: float


class AnalyticsSummary(BaseModel):
    today: PeriodStats
    this_week: PeriodStats
    this_month: PeriodStats
    low_stock: list[LowStockMedicine]
    best_sellers: list[BestSellingMedicine]


class OrderStatus(str, Enum):
    PENDING = "Pending"
    PROCESSING = "Processing"
    SHIPPED = "Shipped"
    DELIVERED = "Delivered"
    CANCELLED = "Cancelled"


class OrderSort(str, Enum):
    NEWEST = "newest"
    OLDEST = "oldest"


class OrderStatusUpdate(BaseModel):
    status: OrderStatus


class Customer(BaseModel):
    username: str
    email: str
    password: str


class CustomerResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    username: str
    email: str


# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------

def create_access_token(data: dict, expires_delta: timedelta | None = None):
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (expires_delta or timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES))
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def decode_token(token: str) -> dict:
    """Decode the shared JWT and pull out the username + role claims.

    This is the single point where every request's token is validated,
    regardless of whether the caller turns out to be an admin or a customer.
    """
    credentials_exception = HTTPException(
        status_code=401, detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        username: str | None = payload.get("sub")
        role: str | None = payload.get("role")
        if username is None or role not in ("admin", "customer"):
            raise credentials_exception
    except JWTError:
        raise credentials_exception

    return {"username": username, "role": role}


def get_current_admin(
    token: str = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
) -> models.Admin:
    payload = decode_token(token)
    if payload["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    admin = db.query(models.Admin).filter(models.Admin.username == payload["username"]).first()
    if not admin:
        raise HTTPException(
            status_code=401, detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return admin


def get_current_customer(
    token: str = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
) -> models.Customer:
    payload = decode_token(token)
    if payload["role"] != "customer":
        raise HTTPException(status_code=403, detail="Customer access required")

    customer = db.query(models.Customer).filter(models.Customer.username == payload["username"]).first()
    if not customer:
        raise HTTPException(
            status_code=401, detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return customer


def order_to_schema(order: models.Order) -> Order:
    return Order(
        id=order.id,
        customer_username=order.customer.username,
        items=[OrderItem.model_validate(i) for i in order.items],
        subtotal=order.subtotal,
        tax_amount=order.tax_amount,
        delivery_fee=order.delivery_fee,
        total_price=order.total_price,
        delivery_address=order.delivery_address,
        status=order.status,
        payment_status=PaymentStatus(order.payment_status),
        payment_reference=order.payment_reference,
        created_at=order.created_at,
    )


def locked_order(db: Session, order_id: uuid.UUID) -> models.Order | None:
    return db.get(models.Order, order_id, with_for_update=True)


def payment_amount(order: models.Order) -> int:
    if order.payment_reference and order.payment_reference.startswith("order_"):
        return int(order.total_price * 100)
    return round(order.total_price * 100)


def refund_amount_matches(order: models.Order, amount: object) -> bool:
    try:
        return int(str(amount)) == payment_amount(order)
    except ValueError:
        return False


def check_payment_transaction(order: models.Order, transaction: dict):
    if transaction.get("reference") != order.payment_reference:
        raise HTTPException(status_code=400, detail="Payment reference does not match order")
    if transaction.get("amount") != payment_amount(order):
        raise HTTPException(status_code=400, detail="Payment amount does not match order amount")


def fetch_paystack_transaction(reference: str) -> dict | None:
    try:
        response = httpx.get(
            f"https://api.paystack.co/transaction/verify/{reference}",
            headers={"Authorization": f"Bearer {PAYSTACK_SECRET_KEY}"},
        )
        payload = response.json()
    except (httpx.RequestError, ValueError) as exc:
        raise HTTPException(status_code=502, detail="Could not verify payment") from exc

    if not isinstance(payload, dict):
        raise HTTPException(status_code=502, detail="Could not verify payment")
    if response.status_code == 404 or (
        response.status_code == 400 and payload.get("code") == "transaction_not_found"
    ):
        return None
    if response.status_code != 200 or not isinstance(payload.get("data"), dict):
        raise HTTPException(status_code=502, detail="Could not verify payment")
    return payload["data"]


def paystack_refund_data(response: httpx.Response):
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("status") is not True:
        raise ValueError("Paystack did not return refund details")
    return payload.get("data")


def refund_matches_transaction(refund: dict, reference: str | None, transaction_id: int | str | None) -> bool:
    original = refund.get("transaction")
    original_reference = refund.get("transaction_reference")
    original_id = refund.get("transaction_id")
    if isinstance(original, dict):
        original_reference = original_reference or original.get("reference")
        original_id = original_id or original.get("id")
    else:
        original_id = original_id or original
    return (
        reference is not None and reference in (original_reference, original)
        or transaction_id is not None and original_id is not None and str(original_id) == str(transaction_id)
    )


def request_paystack_refund(order: models.Order, transaction_id: int | str | None) -> bool:
    url = "https://api.paystack.co/refund"
    headers = {"Authorization": f"Bearer {PAYSTACK_SECRET_KEY}"}
    if order.payment_status == PaymentStatus.PAID.value:
        refunds = paystack_refund_data(httpx.get(
            url, headers=headers, params={"reference": order.payment_reference},
        ))
        if not isinstance(refunds, list) or not all(isinstance(refund, dict) for refund in refunds):
            raise ValueError("Paystack did not return a refund list")
        refunds = [
            refund for refund in refunds
            if refund.get("status") in ("pending", "processing", "processed")
            and refund_matches_transaction(refund, order.payment_reference, transaction_id)
        ]
        if refunds:
            return any(
                refund.get("status") == "processed" and refund_amount_matches(order, refund.get("amount"))
                for refund in refunds
            )

    refund = paystack_refund_data(httpx.post(
        url, headers=headers,
        json={"transaction": order.payment_reference},
    ))
    if not isinstance(refund, dict) or not isinstance(refund.get("status"), str):
        raise ValueError("Paystack did not return refund details")
    return refund["status"] == "processed"


def record_successful_payment(
    db: Session, order: models.Order, *,
    transaction_id: int | str | None = None, retry_on_refund_failure: bool = False,
):
    if order.payment_status == PaymentStatus.REFUNDED.value:
        return

    payment_status = PaymentStatus.PAID
    refund_error = None
    if order.status == OrderStatus.CANCELLED.value:
        try:
            if request_paystack_refund(order, transaction_id):
                payment_status = PaymentStatus.REFUNDED
        except (httpx.HTTPError, ValueError) as exc:
            refund_error = exc
            logger.warning("Could not refund late Paystack payment for cancelled order %s", order.id)

    if order.payment_status != payment_status.value:
        order.payment_status = payment_status.value
        db.commit()
    if refund_error is not None and retry_on_refund_failure:
        raise HTTPException(status_code=502, detail="Could not submit Paystack refund") from refund_error


async def paystack_event(request: Request) -> dict:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            size = int(content_length)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid Content-Length") from exc
        if size < 0:
            raise HTTPException(status_code=400, detail="Invalid Content-Length")
        if size > PAYSTACK_WEBHOOK_MAX_BYTES:
            raise HTTPException(status_code=413, detail="Paystack event is too large")

    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > PAYSTACK_WEBHOOK_MAX_BYTES:
            raise HTTPException(status_code=413, detail="Paystack event is too large")
        body.extend(chunk)

    signature = request.headers.get("x-paystack-signature", "")
    expected = hmac.digest(PAYSTACK_SECRET_KEY.encode(), body, "sha512").hex()
    if not hmac.compare_digest(signature.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Invalid Paystack signature")
    try:
        payload = json.loads(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid Paystack event") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid Paystack event")
    return payload


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/")
def home():
    # Visitors hitting the deployed domain directly should land on the site,
    # not a bare JSON blob.
    return RedirectResponse(url="/frontend/index.html")


@app.get("/api")
def api_info():
    return {"message": "Welcome to PharmaHub API"}


@app.get("/config")
def get_public_config():
    """Public, non-secret config the frontend needs (e.g. WhatsApp support number)."""
    return {"whatsapp_number": WHATSAPP_NUMBER}


@app.get("/medicines", response_model=list[MedicineResponse])
def get_medicines(db: Session = Depends(get_db)):
    return db.query(models.Medicine).all()


@app.get("/medicines/search", response_model=list[MedicineResponse])
def search_medicines(
    db: Session = Depends(get_db),
    name: str | None = Query(None, min_length=1, max_length=50),
    category: str | None = Query(None, min_length=1, max_length=50),
    min_price: float | None = Query(None, ge=0),
    max_price: float | None = Query(None, ge=0),
    in_stock: bool | None = Query(None),
):
    q = db.query(models.Medicine)

    if name:
        q = q.filter(models.Medicine.name.ilike(f"%{name}%"))
    if category:
        q = q.filter(models.Medicine.category.ilike(category))
    if min_price is not None:
        q = q.filter(models.Medicine.price >= min_price)
    if max_price is not None:
        q = q.filter(models.Medicine.price <= max_price)
    if in_stock is True:
        q = q.filter(models.Medicine.stock > 0)
    if in_stock is False:
        q = q.filter(models.Medicine.stock == 0)

    return q.all()


@app.get("/cart")
def get_cart(
    current_customer: models.Customer = Depends(get_current_customer),
    db: Session = Depends(get_db),
):
    items = db.query(models.CartItem).filter(models.CartItem.customer_id == current_customer.id).all()

    cart_items = []
    total_price = 0.0
    for item in items:
        line_total = item.medicine.price * item.quantity
        cart_items.append({
            "medicine_id": item.medicine_id,
            "name": item.medicine.name,
            "quantity": item.quantity,
            "price": item.medicine.price,
            "total_price": line_total,
        })
        total_price += line_total

    subtotal = total_price
    tax_amount = round(subtotal * TAX_RATE, 2) if cart_items else 0.0
    delivery_fee = DELIVERY_FEE if cart_items else 0.0
    grand_total = subtotal + tax_amount + delivery_fee

    return {
        "cart": cart_items,
        "subtotal": subtotal,
        "tax_amount": tax_amount,
        "tax_rate": TAX_RATE,
        "delivery_fee": delivery_fee,
        "grand_total": grand_total,
    }


@app.get("/medicines/{medicine_id}", response_model=MedicineResponse)
def get_medicine(medicine_id: int, db: Session = Depends(get_db)):
    medicine = db.get(models.Medicine, medicine_id)
    if medicine:
        return medicine
    raise HTTPException(status_code=404, detail="Medicine not found")


@app.get("/admin/orders", response_model=list[Order])
def get_orders(
    sort: OrderSort = OrderSort.NEWEST,
    current_admin: models.Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    order_by = models.Order.created_at.desc() if sort == OrderSort.NEWEST else models.Order.created_at.asc()
    orders = db.query(models.Order).order_by(order_by).all()
    return [order_to_schema(o) for o in orders]


@app.get("/admin/analytics", response_model=AnalyticsSummary)
def get_analytics(
    current_admin: models.Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    now = datetime.now(timezone.utc)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = today_start - timedelta(days=today_start.weekday())  # Monday
    month_start = today_start.replace(day=1)

    def period_stats(since: datetime) -> PeriodStats:
        # Revenue counts only orders that have actually been paid for.
        row = (
            db.query(func.count(models.Order.id), func.coalesce(func.sum(models.Order.total_price), 0.0))
            .filter(models.Order.created_at >= since, models.Order.payment_status == PaymentStatus.PAID.value)
            .one()
        )
        return PeriodStats(orders=row[0] or 0, revenue=float(row[1] or 0.0))

    low_stock = [
        LowStockMedicine(id=m.id, name=m.name, stock=m.stock, category=m.category)
        for m in db.query(models.Medicine)
        .filter(models.Medicine.stock <= LOW_STOCK_THRESHOLD)
        .order_by(models.Medicine.stock.asc())
        .all()
    ]

    best_sellers_rows = (
        db.query(
            models.OrderItem.medicine_id,
            models.OrderItem.name,
            func.sum(models.OrderItem.quantity).label("quantity_sold"),
            func.sum(models.OrderItem.total_price).label("revenue"),
        )
        .join(models.Order, models.Order.id == models.OrderItem.order_id)
        .filter(models.Order.status != OrderStatus.CANCELLED.value)
        .group_by(models.OrderItem.medicine_id, models.OrderItem.name)
        .order_by(func.sum(models.OrderItem.quantity).desc())
        .limit(5)
        .all()
    )
    best_sellers = [
        BestSellingMedicine(id=r.medicine_id, name=r.name, quantity_sold=int(r.quantity_sold), revenue=float(r.revenue))
        for r in best_sellers_rows
    ]

    return AnalyticsSummary(
        today=period_stats(today_start),
        this_week=period_stats(week_start),
        this_month=period_stats(month_start),
        low_stock=low_stock,
        best_sellers=best_sellers,
    )


@app.get("/orders/{order_id}", response_model=Order)
def get_order(order_id: uuid.UUID, current_admin: models.Admin = Depends(get_current_admin), db: Session = Depends(get_db)):
    order = db.get(models.Order, order_id)
    if order:
        return order_to_schema(order)
    raise HTTPException(status_code=404, detail="Order not found")


@app.get("/customer/orders", response_model=list[Order])
def get_customer_orders(
    sort: OrderSort = OrderSort.NEWEST,
    current_customer: models.Customer = Depends(get_current_customer),
    db: Session = Depends(get_db),
):
    order_by = models.Order.created_at.desc() if sort == OrderSort.NEWEST else models.Order.created_at.asc()
    orders = (
        db.query(models.Order)
        .filter(models.Order.customer_id == current_customer.id)
        .order_by(order_by)
        .all()
    )
    return [order_to_schema(o) for o in orders]


@app.post("/medicines", response_model=MedicineResponse)
def add_medicine(
    medicine: Medicine,
    current_admin: models.Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    db_medicine = models.Medicine(**medicine.model_dump())
    db.add(db_medicine)
    db.commit()
    db.refresh(db_medicine)
    return db_medicine


@app.post("/cart")
def add_to_cart(
    item: CartItem,
    current_customer: models.Customer = Depends(get_current_customer),
    db: Session = Depends(get_db),
):
    medicine = db.get(models.Medicine, item.medicine_id, with_for_update={"read": True, "key_share": True})
    if not medicine:
        raise HTTPException(status_code=404, detail="Medicine not found")

    cart_item = db.query(models.CartItem).filter(
        models.CartItem.customer_id == current_customer.id,
        models.CartItem.medicine_id == item.medicine_id,
    ).first()

    previous_quantity = cart_item.quantity if cart_item else 0
    new_quantity = previous_quantity + item.quantity

    if medicine.stock < new_quantity:
        raise HTTPException(status_code=400, detail="Not enough stock available")

    if cart_item:
        cart_item.quantity = new_quantity
    else:
        cart_item = models.CartItem(
            customer_id=current_customer.id, medicine_id=item.medicine_id, quantity=new_quantity
        )
        db.add(cart_item)

    db.commit()

    return {"message": f"Added {new_quantity} of {medicine.name} to cart."}


@app.post("/checkout")
def checkout(
    checkout_request: CheckoutRequest,
    current_customer: models.Customer = Depends(get_current_customer),
    db: Session = Depends(get_db),
):
    db.get(models.Customer, current_customer.id, with_for_update={"key_share": True})
    cart_items = db.query(models.CartItem).filter(models.CartItem.customer_id == current_customer.id).all()
    if not cart_items:
        raise HTTPException(status_code=400, detail="Cart is empty")

    medicines = {
        medicine.id: medicine
        for medicine in db.query(models.Medicine)
        .filter(models.Medicine.id.in_([item.medicine_id for item in cart_items]))
        .order_by(models.Medicine.id)
        .with_for_update()
    }
    order_items_data = []
    subtotal = 0.0

    for cart_item in cart_items:
        medicine = medicines.get(cart_item.medicine_id)
        if not medicine:
            raise HTTPException(status_code=409, detail="A medicine in your cart is no longer available")
        quantity = cart_item.quantity

        if medicine.stock < quantity:
            raise HTTPException(
                status_code=400,
                detail=f"Not enough stock for {medicine.name}. Available: {medicine.stock}, Requested: {quantity}",
            )

        line_total = medicine.price * quantity
        subtotal += line_total
        order_items_data.append(models.OrderItem(
            medicine_id=medicine.id, name=medicine.name, quantity=quantity,
            price=medicine.price, total_price=line_total,
        ))

    tax_amount = round(subtotal * TAX_RATE, 2)
    delivery_fee = DELIVERY_FEE
    total_price = subtotal + tax_amount + delivery_fee

    order = models.Order(
        customer_id=current_customer.id,
        subtotal=subtotal,
        tax_amount=tax_amount,
        delivery_fee=delivery_fee,
        total_price=total_price,
        delivery_address=checkout_request.delivery_address,
        status=OrderStatus.PENDING.value,
        items=order_items_data,
    )
    db.add(order)

    for cart_item in cart_items:
        medicines[cart_item.medicine_id].stock -= cart_item.quantity
        db.delete(cart_item)

    db.commit()
    db.refresh(order)

    return {"message": "Order placed successfully", "order": order_to_schema(order)}


@app.post("/login")
def login(form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    """Single login endpoint for both admins and customers.

    Admin usernames and customer usernames live in separate tables, so we
    just try admin first, then customer. The issued token carries a "role"
    claim that get_current_admin/get_current_customer check afterwards.
    """
    admin = db.query(models.Admin).filter(models.Admin.username == form_data.username).first()
    if admin and password_hash.verify(form_data.password, admin.password):
        access_token = create_access_token(data={"sub": admin.username, "role": "admin"})
        return {"access_token": access_token, "token_type": "bearer", "role": "admin"}

    customer = db.query(models.Customer).filter(models.Customer.username == form_data.username).first()
    if customer and password_hash.verify(form_data.password, customer.password):
        access_token = create_access_token(data={"sub": customer.username, "role": "customer"})
        return {"access_token": access_token, "token_type": "bearer", "role": "customer"}

    raise HTTPException(status_code=401, detail="Invalid username or password")


@app.post("/admin/admins")
def create_admin(
    admin: AdminCreate,
    current_admin: models.Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Lets an existing admin provision another admin account in the database."""
    existing = db.query(models.Admin).filter(models.Admin.username == admin.username).first()
    if existing:
        raise HTTPException(status_code=400, detail="Admin username already exists")

    db_admin = models.Admin(username=admin.username, password=password_hash.hash(admin.password))
    db.add(db_admin)
    db.commit()

    return {"message": f"Admin '{db_admin.username}' created"}


@app.post("/register", response_model=CustomerResponse)
def register_customer(customer: Customer, db: Session = Depends(get_db)):
    existing = db.query(models.Customer).filter(
        (models.Customer.username == customer.username) | (models.Customer.email == customer.email)
    ).first()
    if existing:
        raise HTTPException(status_code=400, detail="Username or email already exists")

    db_customer = models.Customer(
        username=customer.username,
        email=customer.email,
        password=password_hash.hash(customer.password),
    )
    db.add(db_customer)
    db.commit()
    db.refresh(db_customer)

    return db_customer


@app.post("/orders/{order_id}/payment")
def process_payment(
    order_id: uuid.UUID,
    request: Request,
    current_customer: models.Customer = Depends(get_current_customer),
    db: Session = Depends(get_db),
):
    order = locked_order(db, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.customer_id != current_customer.id:
        raise HTTPException(status_code=403, detail="Not authorized to pay for this order")
    if order.payment_status not in (PaymentStatus.PENDING.value, PaymentStatus.FAILED.value):
        raise HTTPException(status_code=400, detail="Payment has already been processed")

    if order.payment_reference:
        transaction = fetch_paystack_transaction(order.payment_reference)
        if transaction is not None:
            check_payment_transaction(order, transaction)
            if transaction.get("status") == "success":
                record_successful_payment(db, order, transaction_id=transaction.get("id"))
                raise HTTPException(status_code=400, detail="Payment has already been processed")
            if transaction.get("status") not in ("abandoned", "failed"):
                raise HTTPException(status_code=409, detail="A payment for this order is still in progress")

    if order.status == OrderStatus.CANCELLED.value:
        raise HTTPException(status_code=400, detail="Cancelled orders cannot be paid")

    reference = f"order-{order_id}-{uuid.uuid4().hex}"
    order.payment_reference = reference
    order.payment_status = PaymentStatus.PENDING.value

    # Paystack redirects the shopper here after they pay, appending its own
    # ?reference=...&trxref=... query params — we tack on order_id ourselves
    # so payment-callback.html knows which order to verify.
    base_url = PUBLIC_BASE_URL.rstrip("/") if PUBLIC_BASE_URL else str(request.base_url).rstrip("/")
    callback_url = f"{base_url}/frontend/payment-callback.html?order_id={order_id}"

    try:
        response = httpx.post(
            "https://api.paystack.co/transaction/initialize",
            headers={"Authorization": f"Bearer {PAYSTACK_SECRET_KEY}", "Content-Type": "application/json"},
            json={
                "email": current_customer.email,
                "amount": payment_amount(order),
                "reference": reference,
                "callback_url": callback_url,
            },
        )
        response.raise_for_status()
        payment_data = response.json()["data"]
        authorization_url = payment_data["authorization_url"]
        if payment_data["reference"] != reference or not isinstance(authorization_url, str):
            raise ValueError
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=502, detail="Could not initialize payment") from exc
    finally:
        db.commit()

    return {
        "message": "Payment initialized",
        "authorization_url": authorization_url,
        "reference": reference,
    }


@app.post("/orders/{order_id}/payment/verify")
def verify_payment(
    order_id: uuid.UUID,
    reference: str,
    current_customer: models.Customer = Depends(get_current_customer),
    db: Session = Depends(get_db),
):
    order = locked_order(db, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.customer_id != current_customer.id:
        raise HTTPException(status_code=403, detail="Not authorized to verify payment for this order")

    if reference != order.payment_reference:
        raise HTTPException(status_code=400, detail="Payment reference does not match order")
    already_paid = order.payment_status == PaymentStatus.PAID.value
    if already_paid and order.status != OrderStatus.CANCELLED.value:
        return {"message": "Payment verified successfully", "order": order_to_schema(order)}
    if order.payment_status == PaymentStatus.REFUNDED.value:
        raise HTTPException(status_code=400, detail="Payment has already been refunded")

    transaction = fetch_paystack_transaction(reference)
    if transaction is None:
        raise HTTPException(status_code=400, detail="Could not verify payment")

    check_payment_transaction(order, transaction)
    if not already_paid and transaction.get("status") != "success":
        if transaction.get("status") in ("abandoned", "failed"):
            order.payment_status = PaymentStatus.FAILED.value
            db.commit()
        return {"message": "Payment verification failed"}

    record_successful_payment(db, order, transaction_id=transaction.get("id"))

    return {"message": "Payment verified successfully", "order": order_to_schema(order)}


@app.post("/payments/paystack/webhook")
def paystack_webhook(event: dict = Depends(paystack_event), db: Session = Depends(get_db)):
    event_type = event.get("event")
    if event_type not in ("charge.success", "refund.processed", "refund.failed"):
        return {"message": "Event ignored"}

    transaction = event.get("data")
    if not isinstance(transaction, dict):
        raise HTTPException(status_code=400, detail="Invalid Paystack event")
    if event_type == "charge.success":
        reference = transaction.get("reference")
    else:
        refund_payment = transaction.get("transaction")
        reference = transaction.get("transaction_reference")
        if reference is None and isinstance(refund_payment, dict):
            reference = refund_payment.get("reference")
    if not isinstance(reference, str):
        raise HTTPException(status_code=400, detail="Invalid Paystack event")

    order = db.query(models.Order).filter(
        models.Order.payment_reference == reference,
    ).with_for_update().first()
    if not order:
        return {"message": "Event ignored"}

    if event_type == "charge.success":
        check_payment_transaction(order, transaction)
        record_successful_payment(db, order, transaction_id=transaction.get("id"), retry_on_refund_failure=True)
    elif order.status == OrderStatus.CANCELLED.value and order.payment_status != PaymentStatus.REFUNDED.value:
        if "amount" in transaction and not refund_amount_matches(order, transaction["amount"]):
            return {"message": "Event ignored"}
        if event_type == "refund.processed":
            order.payment_status = PaymentStatus.REFUNDED.value
        else:
            logger.warning("Paystack reported a failed refund for cancelled order %s", order.id)
            order.payment_status = PaymentStatus.PAID.value
        db.commit()

    return {"message": "Event received"}


@app.put("/medicines/{medicine_id}", response_model=MedicineResponse)
def update_medicine(
    medicine_id: int,
    medicine: MedicineUpdate,
    current_admin: models.Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    db_medicine = db.get(models.Medicine, medicine_id)
    if not db_medicine:
        raise HTTPException(status_code=404, detail="Medicine not found")

    for field, value in medicine.model_dump(exclude_unset=True).items():
        setattr(db_medicine, field, value)

    db.commit()
    db.refresh(db_medicine)
    return db_medicine


@app.put("/cart/{medicine_id}")
def update_cart_item(
    medicine_id: int,
    item: CartUpdate,
    current_customer: models.Customer = Depends(get_current_customer),
    db: Session = Depends(get_db),
):
    medicine = db.get(models.Medicine, medicine_id)
    if not medicine:
        raise HTTPException(status_code=404, detail="Medicine not found")

    cart_item = db.query(models.CartItem).filter(
        models.CartItem.customer_id == current_customer.id,
        models.CartItem.medicine_id == medicine_id,
    ).first()
    if not cart_item:
        raise HTTPException(status_code=404, detail="Item not found in cart")

    if medicine.stock < item.quantity:
        raise HTTPException(status_code=400, detail="Not enough stock available")

    cart_item.quantity = item.quantity
    db.commit()

    return {"message": f"Updated cart item for medicine ID {medicine_id} to quantity {item.quantity}"}


@app.put("/admin/orders/{order_id}/status", response_model=Order)
def update_order_status(
    order_id: uuid.UUID,
    status_update: OrderStatusUpdate,
    current_admin: models.Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    order = locked_order(db, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    current_status = order.status
    new_status = status_update.status.value

    valid_transitions = {
        OrderStatus.PENDING.value: {OrderStatus.PROCESSING.value, OrderStatus.CANCELLED.value},
        OrderStatus.PROCESSING.value: {OrderStatus.SHIPPED.value, OrderStatus.CANCELLED.value},
        OrderStatus.SHIPPED.value: {OrderStatus.DELIVERED.value},
    }

    if current_status in (OrderStatus.DELIVERED.value, OrderStatus.CANCELLED.value):
        raise HTTPException(status_code=400, detail=f"{current_status} orders cannot be changed")

    if new_status not in valid_transitions.get(current_status, set()):
        raise HTTPException(
            status_code=400,
            detail=f"{current_status} orders cannot transition to {new_status}",
        )

    if new_status == OrderStatus.CANCELLED.value:
        for item in sorted(order.items, key=lambda item: item.medicine_id):
            db.query(models.Medicine).filter(models.Medicine.id == item.medicine_id).update(
                {models.Medicine.stock: models.Medicine.stock + item.quantity}
            )
    elif order.payment_status != PaymentStatus.PAID.value:
        raise HTTPException(status_code=400, detail="Order must be paid before it can be fulfilled")

    order.status = new_status
    db.commit()
    db.refresh(order)

    return order_to_schema(order)

@app.delete("/medicines/{medicine_id}", response_model=MedicineResponse)
def delete_medicine(medicine_id: int, current_admin: models.Admin = Depends(get_current_admin), db: Session = Depends(get_db)):
    medicine = db.get(models.Medicine, medicine_id, with_for_update=True)
    if not medicine:
        raise HTTPException(status_code=404, detail="Medicine not found")
    if db.query(models.OrderItem.id).filter(models.OrderItem.medicine_id == medicine_id).first():
        raise HTTPException(status_code=409, detail="This medicine cannot be deleted because it appears in an order")

    deleted_medicine = MedicineResponse.model_validate(medicine)
    db.query(models.CartItem).filter(models.CartItem.medicine_id == medicine_id).delete()
    db.delete(medicine)
    db.commit()
    return deleted_medicine
    
@app.delete("/cart/{medicine_id}")
def remove_from_cart(
    medicine_id: int,
    current_customer: models.Customer = Depends(get_current_customer),
    db: Session = Depends(get_db),
):
    cart_item = db.query(models.CartItem).filter(
        models.CartItem.customer_id == current_customer.id,
        models.CartItem.medicine_id == medicine_id,
    ).first()
    if not cart_item:
        raise HTTPException(status_code=404, detail="Item not found in cart")

    db.delete(cart_item)
    db.commit()
    return {"message": "Item removed from cart"}