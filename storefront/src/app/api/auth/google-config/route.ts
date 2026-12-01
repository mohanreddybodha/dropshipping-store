import { NextResponse } from "next/server";

export const dynamic = "force-dynamic";

/**
 * Public client-side Google Identity Services (GIS) configuration provider.
 * Reads `GOOGLE_CLIENT_ID` (or `NEXT_PUBLIC_GOOGLE_CLIENT_ID`) dynamically on the server
 * so Vercel Secret/Config env vars work without requiring `NEXT_PUBLIC_` build-time baking.
 */
export async function GET() {
  const clientId = (
    process.env.GOOGLE_CLIENT_ID ||
    process.env.NEXT_PUBLIC_GOOGLE_CLIENT_ID ||
    ""
  ).trim();

  return NextResponse.json(
    {
      clientId: clientId || null,
    },
    {
      headers: {
        "Cache-Control": "no-store, no-cache, must-revalidate",
      },
    }
  );
}
