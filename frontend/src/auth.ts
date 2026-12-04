/**
 * Operator Authentication Store & Utilities (ADR-0004).
 */

const TOKEN_KEY = "bayaan_operator_token";
const USER_KEY = "bayaan_operator_user";

export interface LoginResult {
  access_token: string;
  token_type: string;
  expires_in_hours: number;
  username: string;
}

function isTokenExpiredOrMalformed(token: string): boolean {
  const dot = token.indexOf(".");
  if (dot <= 0) {
    return true;
  }
  try {
    const b64 = token.slice(0, dot).replace(/-/g, "+").replace(/_/g, "/");
    const padded = b64 + "=".repeat((4 - (b64.length % 4)) % 4);
    const jsonText = atob(padded);
    const payload = JSON.parse(jsonText) as { exp?: string };
    if (!payload || typeof payload.exp !== "string") {
      return true;
    }
    const expMs = Date.parse(payload.exp);
    if (Number.isNaN(expMs)) {
      return true;
    }
    return Date.now() >= expMs;
  } catch {
    return true;
  }
}

export function shouldClearOperatorSession(
  status: number,
  detail?: string | null
): boolean {
  if (status === 401) {
    return true;
  }
  if (status === 403 && detail) {
    const lowered = detail.toLowerCase();
    return (
      lowered.includes("operator token") ||
      lowered.includes("admin credentials") ||
      lowered.includes("authentication")
    );
  }
  return false;
}

export function getStoredToken(): string | null {
  try {
    const raw = localStorage.getItem(TOKEN_KEY);
    if (!raw) {
      return null;
    }
    if (isTokenExpiredOrMalformed(raw)) {
      clearAuth();
      return null;
    }
    return raw;
  } catch {
    return null;
  }
}

export function getStoredUsername(): string | null {
  try {
    return localStorage.getItem(USER_KEY);
  } catch {
    return null;
  }
}

export function saveAuth(token: string, username: string): void {
  localStorage.setItem(TOKEN_KEY, token);
  localStorage.setItem(USER_KEY, username);
}

export function clearAuth(): void {
  try {
    localStorage.removeItem(TOKEN_KEY);
    localStorage.removeItem(USER_KEY);
  } catch {
    /* ignore storage errors */
  }
}

export function isAuthenticated(): boolean {
  return Boolean(getStoredToken());
}

export async function loginOperator(
  username: string,
  password: string
): Promise<LoginResult> {
  const resp = await fetch("/api/v1/auth/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ username, password }),
  });

  if (!resp.ok) {
    const errorBody = await resp.json().catch(() => ({}));
    throw new Error(
      errorBody.detail || "Authentication failed. Invalid username or password."
    );
  }

  const data: LoginResult = await resp.json();
  saveAuth(data.access_token, data.username);
  return data;
}

export function logoutOperator(): void {
  clearAuth();
  if (typeof window !== "undefined") {
    window.location.href = "/login";
  }
}
