import { NextRequest, NextResponse } from "next/server";
import { buildCatalogFeedResponse } from "@/lib/catalogFeed";

export const dynamic = "force-dynamic";

/**
 * Pinterest Catalogs & Google Merchant Product Feed Endpoint
 * Supports:
 * - ?format=xml (Default): Standard Google Merchant / Pinterest XML RSS 2.0
 * - ?format=csv: Pinterest Catalogs CSV format
 * - ?format=rss: Standard Media RSS feed for Pinterest RSS Auto-Publish
 */
export async function GET(req: NextRequest) {
  try {
    const { searchParams } = new URL(req.url);
    const format = (searchParams.get("format") || "xml").toLowerCase();
    return await buildCatalogFeedResponse(format);
  } catch (error: any) {
    return NextResponse.json(
      { error: error?.message || "Failed to generate catalog feed" },
      { status: 500 }
    );
  }
}
