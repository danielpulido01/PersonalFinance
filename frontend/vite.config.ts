/// <reference types="vitest/config" />
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Dev server proxies /api to the local backend so the browser sees a single origin
// (cookies stay same-site; no CORS). Bound to loopback only.
const apiTarget = process.env.WI_API_PROXY_TARGET ?? "http://127.0.0.1:8000";

export default defineConfig({
  plugins: [react()],
  // The CSP has no font-src data:, so assets are always emitted as same-origin files.
  build: { assetsInlineLimit: 0 },
  server: {
    host: "127.0.0.1",
    port: 5173,
    strictPort: true,
    proxy: { "/api": { target: apiTarget, changeOrigin: false } },
  },
  preview: { host: "127.0.0.1", port: 4173 },
  test: {
    globals: true,
    environment: "jsdom",
    setupFiles: ["./src/test/nodeFetch.js", "./src/test/setup.ts"],
    include: ["src/**/*.test.{ts,tsx}"],
    exclude: ["node_modules", "dist", ".worktrees"],
    restoreMocks: true,
  },
});
