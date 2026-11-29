import { defineConfig, type ProxyOptions } from "vite";
import react from "@vitejs/plugin-react";

// The browser talks only to this origin; /api goes to the API, which needs a signed-in installer
// (an HttpOnly session cookie). The proxy adds no credentials of its own.
const proxy: Record<string, ProxyOptions> = {
  "/api": {
    target: "http://127.0.0.1:8000",
    changeOrigin: true,
    rewrite: (path) => path.replace(/^\/api/, ""),
  },
};

export default defineConfig({
  plugins: [react()],
  server: { port: 5173, strictPort: true, proxy },
  preview: { port: 5173, strictPort: true, proxy },
});
