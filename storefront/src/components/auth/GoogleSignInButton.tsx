"use client";

import React, { useEffect, useRef, useState } from "react";
import { ExternalLink, Copy, Check } from "lucide-react";
import { GOOGLE_OAUTH_CLIENT_ID } from "@/lib/firebaseConfig";
import {
  FirebaseUser,
  isEmbeddedWebView,
  loginWithGoogle,
  signInWithGoogleIdToken,
} from "@/lib/firebase";

declare global {
  interface Window {
    google?: {
      accounts?: {
        id?: {
          initialize: (config: Record<string, any>) => void;
          renderButton: (parent: HTMLElement, options: Record<string, any>) => void;
          prompt: () => void;
          disableAutoSelect?: () => void;
        };
      };
    };
  }
}

let gisScriptPromise: Promise<boolean> | null = null;
let googleClientIdPromise: Promise<string | null> | null = null;

function resolveGoogleClientId(): Promise<string | null> {
  if (GOOGLE_OAUTH_CLIENT_ID) {
    return Promise.resolve(GOOGLE_OAUTH_CLIENT_ID);
  }
  if (typeof window === "undefined") {
    return Promise.resolve(null);
  }
  if (!googleClientIdPromise) {
    googleClientIdPromise = fetch("/api/auth/google-config", { cache: "no-store" })
      .then(async (res) => {
        if (!res.ok) return null;
        const data = await res.json().catch(() => null);
        const cid = typeof data?.clientId === "string" ? data.clientId.trim() : "";
        return cid || null;
      })
      .catch(() => null);
  }
  return googleClientIdPromise;
}

function loadGoogleIdentityScript(): Promise<boolean> {
  if (typeof window === "undefined") return Promise.resolve(false);
  if (window.google?.accounts?.id) return Promise.resolve(true);
  if (gisScriptPromise) return gisScriptPromise;

  gisScriptPromise = new Promise((resolve) => {
    const existing = document.querySelector<HTMLScriptElement>(
      'script[src="https://accounts.google.com/gsi/client"]'
    );
    if (existing) {
      if (window.google?.accounts?.id) {
        resolve(true);
        return;
      }
      existing.addEventListener("load", () => resolve(Boolean(window.google?.accounts?.id)), {
        once: true,
      });
      existing.addEventListener("error", () => resolve(false), { once: true });
      return;
    }

    const script = document.createElement("script");
    script.src = "https://accounts.google.com/gsi/client";
    script.async = true;
    script.defer = true;
    script.onload = () => resolve(Boolean(window.google?.accounts?.id));
    script.onerror = () => resolve(false);
    document.head.appendChild(script);
  });

  return gisScriptPromise;
}

function GoogleGlyph() {
  return (
    <svg className="w-4 h-4 flex-shrink-0" viewBox="0 0 24 24" aria-hidden="true">
      <path
        fill="#4285F4"
        d="M23.745 12.27c0-.7-.06-1.4-.19-2.07H12v4.51h6.6c-.29 1.52-1.14 2.82-2.4 3.68v3.05h3.88c2.27-2.09 3.665-5.17 3.665-9.17Z"
      />
      <path
        fill="#34A853"
        d="M12 24c3.24 0 5.95-1.08 7.93-2.91l-3.88-3.05c-1.08.72-2.45 1.16-4.05 1.16-3.12 0-5.77-2.11-6.72-4.96H1.29v3.14C3.26 21.3 7.31 24 12 24Z"
      />
      <path
        fill="#FBBC05"
        d="M5.28 14.24c-.24-.72-.38-1.49-.38-2.24s.14-1.52.38-2.24V6.62H1.29C.47 8.24 0 10.06 0 12s.47 3.76 1.29 5.38l3.99-3.14Z"
      />
      <path
        fill="#EA4335"
        d="M12 4.75c1.77 0 3.35.61 4.6 1.8l3.42-3.42C17.95 1.19 15.24 0 12 0 7.31 0 3.26 2.7 1.29 6.62l3.99 3.14c.95-2.85 3.6-4.96 6.72-4.96Z"
      />
    </svg>
  );
}

interface GoogleSignInButtonProps {
  onSuccess?: (user: FirebaseUser) => void;
  onError?: (message: string) => void;
  label?: string;
  variant?: "emerald" | "white";
  className?: string;
}

/**
 * Production-grade Google Sign-In button using Google Identity Services (FedCM / Credential Manager)
 * with `signInWithCredential` as primary (eliminating mobile popup/sessionStorage losses),
 * gracefully falling back to Firebase `signInWithPopup` if GIS Client ID is not configured.
 */
export default function GoogleSignInButton({
  onSuccess,
  onError,
  label = "Sign in with Google",
  variant = "white",
  className = "",
}: GoogleSignInButtonProps) {
  const gisContainerRef = useRef<HTMLDivElement | null>(null);
  const [gisReady, setGisReady] = useState(false);
  const [gisUnavailable, setGisUnavailable] = useState(false);
  const [pending, setPending] = useState(false);
  const [inWebView, setInWebView] = useState(false);
  const [copiedUrl, setCopiedUrl] = useState(false);

  const onSuccessRef = useRef(onSuccess);
  const onErrorRef = useRef(onError);
  onSuccessRef.current = onSuccess;
  onErrorRef.current = onError;

  useEffect(() => {
    setInWebView(isEmbeddedWebView());
  }, []);

  useEffect(() => {
    let cancelled = false;

    (async () => {
      const [clientId, loaded] = await Promise.all([
        resolveGoogleClientId(),
        loadGoogleIdentityScript(),
      ]);
      if (cancelled) return;

      const googleId = window.google?.accounts?.id;
      if (!clientId || !loaded || !googleId || !gisContainerRef.current) {
        setGisUnavailable(true);
        return;
      }

      try {
        googleId.initialize({
          client_id: clientId,
          use_fedcm_for_prompt: true,
          auto_select: false,
          ux_mode: "popup",
          callback: async (response: { credential?: string }) => {
            if (!response?.credential) {
              onErrorRef.current?.("Google did not return an identity token. Please try again.");
              return;
            }
            setPending(true);
            try {
              const user = await signInWithGoogleIdToken(response.credential);
              onSuccessRef.current?.(user);
            } catch (err: any) {
              console.error("[Auth] Firebase credential exchange error:", err);
              onErrorRef.current?.(
                err?.message || "Could not complete Google Sign-In. Please try again."
              );
            } finally {
              setPending(false);
            }
          },
        });

        gisContainerRef.current.innerHTML = "";
        const containerWidth = Math.min(
          Math.max(gisContainerRef.current.parentElement?.clientWidth || 280, 220),
          400
        );

        googleId.renderButton(gisContainerRef.current, {
          type: "standard",
          theme: "outline",
          size: "large",
          text: "signin_with",
          shape: "rectangular",
          logo_alignment: "left",
          width: containerWidth,
        });

        setGisReady(true);
        setGisUnavailable(false);
      } catch (err) {
        console.warn("[Auth] GIS initialization fallback to Firebase popup:", err);
        setGisUnavailable(true);
      }
    })();

    return () => {
      cancelled = true;
    };
  }, []);

  const handlePopupFallback = async () => {
    if (pending) return;
    setPending(true);
    try {
      const user = await loginWithGoogle();
      if (user) {
        onSuccessRef.current?.(user);
      }
    } catch (err: any) {
      if (err?.code === "auth/popup-closed-by-user" || err?.code === "auth/cancelled-popup-request") {
        return;
      }
      onErrorRef.current?.(err?.message || "Google Sign-In could not be completed. Please try again.");
    } finally {
      setPending(false);
    }
  };

  const handleCopyCurrentUrl = () => {
    if (typeof window === "undefined") return;
    navigator.clipboard.writeText(window.location.href);
    setCopiedUrl(true);
    setTimeout(() => setCopiedUrl(false), 2500);
  };

  const fallbackBtnClass =
    variant === "emerald"
      ? "w-full py-3 px-4 bg-emerald-600 hover:bg-emerald-700 active:scale-98 text-white font-bold text-xs sm:text-sm rounded-xl transition shadow-md flex items-center justify-center gap-2 disabled:opacity-60 cursor-pointer"
      : "w-full sm:w-auto min-w-[200px] flex items-center justify-center gap-2.5 px-4 py-2.5 bg-white hover:bg-slate-50 text-slate-900 font-bold text-sm rounded-xl border border-slate-300 shadow-2xs hover:border-slate-400 transition active:scale-98 disabled:opacity-60 cursor-pointer";

  return (
    <div className={`space-y-3 ${className}`}>
      {/* Primary GIS Button Container */}
      {!gisUnavailable && (
        <div className="flex flex-col items-center">
          <div
            ref={gisContainerRef}
            className={`min-h-[44px] flex items-center justify-center ${
              pending ? "opacity-60 pointer-events-none" : ""
            }`}
          />
          {!gisReady && !pending && (
            <div className="h-[40px] w-[240px] rounded-lg bg-slate-100 animate-pulse border border-slate-200" />
          )}
          {pending && (
            <p className="text-xs font-semibold text-slate-500 mt-1.5">Completing sign-in...</p>
          )}
        </div>
      )}

      {/* Fallback standard Firebase popup button when GIS Client ID is unset or script is blocked */}
      {gisUnavailable && (
        <button
          type="button"
          onClick={handlePopupFallback}
          disabled={pending}
          className={fallbackBtnClass}
        >
          {variant === "white" && <GoogleGlyph />}
          <span>{pending ? "Signing in..." : label}</span>
        </button>
      )}

      {/* In-App WebView Guidance (e.g., opened inside Gmail, WhatsApp, or Instagram browser) */}
      {inWebView && (
        <div className="p-3 rounded-xl bg-amber-50 border border-amber-200 text-left space-y-2">
          <p className="text-[11px] sm:text-xs font-semibold text-amber-900 leading-relaxed flex items-start gap-1.5">
            <ExternalLink className="w-3.5 h-3.5 mt-0.5 flex-shrink-0 text-amber-700" />
            <span>
              In-app browsers (Gmail / WhatsApp) often block Google Sign-In. For instant login, open this page in Chrome or Safari.
            </span>
          </p>
          <button
            type="button"
            onClick={handleCopyCurrentUrl}
            className="inline-flex items-center gap-1.5 px-2.5 py-1.5 bg-white hover:bg-amber-100/70 text-amber-900 font-bold text-[11px] rounded-lg border border-amber-300 transition cursor-pointer"
          >
            {copiedUrl ? <Check className="w-3 h-3 text-emerald-600" /> : <Copy className="w-3 h-3" />}
            <span>{copiedUrl ? "Link Copied — Paste in Chrome" : "Copy Page Link"}</span>
          </button>
        </div>
      )}
    </div>
  );
}
