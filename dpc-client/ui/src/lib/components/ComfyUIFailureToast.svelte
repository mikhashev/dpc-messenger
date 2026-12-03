<script lang="ts">
  import Toast from './Toast.svelte';
  import { comfyuiJobFailedQueue, dismissComfyUIJobFailed } from '$lib/services/providers';
  import { formatComfyUIJobFailedMessage } from '$lib/utils/comfyuiJobFailedMessage';

  const visibleToasts = $derived($comfyuiJobFailedQueue.slice(0, 1));
</script>

{#each visibleToasts as item (item.id)}
  <Toast
    type="error"
    duration={10000}
    dismissible={true}
    message={formatComfyUIJobFailedMessage(item.event)}
    onDismiss={() => dismissComfyUIJobFailed(item.id)}
  />
{/each}
