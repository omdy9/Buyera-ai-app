import type { UserSession } from "./types";

const DEFAULT_API_URL = "https://buyera-ai-app.vercel.app";

export const API_BASE = (import.meta.env.VITE_API_URL || DEFAULT_API_URL).replace(/\/+$/, "");

const SESSION_KEY = "buyera_session";

export function loadSession(): UserSession | null {
  try {
    const raw = localStorage.getItem(SESSION_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as UserSession;
    return parsed?.token ? parsed : null;
  } catch {
    return null;
  }
}

export function saveSession(session: UserSession | null): void {
  try {
    if (session) {
      localStorage.setItem(SESSION_KEY, JSON.stringify(session));
    } else {
      localStorage.removeItem(SESSION_KEY);
    }
  } catch {
    // ignore storage quota / privacy errors
  }
}

export async function apiRequest<T>(
  path: string,
  options: {
    method?: "GET" | "POST" | "DELETE";
    token?: string;
    params?: Record<string, string | number | boolean | undefined>;
    body?: unknown;
    timeoutMs?: number;
  } = {}
): Promise<T> {
  const { method = "GET", token, params, body, timeoutMs = 30000 } = options;

  const url = new URL(`${API_BASE}${path}`);
  if (params) {
    for (const [k, v] of Object.entries(params)) {
      if (v !== undefined && v !== "") {
        url.searchParams.set(k, String(v));
      }
    }
  }

  const headers: Record<string, string> = {};
  if (token) headers["X-User-Token"] = token;
  if (body !== undefined) headers["Content-Type"] = "application/json";

  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), timeoutMs);

  try {
    const res = await fetch(url.toString(), {
      method,
      headers,
      body: body !== undefined ? JSON.stringify(body) : undefined,
      signal: controller.signal,
    });

    const text = await res.text();
    let data: unknown = null;
    try {
      data = text ? JSON.parse(text) : null;
    } catch {
      data = text;
    }

    if (!res.ok) {
      const detail =
        data && typeof data === "object" && "detail" in data
          ? String((data as { detail: unknown }).detail)
          : text || `HTTP ${res.status}`;
      throw new Error(detail);
    }

    return data as T;
  } finally {
    window.clearTimeout(timer);
  }
}
