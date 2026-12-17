import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  build: {
    rollupOptions: {
      output: {
        // Big third-party libraries get their own files. They change far less
        // often than our code, so the browser keeps them cached across deploys
        // and only re-downloads the (small) app chunks.
        manualChunks(id) {
          // Rollup's CommonJS interop helpers are used by every CJS package;
          // keep them with React so no chunk has to import the chart bundle.
          if (id.includes("commonjsHelpers")) return "vendor-react";
          const m = id.match(/[\\/]node_modules[\\/]((?:@[^\\/]+[\\/])?[^\\/]+)/);
          if (!m) return undefined;
          const pkg = m[1].replace("\\", "/");
          if (/^(react|react-dom|scheduler|react-is|prop-types|clsx|@babel\/runtime)$/.test(pkg)) return "vendor-react";
          // d3 is shared by the charts (via victory-vendor) and the family tree.
          if (/^(d3-.+|internmap)$/.test(pkg)) return "vendor-d3";
          if (/^(recharts|recharts-scale|victory-vendor|react-smooth|decimal\.js-light|lodash|fast-equals|tiny-invariant|react-transition-group|dom-helpers|eventemitter3)$/.test(pkg)) return "vendor-charts";
          if (/^(@xyflow\/.+|@dagrejs\/.+|dagre|classcat|zustand|use-sync-external-store)$/.test(pkg)) return "vendor-graph";
          return undefined;
        },
      },
    },
  },
  server: {
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8000",
        changeOrigin: true,
        secure: false,
        // Strip /api prefix before sending to backend
        rewrite: (path) => path.replace(/^\/api/, ""),
        // Ensure Set-Cookie headers from backend are passed through correctly
        cookieDomainRewrite: "localhost",
      },
    },
  },
});
