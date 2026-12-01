"""Database models and persistence layer for autonomous dropshipping pipeline.

Supports local SQLite development and production Supabase PostgreSQL parity.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    create_engine,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Session,
    mapped_column,
    relationship,
    sessionmaker,
)


def get_utc_now() -> datetime:
    """Return current timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    """Base declarative class for all SQLAlchemy entities."""
    pass


class Product(Base):
    """Catalog product entity mapped to supplier and storefront schemas."""

    __tablename__ = "products"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    pid: Mapped[str] = mapped_column(String(128), unique=True, index=True, nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    brand_title: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    slug: Mapped[str] = mapped_column(String(512), unique=True, index=True, nullable=False)
    category: Mapped[str] = mapped_column(String(128), default="Home & Kitchen", index=True, nullable=False)

    # Media & Visual assets
    hero_image_url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    images_json: Mapped[Optional[List[str]]] = mapped_column(JSON, nullable=True)

    # Rich marketing & conversion copy
    pas_description_html: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    features_json: Mapped[Optional[List[Dict[str, Any]]]] = mapped_column(JSON, nullable=True)
    specs_json: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)

    # Programmatic SEO & AI Video Factory artifacts
    seo_meta_json: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
    faq_schema_json: Mapped[Optional[List[Dict[str, Any]]]] = mapped_column(JSON, nullable=True)
    viral_scripts_json: Mapped[Optional[List[Dict[str, Any]]]] = mapped_column(JSON, nullable=True)

    # Defensive Out-of-Stock monetization
    fallback_affiliate_url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=get_utc_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=get_utc_now, onupdate=get_utc_now, nullable=False
    )

    # Relationship to variants
    variants: Mapped[List[ProductVariant]] = relationship(
        "ProductVariant", back_populates="product", cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:
        return f"<Product(id={self.id}, pid='{self.pid}', title='{self.title[:30]}...', active={self.is_active})>"


class ProductVariant(Base):
    """SKU-level variant entity with pricing tiers, stock, and carrier details."""

    __tablename__ = "product_variants"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    vid: Mapped[str] = mapped_column(String(128), unique=True, index=True, nullable=False)
    product_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("products.id", ondelete="CASCADE"), index=True, nullable=False
    )
    sku: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    image_url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)

    # Cost layers
    wholesale_cost: Mapped[float] = mapped_column(Float, nullable=False)
    shipping_cost: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)

    # Volume pricing tiers
    retail_price: Mapped[float] = mapped_column(Float, nullable=False)
    bundle_2_price: Mapped[float] = mapped_column(Float, nullable=False)
    bundle_3_price: Mapped[float] = mapped_column(Float, nullable=False)

    # Inventory & Fulfillment SLA
    us_warehouse_stock: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    carrier_name: Mapped[str] = mapped_column(String(128), default="USPS", nullable=False)
    delivery_sla: Mapped[str] = mapped_column(String(64), default="3-7 Days", nullable=False)
    is_available: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    variant_name: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    display_name: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    size: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    color: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    # Relationship back to product
    product: Mapped[Product] = relationship("Product", back_populates="variants")

    @property
    def retail_price_1x(self) -> float:
        """Alias property matching storefront and JSON catalog schema."""
        return float(self.retail_price or 0.0)

    @retail_price_1x.setter
    def retail_price_1x(self, val: float) -> None:
        self.retail_price = float(val or 0.0)

    def __repr__(self) -> str:
        return (
            f"<ProductVariant(id={self.id}, vid='{self.vid}', sku='{self.sku}', "
            f"retail={self.retail_price}, stock={self.us_warehouse_stock})>"
        )


class Order(Base):
    """Customer order entity with lifecycle state, payment, and CJ fulfillment metadata."""

    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    internal_order_number: Mapped[str] = mapped_column(String(128), unique=True, index=True, nullable=False)
    cj_order_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    customer_email: Mapped[str] = mapped_column(String(256), index=True, nullable=False)
    customer_phone: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    stripe_payment_intent_id: Mapped[Optional[str]] = mapped_column(String(256), index=True, nullable=True)

    status: Mapped[str] = mapped_column(String(64), default="PAYMENT_CAPTURED", index=True, nullable=False)
    total_retail: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    total_wholesale: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    net_profit: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)

    shipping_name: Mapped[str] = mapped_column(String(256), default="", nullable=False)
    shipping_address: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    shipping_city: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    shipping_province: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    shipping_zip: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    shipping_country: Mapped[str] = mapped_column(String(32), default="US", nullable=False)

    carrier_name: Mapped[str] = mapped_column(String(128), default="USPS", nullable=False)
    tracking_number: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    items_json: Mapped[Optional[List[Dict[str, Any]]]] = mapped_column(JSON, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=get_utc_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=get_utc_now, onupdate=get_utc_now, nullable=False
    )

    def __repr__(self) -> str:
        return (
            f"<Order(id={self.id}, order_num='{self.internal_order_number}', "
            f"status='{self.status}', total={self.total_retail})>"
        )


class User(Base):
    """User account entity synced from Firebase Auth."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    firebase_uid: Mapped[str] = mapped_column(String(128), unique=True, index=True, nullable=False)
    email: Mapped[str] = mapped_column(String(256), unique=True, index=True, nullable=False)
    display_name: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    photo_url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    phone_number: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=get_utc_now, nullable=False
    )
    last_login_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=get_utc_now, onupdate=get_utc_now, nullable=False
    )

    carts: Mapped[List[UserCart]] = relationship(
        "UserCart", back_populates="user", cascade="all, delete-orphan"
    )
    watchlist_items: Mapped[List[UserWatchlist]] = relationship(
        "UserWatchlist", back_populates="user", cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:
        return f"<User(id={self.id}, email='{self.email}', uid='{self.firebase_uid}')>"


class UserCart(Base):
    """Persistent database cart entity linked to authenticated user."""

    __tablename__ = "user_carts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    product_pid: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    variant_vid: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    image_url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    tier: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    selected_size: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    quantity: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    unit_price: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=get_utc_now, onupdate=get_utc_now, nullable=False
    )

    user: Mapped[User] = relationship("User", back_populates="carts")

    def __repr__(self) -> str:
        return f"<UserCart(user_id={self.user_id}, vid='{self.variant_vid}', qty={self.quantity})>"


class UserWatchlist(Base):
    """Persistent database watchlist entity linked to authenticated user."""

    __tablename__ = "user_watchlists"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    product_pid: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=get_utc_now, nullable=False
    )

    user: Mapped[User] = relationship("User", back_populates="watchlist_items")

    def __repr__(self) -> str:
        return f"<UserWatchlist(user_id={self.user_id}, pid='{self.product_pid}')>"


class SyncAuditLog(Base):
    """Audit log tracking catalog ingestion and automated inventory sync runs."""

    __tablename__ = "sync_audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sync_type: Mapped[str] = mapped_column(String(32), index=True, nullable=False)  # DISCOVER, STOCK_SYNC
    items_processed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    items_updated: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    errors_json: Mapped[Optional[List[Dict[str, Any]]]] = mapped_column(JSON, nullable=True)
    timestamp: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=get_utc_now, nullable=False
    )

    def __repr__(self) -> str:
        return (
            f"<SyncAuditLog(id={self.id}, type='{self.sync_type}', "
            f"processed={self.items_processed}, updated={self.items_updated})>"
        )


def _to_psychological_price(raw_price: float, min_price: float = 0.0, max_price: Optional[float] = None) -> float:
    """Snap a computed price to clean .99 psychological ending at or above min_price (and <= max_price when floor allows)."""
    import math
    # Bump min_price slightly (+0.02) so unrounded SQL and rounded Python fee checks both stay strictly above floor
    safe_min = min_price + 0.02 if min_price > 0 else 0.0
    target = max(raw_price, safe_min)
    dollars = math.floor(target)
    candidate = round(dollars + 0.99, 2)
    if candidate < safe_min:
        candidate = round(dollars + 1.99, 2)
    if max_price is not None and candidate > max_price:
        if safe_min <= max_price:
            capped_dollars = math.floor(max_price)
            capped = round(capped_dollars + 0.99, 2)
            if capped > max_price:
                capped = round(capped_dollars - 0.01, 2) if capped_dollars >= 1 else round(max_price, 2)
            candidate = capped if capped >= safe_min else candidate
    return round(candidate, 2)


def calculate_pricing(
    wholesale_cost: float,
    shipping_cost: float = 0.0,
    amazon_price: Optional[float] = None,
    pricing_tier: str = "standard",
    return_risk_high: bool = False,
) -> Dict[str, Any]:
    """Calculate Two-Tier Net Margin retail price, Amazon benchmark cap, bundle tiers, and profit gates.

    Two-Tier Net Margin Policy:
        - COGS = wholesale_cost + shipping_cost
        - PayPal Gateway Fee = ROUND(0.0349 * Retail + 0.49, 2)
        - RTO / Defect Buffer = ROUND(0.08 * Retail, 2)
        - Net Profit = ROUND(Retail - (COGS + Gateway + RTO), 2)
        - Standard Essentials (`pricing_tier="standard"`):
            * Target Net Margin: 30.5% (keeps 1x in 25%-32% net sweet spot AND ensures 3x -18% bundle stays >= 18% net)
            * Elevated return/freight allowance (`return_risk_high=True` or shipping >= 30% of COGS): 35.0% target net margin
            * Hard Net Profit Floor: >= $5.00 per unit (auto-raises price on $3-$7 COGS items so fees/refunds cannot wipe profit)
            * Hard Minimum Net Margin: >= 25.0%
        - High-Demand Hero Items (`pricing_tier="hero"`):
            * Target Net Margin: 44.0% (within 40%-48% target net margin band, capped at $59.99 or Amazon ceiling)
        - Amazon Option 3 Match (when amazon_price provided):
            * Prefer Retail <= amazon_price (match at amazon_price - 0.04 when > $10) while honoring floors
            * Hard ceiling: Retail <= amazon_price + 5.00
        - 2x Bundle: 12% off total (ROUND(Retail * 2.0 * 0.88, 2) - 0.01)
        - 3x Bundle: 18% off total (ROUND(Retail * 3.0 * 0.82, 2) - 0.01)
    """
    total_cost = round(wholesale_cost + shipping_cost, 2)
    tier = (pricing_tier or "standard").strip().lower()
    if tier not in ("standard", "hero"):
        tier = "standard"

    def _eval(price_val: float):
        pf = round(0.0349 * price_val + 0.49, 2)
        rto = round(0.08 * price_val, 2)
        np_val = round(price_val - (total_cost + pf + rto), 2)
        nm_val = round((np_val / price_val) * 100, 2) if price_val > 0 else 0.0
        gm_val = round(((price_val - total_cost) / price_val) * 100, 2) if price_val > 0 else 0.0
        return pf, rto, np_val, nm_val, gm_val

    # Variable fee + RTO ratio = 0.0349 + 0.08 = 0.1149
    # Solve R = (COGS + 0.49) / (1 - 0.1149 - target_net_margin)
    elevated_shipping = total_cost > 0 and (shipping_cost / total_cost) >= 0.30
    if tier == "hero":
        target_net_ratio = 0.44
        min_net_margin_floor = 38.0
    elif return_risk_high or elevated_shipping:
        target_net_ratio = 0.35
        min_net_margin_floor = 25.0
    else:
        target_net_ratio = 0.305
        min_net_margin_floor = 25.0

    min_net_profit_floor = 5.00
    # Floor price required so Net_Profit >= $5.00 AND Net_Margin >= min_net_margin_floor
    floor_for_profit = (total_cost + 0.49 + min_net_profit_floor) / (1.0 - 0.1149)
    floor_for_margin = (total_cost + 0.49) / (1.0 - 0.1149 - (min_net_margin_floor / 100.0))
    hard_floor_price = max(floor_for_profit, floor_for_margin)

    target_raw_price = (total_cost + 0.49) / (1.0 - 0.1149 - target_net_ratio)
    max_cap = 59.99 if tier == "hero" else 54.99
    retail_1x = _to_psychological_price(target_raw_price, min_price=hard_floor_price, max_price=max_cap)

    amazon_compliant = True
    pricing_decision = "HERO_NET_40_48" if tier == "hero" else ("ESSENTIALS_NET_35" if target_net_ratio >= 0.35 else "ESSENTIALS_NET_30")

    if amazon_price is not None and amazon_price > 0:
        if retail_1x <= amazon_price:
            pricing_decision = "VERIFIED_WINNER"
        else:
            cand_match = round(amazon_price - 0.04, 2) if amazon_price > 10.0 else round(amazon_price, 2)
            _, _, m_net, m_nm, m_gm = _eval(cand_match)
            if m_net >= min_net_profit_floor and m_nm >= min_net_margin_floor and m_gm >= 35.0:
                retail_1x = cand_match
                pricing_decision = "ADAPTIVE_MATCH"
            else:
                # Tolerance window: <= Amazon + $5.00 max
                cand_cap = min(retail_1x, round(amazon_price + 4.96, 2))
                _, _, c_net, c_nm, c_gm = _eval(cand_cap)
                if (cand_cap - amazon_price) <= 5.00 and c_net >= min_net_profit_floor and c_nm >= min_net_margin_floor and c_gm >= 35.0:
                    retail_1x = cand_cap
                    pricing_decision = "TOLERANCE_WITHIN_5"
                else:
                    amazon_compliant = False
                    pricing_decision = "REJECT_COMMODITY_TRAP"

    # Multi-unit bundle calculations (using free incremental shipping on domestic)
    bundle_2 = round(retail_1x * 2.0 * 0.88, 2) - 0.01
    bundle_3 = round(retail_1x * 3.0 * 0.82, 2) - 0.01

    payment_fee, rto_buffer, net_profit, net_margin_pct, gross_margin_pct = _eval(retail_1x)
    is_viable = bool(
        amazon_compliant
        and net_profit >= min_net_profit_floor
        and net_margin_pct >= min_net_margin_floor
        and gross_margin_pct >= 35.0
    )

    return {
        "wholesale_cost": round(wholesale_cost, 2),
        "shipping_cost": round(shipping_cost, 2),
        "total_cost": total_cost,
        "retail_price_1x": retail_1x,
        "bundle_2_price": round(bundle_2, 2),
        "bundle_3_price": round(bundle_3, 2),
        "payment_fee": payment_fee,
        "rto_buffer": rto_buffer,
        "net_profit": net_profit,
        "net_margin_pct": net_margin_pct,
        "gross_margin_pct": gross_margin_pct,
        "amazon_price": amazon_price,
        "pricing_tier": tier,
        "pricing_decision": pricing_decision,
        "is_viable": is_viable,
    }


def slugify(text: str) -> str:
    """Generate clean URL-safe slug from text."""
    clean = re.sub(r"[^\w\s-]", "", text).strip().lower()
    slug = re.sub(r"[-\s]+", "-", clean)
    return slug[:120] if slug else "product"


def get_engine(database_url: Optional[str] = None) -> Engine:
    """Create and return SQLAlchemy engine configured for SQLite or PostgreSQL."""
    url = database_url or os.getenv("DATABASE_URL", "sqlite:///data/ecommerce.db")

    # Normalize Heroku / Supabase postgres:// dialect string for SQLAlchemy 2.0+
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql://", 1)

    # If standard postgresql:// is provided without explicit driver, default to psycopg2 or psycopg3
    if url.startswith("postgresql://") and not url.startswith("postgresql+"):
        try:
            import psycopg2  # noqa: F401
            url = url.replace("postgresql://", "postgresql+psycopg2://", 1)
        except ImportError:
            try:
                import psycopg  # noqa: F401
                url = url.replace("postgresql://", "postgresql+psycopg://", 1)
            except ImportError:
                pass

    if url.startswith("sqlite:///"):
        # Ensure SQLite data folder exists
        db_file = url.replace("sqlite:///", "")
        db_path = Path(db_file)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        return create_engine(url, connect_args={"check_same_thread": False})

    return create_engine(url, pool_pre_ping=True, pool_recycle=300)


def init_db(engine: Optional[Engine] = None) -> Engine:
    """Initialize database tables. Production PostgreSQL schema migrations are managed via Alembic."""
    eng = engine or get_engine()
    Base.metadata.create_all(bind=eng)

    # Local SQLite lightweight development fallback
    if str(eng.url).startswith("sqlite"):
        try:
            with eng.connect() as conn:
                res = conn.exec_driver_sql("PRAGMA table_info(products)").fetchall()
                cols = {row[1] for row in res}
                for col_name, col_def in [
                    ("specs_json", "JSON"),
                    ("category", "VARCHAR(128) DEFAULT 'Home & Kitchen'"),
                    ("viral_scripts_json", "JSON"),
                    ("fallback_affiliate_url", "VARCHAR(1024)"),
                ]:
                    if col_name not in cols:
                        conn.exec_driver_sql(f"ALTER TABLE products ADD COLUMN {col_name} {col_def}")

                res_v = conn.exec_driver_sql("PRAGMA table_info(product_variants)").fetchall()
                cols_v = {row[1] for row in res_v}
                if "retail_price_1x" not in cols_v and "retail_price" in cols_v:
                    conn.exec_driver_sql("ALTER TABLE product_variants ADD COLUMN retail_price_1x FLOAT")
                    conn.exec_driver_sql("UPDATE product_variants SET retail_price_1x = retail_price")
                elif "retail_price" not in cols_v and "retail_price_1x" in cols_v:
                    conn.exec_driver_sql("ALTER TABLE product_variants ADD COLUMN retail_price FLOAT")
                    conn.exec_driver_sql("UPDATE product_variants SET retail_price = retail_price_1x")
                conn.commit()
        except Exception:
            pass

    return eng


def get_session(engine: Optional[Engine] = None) -> Session:
    """Provide a new SQLAlchemy session."""
    eng = engine or get_engine()
    session_factory = sessionmaker(bind=eng, autoflush=False, autocommit=False)
    return session_factory()
