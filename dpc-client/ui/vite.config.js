// @ts-expect-error node types are not installed
import { execFileSync } from "node:child_process";
// @ts-expect-error node types are not installed
import { fileURLToPath } from "node:url";
import { defineConfig } from "vite";
import { sveltekit } from "@sveltejs/kit/vite";

// @ts-expect-error process is a nodejs global
const host = process.env.TAURI_DEV_HOST;

/** The commit this window is started or built from; empty outside a git checkout. */
function windowCommit() {
  /** @param {string[]} args */
  const git = (...args) => execFileSync("git", args, {
    cwd: fileURLToPath(new URL(".", import.meta.url)),
    encoding: "utf8",
    stdio: ["ignore", "pipe", "ignore"],
    timeout: 5000,
    windowsHide: true,
  }).trim();
  try {
    // Throws for a copy unpacked inside somebody else's checkout.
    git("ls-files", "--error-unmatch", "vite.config.js");
    const commit = git("rev-parse", "HEAD");
    return /^([0-9a-f]{40}|[0-9a-f]{64})$/.test(commit) ? commit : "";
  } catch {
    return "";
  }
}

// https://vite.dev/config/
export default defineConfig(async () => ({
  plugins: [sveltekit()],
  define: { __WINDOW_COMMIT__: JSON.stringify(windowCommit()) },

  // Vite options tailored for Tauri development and only applied in `tauri dev` or `tauri build`
  //
  // 1. prevent Vite from obscuring rust errors
  clearScreen: false,
  // 2. tauri expects a fixed port, fail if that port is not available
  server: {
    port: 1420,
    strictPort: true,
    host: host || false,
    hmr: host
      ? {
          protocol: "ws",
          host,
          port: 1421,
        }
      : undefined,
    watch: {
      // 3. tell Vite to ignore watching `src-tauri`
      ignored: ["**/src-tauri/**"],
    },
  },
}));
