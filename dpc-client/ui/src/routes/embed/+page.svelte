<!-- One of the settings panels on its own, for a host page that shows it in a frame (dpcd, beside the
     Telegram-style client): `/dpc/embed?panel=firewall`. Closing it tells the host, which closes the frame. -->
<script lang="ts">
  import { connectionStatus, personalContext, sendCommand } from "$lib/coreService";
  import ContextViewer from "$lib/components/ContextViewer.svelte";
  import InstructionsEditor from "$lib/components/InstructionsEditor.svelte";
  import FirewallEditor from "$lib/components/FirewallEditor.svelte";
  import ProvidersEditor from "$lib/components/ProvidersEditor.svelte";
  import VoiceSettingsEditor from "$lib/components/VoiceSettingsEditor.svelte";
  import BackgroundModelsSettingsEditor from "$lib/components/BackgroundModelsSettingsEditor.svelte";
  import PrivacyLoggingSettingsEditor from "$lib/components/PrivacyLoggingSettingsEditor.svelte";
  import TelegramDiscordSettingsEditor from "$lib/components/TelegramDiscordSettingsEditor.svelte";
  import NetworkSettingsEditor from "$lib/components/NetworkSettingsEditor.svelte";
  import AgentMap from "$lib/components/AgentMap.svelte";
  import MusicPlayer from "$lib/components/music/MusicPlayer.svelte";
  import VideoPlayer from "$lib/components/video/VideoPlayer.svelte";

  const panel = new URLSearchParams(window.location.search).get("panel");
  // Opened once the core answers: an editor asks for its data the moment it opens
  let open = $state(false);
  let minimised = $state(false);
  $effect(() => {
    if ($connectionStatus === "connected" && !closed) open = true;
  });
  let closed = false;

  function close() {
    closed = true;
    open = false;
    window.parent?.postMessage({ type: "dpc-panel-closed", panel }, window.location.origin);
  }

  $effect(() => {
    if ($connectionStatus === "connected" && panel === "context") sendCommand("get_personal_context");
  });
</script>

{#if panel === "context"}
  <ContextViewer bind:open context={$personalContext} on:close={close} />
{:else if panel === "instructions"}
  <InstructionsEditor bind:open on:close={close} />
{:else if panel === "firewall"}
  <FirewallEditor bind:open on:close={close} />
{:else if panel === "providers"}
  <ProvidersEditor bind:open on:close={close} />
{:else if panel === "voice"}
  <VoiceSettingsEditor bind:open on:close={close} />
{:else if panel === "background-models"}
  <BackgroundModelsSettingsEditor bind:open on:close={close} />
{:else if panel === "privacy-logging"}
  <PrivacyLoggingSettingsEditor bind:open on:close={close} />
{:else if panel === "telegram-discord"}
  <TelegramDiscordSettingsEditor bind:open on:close={close} />
{:else if panel === "network"}
  <NetworkSettingsEditor bind:open on:close={close} />
{:else if panel === "agent-map"}
  <AgentMap bind:open />
{:else if panel === "music"}
  <MusicPlayer bind:open bind:minimised />
{:else if panel === "video"}
  <VideoPlayer bind:open />
{/if}

<style>
  /* The editors are modal dialogs; in a frame of their own the dialog is the page */
  :global(html, body) {
    margin: 0;
    height: 100%;
  }
  :global(.modal-overlay) {
    background: transparent !important;
    align-items: stretch !important;
    justify-content: stretch !important;
  }
  :global(.modal-overlay > .modal),
  :global(.modal-overlay > .modal-content) {
    width: 100% !important;
    max-width: none !important;
    height: 100% !important;
    max-height: none !important;
    border-radius: 0 !important;
    box-shadow: none !important;
  }
</style>
