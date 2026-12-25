// Tauri doesn't have a Node.js server to do proper SSR
// so we use adapter-static with a fallback to index.html to put the site in SPA mode
// See: https://svelte.dev/docs/kit/single-page-apps
// See: https://v2.tauri.app/start/frontend/sveltekit/ for more info
import adapter from "@sveltejs/adapter-static";
import { vitePreprocess } from "@sveltejs/vite-plugin-svelte";

/** @type {import('@sveltejs/kit').Config} */
const config = {
  preprocess: vitePreprocess(),
  kit: {
    adapter: adapter({
      fallback: "index.html",
    }),
    // Built for dpcd (DPC_BRIDGE_BUILD=1): served under /dpc/, where dpcd answers any address with the
    // one index.html. The desktop build leaves it off.
    ...(process.env.DPC_BRIDGE_BUILD ? { paths: { base: "/dpc", relative: false } } : {}),
  },
};

export default config;
