import { revalidateTag, unstable_cache } from "next/cache";
import { getDb } from "./db";
import { isRedisConfigured, redis } from "./redis";
import seedData from "./seedCatalog.json";
import { Product } from "./types";
import { normalizeCatalogSlugs, toSeoProductSlug } from "./seo";

export const MIN_ACTIVE_US_STOCK = 16; // Strictly > 15 physical US warehouse units

const SHARED_CACHE_TTL_SEC = 21600; // 6 hours (matches scheduled CJ sync cadence)
const L1_CACHE_TTL_MS = 5 * 60 * 1000; // 5 minutes in-process L1 cache
const REDIS_TIMEOUT_MS = 800;
const MAX_REDIS_PAYLOAD_BYTES = 900_000;
const REDIS_VERSION_KEY = "catalog:cache_version";

interface L1Entry<T> {
  data: T;
  ts: number;
}

const l1Cache = new Map<string, L1Entry<unknown>>();
const inFlightLoads = new Map<string, Promise<unknown>>();
let memoizedSeedCatalog: Product[] | null = null;

function isLiveDatabaseConfigured(): boolean {
  const url = process.env.DATABASE_URL || "";
  return Boolean(url && !url.includes("mock") && !url.includes("localhost"));
}

function getNormalizedSeedCatalog(): Product[] {
  if (!memoizedSeedCatalog) {
    memoizedSeedCatalog = normalizeCatalogSlugs(
      (seedData as unknown as Product[])
        .map((p) => ({
          ...p,
          variants: (p.variants || []).filter(isVariantInStock),
        }))
        .filter((p) => p.is_active !== false && p.variants.length > 0)
    );
  }
  return memoizedSeedCatalog;
}

function getL1<T>(key: string): T | null {
  const hit = l1Cache.get(key);
  if (!hit) return null;
  if (Date.now() - hit.ts >= L1_CACHE_TTL_MS) {
    l1Cache.delete(key);
    return null;
  }
  return hit.data as T;
}

function setL1<T>(key: string, data: T): void {
  l1Cache.set(key, { data, ts: Date.now() });
}

async function withTimeout<T>(promise: Promise<T>, ms: number, label: string): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      promise,
      new Promise<never>((_, reject) => {
        timer = setTimeout(() => reject(new Error(`${label} timeout after ${ms}ms`)), ms);
      }),
    ]);
  } finally {
    if (timer) clearTimeout(timer);
  }
}

async function getRedisCatalogVersion(): Promise<number> {
  if (!isRedisConfigured || !redis) return 1;
  try {
    const val = await withTimeout(redis.get<number>(REDIS_VERSION_KEY), REDIS_TIMEOUT_MS, "Redis version get");
    return typeof val === "number" && val > 0 ? val : 1;
  } catch {
    return 1;
  }
}

async function readFromRedis<T>(cacheKey: string): Promise<T | null> {
  if (!isRedisConfigured || !redis) return null;
  try {
    const ver = await getRedisCatalogVersion();
    const raw = await withTimeout(
      redis.get<T>(`catalog:v${ver}:${cacheKey}`),
      REDIS_TIMEOUT_MS,
      "Redis catalog get"
    );
    return raw ?? null;
  } catch {
    return null;
  }
}

async function writeToRedis<T>(cacheKey: string, value: T): Promise<void> {
  if (!isRedisConfigured || !redis) return;
  try {
    const serialized = JSON.stringify(value);
    if (Buffer.byteLength(serialized, "utf8") > MAX_REDIS_PAYLOAD_BYTES) {
      return;
    }
    const ver = await getRedisCatalogVersion();
    await withTimeout(
      redis.set(`catalog:v${ver}:${cacheKey}`, serialized, { ex: SHARED_CACHE_TTL_SEC }),
      REDIS_TIMEOUT_MS,
      "Redis catalog set"
    );
  } catch {
    // Non-fatal: cache write failure never breaks catalog reads
  }
}

async function runWithNextDataCache<T>(keyParts: string[], fn: () => Promise<T>): Promise<T> {
  try {
    const cachedFn = unstable_cache(fn, keyParts, {
      revalidate: SHARED_CACHE_TTL_SEC,
      tags: ["catalog"],
    });
    return await cachedFn();
  } catch (err: any) {
    // Fall back to direct execution only when Next.js incrementalCache runtime is absent
    const msg = String(err?.message || "");
    if (msg.includes("incrementalCache") || msg.includes("Invariant")) {
      return await fn();
    }
    throw err;
  }
}

async function loadSharedCatalogResource<T>(
  cacheKey: string,
  dbFetcher: () => Promise<T | null>
): Promise<T | null> {
  const l1 = getL1<T>(cacheKey);
  if (l1 !== null) return l1;

  const existingFlight = inFlightLoads.get(cacheKey);
  if (existingFlight) {
    return (await existingFlight) as T | null;
  }

  const loadPromise = (async (): Promise<T | null> => {
    try {
      const data = await runWithNextDataCache<T>(["vastire-catalog-v1", cacheKey], async () => {
        const redisHit = await readFromRedis<T>(cacheKey);
        if (redisHit !== null) {
          return redisHit;
        }
        const fresh = await dbFetcher();
        if (fresh === null || (Array.isArray(fresh) && fresh.length === 0)) {
          throw new Error("EMPTY_OR_FAILED_CATALOG_READ");
        }
        await writeToRedis(cacheKey, fresh);
        return fresh;
      });
      setL1(cacheKey, data);
      return data;
    } catch {
      return null;
    } finally {
      inFlightLoads.delete(cacheKey);
    }
  })();

  inFlightLoads.set(cacheKey, loadPromise);
  return loadPromise;
}

export async function clearCatalogCache(): Promise<void> {
  l1Cache.clear();
  try {
    revalidateTag("catalog");
  } catch {
    // Safe fallback when invoked outside Next.js server request context
  }
  if (isRedisConfigured && redis) {
    try {
      await withTimeout(redis.incr(REDIS_VERSION_KEY), REDIS_TIMEOUT_MS, "Redis catalog version bump");
    } catch {
      // Ignore Redis transient errors during cache invalidation
    }
  }
}

export function isVariantInStock(v: { is_available?: boolean; us_warehouse_stock?: number }): boolean {
  if (v.is_available === false) return false;
  if (v.us_warehouse_stock !== undefined && Number(v.us_warehouse_stock) <= 15) return false;
  return true;
}

function parseImageList(rawImages: unknown, heroFallback?: string): string[] {
  const list: string[] = [];
  const raw = Array.isArray(rawImages) && rawImages.length > 0 ? rawImages : heroFallback ? [heroFallback] : [];
  for (const item of raw) {
    if (!item || typeof item !== "string") continue;
    const trimmed = item.trim();
    if (trimmed.startsWith("[") || trimmed.startsWith("{")) {
      try {
        const parsed = JSON.parse(trimmed);
        if (Array.isArray(parsed)) {
          for (const p of parsed) {
            if (typeof p === "string" && p.startsWith("http")) list.push(p);
          }
        }
      } catch {
        const matches = trimmed.match(/https?:\/\/[^\s"',\]\[]+/g);
        if (matches) list.push(...matches);
      }
    } else if (trimmed.startsWith("http")) {
      list.push(trimmed);
    }
  }
  return list.length > 0 ? Array.from(new Set(list)) : [heroFallback || "/placeholder.jpg"];
}

export function mapDbRowToProduct(r: any): Product {
  const variants = (r.variants || [])
    .map((v: any) => ({
      id: v.id,
      vid: String(v.vid || ""),
      sku: String(v.sku || ""),
      variant_name: v.variant_name || undefined,
      display_name: v.display_name || v.variant_name || "Standard Edition",
      title: v.display_name || v.variant_name || undefined,
      size: v.size || undefined,
      color: v.color || undefined,
      image_url: v.image_url || r.hero_image_url,
      wholesale_cost: Number(v.wholesale_cost || 0),
      shipping_cost: Number(v.shipping_cost || 0),
      retail_price_1x: Number(v.retail_price_1x || 0),
      bundle_2_price: Number(v.bundle_2_price || 0),
      bundle_3_price: Number(v.bundle_3_price || 0),
      us_warehouse_stock: Number(v.us_warehouse_stock ?? 100),
      carrier_name: v.carrier_name || "USPS",
      delivery_sla: v.delivery_sla || "3-5 Days",
      is_available: v.is_available !== false,
    }))
    .filter(isVariantInStock);

  const firstVariant = variants[0];
  const seoMeta = r.seo_meta_json || {};
  const ratingVal = Number(r.rating ?? seoMeta.rating ?? 4.7);
  const reviewVal = Number(r.review_count ?? seoMeta.review_count ?? 184);

  return {
    id: r.id,
    pid: String(r.pid || ""),
    title: r.title,
    brand_title: r.brand_title || "Vastire",
    slug: r.slug,
    category: r.category || seoMeta.category || "General",
    rating: Number.isFinite(ratingVal) ? ratingVal : 4.7,
    review_count: Number.isFinite(reviewVal) ? reviewVal : 184,
    hero_image_url: r.hero_image_url,
    images: parseImageList(r.images_json, r.hero_image_url),
    pas_description_html: r.pas_description_html || "",
    features: Array.isArray(r.features_json) ? r.features_json : [],
    specs: r.specs_json || {},
    seo_meta: seoMeta,
    faq_schema: Array.isArray(r.faq_schema_json) ? r.faq_schema_json : [],
    is_active: r.is_active !== false && variants.length > 0,
    variants,
    wholesale_cost: firstVariant ? firstVariant.wholesale_cost : 0,
    retail_price_1x: firstVariant ? firstVariant.retail_price_1x : 0,
  } as Product;
}

const CARD_VARIANT_JSON_SQL = (sql: ReturnType<typeof getDb>) => sql`
  COALESCE(
    json_agg(
      json_build_object(
        'id', v.id,
        'vid', v.vid,
        'sku', v.sku,
        'display_name', COALESCE(v.display_name, v.variant_name, 'Standard Edition'),
        'image_url', v.image_url,
        'retail_price_1x', v.retail_price,
        'bundle_2_price', v.bundle_2_price,
        'bundle_3_price', v.bundle_3_price,
        'us_warehouse_stock', v.us_warehouse_stock,
        'is_available', v.is_available
      ) ORDER BY v.id ASC
    ) FILTER (WHERE v.id IS NOT NULL),
    '[]'
  )
`;

const FEED_VARIANT_JSON_SQL = (sql: ReturnType<typeof getDb>) => sql`
  COALESCE(
    json_agg(
      json_build_object(
        'id', v.id,
        'vid', v.vid,
        'sku', v.sku,
        'variant_name', v.variant_name,
        'display_name', COALESCE(v.display_name, v.variant_name, 'Standard Edition'),
        'size', v.size,
        'color', v.color,
        'image_url', v.image_url,
        'retail_price_1x', v.retail_price,
        'us_warehouse_stock', v.us_warehouse_stock,
        'is_available', v.is_available
      ) ORDER BY v.id ASC
    ) FILTER (WHERE v.id IS NOT NULL),
    '[]'
  )
`;

const FULL_VARIANT_JSON_SQL = (sql: ReturnType<typeof getDb>) => sql`
  COALESCE(
    json_agg(
      json_build_object(
        'id', v.id,
        'vid', v.vid,
        'sku', v.sku,
        'variant_name', v.variant_name,
        'display_name', COALESCE(v.display_name, v.variant_name, 'Standard Edition'),
        'size', v.size,
        'color', v.color,
        'image_url', v.image_url,
        'retail_price_1x', v.retail_price,
        'bundle_2_price', v.bundle_2_price,
        'bundle_3_price', v.bundle_3_price,
        'us_warehouse_stock', v.us_warehouse_stock,
        'carrier_name', v.carrier_name,
        'delivery_sla', v.delivery_sla,
        'is_available', v.is_available
      ) ORDER BY v.id ASC
    ) FILTER (WHERE v.id IS NOT NULL),
    '[]'
  )
`;

/**
 * Lightweight catalog projection (~390 KB vs 1.35 MB) for Home, Collections,
 * Sitemap, Card Carousels, and Catalog Listing APIs.
 * Cached globally across Vercel functions via Next.js Data Cache + Redis (6h TTL).
 */
export async function getAuthoritativeCatalogCards(timeoutMs = 2500): Promise<Product[]> {
  if (isLiveDatabaseConfigured()) {
    const dbCards = await loadSharedCatalogResource<Product[]>("cards", async () => {
      const sql = getDb();
      const dbPromise = sql`
        SELECT
          p.id,
          p.pid,
          p.title,
          p.brand_title,
          p.slug,
          p.category,
          p.hero_image_url,
          p.images_json,
          (p.seo_meta_json->>'rating')::float AS rating,
          (p.seo_meta_json->>'review_count')::int AS review_count,
          p.is_active,
          ${CARD_VARIANT_JSON_SQL(sql)} AS variants
        FROM products p
        LEFT JOIN product_variants v ON v.product_id = p.id
        WHERE p.is_active = true
        GROUP BY p.id
        ORDER BY p.id ASC;
      `;
      const rows = await withTimeout(dbPromise, timeoutMs, "Neon catalog cards");
      if (!Array.isArray(rows) || rows.length === 0) return null;
      return normalizeCatalogSlugs(
        rows.map(mapDbRowToProduct).filter((p) => p.is_active && p.variants.length > 0)
      );
    });

    if (dbCards && dbCards.length > 0) {
      return dbCards;
    }
  }

  return getNormalizedSeedCatalog();
}

/**
 * Full active product catalog projection for XML/RSS Merchant Feeds (~960 KB).
 * Omits unused specs/FAQ/wholesale fields so it stays well within 2 MB cache limits.
 * Backed by shared Data Cache + L1 cache (6h TTL) so feeds never hammer Neon.
 */
export async function getAuthoritativeCatalog(timeoutMs = 2500): Promise<Product[]> {
  if (isLiveDatabaseConfigured()) {
    const dbItems = await loadSharedCatalogResource<Product[]>("full", async () => {
      const sql = getDb();
      const dbPromise = sql`
        SELECT
          p.id,
          p.pid,
          p.title,
          p.brand_title,
          p.slug,
          p.category,
          p.hero_image_url,
          p.images_json,
          p.pas_description_html,
          p.features_json,
          p.seo_meta_json,
          p.is_active,
          ${FEED_VARIANT_JSON_SQL(sql)} AS variants
        FROM products p
        LEFT JOIN product_variants v ON v.product_id = p.id
        WHERE p.is_active = true
        GROUP BY p.id
        ORDER BY p.id ASC;
      `;
      const rows = await withTimeout(dbPromise, timeoutMs, "Neon full catalog");
      if (!Array.isArray(rows) || rows.length === 0) return null;
      return normalizeCatalogSlugs(
        rows.map(mapDbRowToProduct).filter((p) => p.is_active && p.variants.length > 0)
      );
    });

    if (dbItems && dbItems.length > 0) {
      return dbItems;
    }
  }

  return getNormalizedSeedCatalog();
}

function findMatchingCardProduct(catalog: Product[], decoded: string, normalizedHyphen: string): Product | null {
  // 1. Direct candidate matching
  const directMatch = catalog.find((p) => {
    const candidates = [
      p.slug,
      p.legacy_slug,
      toSeoProductSlug(p.title),
      toSeoProductSlug(p.legacy_slug || ""),
    ]
      .filter((s): s is string => Boolean(s))
      .map((s) => s.toLowerCase());

    if (String(p.id) === "1" || p.pid === "1902560845030125569") {
      candidates.push("new-for-keeping-turbo-fans-for-with-9002by");
      candidates.push("portable-high-velocity-usb-turbo-desk-fan");
      candidates.push("high-usb-turbo-desk-fan");
    }

    return (
      candidates.some(
        (c) =>
          c === decoded ||
          c === normalizedHyphen ||
          c.replace(/-/g, " ") === decoded ||
          decoded.replace(/-/g, " ") === c.replace(/-/g, " ")
      ) ||
      String(p.id) === decoded ||
      String(p.pid) === decoded
    );
  });
  if (directMatch) return directMatch;

  // 2. Cross-reference seed data aliases (maps legacy seed slugs to live DB products)
  const seedMatch = getNormalizedSeedCatalog().find((sp) => {
    const seedCandidates = [
      sp.slug,
      sp.legacy_slug,
      toSeoProductSlug(sp.title),
      toSeoProductSlug(sp.legacy_slug || ""),
    ]
      .filter((s): s is string => Boolean(s))
      .map((s) => s.toLowerCase());

    return (
      seedCandidates.some(
        (c) =>
          c === decoded ||
          c === normalizedHyphen ||
          c.replace(/-/g, " ") === decoded
      ) ||
      String(sp.pid) === decoded ||
      String(sp.id) === decoded
    );
  });

  if (seedMatch) {
    const matchedLive = catalog.find(
      (p) =>
        (seedMatch.pid && String(p.pid) === String(seedMatch.pid)) ||
        (seedMatch.id && String(p.id) === String(seedMatch.id))
    );
    if (matchedLive) return matchedLive;
  }

  // 3. Keyword / Token overlap matching
  const getKeywords = (str: string) =>
    str
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, " ")
      .split(" ")
      .filter(
        (w) =>
          w.length > 3 &&
          !["with", "pack", "piece", "sets", "home", "portable", "high"].includes(w)
      );

  const targetKeywords = getKeywords(decoded);
  if (targetKeywords.length >= 2) {
    let bestMatch: Product | null = null;
    let maxOverlap = 0;
    for (const p of catalog) {
      const pWords = new Set([
        ...getKeywords(p.title),
        ...getKeywords(p.slug || ""),
        ...getKeywords(p.legacy_slug || ""),
      ]);
      const overlap = targetKeywords.filter((w) => pWords.has(w)).length;
      if (overlap >= 2 && overlap > maxOverlap) {
        maxOverlap = overlap;
        bestMatch = p;
      }
    }
    if (bestMatch && maxOverlap >= 2) {
      return bestMatch;
    }
  }

  // 4. Normalized title fuzzy containment
  const fuzzyMatch = catalog.find((p) => {
    const pSlug = toSeoProductSlug(p.title);
    return (
      (pSlug.length >= 8 && decoded.includes(pSlug)) ||
      (decoded.length >= 8 && pSlug.includes(decoded))
    );
  });
  return fuzzyMatch || null;
}

/**
 * Resolves a single product by slug/legacy_slug/ID/PID.
 * Resolves target PID from cached catalog cards (0 DB queries for slug resolution or 404s),
 * then fetches ONLY that 1 product (~6.7 KB) from Neon and caches it per-PID for 6 hours.
 */
export async function getAuthoritativeProductBySlug(
  identifier: string,
  timeoutMs = 2500
): Promise<Product | null> {
  const decoded = decodeURIComponent(identifier || "").trim().toLowerCase();
  if (!decoded) return null;
  const normalizedHyphen = decoded.replace(/\s+/g, "-");

  const cardCatalog = await getAuthoritativeCatalogCards(timeoutMs);
  const matchedCard = findMatchingCardProduct(cardCatalog, decoded, normalizedHyphen);

  if (!matchedCard) {
    // Preserve seed fallback if product was omitted from DB
    const seedOnlyMatch = findMatchingCardProduct(getNormalizedSeedCatalog(), decoded, normalizedHyphen);
    return seedOnlyMatch;
  }

  // If DB is not configured, return the full normalized seed product so rich description/specs exist
  if (!isLiveDatabaseConfigured()) {
    return (
      getNormalizedSeedCatalog().find((p) => p.pid === matchedCard.pid) || matchedCard
    );
  }

  const fullProduct = await loadSharedCatalogResource<Product>(
    `product:${matchedCard.pid}`,
    async () => {
      const sql = getDb();
      const dbPromise = sql`
        SELECT
          p.id,
          p.pid,
          p.title,
          p.brand_title,
          p.slug,
          p.category,
          p.hero_image_url,
          p.images_json,
          p.pas_description_html,
          p.features_json,
          p.specs_json,
          p.seo_meta_json,
          p.faq_schema_json,
          p.is_active,
          ${FULL_VARIANT_JSON_SQL(sql)} AS variants
        FROM products p
        LEFT JOIN product_variants v ON v.product_id = p.id
        WHERE p.pid = ${matchedCard.pid}
          AND p.is_active = true
        GROUP BY p.id
        LIMIT 1;
      `;
      const rows = await withTimeout(dbPromise, timeoutMs, "Neon single product");
      if (!Array.isArray(rows) || rows.length === 0) return null;
      const mapped = mapDbRowToProduct(rows[0]);
      if (!mapped.is_active || mapped.variants.length === 0) return null;
      return {
        ...mapped,
        slug: matchedCard.slug,
        legacy_slug: matchedCard.legacy_slug,
      };
    }
  );

  if (fullProduct) {
    return {
      ...fullProduct,
      slug: matchedCard.slug,
      legacy_slug: matchedCard.legacy_slug,
    };
  }

  // Safe fallback to full seed entry if single-row DB lookup timed out
  return (
    getNormalizedSeedCatalog().find((p) => p.pid === matchedCard.pid) || matchedCard
  );
}
