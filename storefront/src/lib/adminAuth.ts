import { NextRequest } from "next/server";
import crypto from "crypto";
import { FIREBASE_PUBLIC_CONFIG } from "./firebaseConfig";

const FIREBASE_CERTS_URL =
  "https://www.googleapis.com/robot/v1/metadata/x509/securetoken@system.gserviceaccount.com";

interface CertCache {
  certs: Record<string, string>;
  expiresAt: number;
  lastFetchedAt: number;
}

let certCache: CertCache | null = null;
let inFlightCertFetch: Promise<Record<string, string> | null> | null = null;

function parseMaxAgeMs(cacheControl: string | null): number {
  const match = cacheControl?.match(/max-age=(\d+)/i);
  const seconds = match ? Number(match[1]) : 3600;
  // Clamp between 60s and 24h
  const clamped = Math.min(Math.max(Number.isFinite(seconds) ? seconds : 3600, 60), 86400);
  return clamped * 1000;
}

async function getFirebasePublicCerts(forceRefresh = false): Promise<Record<string, string> | null> {
  const now = Date.now();
  if (!forceRefresh && certCache && now < certCache.expiresAt) {
    return certCache.certs;
  }

  // Throttle forced refreshes (e.g., on unknown kid) to once per minute to prevent upstream DoS
  if (forceRefresh && certCache && now - certCache.lastFetchedAt < 60_000) {
    return certCache.certs;
  }

  if (inFlightCertFetch) {
    return inFlightCertFetch;
  }

  inFlightCertFetch = (async () => {
    try {
      const res = await fetch(FIREBASE_CERTS_URL, {
        method: "GET",
        cache: "no-store",
        signal: AbortSignal.timeout(5000),
      });
      if (!res.ok) {
        return certCache?.certs ?? null;
      }
      const certs = (await res.json()) as Record<string, string>;
      if (!certs || typeof certs !== "object") {
        return certCache?.certs ?? null;
      }
      const ttlMs = parseMaxAgeMs(res.headers.get("cache-control"));
      const fetchedAt = Date.now();
      certCache = {
        certs,
        expiresAt: fetchedAt + ttlMs,
        lastFetchedAt: fetchedAt,
      };
      return certs;
    } catch (err) {
      console.error("[Auth] Failed to fetch Firebase public certificates:", err);
      return certCache?.certs ?? null;
    } finally {
      inFlightCertFetch = null;
    }
  })();

  return inFlightCertFetch;
}

function decodeJwtPart(segment: string): Record<string, any> | null {
  try {
    const json = Buffer.from(segment, "base64url").toString("utf8");
    const parsed = JSON.parse(json);
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : null;
  } catch {
    return null;
  }
}

/**
 * Cryptographically verifies a Firebase Auth ID token using Google's published
 * X.509 certificates (RS256) without calling Identity Toolkit with a browser API key.
 * Immune to HTTP-referrer restrictions placed on client-side Firebase API keys.
 */
export async function verifyFirebaseIdToken(
  token: string
): Promise<{ email: string; emailVerified: boolean; uid: string } | null> {
  try {
    const parts = token.split(".");
    if (parts.length !== 3 || !parts[0] || !parts[1] || !parts[2]) {
      return null;
    }

    const [headerB64, payloadB64, signatureB64] = parts;
    const header = decodeJwtPart(headerB64);
    if (!header || header.alg !== "RS256" || typeof header.kid !== "string" || !header.kid) {
      return null;
    }

    let certs = await getFirebasePublicCerts(false);
    let certPem = certs?.[header.kid];
    if (!certPem) {
      // Handle key rotation by refreshing once if kid is missing
      certs = await getFirebasePublicCerts(true);
      certPem = certs?.[header.kid];
    }
    if (!certPem || typeof certPem !== "string") {
      return null;
    }

    const verifier = crypto.createVerify("RSA-SHA256");
    verifier.update(`${headerB64}.${payloadB64}`);
    verifier.end();

    const signatureBuf = Buffer.from(signatureB64, "base64url");
    if (signatureBuf.length === 0 || !verifier.verify(certPem, signatureBuf)) {
      return null;
    }

    const payload = decodeJwtPart(payloadB64);
    if (!payload) {
      return null;
    }

    const projectId = (
      process.env.FIREBASE_PROJECT_ID ||
      process.env.NEXT_PUBLIC_FIREBASE_PROJECT_ID ||
      FIREBASE_PUBLIC_CONFIG.projectId
    ).trim();

    const expectedIssuer = `https://securetoken.google.com/${projectId}`;
    const nowSec = Math.floor(Date.now() / 1000);
    const clockSkewSec = 300;

    if (
      payload.aud !== projectId ||
      payload.iss !== expectedIssuer ||
      typeof payload.exp !== "number" ||
      !Number.isFinite(payload.exp) ||
      payload.exp <= nowSec ||
      typeof payload.iat !== "number" ||
      !Number.isFinite(payload.iat) ||
      payload.iat > nowSec + clockSkewSec ||
      typeof payload.auth_time !== "number" ||
      !Number.isFinite(payload.auth_time) ||
      payload.auth_time > nowSec + clockSkewSec ||
      typeof payload.sub !== "string" ||
      payload.sub.length === 0 ||
      payload.sub.length > 128
    ) {
      return null;
    }

    const email = typeof payload.email === "string" ? payload.email.toLowerCase().trim() : "";
    if (!email || !email.includes("@")) {
      return null;
    }

    return {
      email,
      emailVerified: Boolean(payload.email_verified),
      uid: payload.sub,
    };
  } catch (err) {
    console.error("[Auth] Firebase token verification error:", err);
    return null;
  }
}

function parseAllowedAdminEmails(): string[] {
  const adminEmailsRaw =
    process.env.ADMIN_EMAILS || process.env.ADMIN_EMAIL || "";
  return adminEmailsRaw
    .split(/[,;\n]+/)
    .map((e) => e.trim().replace(/^["']|["']$/g, "").trim().toLowerCase())
    .filter(Boolean);
}

export function verifyAdminApiKey(req: NextRequest): boolean {
  const expectedKey = process.env.ADMIN_API_KEY;
  if (!expectedKey) return false;

  let candidate = req.headers.get("x-admin-api-key") || "";
  if (!candidate) {
    const authHeader = req.headers.get("authorization") || "";
    if (authHeader.startsWith("Bearer ")) {
      candidate = authHeader.slice(7).trim();
    }
  }

  if (!candidate || candidate.length !== expectedKey.length) return false;
  try {
    return crypto.timingSafeEqual(
      Buffer.from(candidate),
      Buffer.from(expectedKey)
    );
  } catch {
    return false;
  }
}

export async function verifyAdminAuth(
  req: NextRequest
): Promise<{ authorized: boolean; email?: string; reason?: string }> {
  // 1. Timing-safe Admin API Key verification
  if (verifyAdminApiKey(req)) {
    return { authorized: true, email: "admin-api-key" };
  }

  // 2. Cryptographic Firebase ID Token verification
  const authHeader = req.headers.get("authorization");
  if (authHeader && authHeader.startsWith("Bearer ")) {
    const token = authHeader.substring(7).trim();
    if (token) {
      const verified = await verifyFirebaseIdToken(token);
      if (verified && verified.email) {
        if (!verified.emailVerified) {
          return { authorized: false, reason: "EMAIL_NOT_VERIFIED" };
        }
        const allowedEmails = parseAllowedAdminEmails();

        if (allowedEmails.length > 0) {
          if (allowedEmails.includes(verified.email)) {
            return { authorized: true, email: verified.email };
          }
          return { authorized: false, reason: "EMAIL_NOT_IN_ADMIN_LIST" };
        } else {
          // If ADMIN_EMAILS is not yet configured, allow only in dev mode with valid Google token
          if (process.env.NODE_ENV !== "production") {
            console.warn(
              `[Admin Auth] Warning: ADMIN_EMAILS not set. Permitting verified token user ${verified.email} in dev mode.`
            );
            return { authorized: true, email: verified.email };
          }
          return { authorized: false, reason: "ADMIN_EMAILS_NOT_CONFIGURED" };
        }
      }
      return { authorized: false, reason: "FIREBASE_AUTH_FAILED" };
    }
  }

  return { authorized: false, reason: "UNAUTHORIZED" };
}

export async function verifyUserAuth(
  req: NextRequest,
  targetEmail?: string
): Promise<{ authorized: boolean; email?: string; reason?: string }> {
  // 1. Admin API key override
  if (verifyAdminApiKey(req)) {
    return { authorized: true, email: "admin-api-key" };
  }

  // 2. Bearer token check
  const authHeader = req.headers.get("authorization");
  if (authHeader && authHeader.startsWith("Bearer ")) {
    const token = authHeader.substring(7).trim();
    if (token) {
      const verified = await verifyFirebaseIdToken(token);
      if (verified && verified.email) {
        if (targetEmail) {
          const cleanTarget = targetEmail.trim().toLowerCase();
          if (verified.email === cleanTarget) {
            return { authorized: true, email: verified.email };
          }
          return { authorized: false, reason: "EMAIL_MISMATCH" };
        }
        return { authorized: true, email: verified.email };
      }
    }
  }

  return { authorized: false, reason: "UNAUTHORIZED" };
}
