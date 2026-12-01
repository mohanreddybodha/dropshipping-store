import { GET as getMerchantFeed } from "../merchant-feed.xml/route";

export const revalidate = 21600;

export async function GET() {
  return getMerchantFeed();
}
