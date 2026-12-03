export interface ToastTimerOptions {
  duration: number;
  fadeOutMs?: number;
  onVisibleChange: (visible: boolean) => void;
  onDismiss?: (() => void) | null;
}

export interface ToastTimerController {
  start: () => void;
  dismiss: () => void;
  destroy: () => void;
}

/**
 * Manage fade-in, auto-dismiss, fade-out, and idempotent dismiss/destroy
 * lifecycles for `Toast.svelte`.
 */
export function createToastTimerController(options: ToastTimerOptions): ToastTimerController {
  const fadeOutMs = options.fadeOutMs ?? 300;
  let dismissed = false;
  let destroyed = false;
  let showTimeoutId: ReturnType<typeof setTimeout> | null = null;
  let autoTimeoutId: ReturnType<typeof setTimeout> | null = null;
  let dismissTimeoutId: ReturnType<typeof setTimeout> | null = null;

  function clearPendingTimers() {
    if (showTimeoutId) {
      clearTimeout(showTimeoutId);
      showTimeoutId = null;
    }
    if (autoTimeoutId) {
      clearTimeout(autoTimeoutId);
      autoTimeoutId = null;
    }
    if (dismissTimeoutId) {
      clearTimeout(dismissTimeoutId);
      dismissTimeoutId = null;
    }
  }

  function dismiss() {
    if (dismissed || destroyed) {
      return;
    }
    dismissed = true;
    if (showTimeoutId) {
      clearTimeout(showTimeoutId);
      showTimeoutId = null;
    }
    if (autoTimeoutId) {
      clearTimeout(autoTimeoutId);
      autoTimeoutId = null;
    }
    options.onVisibleChange(false);
    dismissTimeoutId = setTimeout(() => {
      dismissTimeoutId = null;
      if (!destroyed && options.onDismiss) {
        options.onDismiss();
      }
    }, fadeOutMs);
  }

  function start() {
    if (destroyed || dismissed) {
      return;
    }
    showTimeoutId = setTimeout(() => {
      showTimeoutId = null;
      if (!dismissed && !destroyed) {
        options.onVisibleChange(true);
      }
    }, 10);

    if (options.duration > 0) {
      autoTimeoutId = setTimeout(() => {
        autoTimeoutId = null;
        dismiss();
      }, options.duration);
    }
  }

  function destroy() {
    destroyed = true;
    clearPendingTimers();
  }

  return { start, dismiss, destroy };
}
