import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// /api/* (HTTP + WebSocket) -> CorridorWatch API (container cw-api publishes 8002). Override with CW_API_URL.
export default defineConfig({
  plugins: [react()],
  build: {
    chunkSizeWarningLimit: 1200,
    rollupOptions: { output: { manualChunks: { maplibre: ["maplibre-gl"], deck: ["@deck.gl/core", "@deck.gl/layers", "@deck.gl/aggregation-layers", "@deck.gl/mapbox"] } } },
  },
  server: {
    port: 5174,
    proxy: {
      "/api": {
        target: process.env.CW_API_URL ?? "http://localhost:8002",
        changeOrigin: true,
        ws: true,
        rewrite: (p) => p.replace(/^\/api/, ""),
      },
    },
  },
});
