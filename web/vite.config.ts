import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Built into the Python package so FastAPI serves it; `npm run dev` proxies the APIs to a local Drawbridge.
const target = process.env.DRAWBRIDGE_URL ?? "http://127.0.0.1:8090";

export default defineConfig({
  plugins: [react()],
  base: "./",
  build: { outDir: "../src/drawbridge/static", emptyOutDir: true },
  server: {
    proxy: Object.fromEntries(["/api", "/v1", "/openai", "/anthropic", "/outputs"].map((p) => [p, { target }])),
  },
});
