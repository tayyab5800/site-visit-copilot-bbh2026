import { readFileSync } from "node:fs";
import type { IncomingMessage } from "node:http";
import { fileURLToPath } from "node:url";
import { defineConfig, loadEnv, type ProxyOptions } from "vite";
import react from "@vitejs/plugin-react";

const REPO_ROOT = fileURLToPath(new URL("..", import.meta.url));
const TOKEN_FILE = fileURLToPath(new URL("../data/.secrets/api_token", import.meta.url));
const API_TARGET = "http://127.0.0.1:8000";

// Same rule as server/security.py: APP_API_TOKEN (environment, then .env), else the server's token file.
// Read on every request, so the API server may start after this one.
function apiToken(env: Record<string, string>): string {
  const configured = (process.env.APP_API_TOKEN || env.APP_API_TOKEN || "").trim();
  if (configured) return configured;
  try {
    return readFileSync(TOKEN_FILE, "utf8").trim();
  } catch {
    return "";
  }
}

// Only this page's own requests get the token, so another site can't use the proxy.
function isSameOrigin(req: IncomingMessage): boolean {
  const site = req.headers["sec-fetch-site"];
  if (site) return site === "same-origin" || site === "none";
  const origin = req.headers.origin;
  return !origin || origin === `http://${req.headers.host}`;
}

function apiProxy(env: Record<string, string>): Record<string, ProxyOptions> {
  return {
    "/api": {
      target: API_TARGET,
      changeOrigin: true,
      rewrite: (path) => path.replace(/^\/api/, ""),
      configure: (proxy) => {
        proxy.on("proxyReq", (proxyReq, req) => {
          proxyReq.removeHeader("authorization");
          const token = apiToken(env);
          if (token && isSameOrigin(req)) {
            proxyReq.setHeader("Authorization", `Bearer ${token}`);
          }
        });
      },
    },
  };
}

export default defineConfig(({ mode }) => {
  // Only APP_* values are read, and only here in Node: nothing from .env reaches the browser bundle.
  const env = loadEnv(mode, REPO_ROOT, "APP_");
  const proxy = apiProxy(env);
  return {
    plugins: [react()],
    server: { port: 5173, strictPort: true, proxy },
    preview: { port: 5173, strictPort: true, proxy },
  };
});
