import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Dev server proxies like nginx does in Docker, so the app always uses relative URLs.
export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      "/api": "http://localhost:8000",
      "/ws": { target: "ws://localhost:8000", ws: true },
    },
  },
});
