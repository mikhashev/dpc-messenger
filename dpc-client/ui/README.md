# D-PC Messenger UI

The desktop window of D-PC Messenger: a Tauri 2 shell (Rust) around a SvelteKit 2 application
written in Svelte 5 (runes) and TypeScript. The Python backend in
[`../core`](../core/) does the work; the UI talks to it over a WebSocket on `localhost:9999`.

Node 20 or newer, Rust and, on Linux, the system libraries are needed; the commands for each
platform are in [QUICK_START.md](../../QUICK_START.md).

## Commands

Run them in `dpc-client/ui`:

| Command | What it does |
|---|---|
| `npm install` | installs the dependencies |
| `npm run tauri dev` | the desktop app in development; start the backend first |
| `npm run dev` | the Vite server only (port 1420); a page in a browser cannot connect to the backend |
| `npm run check` | type check (`svelte-check`) |
| `npm test` | unit tests (Vitest, in watch mode); `npm test -- --run` runs them once |
| `npm run build` | the frontend into `build/` |
| `npm run tauri build` | the desktop app and its installers, in `src-tauri/target/release/` |

## Where the code lives

| Path | What is there |
|---|---|
| `src/routes/+page.svelte` | the page: layout shell that puts the panels together |
| `src/lib/coreService.ts` | the WebSocket client of the backend |
| `src/lib/panels/` | domain panels (chat, agents, voice, groups and others) |
| `src/lib/services/` | domain state and backend calls |
| `src/lib/components/` | components and settings editors; the music player is in `music/` |
| `src/lib/utils/` | shared helpers |
| `src-tauri/` | the Rust shell: [`main.rs`](src-tauri/src/main.rs), the voice recorder [`audio_recorder.rs`](src-tauri/src/audio_recorder.rs), [`tauri.conf.json`](src-tauri/tauri.conf.json) and the [capabilities](src-tauri/capabilities/default.json) |

Tests (`*.test.ts`) sit beside the code they test.

The wider picture is in [docs/ARCHITECTURE.md](../../docs/ARCHITECTURE.md); the licence (GPL v3)
in [LICENSING.md](../../LICENSING.md).
