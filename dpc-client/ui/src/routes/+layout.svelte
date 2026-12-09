<!-- dpc-client/ui/src/routes/+layout.svelte -->

<script lang="ts">
  import { onMount } from 'svelte';
  import { connectToCoreService } from '$lib/coreService';
  import { setupConsoleRelay } from '$lib/logger';
  import { openUrl } from '@tauri-apps/plugin-opener';
  import { installExternalLinkGuard } from '$lib/utils/externalLinks';

  // Install global console intercept immediately — captures all subsequent console.*
  // calls (including pre-connection startup logs) and relays them to ~/.dpc/logs/ui.log.
  setupConsoleRelay();

  console.log("LAYOUT: Script loading");

  onMount(() => {
    console.log("LAYOUT: onMount called");
    connectToCoreService();
    // A link to another site opens in the system browser, not in this window.
    return installExternalLinkGuard(document, () => window.location.href, openUrl);
  });

  console.log("LAYOUT: Script loaded");
</script>

<div id="app-root">
  <slot />
</div>

<style>
  #app-root {
    width: 100%;
    height: 100vh;
    overflow-x: hidden; /* Prevent horizontal overflow */
    box-sizing: border-box;
  }
</style>