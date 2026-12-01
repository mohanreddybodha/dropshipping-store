import React from "react";
import Link from "next/link";
import { notFound, permanentRedirect } from "next/navigation";
import {
  getAuthoritativeCatalogCards,
  getAuthoritativeProductBySlug,
} from "../../../lib/catalogServer";
import { filterFallbackProducts } from "../../../lib/api";
import {
  ProductGallery,
  ProductInteractivePanel,
  ProductAccordion,
  MobileStickyBuyBar,
  ProductBackButton,
  ProductShareButton,
  ProductWatchlistButton,
  InfiniteCatalogFeed,
} from "../../../components/product";
import TrackRecentlyViewed from "../../../components/product/TrackRecentlyViewed";
import HorizontalProductRow from "../../../components/catalog/HorizontalProductRow";
import {
  buildProductSeoMeta,
  buildProductJsonLdGraph,
  getCollectionSlugForCategory,
  SITE_NAME,
} from "../../../lib/seo";
import { Truck, ShieldCheck, ChevronRight } from "lucide-react";
import type { Metadata } from "next";

export const dynamicParams = true;
export const revalidate = 21600;

interface PageProps {
  params: Promise<{ slug: string }>;
  searchParams?: Promise<{ vid?: string; size?: string; color?: string }>;
}

export async function generateStaticParams() {
  const catalog = await getAuthoritativeCatalogCards(2000).catch(() => filterFallbackProducts());
  return catalog.map((p) => ({
    slug: p.slug,
  }));
}

export async function generateMetadata({ params }: PageProps): Promise<Metadata> {
  const { slug } = await params;
  const product = await getAuthoritativeProductBySlug(slug);
  if (!product) {
    return {
      title: "Product Not Found | Vastire",
      robots: { index: false, follow: false },
    };
  }

  const seo = buildProductSeoMeta(product);

  return {
    title: seo.title,
    description: seo.description,
    keywords: seo.keywords,
    alternates: {
      canonical: seo.canonicalUrl,
    },
    robots: {
      index: true,
      follow: true,
      googleBot: {
        index: true,
        follow: true,
        "max-image-preview": "large",
        "max-snippet": -1,
        "max-video-preview": -1,
      },
    },
    openGraph: {
      title: seo.title,
      description: seo.description,
      url: seo.canonicalUrl,
      siteName: SITE_NAME,
      type: "website",
      images: seo.images.slice(0, 4).map((url) => ({
        url,
        alt: product.title,
      })),
    },
    other: {
      "og:price:amount": (product.variants?.[0]?.retail_price_1x || 0).toFixed(2),
      "og:price:currency": "USD",
      "product:price:amount": (product.variants?.[0]?.retail_price_1x || 0).toFixed(2),
      "product:price:currency": "USD",
      "product:availability": "in stock",
      "product:condition": "new",
      "product:brand": product.brand_title || "Vastire",
    },
    twitter: {
      card: "summary_large_image",
      title: seo.title,
      description: seo.description,
      images: [seo.images[0]],
    },
  };
}

export default async function ProductDetailPage({ params, searchParams }: PageProps) {
  const { slug } = await params;
  const sp = searchParams ? await searchParams : {};
  const product = await getAuthoritativeProductBySlug(slug);

  if (!product) {
    notFound();
  }

  // Canonical URL Enforcement: redirect non-standard or spaced slugs to the official slug
  if (product.slug && decodeURIComponent(slug).trim() !== product.slug) {
    permanentRedirect(`/products/${product.slug}`);
  }

  // Authoritative SSR catalog projection (cached card projection, zero full-catalog DB dump)
  const allProducts = await getAuthoritativeCatalogCards(2000);
  const categoryName = product.category || "Featured";

  const toCardSummary = (p: typeof product) => ({
    id: p.id,
    pid: p.pid,
    slug: p.slug,
    title: p.title,
    hero_image_url: p.hero_image_url || p.images?.[0] || "/placeholder.jpg",
    category: p.category || "General",
    variants: [
      {
        vid: p.variants?.[0]?.vid || "default",
        title: p.variants?.[0]?.title || "Default",
        retail_price_1x: p.variants?.[0]?.retail_price_1x || 0,
      } as any,
    ],
  } as typeof product);

  // Section 1: Same category products (lightweight card projections, max 10)
  const sameCategoryProducts = allProducts
    .filter(
      (p) =>
        p.slug !== product.slug &&
        p.category?.toLowerCase() === product.category?.toLowerCase()
    )
    .slice(0, 10)
    .map(toCardSummary);

  // Section 2: Suggested For You (lightweight card projections, max 24)
  const suggestedProducts = allProducts
    .filter(
      (p) =>
        p.slug !== product.slug &&
        p.category?.toLowerCase() !== product.category?.toLowerCase()
    )
    .slice(0, 24)
    .map(toCardSummary);

  // Match requested variant from deep link if vid, size, or color query parameters are present
  let targetVariant = product.variants[0];
  if (sp.vid) {
    const foundByVid = product.variants.find((v) => v.vid === sp.vid);
    if (foundByVid) targetVariant = foundByVid;
  } else if (sp.color || sp.size) {
    const foundByOption = product.variants.find((v) => {
      const matchColor = !sp.color || (v.color && v.color.toLowerCase() === sp.color.toLowerCase()) || (v.variant_name && v.variant_name.toLowerCase().includes(sp.color.toLowerCase()));
      const matchSize = !sp.size || (v.size && v.size.toLowerCase() === sp.size.toLowerCase()) || (v.variant_name && v.variant_name.toLowerCase().includes(sp.size.toLowerCase()));
      return matchColor && matchSize;
    });
    if (foundByOption) targetVariant = foundByOption;
  }
  const primaryVariant = targetVariant;

  // Complete Merchant-Ready JSON-LD Graph (Product + BreadcrumbList + FAQPage)
  const productSchema = buildProductJsonLdGraph(product, primaryVariant);

  return (
    <div className="w-full max-w-[1920px] mx-auto px-2 sm:px-4 lg:px-6 xl:px-8 pt-1 sm:pt-1.5 pb-[82px] md:pb-6 space-y-2.5 sm:space-y-3">
      <script
        type="application/ld+json"
        dangerouslySetInnerHTML={{ __html: JSON.stringify(productSchema) }}
      />
      <TrackRecentlyViewed product={product} />

      {/* Top Action Row: Back Button on left, Product Name on same line (Zero wasted space) */}
      <div className="flex items-center gap-2.5 sm:gap-3 min-w-0">
        <ProductBackButton />
        <h1 className="text-sm sm:text-base lg:text-lg font-bold text-slate-900 tracking-tight truncate flex-1 min-w-0">
          {product.title}
        </h1>
      </div>

      {/* Main Product Layout */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-5 lg:gap-8 items-start">
        {/* Left Column: Visual Showcase (7 cols) */}
        <div className="lg:col-span-7 space-y-3">
          {/* Interactive Product Gallery Scoped to Selected Variant + Curated Infographics */}
          {(() => {
            const otherVariantImages = new Set(
              (product.variants || [])
                .filter((v) => v.vid !== targetVariant?.vid)
                .map((v) => v.image_url)
                .filter((u): u is string => Boolean(u))
            );

            const allImages: string[] = [];
            if (targetVariant?.image_url) allImages.push(targetVariant.image_url);
            if (product.hero_image_url && !otherVariantImages.has(product.hero_image_url)) {
              allImages.push(product.hero_image_url);
            }
            if (product.images && Array.isArray(product.images)) {
              for (const img of product.images) {
                if (img && !otherVariantImages.has(img)) {
                  allImages.push(img);
                }
              }
            }
            const uniqueImages = Array.from(new Set(allImages.filter(Boolean))).slice(0, 6);
            return (
              <ProductGallery
                images={uniqueImages.length > 0 ? uniqueImages : ["/placeholder.jpg"]}
                title={product.title}
                topRightActions={
                  <>
                    <ProductWatchlistButton product={product} />
                    <ProductShareButton
                      title={product.title}
                      heroImage={product.hero_image_url || product.images?.[0]}
                      slug={product.slug}
                    />
                  </>
                }
              />
            );
          })()}

          {/* Free Delivery & Domestic Fulfillment Status opposite each other below images */}
          <div className="flex items-center justify-between py-1.5 px-1 text-xs border-b border-slate-100">
            <span className="font-bold text-emerald-700 bg-emerald-50 px-2.5 py-0.5 rounded-full border border-emerald-100 flex items-center gap-1.5 text-[11px]">
              <Truck className="w-3.5 h-3.5 text-emerald-600" />
              Free Delivery
            </span>

            {/* Fulfillment Trust Badge */}
            <div className="flex items-center gap-1.5 text-slate-600 font-semibold text-[11px]">
              <ShieldCheck className="w-3.5 h-3.5 text-emerald-600" />
              <span>Contiguous US Fulfillment</span>
            </div>
          </div>
        </div>

        {/* Right Column: Pricing & Bundle Selector + Product Details Accordion (5 cols) */}
        <div className="lg:col-span-5 space-y-3 sm:space-y-4">
          <ProductInteractivePanel
            product={product}
            variant={targetVariant}
            initialSize={sp.size}
            initialColor={sp.color}
          />

          {/* Compact Product Details, Specs & Features Accordion (collapsed by default, smooth animated) */}
          <ProductAccordion product={product} />
        </div>
      </div>

      {/* 1. More in Category (Horizontal Swipeable Carousel) */}
      {sameCategoryProducts.length > 0 && (
        <HorizontalProductRow
          title={`More in ${categoryName}`}
          viewAllHref={`/collections/${getCollectionSlugForCategory(categoryName)}`}
          viewAllText="View All"
          products={sameCategoryProducts.slice(0, 10)}
        />
      )}

      {/* 2. Suggested For You (Vertical 2-Column Endless Scroll, Zero Category Overlap) */}
      <InfiniteCatalogFeed
        products={suggestedProducts}
        title="Suggested For You"
      />

      {/* Mobile Sticky Bottom Action Bar */}
      <MobileStickyBuyBar product={product} variant={targetVariant} />
    </div>
  );
}
