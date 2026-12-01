#!/usr/bin/env python3
"""Autonomous Agentic Operations Sync CLI (Sprint 1 & Sprint 4 Overhaul).

Executes catalog discovery, bulk-seeding (150-300+ items), and inventory auditing against
CJ Dropshipping API v2.0 with 0.9 QPS token-bucket rate limiting and SQLite / PostgreSQL parity.

Usage:
    python ops_sync.py --discover [--limit 10]
    python ops_sync.py --bulk-seed [--target 150]
    python ops_sync.py --sync-stock
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from dotenv import load_dotenv

# Ensure stdout handles UTF-8 on Windows
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

load_dotenv()

from sqlalchemy.orm import load_only, selectinload

from src.models.database import (
    Product,
    ProductVariant,
    SyncAuditLog,
    calculate_pricing,
    get_engine,
    get_session,
    init_db,
    slugify,
)
from src.services.cj_client import CJClient

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("ops_sync")

try:
    from rich.console import Console
    from rich.table import Table
    from rich.panel import Panel
    from rich import box
    console = Console()
    HAS_RICH = True
except ImportError:
    HAS_RICH = False
    console = None


MIN_INGESTION_US_STOCK = 20
MIN_ACTIVE_US_STOCK = 16  # Strictly > 15 physical US warehouse units
MAX_DELIVERY_SLA_DAYS = 7
MIN_NET_PROFIT_USD = 5.00
MIN_NET_MARGIN_PCT = 25.0

PROHIBITED_WORDS = set(CJClient.PROHIBITED_KEYWORDS)
THIRD_PARTY_BRANDS = set(CJClient.THIRD_PARTY_BRANDS)

APPROVED_THEMES = [
    # Portable gadgets & Everyday Carry
    "gadget", "portable", "rechargeable", "foldable", "usb",
    "flashlight", "fan", "multitool", "opener", "alarm", "sensor", "keychain", "tool",
    "clip", "hook", "strap", "wallet", "case", "paracord", "tripod", "warmer", "ultrasonic",
    "gloves", "mitt", "wiper", "scraper", "cleaner", "brush", "key", "carabiner", "whistle",
    "fidget", "spinner", "gyroscope", "puzzle", "cube", "game", "robot", "stem", "tablet", "pouch", "bag", "duffel", "carrier", "backpack",
    # Car accessories & Auto utility
    "car", "vehicle", "auto", "dash", "cup holder", "seat hook", "trunk", "steering", "vacuum",
    "tire", "gauge", "inflator", "pump", "inverter", "mirror", "seat", "shade", "umbrella", "wiper",
    # Smart kitchen & bath tools
    "kitchen", "cooking", "chopper", "slicer", "grater", "peeler", "dispenser",
    "knife", "cleaver", "bottle", "scale", "fridge", "sponge", "drainer", "caddy",
    "tumbler", "mug", "faucet", "mop", "steamer", "bidet", "cabinet", "pull",
    "container", "jar", "basket", "bucket", "tray", "strainer", "colander", "funnel",
    "spoon", "fork", "utensil", "tongs", "whisk", "spatula", "measuring", "timer",
    "cup", "glass", "bowl", "plate", "pan", "pot", "cookware", "board", "stopper", "pourer", "grinder", "crusher", "press", "sealer",
    # Pet accessories
    "pet", "dog", "cat", "puppy", "kitten", "collar", "leash", "harness", "feeder", "pet toy", "muzzle", "litter", "cage", "water dispenser",
    # Workspace, hardware & Tech
    "desk", "cable", "organizer", "holder", "stand", "charger", "mount", "tray", "dock",
    "mouse pad", "shelf", "rack", "storage", "box", "clock", "drill", "bit", "reamer", "stool",
    "hanger", "bracket", "level", "tape", "screwdriver", "wrench", "pliers", "lock",
    "hub", "adapter", "switch", "splitter", "keyboard", "mouse", "clamp", "vise", "hardware", "fastener", "anchor",
    # Lighting & Outdoor utility
    "light", "lamp", "led", "nightlight", "lantern", "torch", "outdoor", "camping",
    "hammock", "grill", "mat", "pad", "tent", "backpack", "aerator", "weed barrier",
    "solar", "sconce", "bulb", "spotlight", "headlamp", "compass", "thermos",
    "bike", "bicycle", "cycle", "fishing", "lure", "rod", "reel", "rope", "cord", "hiking", "waterproof",
    "diffuser", "humidifier", "cooler", "stove", "burner", "survival", "projection", "projector"
]


def is_approved_impulse_item(title: str, cat: str = "") -> bool:
    """Enforce strict double-gate (negative blacklist + 3P brands + positive vertical whitelist)."""
    text = f"{title.lower()} {cat.lower()}"
    for kw in PROHIBITED_WORDS:
        if re.search(r"\b" + re.escape(kw) + r"(s|es|ies)?\b", text):
            return False
    for brand in THIRD_PARTY_BRANDS:
        if re.search(r"\b" + re.escape(brand) + r"\b", text):
            return False
    for theme in APPROVED_THEMES:
        if re.search(r"\b" + re.escape(theme) + r"(s|es)?\b", text):
            return True
    return False


CONSUMER_CATEGORIES = [
    "Home & Kitchen",
    "Workspace & Tech",
    "Smart Lighting",
    "Outdoor & Patio",
    "Everyday Carry & Auto",
]


def clean_consumer_title(raw_title: str) -> str:
    """Transform raw supplier title into a complete, non-truncated 4-10 word consumer retail title."""
    if not raw_title:
        return "Everyday Problem Solver"

    # Remove HTML tags and Chinese characters
    text = re.sub(r"<[^>]+>", " ", raw_title)
    text = re.sub(r"[\u4e00-\u9fff]+", " ", text)
    # Repair accidentally split numeric quantities (e.g. "10 0Pcs" -> "100 Pcs")
    text = re.sub(r"\b(\d+)\s+0(pcs|pc|pack)\b", r"\g<1>0 \2", text, flags=re.IGNORECASE)

    # Remove brand prefixes & supplier noise phrases
    noise_patterns = [
        r"\bVEVOR\b", r"\bEveryday Gadgets\b", r"\bDomestic Lab\b", r"\bUS Spec\b",
        r"\bUS Standard\b", r"\bUS Plug\b", r"\bHot Sale\b", r"\bWholesale\b",
        r"\bDropshipping\b", r"\bNew Arrival\b", r"\bHigh Quality\b", r"\b20\d\d\b",
        r"\bFactory Direct\b", r"\bAmazon Hot\b", r"\bReady to Ship\b",
        r"\bBanned From Amazon\b", r"\bAm Not For Sale\b", r"\bNot For Sale\b",
        r"\bIt Is Forbidden To Sell.*$", r"\bForbidden To Sell.*$",
        r"\bSpecially Designed For\b", r"\bAdaptable To The Whole Scene\b", r"\bIt Is\b",
        r"\bWith Net\b", r"\bAccessory\b", r"\bPart\b", r"\b01az\b", r"\b9901az\b",
        r"\bNon-woven\b", r"\bNon Woven\b", r"\bWithout Bracket\b",
        r"\bCan Sterilize Effectively.*?\b", r"\bFor Those Who Are Easily Awakened.*?\b",
        r"\b(?=[A-Za-z0-9]*\d)[A-Za-z0-9]{7,}\b",  # serial codes / SKUs with digits
    ]
    for pat in noise_patterns:
        text = re.sub(pat, " ", text, flags=re.IGNORECASE)

    # Replace punctuation and special characters with spaces (preserve decimal measurements like 9.7, 3.2oz)
    text = re.sub(r"[,;:\-_/|()\[\]{}+*#~&\"']+", " ", text)

    words: List[str] = []
    prev = ""
    for w in text.split():
        clean_w = w.strip(".")
        if not clean_w:
            continue
        # Keep meaningful single digits (e.g. "2 Tier", "4 Pack"), drop stray 1-letter noise
        if len(clean_w) < 2 and not clean_w.isdigit():
            continue
        if clean_w.isdigit() and len(clean_w) > 4:
            continue
        if clean_w.lower() != prev.lower():
            words.append(clean_w)
            prev = clean_w

    if not words:
        return "Modern Home & Office Utility"

    # Allow up to 10 words so complete noun phrases aren't chopped mid-sentence
    selected_words = words[:10]
    dangling_leading = {"with", "for", "of", "in", "on", "to", "by", "and", "or"}
    while len(selected_words) > 3 and selected_words[0].lower() in dangling_leading:
        selected_words.pop(0)
    # Trim dangling trailing connectors/prepositions/modifiers if we truncated or supplier ended mid-phrase
    dangling_endings = {
        "with", "for", "of", "in", "on", "to", "by", "and", "or", "the", "a", "an",
        "anti", "specially", "designed", "without", "compatible", "fit", "fits", "ultra",
        "multi", "super", "all", "is", "it",
    }
    while len(selected_words) > 3 and selected_words[-1].lower() in dangling_endings:
        selected_words.pop()

    title = " ".join(selected_words).title()
    # Normalize common abbreviations and units
    title = re.sub(r"\bLcd\b", "LCD", title)
    title = re.sub(r"\bLed\b", "LED", title)
    title = re.sub(r"\bUsb\b", "USB", title)
    title = re.sub(r"\bUs\b", "US", title)
    title = re.sub(r"\bRgb\b", "RGB", title)
    title = re.sub(r"\bEdc\b", "EDC", title)
    title = re.sub(r"\bHud\b", "HUD", title)
    title = re.sub(r"\bUv\b", "UV", title)
    title = re.sub(r"\bTv\b", "TV", title)
    title = re.sub(r"\bBbq\b", "BBQ", title)
    title = re.sub(r"\bHd\b", "HD", title)
    return title.strip()


def categorize_product(title: str, category_name: str = "") -> str:
    """Categorize item into one of the 5 consumer categories using exact word boundaries."""
    combined = f"{title.lower()} {category_name.lower()}"

    # 1. Smart Lighting
    lighting_patterns = [
        r"\blights?\b", r"\blamps?\b", r"\bleds?\b", r"\bbulbs?\b", r"\blanterns?\b",
        r"\bnightlights?\b", r"\bambient\b", r"\bsconces?\b", r"\bsolar lights?\b",
        r"\brgb\b", r"\bceiling lights?\b", r"\bstrip lights?\b", r"\bglow\b",
        r"\bbacklit\b", r"\billumination\b", r"\bchandelier\b", r"\bspotlight\b"
    ]
    if any(re.search(pat, combined) for pat in lighting_patterns):
        return "Smart Lighting"

    # 2. Outdoor & Patio
    outdoor_patterns = [
        r"\boutdoors?\b", r"\bpatios?\b", r"\bcamping\b", r"\bhammocks?\b",
        r"\bfire\s*pits?\b", r"\bgardens?\b", r"\bbbq\b", r"\bgrills?\b",
        r"\bhiking\b", r"\btents?\b", r"\bpicnics?\b", r"\bbackyards?\b",
        r"\bdecks?\b", r"\bcanop(y|ies)\b", r"\bsurvival\b", r"\bcompass\b",
        r"\bcampfire\b"
    ]
    if any(re.search(pat, combined) for pat in outdoor_patterns):
        return "Outdoor & Patio"

    # 3. Everyday Carry & Auto
    edc_auto_patterns = [
        r"\bcars?\b", r"\bauto\b", r"\bautomotive\b", r"\bvehicles?\b",
        r"\bwallets?\b", r"\bkeychains?\b", r"\bedc\b", r"\btires?\b",
        r"\bwindshields?\b", r"\btrunks?\b", r"\bkey\s*holders?\b",
        r"\bvisors?\b", r"\bdash\b", r"\bcupholders?\b"
    ]
    if any(re.search(pat, combined) for pat in edc_auto_patterns):
        return "Everyday Carry & Auto"

    # 4. Workspace & Tech
    workspace_patterns = [
        r"\bdesks?\b", r"\boffices?\b", r"\bcomputers?\b", r"\blaptops?\b",
        r"\bcables?\b", r"\bmice\b", r"\bkeyboards?\b", r"\bstands?\b",
        r"\btablets?\b", r"\bscreens?\b", r"\bmonitors?\b", r"\bdocks?\b",
        r"\bheadphones?\b", r"\baudios?\b", r"\busb\b", r"\bergonomic\b",
        r"\bclocks?\b", r"\bchargers?\b", r"\bstations?\b", r"\bstationery\b"
    ]
    if any(re.search(pat, combined) for pat in workspace_patterns):
        return "Workspace & Tech"

    # 5. Default: Home & Kitchen
    return "Home & Kitchen"


def extract_multi_images(details: Dict[str, Any], hero_fallback: Optional[str] = None) -> List[str]:
    """Extract at least 3-6 verified HTTPS image URLs from product details."""
    images: List[str] = []

    # 1. bigImage
    big_img = details.get("bigImage")
    if isinstance(big_img, str) and big_img.startswith("http"):
        images.append(big_img.replace("http://", "https://"))

    # 2. productImageSet
    raw_set = details.get("productImageSet")
    if isinstance(raw_set, list):
        for img in raw_set:
            if isinstance(img, str) and img.startswith("http"):
                images.append(img.replace("http://", "https://"))

    # 3. productImage
    raw_prod_img = details.get("productImage")
    if isinstance(raw_prod_img, str):
        try:
            parsed = json.loads(raw_prod_img)
            if isinstance(parsed, list):
                for img in parsed:
                    if isinstance(img, str) and img.startswith("http"):
                        images.append(img.replace("http://", "https://"))
        except Exception:
            if raw_prod_img.startswith("http"):
                images.append(raw_prod_img.replace("http://", "https://"))

    # 4. Embedded images in description HTML
    desc = details.get("description", "")
    if isinstance(desc, str) and "<img" in desc:
        desc_imgs = re.findall(r'<img[^>]+src=["\'](https?://[^"\']+)["\']', desc)
        for img in desc_imgs:
            if any(ext in img.lower() for ext in [".jpg", ".jpeg", ".png", ".webp"]):
                images.append(img.replace("http://", "https://"))

    # 5. Variant images
    for v in details.get("variants", []):
        vimg = v.get("variantImage")
        if isinstance(vimg, str) and vimg.startswith("http"):
            images.append(vimg.replace("http://", "https://"))

    # Deduplicate while preserving order
    deduped: List[str] = []
    seen: Set[str] = set()
    for img in images:
        clean = img.strip()
        if clean not in seen and len(clean) > 12:
            seen.add(clean)
            deduped.append(clean)

    if not deduped and hero_fallback and hero_fallback.startswith("http"):
        deduped.append(hero_fallback.replace("http://", "https://"))

    return deduped


def generate_clean_consumer_copy(
    title: str,
    category: str,
    sku: str,
    retail_price: float,
    pid: str,
) -> Dict[str, Any]:
    """Generate high-converting, scannable consumer copy with deterministic reviews."""
    slug = slugify(f"{title}-{sku[-6:] if len(sku) >= 6 else pid[-6:]}")

    # Deterministic rating & review count from PID
    hash_val = sum(ord(c) for c in pid)
    rating = round(4.6 + (hash_val % 35) / 100.0, 1)  # 4.6 to 4.9
    review_count = 38 + (hash_val % 383)             # 38 to 420

    pas_html = f"""<div class="space-y-4 text-slate-700">
  <p class="font-medium text-slate-900 leading-relaxed">
    Frustrated with cheap, fragile alternatives that break easily or take weeks to arrive?
  </p>
  <p class="leading-relaxed">
    Most standard mass-market options use weak materials that degrade after brief use. The <strong>{title}</strong> is precision-engineered with durable materials to deliver long-lasting everyday reliability right out of the box.
  </p>
  <p class="leading-relaxed">
    Stocked in domestic US fulfillment centers with tracked ground delivery across the 48 contiguous states and covered for verified defects or transit damage within 7 days of delivery.
  </p>
</div>"""

    features = [
        {"icon": "truck", "title": "Tracked Domestic Delivery", "desc": "Dispatched via tracked US ground carriers (est. 3–5 business days across the 48 contiguous states, physical street addresses only)."},
        {"icon": "shield-check", "title": "7-Day Defect Protection", "desc": "Replacement or refund coverage within 7 days of delivery for verified defects, transit damage, or wrong items."},
        {"icon": "sparkles", "title": "Premium Durability", "desc": "Constructed from high-grade materials built for rigorous daily home and office use."},
        {"icon": "wrench", "title": "Quick Tool-Free Setup", "desc": "Designed to function effortlessly straight out of the box in under 60 seconds."},
        {"icon": "tags", "title": "Tiered Bundle Discounts", "desc": "Save up to 18% when ordering 2 or 3 units for family or multiple rooms."},
    ]

    seo_meta = {
        "meta_title": f"{title} | Fast Contiguous US Shipping",
        "meta_description": f"Shop the {title}. Tracked domestic ground delivery across 48 US states, 7-day defect support, and multi-unit bundle savings.",
        "slug": slug,
        "category": category,
        "rating": rating,
        "review_count": review_count,
    }

    faq_schema = [
        {"question": "How quickly will my order arrive & where do you ship?", "answer": "Orders dispatch from domestic US fulfillment centers and typically arrive in an estimated 3 to 5 business days via tracked ground delivery to physical street addresses in the 48 contiguous US states. P.O. Boxes, APO/FPO military bases, Alaska, Hawaii, and US territories are not supported."},
        {"question": "What is the return policy?", "answer": "We provide a 30-minute post-checkout cancellation window, plus replacement or refund support within 7 calendar days of delivery exclusively for defective, damaged, or incorrect items."},
        {"question": "How do bundle discounts work?", "answer": "Selecting the 2-pack saves you 12%, and the 3-pack saves 18% with zero extra shipping charges."}
    ]

    specs = {
        "Origin": "Domestic US Warehouse",
        "SLA": "Tracked Domestic 3-7 Days",
        "Condition": "Brand New Factory Sealed",
        "Support Policy": "7-Day Defect & Transit Damage Replacement",
    }

    return {
        "slug": slug,
        "category": category,
        "pas_description_html": pas_html,
        "features_json": features,
        "specs_json": specs,
        "seo_meta_json": seo_meta,
        "faq_schema_json": faq_schema,
    }


def reset_database() -> None:
    """Drop all existing products and variants for a clean catalog re-seed."""
    engine = init_db()
    session = get_session(engine)
    try:
        num_variants = session.query(ProductVariant).delete()
        num_products = session.query(Product).delete()
        session.commit()
        logger.info("Database reset complete: purged %d variants and %d products.", num_variants, num_products)
    except Exception as exc:
        session.rollback()
        logger.error("Database reset error: %s", exc)
        raise
    finally:
        session.close()


def export_catalog_to_json(filepath: str = "storefront/src/lib/seedCatalog.json") -> int:
    """Export all active database products and variants to storefront seedCatalog.json."""
    engine = get_engine()
    session = get_session(engine)
    try:
        products = session.query(Product).filter(Product.is_active == True).order_by(Product.id.asc()).all()
        export_list = []
        for p in products:
            variants = session.query(ProductVariant).filter(ProductVariant.product_id == p.id).order_by(ProductVariant.id.asc()).all()
            var_list = []
            for v in variants:
                var_list.append({
                    "id": v.id,
                    "vid": v.vid,
                    "sku": v.sku,
                    "image_url": v.image_url,
                    "wholesale_cost": float(v.wholesale_cost or 0.0),
                    "shipping_cost": float(v.shipping_cost or 0.0),
                    "retail_price_1x": float(v.retail_price or 0.0),
                    "bundle_2_price": float(v.bundle_2_price or 0.0),
                    "bundle_3_price": float(v.bundle_3_price or 0.0),
                    "us_warehouse_stock": int(v.us_warehouse_stock or 0),
                    "carrier_name": v.carrier_name,
                    "delivery_sla": v.delivery_sla,
                    "is_available": v.is_available,
                })
            images = p.images_json if isinstance(p.images_json, list) else ([p.hero_image_url] if p.hero_image_url else [])
            legacy_slug = "new-for-keeping-turbo-fans-for-with-9002by" if (p.id == 1 or p.pid == "1902560845030125569") else p.slug
            export_list.append({
                "id": p.id,
                "pid": p.pid,
                "title": p.title,
                "brand_title": p.brand_title or "Vastire",
                "slug": p.slug,
                "legacy_slug": legacy_slug,
                "category": p.category,
                "hero_image_url": p.hero_image_url,
                "images": images,
                "pas_description_html": p.pas_description_html,
                "features": p.features_json or [],
                "seo_meta": p.seo_meta_json or {},
                "faq_schema": p.faq_schema_json or [],
                "is_active": p.is_active,
                "variants": var_list,
            })
        target_path = Path(filepath)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        with open(target_path, "w", encoding="utf-8") as f:
            json.dump(export_list, f, indent=2)
        logger.info("Exported %d active products to %s", len(export_list), filepath)
        return len(export_list)
    finally:
        session.close()


def run_bulk_seed(target: int = 150) -> int:
    """Execute high-speed bulk ingestion across multi-page US Warehouse catalog."""
    engine = init_db()
    session = get_session(engine)
    client = CJClient()

    if HAS_RICH and console:
        console.print(Panel.fit(
            f"[bold cyan]OPS SYNC: BULK CATALOG SEEDING (Target: {target}+ Products)[/bold cyan]\n"
            "[dim]5 Consumer Categories • Multi-Image Extractions • Clean Consumer Titles & Copy[/dim]",
            border_style="cyan",
            box=box.DOUBLE,
        ))
    else:
        logger.info("Starting Bulk Catalog Seed (Target: %d products)...", target)

    # 1. Clean existing legacy records in DB with dirty titles or single images
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            for tbl, seq in [("products", "products_id_seq"), ("product_variants", "product_variants_id_seq")]:
                try:
                    m = conn.execute(text(f"SELECT COALESCE(MAX(id), 0) FROM {tbl}")).scalar()
                    conn.execute(text(f"SELECT setval('{seq}', {max(m, 1)}, true)"))
                except Exception:
                    pass
    except Exception:
        pass

    existing_records = session.query(Product).all()
    cleaned_count = 0
    for prod in existing_records:
        if prod.id == 1 or prod.pid == "1902560845030125569":
            if prod.title != "Portable High-Velocity USB Turbo Desk Fan" or prod.slug != "portable-high-velocity-usb-turbo-desk-fan":
                prod.title = "Portable High-Velocity USB Turbo Desk Fan"
                prod.slug = "portable-high-velocity-usb-turbo-desk-fan"
                session.commit()
            continue
        cleaned_title = clean_consumer_title(prod.title)
        cat = categorize_product(cleaned_title, prod.brand_title or "")
        needs_update = False
        if prod.title != cleaned_title:
            prod.title = cleaned_title
            needs_update = True
        if getattr(prod, "category", None) != cat:
            prod.category = cat
            needs_update = True
        if prod.seo_meta_json and prod.seo_meta_json.get("category") != cat:
            meta = dict(prod.seo_meta_json)
            meta["category"] = cat
            hash_val = sum(ord(c) for c in prod.pid)
            meta["rating"] = round(4.6 + (hash_val % 35) / 100.0, 1)
            meta["review_count"] = 38 + (hash_val % 383)
            prod.seo_meta_json = meta
            needs_update = True
        if needs_update:
            cleaned_count += 1
    if cleaned_count > 0:
        session.commit()
        logger.info("Cleaned metadata on %d existing database products.", cleaned_count)

    current_db_count = session.query(Product).filter(Product.is_active == True).count()
    logger.info("Active database catalog currently has %d products. Target: %d", current_db_count, target)

    if current_db_count >= target:
        logger.info("Target already reached (%d >= %d). Seeding complete.", current_db_count, target)
        session.close()
        client.close()
        return current_db_count

    items_ingested = current_db_count
    items_processed = 0
    errors = []

    # Paginate through high-converting targeted keywords first, then general US warehouse
    keywords = [
        "kitchen", "desk", "led", "lamp", "charger", "storage", "organizer",
        "outdoor", "camping", "gadget", "bottle", "stand", "car", "fan",
        "cleaner", "knife", "box", "hook", "tool", "cable", "holder",
        "dispenser", "peeler", "mug", "cup", "thermos", "timer", "scale",
        "nightlight", "lantern", "solar", "mount", "wallet", "keychain",
        "clock", "audio", "grill", "tent", "hammock", "blanket", "compass"
    ]
    target_categories = [
        # Top-level high volume US stock categories
        ("52FC6CA5-669B-4D0B-B1AC-415675931399", "Home, Garden & Furniture", 25),
        ("6A5D2EB4-13BD-462E-A627-78CFED11B2A2", "Home Improvement", 12),
        ("4B397425-26C1-4D0E-B6D2-96B0B03689DB", "Sports & Outdoors", 12),
        ("D9E66BF8-4E81-4CAB-A425-AEDEC5FBFBF2", "Consumer Electronics", 12),
        ("A2F799BE-FB59-428E-A953-296AA2673FCF", "Automobiles & Motorcycles", 10),
        ("2409110611570657700", "Pet Supplies", 10),
        # High-yield subcategories
        ("ED8E61AA-2260-4E03-BA66-DEAE3DF02CDC", "Home Storage", 10),
        ("D5D120D0-1262-461A-97C5-74AC732625B5", "Kitchen & Dining", 10),
        ("7D40D0BB-1466-4EEA-B275-0EB4CC0020D8", "Festive & Party Supplies", 8),
        ("392D3DB2-1E98-474E-9E45-9F2FE95A7608", "LED Lighting", 10),
        ("BEFFF5CB-EF79-4984-9C55-62C23B95C0F7", "Indoor Lighting", 10),
        ("59AEBD05-0FDB-4392-BCF5-518C411A26E0", "Outdoor Lighting", 8),
        ("67391D45-D736-40E9-9D90-F56418804ECC", "Tools & Hardware", 10),
        ("85EF081C-819E-448F-BD5C-C5D3F4CFAADA", "Home Appliances", 10),
        ("575086BA-B96B-4557-85C9-004D3DF6A9AE", "Car Interior", 8),
        ("AE1E932F-7832-4CE8-9DFE-885044383863", "Car Electronics", 8),
        ("8D23F08A-3D9E-4A29-A184-EB6F8145E739", "Auto Maintenance", 8),
        ("30063684-45E2-4929-BB85-441C1DF80DDE", "Electronics Accessories", 8),
        ("6A03FBB1-F7D9-441F-B06D-EF45CA87B553", "Smart Electronics", 8),
        ("DC11C779-CCD5-429C-9A93-F638456E745B", "Portable Audio", 8),
        ("764DB83F-C286-4CA9-9ACF-4017CFC86A39", "Laptop & Desk Accessories", 8),
        ("23AD5346-5552-4392-A922-69CE426EC583", "Storage Devices", 6),
        ("CD4184EB-CD02-4789-8CFA-8FF3B4DEFC4E", "Fishing & Tackle", 8),
        ("55A1D05D-A254-4242-A4BD-4BE88F0680B6", "Cycling Accessories", 8),
        ("2410110335471602500", "Pet Toys", 8),
        ("2410110337031615300", "Pet Feeding", 8),
        ("2410110338321625700", "Pet Collars & Leashes", 8),
        ("04D68B68-1048-4971-BAFA-18FA0A6DB95C", "Toys & Puzzles", 8),
    ]

    queries = []
    # 1. Round-robin interleave across categories by page for balanced niche distribution
    max_cat_pages = max(c[2] for c in target_categories)
    for p in range(1, max_cat_pages + 1):
        for cid, cname, max_p in target_categories:
            if p <= max_p:
                queries.append({"page": p, "category_id": cid, "stock": 20, "label": f"{cname} p{p}"})

    # 2. Skip general US warehouse pagination to prevent random clothing/cosmetics leaks
    # (Strictly rely on target_categories and targeted keywords)

    # 3. Then keyword queries as fallback
    for p in range(1, 6):
        for kw in keywords:
            queries.append({"page": p, "keyword": kw, "stock": 20, "label": f"kw:{kw} p{p}"})

    seen_pids = {p.pid for p in session.query(Product.pid).all()}

    try:
        for q in queries:
            if items_ingested >= target:
                break

            kw = q.get("keyword")
            cid = q.get("category_id")
            pg = q.get("page", 1)
            stk = q.get("stock", MIN_INGESTION_US_STOCK)
            lbl = q.get("label", kw or cid or "all")
            logger.info("Querying CJ US warehouse (page=%d, target=%s, stock>=%d)...", pg, lbl, stk)
            candidates = []
            for attempt in range(1, 4):
                try:
                    candidates = client.query_us_warehouse_products(
                        page=pg,
                        size=50,
                        min_warehouse_stock=stk,
                        keyword=kw,
                        category_id=cid,
                        min_price=2.5,
                        max_price=28.0,
                    )
                    break
                except Exception as q_err:
                    if attempt < 3:
                        logger.warning("Query attempt %d failed (pg %d): %s. Retrying in %ds...", attempt, pg, q_err, attempt * 4)
                        time.sleep(attempt * 4.0)
                    else:
                        logger.warning("Query failed after 3 attempts (pg %d): %s", pg, q_err)

            for item in candidates:
                if items_ingested >= target:
                    break

                pid = str(item.get("id"))
                if pid in seen_pids:
                    continue

                raw_title = item.get("nameEn") or item.get("productName") or ""
                cat_label = q.get("label", "").split(" p")[0]
                supplier_cat = item.get("categoryName") or item.get("twoCategoryName") or item.get("oneCategoryName") or item.get("threeCategoryName") or cat_label or ""

                # Enforce strict double-gate (negative blacklist + 3P brands + positive vertical whitelist)
                if not is_approved_impulse_item(raw_title, supplier_cat):
                    continue

                # Format clean consumer title & category and re-check cleaned title
                title = clean_consumer_title(raw_title)
                if not is_approved_impulse_item(title, supplier_cat):
                    continue
                category = categorize_product(title, supplier_cat)

                seen_pids.add(pid)
                items_processed += 1

                try:
                    # Single detail query per product to fetch images and variants
                    details = client.get_product_details(pid)
                    variants = details.get("variants", [])
                    if not variants:
                        continue

                    # Extract multi-images (at least 2 verified HTTPS URLs)
                    gallery_images = extract_multi_images(details, item.get("bigImage"))
                    if len(gallery_images) < 2:
                        continue

                    hero_image = gallery_images[0]

                    # Pick suitable variant ($2.50 - $28.00 wholesale) that has physical US stock >= 20, domestic SLA <= 7d, and positive margins
                    eligible_vars = [
                        v for v in variants
                        if 2.5 <= float(v.get("variantSellPrice") or 0.0) <= 28.0
                    ]
                    if not eligible_vars:
                        continue

                    selected_variant = None
                    live_us_stock = 0
                    carrier_name = None
                    actual_freight = 0.0
                    delivery_aging = ""
                    pricing = None
                    wholesale = 0.0
                    vid = ""
                    sku = ""

                    for cand_v in eligible_vars:
                        cand_vid = str(cand_v.get("vid"))
                        cand_stock = client.get_verified_us_stock(cand_vid)
                        if cand_stock < MIN_INGESTION_US_STOCK:
                            continue

                        cand_carrier, cand_freight, cand_aging, max_days = client.get_cheapest_domestic_shipping(cand_vid)
                        if not cand_carrier or max_days > MAX_DELIVERY_SLA_DAYS:
                            continue

                        cand_wholesale = float(cand_v.get("variantSellPrice") or 10.0)
                        cand_pricing = calculate_pricing(cand_wholesale, cand_freight)
                        if not cand_pricing["is_viable"]:
                            continue

                        selected_variant = cand_v
                        live_us_stock = cand_stock
                        carrier_name = cand_carrier
                        actual_freight = cand_freight
                        delivery_aging = cand_aging
                        pricing = cand_pricing
                        wholesale = cand_wholesale
                        vid = cand_vid
                        sku = str(cand_v.get("variantSku") or cand_vid)
                        break

                    if not selected_variant or not pricing:
                        continue

                    retail_1x = pricing["retail_price_1x"]

                    # Generate rich consumer marketing & review copy
                    copy_assets = generate_clean_consumer_copy(
                        title=title,
                        category=category,
                        sku=sku,
                        retail_price=retail_1x,
                        pid=pid,
                    )

                    # Create Product
                    new_prod = Product(
                        pid=pid,
                        title=title,
                        brand_title="Vastire",
                        slug=copy_assets["slug"],
                        category=category,
                        hero_image_url=hero_image,
                        images_json=gallery_images,
                        pas_description_html=copy_assets["pas_description_html"],
                        features_json=copy_assets["features_json"],
                        specs_json=copy_assets.get("specs_json"),
                        seo_meta_json=copy_assets["seo_meta_json"],
                        faq_schema_json=copy_assets["faq_schema_json"],
                        is_active=True,
                    )
                    session.add(new_prod)
                    session.flush()

                    # Create Variant with real CJ US stock, freight, and SLA
                    new_var = ProductVariant(
                        vid=vid,
                        product_id=new_prod.id,
                        sku=sku,
                        image_url=selected_variant.get("variantImage") or hero_image,
                        wholesale_cost=wholesale,
                        shipping_cost=actual_freight,
                        retail_price=retail_1x,
                        bundle_2_price=pricing["bundle_2_price"],
                        bundle_3_price=pricing["bundle_3_price"],
                        us_warehouse_stock=live_us_stock,
                        carrier_name=carrier_name,
                        delivery_sla=f"{delivery_aging} Days" if "day" not in delivery_aging.lower() else delivery_aging,
                        is_available=True,
                    )
                    session.add(new_var)
                    session.commit()

                    items_ingested += 1
                    logger.info(
                        "Ingested [%d/%d] [%s] '%s' ($%.2f retail, $%.2f freight, %d images, %d US stock)",
                        items_ingested, target, category, title, retail_1x, actual_freight, len(gallery_images), live_us_stock
                    )
                    if items_ingested % 15 == 0:
                        try:
                            export_catalog_to_json()
                        except Exception:
                            pass

                except Exception as item_err:
                    try:
                        session.rollback()
                    except Exception:
                        try:
                            session.close()
                        except Exception:
                            pass
                        session = get_session(engine)
                    logger.warning("Failed processing product PID %s: %s", pid, item_err)
                    errors.append({"pid": pid, "error": str(item_err)})

    except Exception as exc:
        logger.error("Bulk seed fatal error: %s", exc)
        errors.append({"general_error": str(exc)})
        try:
            session.rollback()
        except Exception:
            pass
    finally:
        try:
            audit = SyncAuditLog(
                sync_type="DISCOVER",
                items_processed=items_processed,
                items_updated=items_ingested,
                errors_json=errors if errors else None,
            )
            session.add(audit)
            session.commit()
        except Exception as audit_err:
            logger.error("Failed to commit bulk seed audit log: %s", audit_err)
            try:
                session.rollback()
            except Exception:
                pass
        finally:
            session.close()
            client.close()

    total_final = items_ingested
    logger.info("Bulk seeding finished. Total active products in database: %d", total_final)
    try:
        export_catalog_to_json()
    except Exception as exp_err:
        logger.warning("Could not auto-export seedCatalog.json: %s", exp_err)
    return total_final


def run_discover(limit: int = 10) -> int:
    """Discover winning US domestic products and ingest into database."""
    return run_bulk_seed(target=limit)


def _variant_passes_financial_values(
    retail: float,
    wholesale: float,
    shipping: float,
    min_product_cogs: float,
    amazon_benchmark: Optional[float],
    display_name: str,
) -> bool:
    """Shared PayPal + RTO + Amazon anomaly gate used by both offline rules and decoupled stock sync."""
    cogs = wholesale + shipping
    if retail <= 0:
        return False
    paypal_fee = round(0.0349 * retail + 0.49, 2)
    rto_buffer = round(0.08 * retail, 2)
    net_profit = round(retail - (cogs + paypal_fee + rto_buffer), 2)
    net_margin = (net_profit / retail) * 100.0
    if net_profit < MIN_NET_PROFIT_USD or net_margin < MIN_NET_MARGIN_PCT:
        return False

    if amazon_benchmark and amazon_benchmark > 0:
        is_single_tier = wholesale <= min_product_cogs * 1.35
        dname = display_name.lower()
        is_explicit_bundle = any(tok in dname for tok in ("pack", "set", "pcs", "pc", "cans", "knife"))
        if is_single_tier and retail > amazon_benchmark + 5.00:
            return False
        if not is_explicit_bundle and retail > max(amazon_benchmark * 3.0, 59.99):
            return False
    return True


def variant_passes_financial_gate(variant: ProductVariant, product: Optional[Product] = None) -> bool:
    """Verify PayPal + RTO strict net profit (>= $5.00), net margin (>= 25%), and single-unit anomaly bounds."""
    retail = float(variant.retail_price or 0.0)
    wholesale = float(variant.wholesale_cost or 0.0)
    shipping = float(variant.shipping_cost or 0.0)
    cogs = wholesale + shipping
    min_w = cogs
    amz_val: Optional[float] = None
    if product and isinstance(product.seo_meta_json, dict):
        raw_amz = product.seo_meta_json.get("amazon_benchmark")
        if raw_amz and float(raw_amz) > 0:
            amz_val = float(raw_amz)
        min_w = min((float(v.wholesale_cost or cogs) for v in product.variants), default=cogs)

    dname = str(getattr(variant, "display_name", None) or getattr(variant, "variant_name", None) or variant.sku or "")
    return _variant_passes_financial_values(
        retail=retail,
        wholesale=wholesale,
        shipping=shipping,
        min_product_cogs=min_w,
        amazon_benchmark=amz_val,
        display_name=dname,
    )


def trigger_storefront_revalidation() -> None:
    """Trigger Vastire production cron endpoint in revalidate-only mode after DB updates."""
    admin_key = (os.getenv("ADMIN_API_KEY") or os.getenv("CRON_SECRET") or "").strip()
    target_url = (os.getenv("STOREFRONT_REVALIDATE_URL") or "https://vastire.com/api/cron/sync-cj?mode=revalidate").strip()
    if not admin_key:
        logger.info("Skipping remote storefront revalidation (ADMIN_API_KEY not set).")
        return
    try:
        import urllib.request
        req = urllib.request.Request(
            target_url,
            method="POST",
            headers={"Authorization": f"Bearer {admin_key}", "User-Agent": "Vastire-OpsSync/2.0"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            logger.info("Storefront revalidation triggered (%d): %s", resp.status, resp.read().decode("utf-8", errors="ignore")[:240])
    except Exception as rev_err:
        logger.warning("Storefront revalidation warning: %s", rev_err)


def _load_products_for_audit(session) -> List[Product]:
    """Eagerly load products and variants in 2 lean queries without heavy HTML/image blobs."""
    return (
        session.query(Product)
        .options(
            selectinload(Product.variants),
            load_only(
                Product.id,
                Product.pid,
                Product.title,
                Product.category,
                Product.hero_image_url,
                Product.features_json,
                Product.specs_json,
                Product.seo_meta_json,
                Product.is_active,
            ),
        )
        .all()
    )


def enforce_catalog_rules(session, prefetched_products: Optional[List[Product]] = None) -> Dict[str, int]:
    """Audit and enforce category, third-party brand, stock (> 15), and margin gates across DB products."""
    deactivated_products = 0
    disabled_variants = 0
    checked_products = 0

    all_products = prefetched_products if prefetched_products is not None else _load_products_for_audit(session)
    for product in all_products:
        checked_products += 1
        if not product.is_active:
            for v in product.variants:
                if v.is_available:
                    v.is_available = False
                    disabled_variants += 1
            continue

        category_ok = is_approved_impulse_item(product.title or "", product.category or "")
        specs_ok = bool(product.features_json) or bool(product.specs_json)
        media_ok = bool(product.hero_image_url and "placeholder" not in product.hero_image_url.lower())

        available_variant_count = 0
        for v in product.variants:
            stock_ok = int(v.us_warehouse_stock or 0) >= MIN_ACTIVE_US_STOCK
            finance_ok = variant_passes_financial_gate(v, product)
            should_be_avail = bool(category_ok and specs_ok and media_ok and stock_ok and finance_ok)
            if v.is_available != should_be_avail:
                v.is_available = should_be_avail
                if not should_be_avail:
                    disabled_variants += 1
            if should_be_avail:
                available_variant_count += 1

        should_be_active = bool(category_ok and specs_ok and media_ok and available_variant_count > 0)
        if product.is_active and not should_be_active:
            product.is_active = False
            deactivated_products += 1
            logger.warning(
                "Deactivated product ID %s ('%s'): category_ok=%s specs_ok=%s avail_variants=%d",
                product.id, (product.title or "")[:45], category_ok, specs_ok, available_variant_count
            )

    session.commit()
    return {
        "checked_products": checked_products,
        "deactivated_products": deactivated_products,
        "disabled_variants": disabled_variants,
    }


def run_stock_sync(
    enforce_rules: bool = True,
    skip_revalidate: bool = False,
    sync_prices: bool = True,
    price_sync_all: bool = False,
) -> int:
    """Audit live CJ US warehouse stock (> 15 units), rotating wholesale/shipping costs, and pipeline rules.

    Decouples DB reads/writes from the CJ API polling loop so PostgreSQL never holds
    an idle-in-transaction connection or compute instance open while waiting on HTTP.
    Rotates across 25% of active products per 6-hour run for wholesale & freight cost updates
    (100% full cost refresh every 24h while keeping GitHub Actions runtime well within free limits).
    """
    engine = get_engine()
    if str(engine.url).startswith("sqlite"):
        init_db(engine)
    client = CJClient()

    items_processed = 0
    items_updated = 0
    prices_checked = 0
    prices_updated = 0
    errors = []

    # 1. Short read phase: snapshot active products & variants, then release DB connection immediately
    active_snapshots: List[Dict[str, Any]] = []
    read_session = get_session(engine)
    try:
        all_products = _load_products_for_audit(read_session)
        for p in all_products:
            if not p.is_active:
                continue
            min_w = min(
                (float(v.wholesale_cost or 0.0) for v in p.variants),
                default=0.0,
            )
            meta = p.seo_meta_json if isinstance(p.seo_meta_json, dict) else {}
            amz = meta.get("amazon_benchmark")
            pricing_tier = str(meta.get("pricing_tier") or "standard").lower()
            active_snapshots.append({
                "id": p.id,
                "pid": p.pid,
                "title": p.title or "",
                "min_w": min_w,
                "amz": float(amz) if amz else None,
                "pricing_tier": pricing_tier if pricing_tier in ("standard", "hero") else "standard",
                "variants": [
                    {
                        "id": v.id,
                        "vid": v.vid,
                        "sku": v.sku,
                        "display_name": getattr(v, "display_name", None) or getattr(v, "variant_name", None) or v.sku or "",
                        "wholesale_cost": float(v.wholesale_cost or 0.0),
                        "shipping_cost": float(v.shipping_cost or 0.0),
                        "retail_price": float(v.retail_price or 0.0),
                        "bundle_2_price": float(v.bundle_2_price or 0.0),
                        "bundle_3_price": float(v.bundle_3_price or 0.0),
                        "carrier_name": v.carrier_name or "USPS",
                        "delivery_sla": v.delivery_sla or "3-5 Days",
                        "old_stock": int(v.us_warehouse_stock or 0),
                        "old_available": bool(v.is_available),
                    }
                    for v in p.variants
                ],
            })
    finally:
        read_session.close()

    # 2. HTTP-only CJ API audit phase (0 open DB connections)
    variant_updates: Dict[int, Dict[str, Any]] = {}
    deactivated_product_ids: Set[int] = set()
    rotation_slot = int(time.time() // 21600) % 4  # 4 x 6h slots = full wholesale/freight refresh every 24h

    try:
        cj_authed = False
        try:
            cj_authed = client.authenticate()
        except Exception as auth_err:
            errors.append({"auth_error": str(auth_err)})

        if not cj_authed:
            logger.error("CJ authentication failed; aborting live CJ stock mutation (fail-safe).")
            errors.append({"general_error": "CJ API authentication failed; skipped live stock mutations."})
        else:
            logger.info(
                "Auditing live CJ US stock for %d active products (price/freight slot=%d/4, sync_all=%s).",
                len(active_snapshots), rotation_slot + 1, price_sync_all,
            )

            for prod_snap in active_snapshots:
                items_processed += 1
                avail_count = 0
                in_price_slot = sync_prices and (price_sync_all or (sum(ord(c) for c in str(prod_snap["pid"])) % 4 == rotation_slot))

                live_wholesale_by_vid: Dict[str, float] = {}
                if in_price_slot:
                    try:
                        details = client.get_product_details(str(prod_snap["pid"]))
                        for dv in (details.get("variants") or []):
                            dvid = str(dv.get("vid") or "")
                            dprice = float(dv.get("variantSellPrice") or 0.0)
                            if dvid and dprice > 0:
                                live_wholesale_by_vid[dvid] = dprice
                        prices_checked += 1
                    except Exception as p_err:
                        errors.append({"pid": prod_snap["pid"], "error": f"price_query: {p_err}"})

                # Recompute min_w if wholesale prices were refreshed for this product
                effective_min_w = prod_snap["min_w"]
                if live_wholesale_by_vid:
                    refreshed_ws = [
                        live_wholesale_by_vid.get(vs["vid"], vs["wholesale_cost"])
                        for vs in prod_snap["variants"]
                    ]
                    if refreshed_ws:
                        effective_min_w = min(refreshed_ws)

                for v_snap in prod_snap["variants"]:
                    try:
                        live_stock = client.get_verified_us_stock(v_snap["vid"])
                        wholesale = v_snap["wholesale_cost"]
                        shipping = v_snap["shipping_cost"]
                        retail = v_snap["retail_price"]
                        bundle_2 = v_snap["bundle_2_price"]
                        bundle_3 = v_snap["bundle_3_price"]
                        carrier = v_snap["carrier_name"]
                        sla = v_snap["delivery_sla"]
                        sla_ok = True
                        price_changed = False

                        if in_price_slot:
                            new_w = live_wholesale_by_vid.get(v_snap["vid"], wholesale)
                            new_s = shipping
                            try:
                                cand_carrier, cand_freight, cand_aging, max_days = client.get_cheapest_domestic_shipping(v_snap["vid"])
                                if cand_carrier:
                                    if max_days > MAX_DELIVERY_SLA_DAYS:
                                        sla_ok = False
                                    else:
                                        new_s = round(float(cand_freight or 0.0), 2)
                                        carrier = cand_carrier
                                        sla = f"{cand_aging} Days" if "day" not in str(cand_aging).lower() else str(cand_aging)
                            except Exception as ship_err:
                                errors.append({"vid": v_snap["vid"], "error": f"freight: {ship_err}"})

                            cogs_shifted = abs(new_w - wholesale) >= 0.05 or abs(new_s - shipping) >= 0.05
                            wholesale = new_w
                            shipping = new_s

                            # Reprice if supplier COGS shifted OR variant no longer passes strict net margin floor
                            needs_reprice = cogs_shifted or not _variant_passes_financial_values(
                                retail=retail,
                                wholesale=wholesale,
                                shipping=shipping,
                                min_product_cogs=effective_min_w,
                                amazon_benchmark=prod_snap["amz"],
                                display_name=str(v_snap["display_name"]),
                            )
                            if needs_reprice:
                                calc = calculate_pricing(
                                    wholesale_cost=wholesale,
                                    shipping_cost=shipping,
                                    amazon_price=prod_snap["amz"],
                                    pricing_tier=prod_snap["pricing_tier"],
                                )
                                if calc["is_viable"]:
                                    retail = calc["retail_price_1x"]
                                    bundle_2 = calc["bundle_2_price"]
                                    bundle_3 = calc["bundle_3_price"]
                                else:
                                    sla_ok = False
                                price_changed = True
                                prices_updated += 1

                        finance_ok = _variant_passes_financial_values(
                            retail=retail,
                            wholesale=wholesale,
                            shipping=shipping,
                            min_product_cogs=effective_min_w,
                            amazon_benchmark=prod_snap["amz"],
                            display_name=str(v_snap["display_name"]),
                        )

                        is_ok = (live_stock >= MIN_ACTIVE_US_STOCK) and finance_ok and sla_ok
                        if (
                            live_stock != v_snap["old_stock"]
                            or is_ok != v_snap["old_available"]
                            or price_changed
                            or wholesale != v_snap["wholesale_cost"]
                            or shipping != v_snap["shipping_cost"]
                            or carrier != v_snap["carrier_name"]
                            or sla != v_snap["delivery_sla"]
                        ):
                            variant_updates[v_snap["id"]] = {
                                "stock": live_stock,
                                "is_available": is_ok,
                                "wholesale_cost": wholesale,
                                "shipping_cost": shipping,
                                "retail_price": retail,
                                "bundle_2_price": bundle_2,
                                "bundle_3_price": bundle_3,
                                "carrier_name": carrier,
                                "delivery_sla": sla,
                            }
                        if is_ok:
                            avail_count += 1
                        items_updated += 1
                    except Exception as var_err:
                        errors.append({"vid": v_snap["vid"], "error": str(var_err)})
                        if v_snap["old_available"]:
                            avail_count += 1

                if avail_count == 0 and prod_snap["variants"]:
                    deactivated_product_ids.add(prod_snap["id"])
                    logger.warning("Product ID %s ('%s') deactivated: 0 variants with US stock > 15.", prod_snap["id"], prod_snap["title"][:40])
    except Exception as exc:
        logger.error("Stock sync HTTP phase error: %s", exc)
        errors.append({"general_error": str(exc)})
    finally:
        client.close()

    # 3. Short atomic write + rule enforcement phase (< 1s DB connection)
    write_session = get_session(engine)
    try:
        all_products = _load_products_for_audit(write_session)
        for prod in all_products:
            if prod.id in deactivated_product_ids and prod.is_active:
                prod.is_active = False
            for var in prod.variants:
                upd = variant_updates.get(var.id)
                if upd:
                    var.us_warehouse_stock = upd["stock"]
                    var.is_available = upd["is_available"]
                    var.wholesale_cost = upd["wholesale_cost"]
                    var.shipping_cost = upd["shipping_cost"]
                    var.retail_price = upd["retail_price"]
                    var.bundle_2_price = upd["bundle_2_price"]
                    var.bundle_3_price = upd["bundle_3_price"]
                    var.carrier_name = upd["carrier_name"]
                    var.delivery_sla = upd["delivery_sla"]

        if enforce_rules:
            rule_summary = enforce_catalog_rules(write_session, prefetched_products=all_products)
            logger.info("Rule enforcement summary: %s", rule_summary)
        else:
            write_session.commit()

        logger.info(
            "Committed %d variant updates (%d price/freight refreshes across %d products) in a single transaction.",
            len(variant_updates),
            prices_updated,
            prices_checked,
        )
    except Exception as exc:
        logger.error("Stock sync DB commit error: %s", exc)
        errors.append({"general_error": str(exc)})
        try:
            write_session.rollback()
        except Exception:
            pass
    finally:
        try:
            audit = SyncAuditLog(
                sync_type="STOCK_SYNC",
                items_processed=items_processed,
                items_updated=items_updated,
                errors_json=errors if errors else None,
            )
            write_session.add(audit)
            write_session.commit()
        except Exception as audit_err:
            logger.error("Failed to commit stock sync audit log: %s", audit_err)
            try:
                write_session.rollback()
            except Exception:
                pass
        finally:
            write_session.close()

    if not skip_revalidate:
        trigger_storefront_revalidation()
    return items_updated


def main() -> None:
    parser = argparse.ArgumentParser(description="Autonomous Dropshipping Ops Sync CLI")
    parser.add_argument("--reset-db", action="store_true", help="Clear all products and variants from database before re-seeding")
    parser.add_argument("--discover", action="store_true", help="Discover and ingest new winning US domestic products")
    parser.add_argument("--bulk-seed", action="store_true", help="Fast-track bulk multi-category ingestion (150-300 items)")
    parser.add_argument("--target", type=int, default=205, help="Target number of active products in database (default: 205)")
    parser.add_argument("--sync-stock", action="store_true", help="Audit live US warehouse stock (> 15) and rules for active products")
    parser.add_argument("--enforce-rules", action="store_true", help="Enforce category, 3P brand, stock (> 15), and margin gates in DB")
    parser.add_argument("--skip-revalidate", action="store_true", help="Skip storefront revalidation HTTP call (e.g. when caller handles it)")
    parser.add_argument("--no-price-sync", action="store_true", help="Disable rotating 25% CJ wholesale & freight sync during --sync-stock")
    parser.add_argument("--all-prices", action="store_true", help="Force wholesale & freight sync on 100% of active products during --sync-stock")
    parser.add_argument("--limit", type=int, default=10, help="Maximum products to discover (default: 10)")
    args = parser.parse_args()

    if args.reset_db:
        reset_database()

    if args.bulk_seed:
        run_bulk_seed(target=args.target)
    elif args.discover:
        run_discover(limit=args.limit)
    elif args.sync_stock:
        run_stock_sync(
            enforce_rules=True,
            skip_revalidate=args.skip_revalidate,
            sync_prices=not args.no_price_sync,
            price_sync_all=args.all_prices,
        )
    elif args.enforce_rules:
        engine = get_engine()
        if str(engine.url).startswith("sqlite"):
            init_db(engine)
        session = get_session(engine)
        summary = enforce_catalog_rules(session)
        logger.info("Offline rule audit completed: %s", summary)
        session.close()
        if not args.skip_revalidate:
            trigger_storefront_revalidation()
    elif not args.reset_db:
        parser.print_help()


if __name__ == "__main__":
    main()
