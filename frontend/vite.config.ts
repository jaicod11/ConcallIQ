// Vite (dev server + build) and Vitest config.
//
// Dev: `npm run dev` serves the app on http://localhost:5173 and proxies /api and /ws to the
// backend (VITE_BACKEND_URL, default http://127.0.0.1:8000), so the browser talks to one
// origin, as in production, where the backend serves the built app itself.
import react from "@vitejs/plugin-react";
import { defineConfig, loadEnv } from "vite";

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), "");
  const backend = env.VITE_BACKEND_URL || "http://127.0.0.1:8000";
  return {
    plugins: [react()],
    server: {
      port: 5173,
      proxy: {
        "/api": backend,
        "/ws": { target: backend.replace(/^http/, "ws"), ws: true },
      },
    },
    test: {
      environment: "jsdom",
      setupFiles: ["./src/test/setup.ts"],
      // `npm run test:coverage`: the app's code only (not the tests or the entry point).
      coverage: {
        provider: "v8",
        include: ["src/**/*.{ts,tsx}"],
        exclude: ["src/test/**", "src/**/*.test.{ts,tsx}", "src/main.tsx", "src/**/*.d.ts"],
        reporter: ["text"],
      },
    },
  };
});
