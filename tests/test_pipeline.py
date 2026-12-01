"""Unit test suite for Sprint 1: Database models, pricing math, and rate limiter."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from src.models.database import (
    Base,
    Product,
    ProductVariant,
    SyncAuditLog,
    calculate_pricing,
    init_db,
    slugify,
)
from src.services.cj_client import CJClient, TokenBucketRateLimiter


class TestPricingAndUnitEconomics:
    """Validate mathematical correctness of pricing formulas and margin gates."""

    def test_tiered_pricing_formulas(self):
        """Verify Two-Tier Net Margin Policy: standard essentials (25-35% net + $5 floor) and hero (40-48% net)."""
        # Low COGS ($5.00): protected by $5.00 minimum net profit floor instead of razor-thin % margin
        calc_low = calculate_pricing(5.00, 0.00)
        assert calc_low["retail_price_1x"] == 11.99
        assert calc_low["bundle_2_price"] == round(11.99 * 2.0 * 0.88, 2) - 0.01
        assert calc_low["bundle_3_price"] == round(11.99 * 3.0 * 0.82, 2) - 0.01
        assert calc_low["is_viable"] is True
        assert calc_low["net_profit"] >= 5.00
        assert calc_low["net_margin_pct"] >= 25.0

        # Mid COGS daily necessity ($12.00): priced cleanly in ~30% net margin band (competitive vs Amazon/Walmart)
        calc_mid = calculate_pricing(12.00, 0.00)
        assert 25.0 <= calc_mid["net_margin_pct"] <= 34.0
        assert calc_mid["net_profit"] >= 5.00
        assert calc_mid["is_viable"] is True

        # Elevated return/freight risk essentials ($12.00 + $6.00 shipping): ~35% net margin allowance
        calc_elev = calculate_pricing(12.00, 6.00)
        assert calc_elev["net_margin_pct"] >= 33.0
        assert calc_elev["is_viable"] is True

        # High-demand Hero tier ($12.00 COGS): 40%-48% net margin band
        calc_hero = calculate_pricing(12.00, 0.00, pricing_tier="hero")
        assert 40.0 <= calc_hero["net_margin_pct"] <= 48.0
        assert calc_hero["is_viable"] is True

        # High COGS ceiling: never exceeds $54.99 on standard essentials (and $59.99 on hero)
        calc_capped = calculate_pricing(28.00, 0.00)
        assert calc_capped["retail_price_1x"] <= 54.99

    def test_freight_addition_in_pricing(self):
        """Verify retail price incorporates non-zero freight cost and enforces $5.00 floor + 25% net margin."""
        wholesale = 5.00
        shipping = 2.00
        calc = calculate_pricing(wholesale, shipping)

        assert calc["total_cost"] == 7.00
        assert calc["net_profit"] >= 5.00
        assert calc["net_margin_pct"] >= 25.0
        assert calc["is_viable"] is True

    def test_slugify_helper(self):
        """Verify URL slug sanitization."""
        slug = slugify("Under-Desk Heavy-Duty Cable Tray (No Drill!) - Black")
        assert "no-drill" in slug
        assert "(" not in slug
        assert "!" not in slug
        assert slug.islower()


class TestRateLimiter:
    """Validate Token Bucket Rate Limiter timing and thread safety."""

    def test_token_bucket_spacing(self):
        """Verify consecutive requests are throttled to configured rate."""
        rate = 5.0  # 5 tokens/second -> 0.20s spacing
        limiter = TokenBucketRateLimiter(rate=rate, capacity=1.0)

        t0 = time.monotonic()
        # First call has available token -> 0 wait
        w1 = limiter.acquire()
        # Second call must wait ~0.20s
        w2 = limiter.acquire()
        t1 = time.monotonic()

        elapsed = t1 - t0
        assert elapsed >= 0.18  # Allow slight timing tolerance
        assert w2 > 0.15

    def test_thread_safe_token_bucket(self):
        """Verify concurrent multi-threaded acquires do not cause race conditions."""
        rate = 20.0  # 20 tokens/sec -> 0.05s per token
        limiter = TokenBucketRateLimiter(rate=rate, capacity=1.0)

        def worker():
            return limiter.acquire()

        t0 = time.monotonic()
        with ThreadPoolExecutor(max_workers=5) as executor:
            waits = list(executor.map(lambda _: worker(), range(5)))
        t1 = time.monotonic()

        elapsed = t1 - t0
        # 5 requests at 20 QPS requires at least 4 intervals = 0.20s total
        assert elapsed >= 0.18
        assert len(waits) == 5


class TestLiabilityWhitelist:
    """Validate filtering of restricted cosmetic and ingestible categories."""

    def test_prohibited_keywords(self):
        client = CJClient(api_key="mock_key")
        assert client.is_prohibited_product("EELHOE Collagen Anti-Aging Face Cream") is True
        assert client.is_prohibited_product("Herbal Slimming Detox Tea") is True
        assert client.is_prohibited_product("Heavy Blend Fleece Cotton Hoodie") is True
        assert client.is_prohibited_product("Men's Athletic Running Shoes") is True
        assert client.is_prohibited_product("Moisturizing Face Mask Gel") is True
        assert client.is_prohibited_product("EMS Microcurrent Facial Sculpting Device") is True
        assert client.is_prohibited_product("Deep Pore Cleansing Blackhead Remover Strips") is True
        assert client.is_prohibited_product("SANSI 60W Equivalent LED Light Bulbs") is True
        assert client.is_prohibited_product("OUHOE Automotive Rust Remover Spray") is True

    def test_amazon_option3_pricing_gate(self):
        """Verify Amazon Option 3 verified winner, adaptive match, and commodity trap rejection."""
        # Standard target already beats Amazon price ($15.99 <= $19.99)
        winner = calculate_pricing(8.00, 0.00, amazon_price=19.99)
        assert winner["retail_price_1x"] == 15.99
        assert winner["pricing_decision"] == "VERIFIED_WINNER"
        assert winner["is_viable"] is True

        # Adaptive match down to Amazon price ($19.99) when standard target ($21.99) is higher
        matched = calculate_pricing(12.00, 0.00, amazon_price=19.99)
        assert matched["retail_price_1x"] == 19.95
        assert matched["pricing_decision"] == "ADAPTIVE_MATCH"
        assert matched["is_viable"] is True

        # Commodity trap: COGS $25.74 vs Amazon $24.99 cannot pass minimum margin/profit
        rejected = calculate_pricing(25.74, 0.00, amazon_price=24.99)
        assert rejected["is_viable"] is False
        assert rejected["pricing_decision"] == "REJECT_COMMODITY_TRAP"

    def test_whitelisted_products(self):
        client = CJClient(api_key="mock_key")
        assert client.is_prohibited_product("Under Desk Cable Management Tray") is False
        assert client.is_prohibited_product("Magnetic LED Rechargeable Cabinet Bar") is False
        assert client.is_prohibited_product("Car Seat Leather Gap Storage Organizer") is False
        assert client.is_prohibited_product("Adjustable Aluminum Laptop Stand") is False
        assert client.is_prohibited_product("Electric Automatic Jar Opener") is False


class TestDatabaseModels:
    """Validate SQLAlchemy model mapping and relational integrity."""

    @pytest.fixture
    def db_session(self):
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(bind=engine)
        SessionLocal = sessionmaker(bind=engine)
        session = SessionLocal()
        yield session
        session.close()

    def test_product_and_variant_persistence(self, db_session: Session):
        """Test creating a product with variants and cascading relationship."""
        product = Product(
            pid="CJ-TEST-PID-001",
            title="Magnetic Wireless LED Closet Light",
            brand_title="HomeLight Pro",
            slug="magnetic-wireless-led-closet-light",
            pas_description_html="<p>Test PAS copy</p>",
            features_json=[{"title": "USB-C", "desc": "Fast charging"}],
            seo_meta_json={"meta_title": "LED Closet Light"},
            faq_schema_json=[{"question": "How fast?", "answer": "3-7 days"}],
            viral_scripts_json=[{"index": 1, "hook": "Test hook"}],
            is_active=True,
        )
        db_session.add(product)
        db_session.flush()

        variant = ProductVariant(
            vid="CJ-TEST-VID-001",
            product_id=product.id,
            sku="CJST001-WHITE",
            wholesale_cost=8.50,
            shipping_cost=0.00,
            retail_price=21.24,
            bundle_2_price=37.38,
            bundle_3_price=52.25,
            us_warehouse_stock=150,
            carrier_name="USPS",
            delivery_sla="3-5 Days",
            is_available=True,
        )
        db_session.add(variant)
        db_session.commit()

        # Query back
        saved = db_session.query(Product).filter_by(pid="CJ-TEST-PID-001").first()
        assert saved is not None
        assert saved.title == "Magnetic Wireless LED Closet Light"
        assert len(saved.variants) == 1
        assert saved.variants[0].vid == "CJ-TEST-VID-001"
        assert saved.variants[0].us_warehouse_stock == 150
        assert saved.variants[0].product.pid == "CJ-TEST-PID-001"

    def test_sync_audit_log_persistence(self, db_session: Session):
        """Test persisting sync audit logs."""
        log = SyncAuditLog(
            sync_type="DISCOVER",
            items_processed=15,
            items_updated=8,
            errors_json=[{"pid": "123", "error": "Low stock"}],
        )
        db_session.add(log)
        db_session.commit()

        saved_log = db_session.query(SyncAuditLog).first()
        assert saved_log is not None
        assert saved_log.sync_type == "DISCOVER"
        assert saved_log.items_processed == 15
        assert saved_log.items_updated == 8
        assert len(saved_log.errors_json) == 1
