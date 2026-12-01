import { buildCatalogFeedResponse } from "@/lib/catalogFeed";

export const revalidate = 21600;

export async function GET() {
  return buildCatalogFeedResponse("xml");
}
