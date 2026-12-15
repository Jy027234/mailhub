import { fileURLToPath } from "node:url";
import { defineConfig } from "vite";

export default defineConfig({
  root: "standalone-app",
  base: "/workspace/",
  build: {
    outDir: fileURLToPath(new URL("../../../local-host/local_host/web_dist/", import.meta.url)),
    emptyOutDir: true,
    assetsDir: "assets",
    sourcemap: false,
  },
});
