import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

// In development the API runs on :8000; the dev server proxies to it so the app is same-origin
// (no CORS, and the bearer token never goes to another origin). In Docker, nginx does the same.
const api = process.env.VITE_API_PROXY ?? "http://127.0.0.1:8000";

export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: {
    port: 5173,
    proxy: { "/api": api, "/health": api, "/ready": api },
  },
  test: { environment: "node" },
});
