<script lang="ts">
  import { onMount } from 'svelte';
  import { createToastTimerController, type ToastTimerController } from '$lib/utils/toastLifecycle';

  // Props
  export let message: string = '';
  export let type: 'info' | 'warning' | 'error' = 'info';
  export let duration: number = 5000; // Auto-dismiss after 5 seconds (0 = no auto-dismiss)
  export let dismissible: boolean = true;
  export let onDismiss: (() => void) | null = null;
  export let onClick: (() => void) | null = null; // Optional click handler for the toast

  let visible = false;
  let controller: ToastTimerController | null = null;

  onMount(() => {
    controller = createToastTimerController({
      duration,
      onVisibleChange: (nextVisible) => {
        visible = nextVisible;
      },
      onDismiss: () => {
        if (onDismiss) {
          onDismiss();
        }
      },
    });
    controller.start();

    return () => {
      controller?.destroy();
      controller = null;
    };
  });

  function handleDismiss() {
    controller?.dismiss();
  }

  // Map type to icon and color
  const typeConfig = {
    info: { icon: 'ℹ️', color: '#2196F3' },
    warning: { icon: '⚠️', color: '#ff9800' },
    error: { icon: '❌', color: '#f44336' }
  };

  $: config = typeConfig[type];
</script>

<!-- svelte-ignore a11y-click-events-have-key-events -->
<!-- svelte-ignore a11y-no-noninteractive-element-interactions -->
<div
  class="toast"
  class:visible
  class:info={type === 'info'}
  class:warning={type === 'warning'}
  class:error={type === 'error'}
  class:clickable={onClick !== null}
  role="alert"
  aria-live="polite"
  on:click={() => onClick && onClick()}
>
  <div class="toast-content">
    <span class="toast-icon">{config.icon}</span>
    <span class="toast-message">{message}</span>
  </div>

  {#if dismissible}
    <button
      class="toast-dismiss"
      on:click={handleDismiss}
      aria-label="Dismiss notification"
    >
      ✕
    </button>
  {/if}
</div>

<style>
  .toast {
    position: fixed;
    top: 80px;
    right: 20px;
    min-width: 300px;
    max-width: 500px;
    padding: 1rem 1.25rem;
    background: white;
    border-radius: 8px;
    box-shadow: 0 4px 12px rgba(0, 0, 0, 0.15);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 1rem;
    z-index: 10000;
    opacity: 0;
    transform: translateX(400px);
    transition: opacity 0.3s ease, transform 0.3s ease;
    border-left: 4px solid #ccc;
  }

  .toast.visible {
    opacity: 1;
    transform: translateX(0);
  }

  .toast.clickable {
    cursor: pointer;
  }

  .toast.clickable:hover {
    box-shadow: 0 6px 16px rgba(0, 0, 0, 0.2);
  }

  .toast.info {
    border-left-color: #2196F3;
    background: #e3f2fd;
  }

  .toast.warning {
    border-left-color: #ff9800;
    background: #fff3e0;
  }

  .toast.error {
    border-left-color: #f44336;
    background: #ffebee;
  }

  .toast-content {
    display: flex;
    align-items: center;
    gap: 0.75rem;
    flex: 1;
  }

  .toast-icon {
    font-size: 1.25rem;
    flex-shrink: 0;
  }

  .toast-message {
    color: #333;
    font-size: 0.95rem;
    line-height: 1.4;
  }

  .toast-dismiss {
    background: none;
    border: none;
    color: #666;
    font-size: 1.25rem;
    cursor: pointer;
    padding: 0.25rem;
    border-radius: 4px;
    transition: all 0.2s;
    flex-shrink: 0;
    line-height: 1;
  }

  .toast-dismiss:hover {
    background: rgba(0, 0, 0, 0.1);
    color: #333;
  }

  .toast-dismiss:focus {
    outline: 2px solid rgba(0, 0, 0, 0.2);
    outline-offset: 2px;
  }
</style>
