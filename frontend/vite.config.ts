import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

/**
 * Where the dev server forwards /api and /ws.
 *
 * ADR-0026: the backend can be served over HTTPS (a self-signed certificate for
 * the LAN address), which is what makes the microphone usable from a phone. The
 * proxy then has to speak https too, or every cockpit request fails with a
 * connection reset. Rather than ask the operator for a second setting, read the
 * backend/.env the backend itself reads: one setting, one truth.
 */
function backendBaseUrl(): string {
  if (process.env.BAYAAN_BACKEND_URL) {
    return process.env.BAYAAN_BACKEND_URL;
  }
  const envPath = resolve(dirname(fileURLToPath(import.meta.url)), "../backend/.env");
  let tls = false;
  let httpsPort = "8443";
  try {
    const text = readFileSync(envPath, "utf8");
    for (const line of text.split(/\r?\n/)) {
      const match = /^\s*([A-Z0-9_]+)\s*=\s*(.*?)\s*$/.exec(line);
      if (!match) continue;
      const key = match[1];
      const value = match[2].replace(/\s+#.*$/, "").replace(/^["']|["']$/g, "");
      if (key === "BAYAAN_TLS__ENABLED") {
        tls = ["1", "true", "yes", "on"].includes(value.toLowerCase());
      }
      if (key === "BAYAAN_TLS__HTTPS_PORT" && value) {
        httpsPort = value;
      }
    }
  } catch {
    // No .env yet: the plain-HTTP default is the right answer.
  }
  return tls ? `https://127.0.0.1:${httpsPort}` : "http://127.0.0.1:8000";
}

const backend = backendBaseUrl();
const wsBackend = backend.replace(/^http/, "ws");
// A self-signed LAN certificate would otherwise be rejected by the proxy.
const verifyCertificates = backend.startsWith("http://");

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      // BUG-RL-002: `xfwd: true` makes the dev proxy forward the phone's real
      // address (X-Forwarded-For). Without it every worshipper looked like
      // 127.0.0.1 and shared one rate-limit bucket with the whole congregation.
      "/api": {
        target: backend,
        changeOrigin: true,
        xfwd: true,
        secure: verifyCertificates,
      },
      "/health": {
        target: backend,
        changeOrigin: true,
        secure: verifyCertificates,
      },
      "/ws": {
        target: wsBackend,
        ws: true,
        xfwd: true,
        secure: verifyCertificates,
      },
    },
  },
  build: { outDir: "dist" },
});
