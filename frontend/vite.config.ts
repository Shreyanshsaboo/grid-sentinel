import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The console is served by the backend in production, so the build emits a
// plain static bundle. In dev, /api and /ws are proxied to the backend so the
// same code runs unchanged either way.
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      "/api": "http://localhost:8000",
      "/scheduled-outages": "http://localhost:8000",
      "/ws": { target: "ws://localhost:8000", ws: true },
    },
  },
  build: { outDir: "dist", sourcemap: false, chunkSizeWarningLimit: 900 },
});
