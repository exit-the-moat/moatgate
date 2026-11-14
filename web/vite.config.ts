import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Built into the Python package so FastAPI serves it; `npm run dev` proxies the APIs to a local Moatgate.
const target = process.env.MOATGATE_URL ?? "http://127.0.0.1:8090";

export default defineConfig({
  plugins: [react()],
  base: "./",
  build: { outDir: "../src/moatgate/static", emptyOutDir: true },
  server: {
    proxy: Object.fromEntries(["/api", "/v1", "/openai", "/anthropic", "/outputs"].map((p) => [p, { target }])),
  },
});
