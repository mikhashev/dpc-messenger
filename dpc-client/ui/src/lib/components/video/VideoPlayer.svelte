<!-- VideoPlayer.svelte — the Video Player window, a stub until the player is built. -->
<!--
  The sidebar's VIDEO PLAYER button opens this. It says plainly that the player is not built and
  carries no control that does nothing (THE-SIDEBAR-HAS-NO-VIDEO-PLAYER-BUTTON-UNDER-MUSIC-PLAYER).
  The player itself is the epic DPC-HAS-A-MUSIC-PLAYER-THAT-ALSO-GENERATES-AND-NO-VIDEO-PLAYER-OF-
  THE-SAME-KIND: the Music Player's twin for video, with ComfyUI as its engine for now.
-->

<script lang="ts">
  let { open = $bindable(false) }: { open?: boolean } = $props();

  let dialog = $state<HTMLDivElement | null>(null);

  function close() {
    open = false;
  }

  function onKeydown(e: KeyboardEvent) {
    if (e.key === 'Escape') {
      e.stopPropagation();
      close();
    }
  }

  $effect(() => {
    if (open) dialog?.focus();
  });
</script>

{#if open}
  <div class="overlay" role="presentation" onclick={close}>
    <!-- svelte-ignore a11y_click_events_have_key_events -->
    <div
      class="window"
      role="dialog"
      aria-modal="true"
      aria-labelledby="video-player-title"
      tabindex="-1"
      bind:this={dialog}
      onkeydown={onKeydown}
      onclick={e => e.stopPropagation()}
    >
      <header>
        <h2 id="video-player-title">Video Player</h2>
        <button type="button" class="close" onclick={close} aria-label="Close the Video Player">&times;</button>
      </header>
      <p class="lead">The Video Player is planned.</p>
      <p>
        It is planned as the Music Player's twin for video: a library of your clips that you can play,
        and the same window will make new video, the way the Music Player makes music. ComfyUI is its
        engine for now.
      </p>
      <p class="muted">Nothing here plays or makes video yet.</p>
      <p>
        Your agents can already make images and video through their ComfyUI tools, when you turn
        them on:
        <a
          href="https://github.com/mikhashev/dpc-messenger/blob/main/docs/agent/DPC_AGENT_COMFYUI.md"
          target="_blank"
          rel="noopener noreferrer"
        >how agents work with ComfyUI</a>.
      </p>
    </div>
  </div>
{/if}

<style>
  /* The tutorial link: the webview's default link blue is unreadable on this dark window. */
  .window a {
    color: #58a6ff;
    text-decoration: underline;
  }
  .window a:hover {
    color: #79b8ff;
  }

  .overlay {
    position: fixed;
    inset: 0;
    background: rgba(0, 0, 0, 0.5);
    display: flex;
    align-items: center;
    justify-content: center;
    z-index: 1000;
  }
  .window {
    width: min(480px, calc(100vw - 32px));
    padding: 16px 20px 20px;
    border-radius: 10px;
    background: var(--bg-secondary, #1d2025);
    border: 1px solid var(--border-color, #3a3f47);
    color: var(--text-primary, #e8eaed);
    box-shadow: 0 12px 40px rgba(0, 0, 0, 0.45);
    outline: none;
  }
  header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin-bottom: 8px;
  }
  h2 {
    margin: 0;
    font-size: 18px;
  }
  .close {
    border: none;
    background: none;
    color: inherit;
    font-size: 22px;
    line-height: 1;
    cursor: pointer;
    padding: 2px 6px;
    border-radius: 6px;
  }
  .close:hover {
    background: var(--bg-hover, #2c3036);
  }
  p {
    margin: 8px 0 0;
    line-height: 1.45;
  }
  .lead {
    font-weight: 600;
  }
  .muted {
    color: var(--text-secondary, #a9b0bb);
    font-size: 13px;
  }
</style>
