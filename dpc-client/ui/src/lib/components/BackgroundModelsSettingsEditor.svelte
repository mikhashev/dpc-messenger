<!-- BackgroundModelsSettingsEditor.svelte -->
<!-- Edit the node-level background model keys of config.ini: [memory] embedding_device, -->
<!-- [knowledge_graph] gliner_device and backend (A-NODE-HAS-NO-ONE-SWITCH-THAT-KEEPS-ITS- -->
<!-- BACKGROUND-MODELS-OFF-THE-GPU, audit/config_ui_parity_2026-11-27.md). Unlike the voice -->
<!-- form's keys, not all of these are live: each field's hint says when a save takes -->
<!-- effect, as the readers say it (settings.get_background_model_settings). -->
<!-- Also [hf] offline_mode (config-parity card, order 7): three states, because with the -->
<!-- key absent run_service's own cache check decides per start. -->
<!-- Also the [comfyui] keys (Mike, DPC Project #173 and #182): this node's ComfyUI address, -->
<!-- which every comfyui_* tool and the card coordinator use, how often DPC reads its queue for -->
<!-- jobs not queued through DPC, and the idle unload. ComfyUI is a GPU card client like the -->
<!-- background models, and the UI had no ComfyUI settings place before. -->
<!-- Also the install keys install_dir, python and extra_args (ADR-057 D1, slice S1): the -->
<!-- ComfyUI DPC starts itself when an agent needs it and stops after idle. -->

<script lang="ts">
  import { createEventDispatcher } from 'svelte';
  import { sendCommand } from '$lib/coreService';
  import {
    allowedValue,
    COMFYUI_DEFAULT_API_URL,
    EMBEDDING_DEVICES,
    formatWhisperIdleSeconds,
    GLINER_DEVICES,
    KG_BACKENDS,
    parseComfyuiApiUrl,
    parseComfyuiExtraArgs,
    parseComfyuiInstall,
    parseIdleSeconds,
    parseWhisperIdleSeconds,
  } from '$lib/utils/backgroundModels';
  import { hfStateOf } from '$lib/utils/featureKeys';

  export let open: boolean = false;

  const dispatch = createEventDispatcher();

  // The drafts hold one of their select's options; a load normalises whatever the
  // command answered into one (the getters fall back on an unknown stored value,
  // so the answer is one already — this guards the error paths).
  let bmDraft = {
    embedding_device: 'auto',
    gliner_device: 'auto',
    backend: 'sqlite',
    model_child: false,
    whisper_idle_s: '30',
    gliner_idle_s: '30',
    embedding_idle_s: '30',
  };

  // Where the embedding model runs right now: the loaded provider's device, or
  // null before the first use in this backend run (the backend reads it off the
  // loaded provider only — resolving auto would import torch, and the model is
  // lazy). The status line under the select says which of the two it is.
  let embeddingDeviceInUse: string | null = null;

  let loading = false;
  let loadError = '';
  let bmBusy = false;
  let bmError = '';
  let bmSaved = false;

  // [hf] offline_mode (config-parity card, order 7): three states, because with the
  // key absent run_service goes offline by itself exactly when every model it needs
  // is already cached — so "auto" means "remove the key", not "false".
  let hfDraft = 'auto';
  let hfBusy = false;
  let hfError = '';
  let hfSaved = false;

  // [comfyui] api_url, queue_poll_s and idle_unload_s: every one is read at its next use.
  // install_dir, python and extra_args: read the next time DPC starts ComfyUI; empty = never.
  let comfyDraft = {
    api_url: COMFYUI_DEFAULT_API_URL,
    queue_poll_s: '5',
    idle_unload_s: '300',
    install_dir: '',
    python: '',
    extra_args: '',
  };
  let comfyBusy = false;
  let comfyError = '';
  let comfySaved = false;

  // Loads the section each time the editor opens (the only dependency named is
  // `open`, so the statement runs exactly when it flips).
  $: if (open) loadAll();

  async function loadAll() {
    loading = true;
    loadError = '';
    try {
      const bm = await sendCommand('get_background_model_config', {});
      if (bm?.status === 'success') {
        bmDraft = {
          embedding_device: allowedValue(bm.embedding_device, EMBEDDING_DEVICES, 'auto'),
          gliner_device: allowedValue(bm.gliner_device, GLINER_DEVICES, 'auto'),
          backend: allowedValue(bm.backend, KG_BACKENDS, 'sqlite'),
          model_child: Boolean(bm.model_child),
          whisper_idle_s: formatWhisperIdleSeconds(bm.whisper_idle_s, '30'),
          gliner_idle_s: formatWhisperIdleSeconds(bm.gliner_idle_s, '30'),
          embedding_idle_s: formatWhisperIdleSeconds(bm.embedding_idle_s, '30'),
        };
        embeddingDeviceInUse = typeof bm.embedding_device_in_use === 'string'
          ? bm.embedding_device_in_use
          : null;
      } else if (bm?.status === 'error') {
        loadError = bm.message || 'Could not read the background model settings';
      }
      const hf = await sendCommand('get_hf_config', {});
      if (hf?.status === 'success') {
        hfDraft = hfStateOf(hf.offline_mode);
      } else if (hf?.status === 'error' && !loadError) {
        loadError = hf.message || 'Could not read the HuggingFace offline mode';
      }
      const comfy = await sendCommand('get_comfyui_config', {});
      if (comfy?.status === 'success') {
        comfyDraft = {
          api_url: typeof comfy.api_url === 'string' && comfy.api_url ? comfy.api_url : COMFYUI_DEFAULT_API_URL,
          queue_poll_s: formatWhisperIdleSeconds(comfy.queue_poll_s, '5'),
          idle_unload_s: formatWhisperIdleSeconds(comfy.idle_unload_s, '300'),
          install_dir: textOf(comfy.install_dir),
          python: textOf(comfy.python),
          extra_args: textOf(comfy.extra_args),
        };
      } else if (comfy?.status === 'error' && !loadError) {
        loadError = comfy.message || 'Could not read the ComfyUI settings';
      }
      bmSaved = false;
      bmError = '';
      hfSaved = false;
      hfError = '';
      comfySaved = false;
      comfyError = '';
    } catch (error) {
      loadError = `Error: ${error}`;
    } finally {
      loading = false;
    }
  }

  function textOf(value: unknown): string {
    return typeof value === 'string' ? value : '';
  }

  function close() {
    dispatch('close');
  }

  function handleKeydown(event: KeyboardEvent) {
    if (event.key === 'Escape' && !bmBusy) close();
  }

  async function saveBackgroundModels() {
    const parsedIdle = parseWhisperIdleSeconds(bmDraft.whisper_idle_s);
    if (!parsedIdle.ok) {
      bmError = parsedIdle.error;
      bmSaved = false;
      return;
    }
    const parsedGlinerIdle = parseIdleSeconds(bmDraft.gliner_idle_s, 'gliner_idle_s');
    if (!parsedGlinerIdle.ok) {
      bmError = parsedGlinerIdle.error;
      bmSaved = false;
      return;
    }
    const parsedEmbeddingIdle = parseIdleSeconds(bmDraft.embedding_idle_s, 'embedding_idle_s');
    if (!parsedEmbeddingIdle.ok) {
      bmError = parsedEmbeddingIdle.error;
      bmSaved = false;
      return;
    }
    bmBusy = true;
    bmError = '';
    try {
      const r = await sendCommand('save_background_model_config', {
        config: {
          embedding_device: bmDraft.embedding_device,
          gliner_device: bmDraft.gliner_device,
          backend: bmDraft.backend,
          model_child: bmDraft.model_child,
          whisper_idle_s: parsedIdle.value,
          gliner_idle_s: parsedGlinerIdle.value,
          embedding_idle_s: parsedEmbeddingIdle.value,
        },
      });
      if (r?.status === 'success') {
        bmSaved = true;
      } else {
        bmError = r?.message || 'Could not save the background model settings';
        bmSaved = false;
      }
    } catch (error) {
      bmError = `Error: ${error}`;
      bmSaved = false;
    } finally {
      bmBusy = false;
    }
  }

  async function saveComfyui() {
    const parsedUrl = parseComfyuiApiUrl(comfyDraft.api_url);
    if (!parsedUrl.ok) {
      comfyError = parsedUrl.error;
      comfySaved = false;
      return;
    }
    const parsedPoll = parseIdleSeconds(comfyDraft.queue_poll_s, 'queue_poll_s');
    if (!parsedPoll.ok) {
      comfyError = parsedPoll.error;
      comfySaved = false;
      return;
    }
    const parsedIdleUnload = parseIdleSeconds(comfyDraft.idle_unload_s, 'idle_unload_s');
    if (!parsedIdleUnload.ok) {
      comfyError = parsedIdleUnload.error;
      comfySaved = false;
      return;
    }
    const parsedExtraArgs = parseComfyuiExtraArgs(comfyDraft.extra_args);
    if (!parsedExtraArgs.ok) {
      comfyError = parsedExtraArgs.error;
      comfySaved = false;
      return;
    }
    const parsedInstall = parseComfyuiInstall(comfyDraft.install_dir, comfyDraft.python);
    if (!parsedInstall.ok) {
      comfyError = parsedInstall.error;
      comfySaved = false;
      return;
    }
    comfyBusy = true;
    comfyError = '';
    try {
      const r = await sendCommand('save_comfyui_config', {
        config: {
          api_url: parsedUrl.value,
          queue_poll_s: parsedPoll.value,
          idle_unload_s: parsedIdleUnload.value,
          install_dir: parsedInstall.install_dir,
          python: parsedInstall.python,
          extra_args: parsedExtraArgs.value,
        },
      });
      if (r?.status === 'success') {
        comfySaved = true;
        if (typeof r.api_url === 'string') comfyDraft = { ...comfyDraft, api_url: r.api_url };
        for (const key of ['install_dir', 'python', 'extra_args'] as const) {
          if (typeof r[key] === 'string') comfyDraft = { ...comfyDraft, [key]: r[key] };
        }
      } else {
        comfyError = r?.message || 'Could not save the ComfyUI settings';
        comfySaved = false;
      }
    } catch (error) {
      comfyError = `Error: ${error}`;
      comfySaved = false;
    } finally {
      comfyBusy = false;
    }
  }

  async function saveHf() {
    hfBusy = true;
    hfError = '';
    try {
      const r = await sendCommand('save_hf_config', { config: { offline_mode: hfDraft } });
      if (r?.status === 'success') {
        hfSaved = true;
      } else {
        hfError = r?.message || 'Could not save the HuggingFace offline mode';
        hfSaved = false;
      }
    } catch (error) {
      hfError = `Error: ${error}`;
      hfSaved = false;
    } finally {
      hfBusy = false;
    }
  }
</script>

{#if open}
  <!-- svelte-ignore a11y_no_static_element_interactions -->
  <div class="modal-overlay" on:keydown={handleKeydown} role="presentation">
    <div class="modal" role="dialog" aria-labelledby="background-models-title" tabindex="-1">
      <div class="modal-header">
        <h2 id="background-models-title">Background Models</h2>
        <button class="close-btn" on:click={close}>&times;</button>
      </div>

      <div class="modal-body">
        {#if loadError}
          <p class="section-error">{loadError}</p>
        {/if}

        <section class="settings-section">
          <h3>Background models</h3>
          <p class="section-hint">
            Where the background models of this node run, and which store the agent graphs
            use. The embedding device is read once at backend start; the knowledge graph
            keys at each graph open.
          </p>
          {#if bmError}
            <p class="section-error">{bmError}</p>
          {:else if bmSaved}
            <p class="section-saved">Saved.</p>
          {/if}
          <div class="form-row">
            <label for="bm-embedding-device">Embedding device</label>
            <select id="bm-embedding-device" bind:value={bmDraft.embedding_device} disabled={bmBusy}>
              {#each EMBEDDING_DEVICES as device (device)}
                <option value={device}>{device}</option>
              {/each}
            </select>
            {#if embeddingDeviceInUse}
              <span class="field-status">Embedding model runs on: {embeddingDeviceInUse}</span>
            {:else}
              <span class="field-status">Embedding model is not loaded yet; it takes this setting at first use.</span>
            {/if}
            <span class="field-hint">
              The embedding model (indexing, Active Recall) for every agent. auto = cuda, then mps, then cpu; any other value is used as is. One setting for the whole node: a profile's copy no longer decides. Takes effect at the next backend start — the model loads once per run.
            </span>
          </div>
          <div class="form-row">
            <label for="bm-gliner-device">GLiNER entity-extraction device</label>
            <select id="bm-gliner-device" bind:value={bmDraft.gliner_device} disabled={bmBusy}>
              {#each GLINER_DEVICES as device (device)}
                <option value={device}>{device}</option>
              {/each}
            </select>
            <span class="field-hint">
              The GLiNER entity model of the knowledge graphs. auto = an agent's own
              config.json choice, else cuda when a card is seen, else cpu; any other value
              overrides the agents. Takes effect the next time GLiNER loads — at the latest
              after a backend restart.
            </span>
          </div>
          <div class="form-row">
            <label for="bm-backend">Knowledge graph backend</label>
            <select id="bm-backend" bind:value={bmDraft.backend} disabled={bmBusy}>
              {#each KG_BACKENDS as backend (backend)}
                <option value={backend}>{backend}</option>
              {/each}
            </select>
            <span class="field-hint">
              The agent graph store: sqlite is the stable default, grafeo the migration
              target (ADR-024). An agent's own kg_backend override still wins. Takes effect
              the next time a knowledge graph opens.
            </span>
          </div>
          <div class="form-row">
            <label for="bm-model-child">Background models in a separate process (model child)</label>
            <input
              id="bm-model-child"
              type="checkbox"
              bind:checked={bmDraft.model_child}
              disabled={bmBusy}
            />
            <span class="field-hint">
              Runs local Whisper, GLiNER (entity extraction) and bge-m3 (the embedding model of
              memory search and Active Recall) in isolated child processes that exit when idle to
              return memory (ADR-055; off by default). Whisper takes it on its next model load — an
              already-loaded model keeps its current mode until it unloads or the backend restarts;
              GLiNER on its next extraction pass; bge-m3 on its next embedding call.
            </span>
          </div>
          <div class="form-row">
            <label for="bm-whisper-idle-s">Whisper: exit after N s idle (0 = never)</label>
            <input
              id="bm-whisper-idle-s"
              type="text"
              inputmode="decimal"
              bind:value={bmDraft.whisper_idle_s}
              disabled={bmBusy}
              placeholder="30"
            />
            <span class="field-hint">
              Seconds after a transcription before an idle Whisper model child (and its CPU twin,
              unless cpu_idle_unload_s is set) exits; 0 = never. Takes effect immediately for the
              next idle timer scheduled after a transcription finishes — no restart needed.
            </span>
          </div>
          <div class="form-row">
            <label for="bm-gliner-idle-s">GLiNER: exit after N s idle (0 = never)</label>
            <input
              id="bm-gliner-idle-s"
              type="text"
              inputmode="decimal"
              bind:value={bmDraft.gliner_idle_s}
              disabled={bmBusy}
              placeholder="30"
            />
            <span class="field-hint">
              Seconds after the last entity extraction before the idle GLiNER model child on the CPU
              exits; 0 = never. The card child exits when its stint ends, whatever this says. Holds
              from the next idle wait — no restart needed.
            </span>
          </div>
          <div class="form-row">
            <label for="bm-embedding-idle-s">bge-m3: exit after N s idle (0 = never)</label>
            <input
              id="bm-embedding-idle-s"
              type="text"
              inputmode="decimal"
              bind:value={bmDraft.embedding_idle_s}
              disabled={bmBusy}
              placeholder="30"
            />
            <span class="field-hint">
              Seconds after the last embedding call (a memory search, an Active Recall query, an
              index pass) before the idle bge-m3 model child exits; 0 = never. The card child of an
              index pass exits when the pass ends, whatever this says. Holds from the next embedding
              call — no restart needed.
            </span>
          </div>
          <button class="btn-save" on:click={saveBackgroundModels} disabled={bmBusy || loading}>
            {bmBusy ? 'Saving...' : 'Save background models'}
          </button>
        </section>

        <section class="settings-section">
          <h3>ComfyUI</h3>
          <p class="section-hint">
            This node's ComfyUI server. Every comfyui_* tool uses this address when an agent
            names none, and DPC holds the GPU card for ComfyUI's work. Each key is read at its
            next use — no restart needed; the folder, Python and start options at the next time
            DPC starts ComfyUI.
          </p>
          {#if comfyError}
            <p class="section-error">{comfyError}</p>
          {:else if comfySaved}
            <p class="section-saved">Saved.</p>
          {/if}
          <div class="form-row">
            <label for="comfyui-api-url">ComfyUI address</label>
            <input
              id="comfyui-api-url"
              type="text"
              bind:value={comfyDraft.api_url}
              disabled={comfyBusy}
              placeholder={COMFYUI_DEFAULT_API_URL}
            />
            <span class="field-hint">
              config.ini [comfyui] api_url (DPC_COMFYUI_API_URL overrides it). The default is
              {COMFYUI_DEFAULT_API_URL}; set the port your ComfyUI listens on.
            </span>
          </div>
          <div class="form-row">
            <label for="comfyui-queue-poll-s">Read ComfyUI's queue every N s (0 = never)</label>
            <input
              id="comfyui-queue-poll-s"
              type="text"
              inputmode="decimal"
              bind:value={comfyDraft.queue_poll_s}
              disabled={comfyBusy}
              placeholder="5"
            />
            <span class="field-hint">
              Jobs queued straight into ComfyUI (a script, curl, ComfyUI's own page) instead of
              through DPC still load onto the card. While DPC sees any, ComfyUI holds the card in
              DPC's card queue and local models wait for it; the Agent map names them. Only for an
              address on this machine.
            </span>
          </div>
          <div class="form-row">
            <label for="comfyui-idle-unload-s">Unload ComfyUI's models after N s idle (0 = never)</label>
            <input
              id="comfyui-idle-unload-s"
              type="text"
              inputmode="decimal"
              bind:value={comfyDraft.idle_unload_s}
              disabled={comfyBusy}
              placeholder="300"
            />
            <span class="field-hint">
              Seconds after ComfyUI's last job before DPC asks it to unload its models (POST /free)
              and lets go of the card. A ComfyUI that DPC started itself is stopped instead.
            </span>
          </div>
          <div class="form-row">
            <label for="comfyui-install-dir">ComfyUI folder</label>
            <input
              id="comfyui-install-dir"
              type="text"
              bind:value={comfyDraft.install_dir}
              disabled={comfyBusy}
              placeholder="empty = DPC does not start ComfyUI"
            />
            <span class="field-hint">
              The folder that holds ComfyUI's main.py. When an agent needs ComfyUI, DPC starts it
              from this folder with the Python below, and stops it after the idle time above.
              Fill in both this and the Python below, or leave both empty: then DPC does not start
              ComfyUI and uses one that already runs at the address. config.ini [comfyui] install_dir
              (DPC_COMFYUI_INSTALL_DIR overrides it).
            </span>
          </div>
          <div class="form-row">
            <label for="comfyui-python">Python for ComfyUI</label>
            <input
              id="comfyui-python"
              type="text"
              bind:value={comfyDraft.python}
              disabled={comfyBusy}
              placeholder="needed with the ComfyUI folder"
            />
            <span class="field-hint">
              The Python program DPC starts ComfyUI with, usually the one in ComfyUI's own
              environment (venv\Scripts\python.exe on Windows, venv/bin/python elsewhere).
              Needed together with the ComfyUI folder above. config.ini [comfyui] python
              (DPC_COMFYUI_PYTHON overrides it).
            </span>
          </div>
          <div class="form-row">
            <label for="comfyui-extra-args">Extra start options</label>
            <input
              id="comfyui-extra-args"
              type="text"
              bind:value={comfyDraft.extra_args}
              disabled={comfyBusy}
              placeholder="--lowvram"
            />
            <span class="field-hint">
              Options DPC adds to ComfyUI's command line when it starts it, such as --lowvram.
              Not --listen or --port: DPC sets both from the address above. config.ini
              [comfyui] extra_args (DPC_COMFYUI_EXTRA_ARGS overrides it).
            </span>
          </div>
          <button class="btn-save" on:click={saveComfyui} disabled={comfyBusy || loading}>
            {comfyBusy ? 'Saving...' : 'Save ComfyUI'}
          </button>
        </section>

        <section class="settings-section">
          <h3>Hugging Face offline mode</h3>
          <p class="section-hint">
            Read once at process start, before huggingface loads: with it on, transformers,
            sentence-transformers and GLiNER skip the HF Hub HEAD requests and read the cache
            directly. Takes effect after the next backend start; an HF_HUB_OFFLINE variable
            already in the environment wins over this key whatever it says.
          </p>
          {#if hfError}
            <p class="section-error">{hfError}</p>
          {:else if hfSaved}
            <p class="section-saved">Saved.</p>
          {/if}
          <div class="form-row">
            <label for="bm-hf-offline">Offline mode</label>
            <select id="bm-hf-offline" bind:value={hfDraft} disabled={hfBusy || loading}>
              <option value="auto">auto — go offline only when every model this install needs is already cached</option>
              <option value="on">on — always offline, never contact huggingface.co</option>
              <option value="off">off — always online, refresh the caches</option>
            </select>
            <span class="field-hint">
              auto removes the key from config.ini, so the per-start cache check decides; on
              writes true and off writes false. A first install needs offline off or auto
              until the models are downloaded.
            </span>
          </div>
          <button class="btn-save" on:click={saveHf} disabled={hfBusy || loading}>
            {hfBusy ? 'Saving...' : 'Save offline mode'}
          </button>
        </section>
      </div>
    </div>
  </div>
{/if}

<style>
  .modal-overlay {
    position: fixed;
    top: 0;
    left: 0;
    width: 100%;
    height: 100%;
    background: rgba(0, 0, 0, 0.5);
    display: flex;
    align-items: center;
    justify-content: center;
    z-index: 1000;
  }

  .modal {
    background: white;
    border-radius: 8px;
    width: 95%;
    max-width: 640px;
    max-height: 90vh;
    display: flex;
    flex-direction: column;
    box-shadow: 0 4px 20px rgba(0, 0, 0, 0.3);
  }

  .modal-header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    padding: 1rem 1.5rem;
    border-bottom: 1px solid #e0e0e0;
  }

  .modal-header h2 {
    margin: 0;
    font-size: 1.3rem;
    color: #333;
  }

  .close-btn {
    background: none;
    border: none;
    font-size: 2rem;
    cursor: pointer;
    color: #999;
    line-height: 1;
  }

  .close-btn:hover {
    color: #333;
  }

  .modal-body {
    padding: 1rem 1.5rem;
    overflow-y: auto;
  }

  .settings-section {
    padding: 0.75rem 0;
    border-bottom: 1px solid #e0e0e0;
  }

  .settings-section:last-child {
    border-bottom: none;
  }

  .settings-section h3 {
    margin: 0 0 0.25rem 0;
    font-size: 1.05rem;
    color: #333;
  }

  .section-hint {
    margin: 0 0 0.5rem 0;
    color: #666;
    font-size: 0.85rem;
  }

  .field-hint {
    display: block;
    color: #888;
    font-size: 0.8rem;
  }

  .field-status {
    display: block;
    color: #888;
    font-size: 0.8rem;
    font-style: italic;
  }

  .section-error {
    padding: 0.5rem;
    background: #f8d7da;
    color: #721c24;
    border: 1px solid #f5c6cb;
    border-radius: 4px;
    font-size: 0.85rem;
    margin: 0 0 0.5rem 0;
  }

  .section-saved {
    padding: 0.5rem;
    background: #d4edda;
    color: #155724;
    border: 1px solid #c3e6cb;
    border-radius: 4px;
    font-size: 0.85rem;
    margin: 0 0 0.5rem 0;
  }

  .form-row {
    display: grid;
    grid-template-columns: 170px 1fr;
    align-items: center;
    column-gap: 0.75rem;
    row-gap: 0.15rem;
    margin-bottom: 0.75rem;
  }

  .form-row label {
    font-size: 0.9rem;
    font-weight: 500;
    color: #555;
  }

  .form-row select,
  .form-row input[type="text"] {
    grid-column: 2;
    padding: 0.45rem;
    border: 1px solid #ddd;
    border-radius: 4px;
    font-size: 0.95rem;
  }

  .form-row input[type="checkbox"] {
    grid-column: 2;
    justify-self: start;
    width: 1.1rem;
    height: 1.1rem;
    cursor: pointer;
  }

  .form-row select:focus,
  .form-row input[type="text"]:focus {
    outline: none;
    border-color: #1976d2;
    box-shadow: 0 0 0 3px rgba(25, 118, 210, 0.1);
  }

  .form-row .field-hint,
  .form-row .field-status {
    grid-column: 2;
    margin-bottom: 0.25rem;
  }

  .btn-save {
    padding: 0.5rem 1rem;
    background: #1976d2;
    color: white;
    border: none;
    border-radius: 4px;
    font-size: 0.9rem;
    cursor: pointer;
    transition: background 0.2s;
  }

  .btn-save:hover:not(:disabled) {
    background: #1258a0;
  }

  .btn-save:disabled {
    opacity: 0.6;
    cursor: not-allowed;
  }

  @media (max-width: 560px) {
    .form-row {
      grid-template-columns: 1fr;
    }

    .form-row select,
    .form-row input[type="text"],
    .form-row input[type="checkbox"],
    .form-row .field-hint,
    .form-row .field-status {
      grid-column: 1;
    }
  }
</style>
