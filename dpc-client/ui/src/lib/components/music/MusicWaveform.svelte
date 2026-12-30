<!-- MusicWaveform.svelte — the waveform view of a track: bars, time ruler, playhead, comment markers, zoom, spectrogram. -->
<!--
  Replaces the plain position slider on the Now playing card and in the A/B review. The core
  decodes the audio (ffmpeg) and sends `[min, max]` peaks (services/musicPeaks.ts); this draws
  them on a canvas: the bars once into two offscreen layers (unplayed grey, played colour), then
  every frame only composites the played part, the comment markers, the playhead and the hover
  line. Click seeks (`onseek`: the caller's own safe seek), a drag selects a region and opens the
  comment form on release (`onregion`); Region (R) arms a click to make a short region at that point.

  Zoom (utils/musicWaveform.ts `View`): +/−/Fit, Ctrl or ⌘ + wheel or a trackpad pinch at the
  pointer, Shift + wheel or a sideways swipe scrolls, and the overview strip under the ruler shows
  the whole track with the visible part boxed (click or drag it to move there). Zoomed in, the
  bars come from the core's 5 ms peaks of the visible window; the playhead turns the page while
  it plays. Spectrogram (S) shows the core's grid (music/spectrogram.py) under the waveform, on
  the same time axis and zoom; red marks over it are columns with clipped samples (abs >= 0.999).

  Follow (zoomed, off by default): instead of turning the page, the window slides with the
  playhead, which stays at the centre while the bars and the spectrogram scroll under it. `position`
  arrives every 15-250 ms, so a requestAnimationFrame loop runs the playhead on between updates
  (`playheadAt`). The bars are built once into layers twice as wide as the view, and a
  frame only moves the source rectangle of one drawImage; the layers and the fine peaks / spectrogram
  windows are asked again only when the view has used up a quarter of its margin.

  Loop (L, when the parent passes `onloop`): the selection plays in a loop (the parent hands it to
  services/music.ts and passes it back as `loop`). A wrap is a seek the person did not make: it is not a
  jump, so it neither resumes a Follow the person paused by scrolling nor counts as scrolling away; the
  page turns back to the start when the wrap lands off the page, and Follow keeps the loop's middle at
  the centre while the loop fits in the view (utils/musicLoop.ts).

  The red "N clipped samples" note is a button: each press seeks to the next clipped place after the
  playhead (wrapping to the first), from the clipped columns in hand: the spectrogram window, and
  for places outside it the whole-track grid (asked once, at most 4000 columns). It lands at the
  start of the column (or run of columns) holding the clip: 20 ms columns, wider where the core
  pooled them. Zoomed, the view moves there; not zoomed, it zooms to CLIP_VIEW_S around the place.

  A real range input stays in the DOM, visually hidden while the waveform shows: arrows, Home/End
  and screen readers keep working through it. While the peaks load a skeleton shows; when they
  cannot be made the old slider and marker strip come back with the reason.
-->

<script lang="ts">
  import { onMount, untrack } from 'svelte';
  import { formatTime } from '$lib/utils/musicPlayer';
  import { commentTimeLabel, type MusicComment } from '$lib/utils/musicComments';
  import {
    barCount,
    barRect,
    chooseTicks,
    clampView,
    clickRegionS,
    dragMinRegionS,
    dragToRegion,
    followPlayhead,
    formatTimeFine,
    fullView,
    hitMarker,
    holdBack,
    layerNeedsRebuild,
    mergeBars,
    isZoomed,
    minSpan,
    needsFinerPeaks,
    normalizeRegion,
    outsideDraft,
    panView,
    peaksForView,
    peakWindowFor,
    playheadAt,
    resamplePeaks,
    rulerNeedsRedraw,
    seekTarget,
    slideView,
    tickTimesIn,
    xToTime,
    viewOfRange,
    viewTimeToX,
    viewXToTime,
    zoomView,
    DRAG_THRESHOLD_PX,
    WHEEL_ZOOM_STEP,
    ZOOM_STEP,
    type View,
  } from '$lib/utils/musicWaveform';
  import {
    clipJumpFrom,
    clipPlaceList,
    clippingNote,
    coversWholeTrack,
    freqTicks,
    nextClipPlace,
    paletteLut,
    spectrogramCols,
    spectrogramRgba,
    type SpectrogramWindow,
  } from '$lib/utils/musicSpectrogram';
  import { isLoopWrapStep, loopHoldTolerance, loopedPlayhead, slideFocus, type LoopRange } from '$lib/utils/musicLoop';
  import { loadPeaks, loadPeakWindow, loadSpectrogram, type PeakWindow, type TrackPeaks } from '$lib/services/musicPeaks';
  import CommentMarkers from './CommentMarkers.svelte';

  // Expand (Mike, 2026-12-11: "to see more"): a taller waveform and spectrogram, remembered.
  const TALL_KEY = 'dpc.music.waveformTall';
  let tall = $state(typeof localStorage !== 'undefined' && localStorage.getItem(TALL_KEY) === '1');
  function toggleTall() {
    tall = !tall;
    try { localStorage.setItem(TALL_KEY, tall ? '1' : '0'); } catch { /* storage closed: session only */ }
  }
  // Follow (Mike, 2026-12-11: "track window"): the zoomed window slides with the playhead. One label.
  const FOLLOW_LABEL = 'Follow';
  const FOLLOW_KEY = 'dpc.music.waveformFollow';
  let slideOn = $state(typeof localStorage !== 'undefined' && localStorage.getItem(FOLLOW_KEY) === '1');
  function toggleSlide() {
    slideOn = !slideOn;
    slidePaused = false;
    try { localStorage.setItem(FOLLOW_KEY, slideOn ? '1' : '0'); } catch { /* storage closed: session only */ }
  }
  let HEIGHT = $derived(tall ? 160 : 72);
  const SPEC_GAP = 4;
  let SPEC_HEIGHT = $derived(tall ? 288 : 96);
  const RULER_HEIGHT = 18;
  const OVERVIEW_HEIGHT = 16;
  const BAR_PX = 2;
  const GAP_PX = 1;
  const DEFAULT_REGION_S = 4;
  const FETCH_DELAY_MS = 120;
  // A sliding view asks for finer peaks and spectrogram columns once less than this much of a view
  // is left beyond its edge (the window asked for holds one view on each side).
  const SLIDE_ASK_MARGIN = 0.75;
  // The bars layers of a slide reach this many views beyond each side of the view.
  const SLIDE_LAYER_MARGIN = 0.5;
  const OVERVIEW_EVERY_MS = 100;
  // A jump to a clipped place from the whole-track view zooms to this many seconds around it.
  const CLIP_VIEW_S = 4;
  // The whole-track grid asked for the clipped places outside the zoomed window.
  const CLIP_MAP_COLS = 4000;

  let {
    trackId = null,
    comments = [],
    position = 0,
    duration = 0,
    seekable = true,
    ariaLabel = 'Position in the track',
    draft = null,
    regionSignal = 0,
    spectrogramSignal = 0,
    playing = false,
    loop = null,
    onseek,
    onregion,
    ondraftaway,
    onloop,
  }: {
    trackId?: string | null;
    comments?: MusicComment[];
    position?: number;
    duration?: number;
    /** False while nothing is loaded to seek (clicks then do nothing; regions still work). */
    seekable?: boolean;
    ariaLabel?: string;
    /** A region chosen but not saved yet (the comment form is open on it). */
    draft?: { start: number; end: number } | null;
    /** Bumped by the parent (the R key outside this view) to toggle the region mode. */
    regionSignal?: number;
    /** Bumped by the parent (the S key outside this view) to toggle the spectrogram. */
    spectrogramSignal?: number;
    /** The audio is playing: Follow runs the playhead on between the position updates. */
    playing?: boolean;
    /** The selection playing in a loop, or null (Loop is off). */
    loop?: LoopRange | null;
    onseek: (seconds: number) => void;
    onregion: (start: number, end: number) => void;
    /** A click landed outside the draft region: the caller may let the draft go. */
    ondraftaway?: () => void;
    /** Loop on / off (the button and L); without it there is no Loop button. */
    onloop?: () => void;
  } = $props();

  let status = $state<'empty' | 'loading' | 'ready' | 'failed'>('empty');
  let reason = $state('');
  let data = $state<TrackPeaks | null>(null);

  $effect(() => {
    const id = trackId;
    data = null;
    reason = '';
    fine = null;
    specWin = null;
    clipMap = null;
    lastClipJump = null;
    specStatus = 'idle';
    viewState = null;
    slideStart = null;
    slidePaused = false;
    follow = true;
    if (!id) {
      status = 'empty';
      return;
    }
    status = 'loading';
    let live = true;
    loadPeaks(id).then(
      r => {
        if (!live) return;
        data = r;
        status = 'ready';
      },
      (e: unknown) => {
        if (!live) return;
        reason = e instanceof Error ? e.message : String(e);
        status = 'failed';
      },
    );
    return () => {
      live = false;
    };
  });

  // No track: nothing to seek in or select, whatever duration the parent still passes.
  let total = $derived(status === 'empty' ? 0 : duration > 0 ? duration : (data?.duration ?? 0));
  let showWave = $derived(status !== 'failed');

  // -- the range input: the accessible and the fallback control --------------------

  let scrub = $state<number | null>(null);
  function onScrub(e: Event) {
    scrub = parseFloat((e.currentTarget as HTMLInputElement).value);
  }
  function onSeekCommit(e: Event) {
    const v = parseFloat((e.currentTarget as HTMLInputElement).value);
    scrub = null;
    slidePaused = false;
    if (Number.isFinite(v)) onseek(v);
  }

  // -- zoom ------------------------------------------------------------------------

  let width = $state(0);
  // The seconds the canvas shows: null is the whole track (it follows a refined duration); a
  // zoomed view is kept inside the track as the duration or the width change.
  let viewState = $state<View | null>(null);
  // The view the person set (and the one the layers and the fetches follow); while Follow slides,
  // `slideStart` moves the live view along it every frame without touching them.
  let committedView = $derived(viewState && total > 0 ? clampView(viewState, total, width) : fullView(total));
  let slideStart = $state<number | null>(null);
  let view = $derived(slideStart != null ? { start: slideStart, span: committedView.span } : committedView);
  let zoomed = $derived(isZoomed(view, total));
  let canZoomIn = $derived(total > 0 && width > 0 && view.span > minSpan(total, width) + 1e-9);
  // Whether the view turns its page with the playhead: false after the person scrolls it away.
  let follow = true;
  // The person scrolled the view away: Follow stops sliding until a seek or the playhead returns.
  let slidePaused = $state(false);
  let slideRunning = false;

  function setView(next: View, byHand = false) {
    if (byHand) slidePaused = true;
    slideStart = null;
    viewState = isZoomed(next, total) ? next : null;
    const at = headTime();
    follow = at >= next.start && at <= next.start + next.span;
  }

  // Where the playhead is drawn: while Follow slides, the extrapolated time between two updates.
  function headTime(): number {
    return scrub ?? (slideRunning && slideAt != null ? slideAt : position);
  }

  function anchorTime(): number {
    const at = headTime();
    if (at >= view.start && at <= view.start + view.span) return at;
    return view.start + view.span / 2;
  }

  function zoomBy(factor: number, anchor = anchorTime()) {
    if (!(total > 0)) return;
    setView(zoomView(view, factor, anchor, total, width));
  }

  function fit() {
    if (!(total > 0)) return;
    viewState = null;
    slideStart = null;
    slidePaused = false;
    follow = true;
  }

  function zoomToDraft() {
    if (!draft || !(total > 0)) return;
    setView(viewOfRange(draft.start, draft.end, total, width), true);
  }

  // The playhead turns the page while it plays; a jump (a seek) brings the view back to it.
  // While Follow slides the view there is no page to turn.
  let lastAt = 0;
  let wasOutside = false;
  $effect(() => {
    const at = scrub ?? position;
    untrack(() => {
      // A wrap of the loop is not the person's jump (see the header).
      const jumped = Math.abs(at - lastAt) > 1.5 && !isLoopWrapStep(lastAt, at, loop);
      lastAt = at;
      if (!isZoomed(view, total)) return;
      const inside = at >= view.start && at <= view.start + view.span;
      if (jumped) slidePaused = false;
      if (!inside) wasOutside = true;
      else if (wasOutside) {
        wasOutside = false;
        slidePaused = false;
      }
      if (slideRunning) return;
      if (inside || jumped) follow = true;
      if (!follow || inside) return;
      const next = followPlayhead(view, at, total, width);
      if (next.start !== view.start) viewState = next;
    });
  });

  // -- finer peaks for a zoomed view -----------------------------------------------

  let fine = $state<(PeakWindow & { span: number }) | null>(null);
  let fineTimer: ReturnType<typeof setTimeout> | null = null;
  let fineAsk = 0;
  let fineShown = 0;

  // Asks the core for finer peaks when the view needs them. Sliding, it is called every frame: it
  // asks only when the window in hand is nearly used up, and never re-arms a request in flight.
  function askFine() {
    const id = trackId;
    const v = view;
    const d = data;
    const keep = slideRunning && fineTimer != null;
    if (fineTimer && !keep) clearTimeout(fineTimer);
    if (!keep) fineTimer = null;
    if (!id || !d || !(total > 0) || !isZoomed(v, total)) return;
    const bars = barCount(width, BAR_PX, GAP_PX);
    if (!needsFinerPeaks(d.peaks.length, d.duration, v, bars)) return;
    const want = peakWindowFor(v, total, fine ? { from: fine.from, to: fine.to, span: fine.span } : null, slideRunning ? SLIDE_ASK_MARGIN : 0);
    if (!want || keep) return;
    const n = Math.max(50, Math.min(8000, Math.round((bars * (want.to - want.from)) / v.span)));
    const ask = ++fineAsk;
    fineTimer = setTimeout(() => {
      fineTimer = null;
      loadPeakWindow(id, want.from, want.to, n).then(
        r => {
          // A newer answer than the one shown is kept even when the view moved on meanwhile.
          if (ask > fineShown && id === trackId) {
            fineShown = ask;
            fine = { ...r, span: v.span };
          }
        },
        () => {}, // the whole-track peaks stay drawn; the next scroll asks again
      );
    }, FETCH_DELAY_MS);
  }

  $effect(() => {
    void trackId;
    void committedView;
    void width;
    void data;
    untrack(askFine);
  });

  // -- spectrogram -----------------------------------------------------------------

  let spec = $state(false);
  let specStatus = $state<'idle' | 'loading' | 'ready' | 'failed'>('idle');
  let specReason = $state('');
  let specWin = $state<(SpectrogramWindow & { span: number }) | null>(null);
  let specTimer: ReturnType<typeof setTimeout> | null = null;
  let specAsk = 0;
  let specShown = 0;
  let specLayer: HTMLCanvasElement | null = null;
  let clipLayer: HTMLCanvasElement | null = null;
  let lut: Uint8ClampedArray | null = null;
  let specBlock = $derived(spec && showWave && status !== 'empty' ? SPEC_GAP + SPEC_HEIGHT : 0);
  let stageHeight = $derived(HEIGHT + specBlock);
  let clipNote = $derived(spec && specWin ? clippingNote(specWin.clippedSamples) : '');
  // The whole-track clipped columns, for the places outside a zoomed window (see the header).
  let clipMap = $state<SpectrogramWindow | null>(null);
  let lastClipJump: number | null = null;
  let clipBusy = $state(false);

  $effect(() => {
    const s = specWin;
    if (s && coversWholeTrack(s, total)) untrack(() => (clipMap = s));
  });

  async function jumpToClip() {
    const id = trackId;
    if (!id || !(total > 0) || clipBusy) return;
    if (!clipMap && !(specWin && coversWholeTrack(specWin, total))) {
      clipBusy = true;
      try {
        const m = await loadSpectrogram(id, 0, total, CLIP_MAP_COLS);
        if (id === trackId) clipMap = m;
      } catch {
        // the window in hand still answers for its own seconds
      } finally {
        clipBusy = false;
      }
      if (id !== trackId) return;
    }
    const places = clipPlaceList(specWin, clipMap);
    const at = nextClipPlace(places, clipJumpFrom(headTime(), lastClipJump));
    if (at == null) return;
    lastClipJump = at;
    if (zoomed) {
      if (at < view.start || at > view.start + view.span) setView(clampView({ start: at - view.span / 2, span: view.span }, total, width));
    } else {
      setView(clampView({ start: at - CLIP_VIEW_S / 4, span: Math.max(CLIP_VIEW_S, minSpan(total, width)) }, total, width));
    }
    slidePaused = false;
    onseek(at);
  }

  function toggleSpectrogram() {
    if (!(total > 0) && !spec) return;
    spec = !spec;
  }

  let lastSpecSignal = untrack(() => spectrogramSignal);
  $effect(() => {
    const n = spectrogramSignal;
    if (n !== lastSpecSignal) {
      lastSpecSignal = n;
      untrack(toggleSpectrogram);
    }
  });

  function askSpec() {
    const id = trackId;
    const on = spec;
    const v = view;
    const w = width;
    const keep = slideRunning && specTimer != null;
    if (specTimer && !keep) clearTimeout(specTimer);
    if (!keep) specTimer = null;
    if (!on || !id || status !== 'ready' || !(total > 0) || !(v.span > 0) || !(w > 0)) return;
    const want = peakWindowFor(v, total, specWin ? { from: specWin.from, to: specWin.to, span: specWin.span } : null, slideRunning ? SLIDE_ASK_MARGIN : 0);
    if (!want || keep) return;
    const cols = spectrogramCols(want.from, want.to, w / v.span);
    const ask = ++specAsk;
    if (!specWin) specStatus = 'loading';
    specTimer = setTimeout(() => {
      specTimer = null;
      loadSpectrogram(id, want.from, want.to, cols).then(
        r => {
          if (ask <= specShown || id !== trackId) return;
          specShown = ask;
          specWin = { ...r, span: v.span };
          specStatus = 'ready';
        },
        (e: unknown) => {
          if (ask !== specAsk || id !== trackId) return;
          specReason = e instanceof Error ? e.message : String(e);
          if (!specWin) specStatus = 'failed';
        },
      );
    }, specWin ? FETCH_DELAY_MS : 0);
  }

  $effect(() => {
    void trackId;
    void spec;
    void committedView;
    void width;
    void status;
    untrack(askSpec);
  });

  // The grid as an image, once per answer: a canvas `cols` wide and `rows` tall, drawn stretched
  // over its own seconds, so it stays on the waveform's time axis at any zoom.
  $effect(() => {
    const s = specWin;
    untrack(() => {
      specLayer = clipLayer = null;
      if (!s || s.cols <= 0 || s.rows <= 0) {
        schedule();
        return;
      }
      lut ??= paletteLut();
      const layer = document.createElement('canvas');
      layer.width = s.cols;
      layer.height = s.rows;
      const g = layer.getContext('2d');
      if (g) {
        const img = g.createImageData(s.cols, s.rows);
        img.data.set(spectrogramRgba(s.grid, s.cols, s.rows, lut));
        g.putImageData(img, 0, 0);
        specLayer = layer;
      }
      if (s.clip.some(c => c > 0)) {
        const marks = document.createElement('canvas');
        marks.width = s.cols;
        marks.height = 1;
        const mg = marks.getContext('2d');
        if (mg) {
          const img = mg.createImageData(s.cols, 1);
          for (let i = 0; i < s.cols; i++) {
            if (s.clip[i] > 0) img.data.set([255, 64, 64, 255], i * 4);
          }
          mg.putImageData(img, 0, 0);
          clipLayer = marks;
        }
      }
      schedule();
    });
  });

  // -- canvas ----------------------------------------------------------------------

  let wrap = $state<HTMLDivElement | null>(null);
  let stage = $state<HTMLDivElement | null>(null);
  let canvas = $state<HTMLCanvasElement | null>(null);
  let rulerCanvas = $state<HTMLCanvasElement | null>(null);
  let overviewCanvas = $state<HTMLCanvasElement | null>(null);
  let dpr = 1;
  let layerGrey: HTMLCanvasElement | null = null;
  let layerPlayed: HTMLCanvasElement | null = null;
  let colors = { unplayed: '#4a505a', played: '#58a6ff', head: '#e8eaed', point: '#e3b341', region: 'rgba(88,166,255,0.22)', regionEdge: 'rgba(88,166,255,0.8)', text: '#a9b0bb', tick: '#4a505a' };
  let colorsVersion = $state(0);

  function readColors() {
    if (!wrap) return;
    const cs = getComputedStyle(wrap);
    const get = (name: string, fallback: string) => cs.getPropertyValue(name).trim() || fallback;
    colors = {
      unplayed: get('--wf-unplayed', colors.unplayed),
      played: get('--wf-played', colors.played),
      head: get('--wf-head', colors.head),
      point: get('--wf-point', colors.point),
      region: get('--wf-region', colors.region),
      regionEdge: get('--wf-region-edge', colors.regionEdge),
      text: get('--wf-text', colors.text),
      tick: get('--wf-tick', colors.tick),
    };
    colorsVersion += 1;
  }

  // Follow: the layers hold the view plus SLIDE_LAYER_MARGIN of it on each side, and a frame draws
  // the part of them that the live view shows (`layerBuiltStart` is the view start they were built at).
  let layerWide = false;
  let layerBuiltStart = 0;
  let layerBuiltSpan = 0;
  let layerLeftPx = 0;

  function makeLayer(color: string, bars: ReturnType<typeof resamplePeaks>, stepPx: number, cssWidth: number): HTMLCanvasElement {
    const layer = document.createElement('canvas');
    layer.width = Math.max(1, Math.round(cssWidth * dpr));
    layer.height = Math.max(1, Math.round(HEIGHT * dpr));
    const g = layer.getContext('2d');
    if (!g) return layer;
    g.scale(dpr, dpr);
    g.fillStyle = color;
    for (let i = 0; i < bars.length; i++) {
      const r = barRect(bars[i], HEIGHT);
      g.fillRect(i * stepPx, r.y, BAR_PX, r.h);
    }
    return layer;
  }

  /** Static layers: the bars of the view, drawn once per size, colour, data or view change. */
  function rebuildLayers() {
    layerGrey = layerPlayed = null;
    overviewBars = [];
    if (!canvas || !data || width <= 0) return;
    dpr = Math.max(1, window.devicePixelRatio || 1);
    canvas.width = Math.round(width * dpr);
    canvas.height = Math.round(stageHeight * dpr);
    const n = barCount(width, BAR_PX, GAP_PX);
    let bars;
    let step;
    let cssWidth = width;
    layerWide = false;
    if (!zoomed) {
      bars = resamplePeaks(data.peaks, n);
      // Spread the bars over the full width so the last one ends at the right edge.
      step = bars.length > 1 ? (width - BAR_PX) / (bars.length - 1) : BAR_PX + GAP_PX;
    } else {
      // Zoomed: each bar covers its own slice of time, from the finer window when it covers the view.
      step = width / n;
      if (slideOn) {
        // Wide layers for Follow: bar-aligned margins, the finer bars wherever the window covers them.
        const k = Math.ceil(n * SLIDE_LAYER_MARGIN);
        const all = n + 2 * k;
        const strip = { start: view.start - (k * view.span) / n, span: (view.span * all) / n };
        const coarse = peaksForView(data.peaks, 0, data.duration, strip, all);
        bars = fine && fine.peaks.length > 0
          ? mergeBars(coarse, peaksForView(fine.peaks, fine.from, fine.to, strip, all), strip, fine.from, fine.to)
          : coarse;
        cssWidth = all * step;
        layerWide = true;
        layerBuiltStart = view.start;
        layerBuiltSpan = view.span;
        layerLeftPx = k * step;
      } else {
        const end = view.start + view.span;
        const useFine = fine && fine.peaks.length > 0 && fine.from <= view.start + 1e-6 && fine.to >= Math.min(total, end) - 1e-6;
        bars = useFine ? peaksForView(fine!.peaks, fine!.from, fine!.to, view, n) : peaksForView(data.peaks, 0, data.duration, view, n);
      }
    }
    layerGrey = makeLayer(colors.unplayed, bars, step, cssWidth);
    layerPlayed = makeLayer(colors.played, bars, step, cssWidth);
  }

  /** The canvas's context, cleared, in CSS pixels. Setting a canvas's size makes a new surface even
   *  when the size is the same, so it is set only when it changes. */
  function clearedContext(c: HTMLCanvasElement, cssHeight: number): CanvasRenderingContext2D | null {
    dpr = Math.max(1, window.devicePixelRatio || 1);
    const w = Math.round(width * dpr);
    const h = Math.round(cssHeight * dpr);
    if (c.width !== w) c.width = w;
    if (c.height !== h) c.height = h;
    const g = c.getContext('2d');
    if (!g) return null;
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    g.clearRect(0, 0, width + 1, cssHeight + 1);
    return g;
  }

  function drawRuler() {
    const c = rulerCanvas;
    if (!c || width <= 0) return;
    const g = clearedContext(c, RULER_HEIGHT); // a stale ruler goes even when nothing replaces it
    if (!g || !(total > 0) || !(view.span > 0)) return;
    const plan = chooseTicks(view.span, width, 64, zoomed);
    g.strokeStyle = colors.tick;
    g.fillStyle = colors.text;
    g.font = '10px system-ui, sans-serif';
    g.textBaseline = 'top';
    g.lineWidth = 1;
    for (const t of tickTimesIn(view.start, view.start + view.span, plan)) {
      const x = Math.min(width - 0.5, Math.max(0.5, Math.round(viewTimeToX(t.t, view, width)) + 0.5));
      g.beginPath();
      g.moveTo(x, 0);
      g.lineTo(x, t.labelled ? 6 : 3);
      g.stroke();
      if (t.labelled) {
        const label = plan.label < 1 ? formatTimeFine(t.t) : formatTime(t.t);
        const w = g.measureText(label).width;
        const lx = Math.min(width - w, Math.max(0, x - w / 2));
        g.fillText(label, lx, 7);
      }
    }
  }

  // The overview strip (zoomed only): the whole track, the visible part boxed, the playhead.
  let overviewBars: ReturnType<typeof resamplePeaks> = [];
  function drawOverview() {
    const c = overviewCanvas;
    if (!c || width <= 0 || !zoomed || !data) return;
    const g = clearedContext(c, OVERVIEW_HEIGHT);
    if (!g) return;
    const n = Math.max(1, Math.floor(width / 2));
    if (overviewBars.length !== n) overviewBars = resamplePeaks(data.peaks, n);
    g.fillStyle = colors.unplayed;
    g.globalAlpha = 0.7;
    for (let i = 0; i < overviewBars.length; i++) {
      const r = barRect(overviewBars[i], OVERVIEW_HEIGHT);
      g.fillRect((i * width) / n, r.y, 1, r.h);
    }
    g.globalAlpha = 1;
    const x0 = viewTimeToX(view.start, { start: 0, span: total }, width);
    const x1 = viewTimeToX(view.start + view.span, { start: 0, span: total }, width);
    g.fillStyle = colors.region;
    g.fillRect(x0, 0, Math.max(3, x1 - x0), OVERVIEW_HEIGHT);
    g.strokeStyle = colors.regionEdge;
    g.lineWidth = 1;
    g.strokeRect(Math.round(x0) + 0.5, 0.5, Math.max(3, Math.round(x1 - x0) - 1), OVERVIEW_HEIGHT - 1);
    g.fillStyle = colors.head;
    g.fillRect(viewTimeToX(headTime(), { start: 0, span: total }, width) - 0.5, 0, 1, OVERVIEW_HEIGHT);
  }

  let hoverX = $state<number | null>(null);
  let dragFrom = $state<number | null>(null);
  let dragTo = $state<number | null>(null);
  let regionMode = $state(false);

  function drawSpectrogram(g: CanvasRenderingContext2D) {
    const top = HEIGHT + SPEC_GAP;
    g.fillStyle = '#000004';
    g.fillRect(0, top, width, SPEC_HEIGHT);
    const s = specWin;
    if (s && specLayer) {
      const x0 = viewTimeToX(s.from, view, width);
      const x1 = viewTimeToX(s.to, view, width);
      g.drawImage(specLayer, 0, 0, s.cols, s.rows, x0, top, x1 - x0, SPEC_HEIGHT);
      if (clipLayer) {
        g.imageSmoothingEnabled = false;
        g.drawImage(clipLayer, 0, 0, s.cols, 1, x0, top, x1 - x0, 3);
        g.imageSmoothingEnabled = true;
      }
      g.fillStyle = 'rgba(255,255,255,0.55)';
      g.font = '9px system-ui, sans-serif';
      g.textBaseline = 'middle';
      for (const t of freqTicks(s.maxHz, SPEC_HEIGHT)) {
        g.fillRect(0, top + t.y, 4, 1);
        g.fillText(t.label, 6, top + t.y);
      }
    }
  }

  function drawFrame() {
    raf = 0;
    const c = canvas;
    const g = c?.getContext('2d');
    if (!c || !g || width <= 0) return;
    dpr = Math.max(1, window.devicePixelRatio || 1);
    g.setTransform(1, 0, 0, 1, 0, 0);
    g.clearRect(0, 0, c.width, c.height);
    if (status === 'empty') {
      // A calm, static centre line: nothing is loaded, nothing is animated.
      g.fillStyle = colors.unplayed;
      g.globalAlpha = 0.45;
      g.fillRect(0, Math.round(c.height / 2) - 1, c.width, Math.max(1, Math.round(dpr)));
      g.globalAlpha = 1;
      return;
    }
    if (!layerGrey || !layerPlayed) return;
    // Not sliding: the layers are the view, drawn as they are. Sliding: the live view's part of them.
    let sx = 0;
    if (layerWide && layerBuiltSpan === view.span) {
      sx = Math.round(((view.start - layerBuiltStart) * (width / view.span) + layerLeftPx) * dpr);
      sx = Math.max(0, Math.min(layerGrey.width - c.width, sx));
    }
    const lw = Math.min(c.width, layerGrey.width);
    g.drawImage(layerGrey, sx, 0, lw, layerGrey.height, 0, 0, lw, layerGrey.height);
    const at = headTime();
    const px = viewTimeToX(at, view, width);
    const pw = Math.round(Math.max(0, Math.min(width, px)) * dpr);
    if (pw > 0) g.drawImage(layerPlayed, sx, 0, pw, layerPlayed.height, 0, 0, pw, layerPlayed.height);
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    if (specBlock) drawSpectrogram(g);
    const H = stageHeight;
    const tx = (t: number) => viewTimeToX(t, view, width);

    const band = (a: number, b: number, edge: boolean) => {
      const x0 = tx(a);
      const x1 = tx(b);
      if (x1 < 0 || x0 > width) return;
      const l = Math.max(-2, x0);
      const r = Math.min(width + 2, x1);
      g.fillStyle = colors.region;
      g.fillRect(l, 0, Math.max(2, r - l), H);
      if (edge) {
        g.fillStyle = colors.regionEdge;
        if (x0 >= 0) g.fillRect(x0, 0, 1, H);
        if (x1 <= width) g.fillRect(Math.max(x0, x1 - 1), 0, 1, H);
      }
    };
    for (const m of comments) if (m.t_end != null) band(m.t_start, m.t_end, false);
    if (draft) band(draft.start, draft.end, true);
    if (dragFrom != null && dragTo != null) {
      const r = normalizeRegion(xToT(dragFrom), xToT(dragTo), total, 0);
      if (r) band(r.start, r.end, true);
    }
    for (const m of comments) {
      if (m.t_end != null) continue;
      const mx = tx(m.t_start);
      if (mx < -4 || mx > width + 4) continue;
      const x = Math.round(mx) + 0.5;
      g.fillStyle = colors.point;
      g.fillRect(x - 0.5, 0, 1, H);
      g.beginPath();
      g.arc(x, 4, 3.5, 0, Math.PI * 2);
      g.fill();
    }
    if (hoverX != null && dragFrom == null) {
      g.fillStyle = colors.text;
      g.globalAlpha = 0.5;
      g.fillRect(Math.round(hoverX), 0, 1, H);
      g.globalAlpha = 1;
    }
    if (px >= -1 && px <= width + 1) {
      g.fillStyle = colors.head;
      g.fillRect(Math.min(width - 2, Math.max(0, px - 1)), 0, 2, H);
    }
    if (zoomed) {
      // The overview is a small map: 10 Hz is enough while the view slides at frame rate.
      const now = performance.now();
      if (!slideRunning || now - overviewAt >= OVERVIEW_EVERY_MS) {
        overviewAt = now;
        drawOverview();
      }
    }
  }
  let overviewAt = 0;

  let raf = 0;
  function schedule() {
    if (!raf) raf = requestAnimationFrame(drawFrame);
  }

  $effect(() => {
    void width;
    void data;
    void status;
    void colorsVersion;
    void canvas;
    void committedView;
    void slideOn;
    void fine;
    void stageHeight;
    untrack(() => {
      rebuildLayers();
      drawRuler();
      schedule();
    });
  });

  // -- Follow: the window slides with the playhead ---------------------------------

  // The last position update and when it arrived: between two updates the playhead is extrapolated.
  let anchorPos = 0;
  let anchorAt = 0;
  let slideAt: number | null = null;
  let slideRaf = 0;

  $effect(() => {
    const p = position;
    void playing;
    untrack(() => {
      anchorPos = p;
      anchorAt = performance.now();
    });
  });

  function slideTick() {
    slideRaf = 0;
    if (!slideRunning) return;
    const raw = scrub ?? Math.min(total, loopedPlayhead(playheadAt(anchorPos, anchorAt, performance.now(), playing), anchorPos, loop));
    slideAt = scrub != null ? raw : holdBack(slideAt, raw, loopHoldTolerance(loop));
    slideStart = slideView(committedView, slideFocus(slideAt, loop, committedView.span), total, width).start;
    if (!layerWide || layerBuiltSpan !== view.span || layerNeedsRebuild(layerBuiltStart, view.start, view.span)) rebuildLayers();
    askFine();
    askSpec();
    drawRuler();
    if (raf) {
      cancelAnimationFrame(raf);
      raf = 0;
    }
    drawFrame();
    slideRaf = requestAnimationFrame(slideTick);
  }

  $effect(() => {
    if (!(slideOn && playing && zoomed && status === 'ready' && !slidePaused && total > 0 && width > 0)) return;
    slideRunning = true;
    slideAt = null;
    slideRaf = requestAnimationFrame(slideTick);
    return () => {
      if (slideRaf) cancelAnimationFrame(slideRaf);
      slideRaf = 0;
      slideRunning = false;
      slideAt = null;
      // Whatever stops the slide leaves the view where it is.
      if (slideStart != null) {
        viewState = clampView({ start: slideStart, span: committedView.span }, total, width);
        slideStart = null;
      }
    };
  });

  // The ruler is a static offscreen layer drawn from width/data only; it must also follow the
  // duration: peaks usually land before the element knows it (total 0), and it is refined later.
  let rulerTotal = 0;
  $effect(() => {
    const t = total;
    untrack(() => {
      const redraw = rulerNeedsRedraw(rulerTotal, t);
      rulerTotal = t;
      if (redraw) {
        drawRuler();
        schedule();
      }
    });
  });

  $effect(() => {
    void position;
    void scrub;
    void comments;
    void draft;
    void hoverX;
    void dragFrom;
    void dragTo;
    void total;
    void colorsVersion;
    void specWin;
    void overviewCanvas;
    schedule();
  });

  onMount(() => {
    readColors();
    const ro = new ResizeObserver(entries => {
      const w = Math.floor(entries[0]?.contentRect.width ?? 0);
      if (w !== width) width = w;
    });
    if (stage) ro.observe(stage);
    const mo = new MutationObserver(readColors);
    mo.observe(document.documentElement, { attributes: true, attributeFilter: ['class', 'data-theme', 'style'] });
    const mq = window.matchMedia?.('(prefers-color-scheme: dark)');
    mq?.addEventListener?.('change', readColors);
    return () => {
      ro.disconnect();
      mo.disconnect();
      mq?.removeEventListener?.('change', readColors);
      if (raf) cancelAnimationFrame(raf);
      if (slideRaf) cancelAnimationFrame(slideRaf);
      if (fineTimer) clearTimeout(fineTimer);
      if (specTimer) clearTimeout(specTimer);
    };
  });

  // -- wheel and pinch -------------------------------------------------------------
  // Added by hand, not as an attribute: the listener must not be passive, or preventDefault
  // cannot keep a Ctrl + wheel from zooming the whole webview.

  function onWheel(e: WheelEvent) {
    if (!stage || !(total > 0) || status !== 'ready') return;
    const unit = e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? width : 1; // lines, pages
    const dx = e.deltaX * unit;
    const dy = e.deltaY * unit;
    if (e.ctrlKey || e.metaKey) {
      // Ctrl/⌘ + wheel, and a trackpad pinch in WebView2 and WebKitGTK (sent as Ctrl + wheel).
      e.preventDefault();
      const factor = Math.min(ZOOM_STEP, Math.max(1 / ZOOM_STEP, Math.pow(WHEEL_ZOOM_STEP, -dy / 50)));
      zoomBy(factor, viewXToTime(localXOf(e.clientX), view, width, total));
    } else if (zoomed && (e.shiftKey || Math.abs(dx) > Math.abs(dy))) {
      e.preventDefault();
      const px = Math.abs(dx) > Math.abs(dy) ? dx : dy;
      setView(panView(view, (px / width) * view.span, total, width), true);
    }
    // A plain vertical wheel scrolls the page, as before.
  }

  // macOS WKWebView sends a trackpad pinch as non-standard gesture events, not as a wheel.
  let gestureScale = 1;
  function onGestureStart(e: Event) {
    e.preventDefault();
    gestureScale = 1;
  }
  function onGestureChange(e: Event) {
    const scale = (e as unknown as { scale?: number }).scale;
    if (!(typeof scale === 'number' && scale > 0) || !(total > 0)) return;
    e.preventDefault();
    const anchor = hoverX != null ? viewXToTime(hoverX, view, width, total) : anchorTime();
    zoomBy(scale / gestureScale, anchor);
    gestureScale = scale;
  }

  $effect(() => {
    const el = stage;
    if (!el) return;
    el.addEventListener('wheel', onWheel, { passive: false });
    el.addEventListener('gesturestart', onGestureStart);
    el.addEventListener('gesturechange', onGestureChange);
    return () => {
      el.removeEventListener('wheel', onWheel);
      el.removeEventListener('gesturestart', onGestureStart);
      el.removeEventListener('gesturechange', onGestureChange);
    };
  });

  // -- pointer ---------------------------------------------------------------------

  let tip = $state<{ x: number; text: string } | null>(null);
  let downX: number | null = null;

  function localXOf(clientX: number): number {
    const r = stage!.getBoundingClientRect();
    return Math.max(0, Math.min(r.width, clientX - r.left));
  }
  function localX(e: PointerEvent): number {
    return localXOf(e.clientX);
  }
  // Not zoomed, the whole-track mappings exactly as before; zoomed, the view's.
  const xToT = (x: number) => (zoomed ? viewXToTime(x, view, width, total) : xToTime(x, total, width));
  const hitView = () => (zoomed ? view : undefined);

  function updateHover(x: number) {
    hoverX = x;
    const id = hitMarker(x, comments, total, width, undefined, hitView());
    const c = id ? comments.find(m => m.id === id) : null;
    const fineLabel = view.span / Math.max(1, width) < 0.05;
    const text = c
      ? `${commentTimeLabel(c, formatTime)}: ${c.text.length > 140 ? c.text.slice(0, 140) + '…' : c.text}`
      : formatTimeFine(xToT(x), fineLabel ? 2 : 1);
    tip = { x, text };
  }

  function onPointerDown(e: PointerEvent) {
    if (e.button !== 0 || !(total > 0) || !stage) return;
    stage.setPointerCapture(e.pointerId);
    downX = localX(e);
    dragFrom = downX;
    dragTo = downX;
    wrap?.focus({ preventScroll: true });
  }

  function onPointerMove(e: PointerEvent) {
    if (!stage || !(total > 0)) return;
    const x = localX(e);
    updateHover(x);
    if (downX != null) {
      dragTo = x;
      if (Math.abs(x - downX) < DRAG_THRESHOLD_PX) return;
    }
  }

  function defaultRegionAt(t: number) {
    const len = clickRegionS(DEFAULT_REGION_S, view, total);
    const end = Math.min(total, t + len);
    return normalizeRegion(Math.max(0, end - len), end, total);
  }

  function onPointerUp(e: PointerEvent) {
    if (downX == null || !stage) return;
    const x = localX(e);
    const from = downX;
    downX = null;
    dragFrom = dragTo = null;
    if (stage.hasPointerCapture(e.pointerId)) stage.releasePointerCapture(e.pointerId);
    const region = dragToRegion(from, x, total, width, dragMinRegionS(view, total, width), hitView());
    if (region) {
      regionMode = false;
      onregion(region.start, region.end);
      return;
    }
    // Anything shorter is a click, wherever the pointer went in between: it seeks.
    if (regionMode && Math.abs(x - from) < DRAG_THRESHOLD_PX) {
      const r = defaultRegionAt(xToT(x));
      regionMode = false;
      if (r) onregion(r.start, r.end);
      return;
    }
    const at = xToT(x);
    if (outsideDraft(at, draft)) ondraftaway?.();
    if (!seekable) return;
    slidePaused = false;
    onseek(seekTarget(x, comments, total, width, undefined, hitView()));
  }

  function onPointerCancel() {
    downX = null;
    dragFrom = dragTo = null;
  }

  function onPointerLeave() {
    if (downX != null) return;
    hoverX = null;
    tip = null;
  }

  // The overview strip: a press or a drag centres the view on that point of the track.
  let overviewDown = false;
  function overviewTo(e: PointerEvent) {
    const el = e.currentTarget as HTMLElement;
    const r = el.getBoundingClientRect();
    const t = viewXToTime(Math.max(0, Math.min(r.width, e.clientX - r.left)), fullView(total), r.width, total);
    setView(clampView({ start: t - view.span / 2, span: view.span }, total, width), true);
  }
  function onOverviewDown(e: PointerEvent) {
    if (e.button !== 0 || !zoomed) return;
    (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
    overviewDown = true;
    overviewTo(e);
  }
  function onOverviewMove(e: PointerEvent) {
    if (overviewDown) overviewTo(e);
  }
  function onOverviewUp(e: PointerEvent) {
    overviewDown = false;
    const el = e.currentTarget as HTMLElement;
    if (el.hasPointerCapture(e.pointerId)) el.releasePointerCapture(e.pointerId);
  }

  // -- Region (R) ------------------------------------------------------------------

  let lastSignal = untrack(() => regionSignal);
  $effect(() => {
    const n = regionSignal;
    if (n !== lastSignal) {
      lastSignal = n;
      regionMode = !regionMode;
    }
  });

  function onKeydown(e: KeyboardEvent) {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    const k = e.key;
    if (!e.shiftKey && k.toLowerCase() === 'r') {
      if (!(total > 0)) return;
      e.preventDefault();
      e.stopPropagation();
      regionMode = !regionMode;
    } else if (!e.shiftKey && k.toLowerCase() === 's') {
      if (!(total > 0)) return;
      e.preventDefault();
      e.stopPropagation();
      toggleSpectrogram();
    } else if (!e.shiftKey && k.toLowerCase() === 'l') {
      if (!onloop || (!draft && !loop)) return;
      e.preventDefault();
      e.stopPropagation();
      onloop();
    } else if (k === '+' || k === '=') {
      if (!canZoomIn) return;
      e.preventDefault();
      e.stopPropagation();
      zoomBy(ZOOM_STEP);
    } else if (k === '-' || k === '_') {
      if (!zoomed) return;
      e.preventDefault();
      e.stopPropagation();
      zoomBy(1 / ZOOM_STEP);
    } else if (k === '0') {
      if (!zoomed) return;
      e.preventDefault();
      e.stopPropagation();
      fit();
    } else if (k === 'Escape' && regionMode) {
      e.stopPropagation();
      regionMode = false;
    }
  }
</script>

<!-- svelte-ignore a11y_no_static_element_interactions -->
<div class="wf" class:fallback={!showWave} bind:this={wrap} tabindex="-1" onkeydown={onKeydown}>
  {#if showWave}
    <div
      class="stage"
      class:region-mode={regionMode && status !== 'empty'}
      class:skeleton={status === 'loading'}
      class:empty={status === 'empty'}
      bind:this={stage}
      role="presentation"
      style="height:{stageHeight}px"
      onpointerdown={onPointerDown}
      onpointermove={onPointerMove}
      onpointerup={onPointerUp}
      onpointercancel={onPointerCancel}
      onpointerleave={onPointerLeave}
    >
      <canvas bind:this={canvas} style="width:{width}px;height:{stageHeight}px" aria-hidden="true"></canvas>
      {#if status === 'loading'}<span class="skel-note">Drawing the waveform…</span>{/if}
      {#if status === 'empty'}<span class="skel-note empty-note" role="status">No track selected — pick one from the library to see its waveform.</span>{/if}
      {#if specBlock && specStatus === 'loading'}<span class="spec-note" style="top:{HEIGHT + SPEC_GAP}px;height:{SPEC_HEIGHT}px">Computing the spectrogram…</span>{/if}
      {#if specBlock && specStatus === 'failed'}<span class="spec-note" style="top:{HEIGHT + SPEC_GAP}px;height:{SPEC_HEIGHT}px" role="status">spectrogram unavailable: {specReason}</span>{/if}
      {#if tip && status === 'ready'}<span class="tip" style="left:{tip.x}px" class:flip={tip.x > width - 160}>{tip.text}</span>{/if}
    </div>
    <canvas class="ruler" bind:this={rulerCanvas} style="width:{width}px;height:{RULER_HEIGHT}px" aria-hidden="true"></canvas>
    {#if zoomed && status === 'ready'}
      <canvas
        class="overview"
        bind:this={overviewCanvas}
        style="width:{width}px;height:{OVERVIEW_HEIGHT}px"
        aria-hidden="true"
        title="The whole track: click or drag to move the zoomed view"
        onpointerdown={onOverviewDown}
        onpointermove={onOverviewMove}
        onpointerup={onOverviewUp}
        onpointercancel={onOverviewUp}
      ></canvas>
    {/if}
  {/if}

  <input
    class="seek"
    class:visually-hidden={showWave}
    type="range"
    min="0"
    max={total || 0}
    step={showWave ? 1 : 0.1}
    value={scrub ?? position}
    oninput={onScrub}
    onchange={onSeekCommit}
    onblur={() => (scrub = null)}
    disabled={!seekable || !(total > 0)}
    aria-label={ariaLabel}
    aria-valuetext="{formatTime(scrub ?? position)} of {formatTime(total || null)}"
  />

  {#if !showWave}
    <CommentMarkers {comments} duration={total} {onseek} />
    <p class="note" role="status">waveform unavailable: {reason}</p>
  {/if}

  <div class="tools">
    <button
      type="button"
      class="tool"
      class:on={regionMode}
      aria-pressed={regionMode}
      disabled={!(total > 0)}
      onclick={() => (regionMode = !regionMode)}
      title="Drag across the waveform to select a region, or press R and click for a {DEFAULT_REGION_S} s one"
    >Region <kbd>R</kbd></button>
    {#if onloop}
      <button
        type="button"
        class="tool"
        class:on={!!loop}
        aria-pressed={!!loop}
        disabled={!draft && !loop}
        onclick={onloop}
        title={loop || draft ? 'Play the selection in a loop until Loop selection is off or the selection goes (L)' : 'Select a region first (drag, or R and click), then loop it (L)'}
      >Loop selection <kbd>L</kbd></button>
    {/if}
    <button
      type="button"
      class="tool"
      class:on={spec}
      aria-pressed={spec}
      disabled={!showWave || !(total > 0)}
      onclick={toggleSpectrogram}
      title="Show the frequencies under the waveform (up to 22 kHz): clipping is marked red at the top; a hole, a cut-off top end or a click shows in the picture"
    >Spectrogram <kbd>S</kbd></button>
    {#if showWave}
      <span class="zoom" role="group" aria-label="Zoom">
        <button type="button" class="tool" disabled={!zoomed} onclick={() => zoomBy(1 / ZOOM_STEP)} title="Zoom out (−)" aria-label="Zoom out">−</button>
        <button type="button" class="tool" disabled={!canZoomIn} onclick={() => zoomBy(ZOOM_STEP)} title="Zoom in (+); Ctrl or ⌘ + wheel, or pinch, zooms at the pointer" aria-label="Zoom in">+</button>
        <button type="button" class="tool" disabled={!zoomed} onclick={fit} title="Show the whole track (0)">Fit</button>
        {#if zoomed}<button type="button" class="tool" class:on={slideOn} aria-pressed={slideOn} onclick={toggleSlide}
          title="The window slides with the playhead while the track plays"
        >{FOLLOW_LABEL}</button>{/if}
        {#if draft}<button type="button" class="tool" onclick={zoomToDraft} title="Zoom to the selected region">Zoom to selection</button>{/if}
        {#if zoomed}<span class="hint">×{(total / committedView.span).toFixed(total / committedView.span < 10 ? 1 : 0)} · Shift + wheel scrolls</span>{/if}
      </span>
    {/if}
    {#if showWave}
      <button type="button" class="tool" class:on={tall} aria-pressed={tall} onclick={toggleTall}
        title={tall ? 'Back to the compact waveform' : 'A taller waveform and spectrogram, to see more'}
      >{tall ? 'Collapse' : 'Expand'}</button>
    {/if}
    {#if regionMode}<span class="hint">Click or drag on the waveform</span>{/if}
    {#if clipNote}<button type="button" class="tool clip" onclick={jumpToClip} disabled={clipBusy}
      title="Go to the next clipped place after the playhead (wraps to the first); it lands at the start of the spectrogram column holding the clip"
    >{clipNote}</button>{/if}
    {#if spec && specWin?.truncated}<span class="hint">spectrogram: first 20 minutes</span>{/if}
  </div>
</div>

<style>
  .wf {
    --wf-unplayed: var(--text-secondary, #6b7280);
    --wf-played: var(--accent-color, #58a6ff);
    --wf-head: var(--text-primary, #e8eaed);
    --wf-point: #e3b341;
    --wf-region: rgba(88, 166, 255, 0.22);
    --wf-region-edge: rgba(88, 166, 255, 0.85);
    --wf-text: var(--text-secondary, #a9b0bb);
    --wf-tick: var(--border-color, #4a505a);
    display: flex;
    flex-direction: column;
    gap: 2px;
    min-width: 0;
    width: 100%;
    outline: none;
  }
  .stage {
    position: relative;
    width: 100%;
    border-radius: 6px;
    background: var(--bg-primary, #14161a);
    border: 1px solid var(--border-color, #2c3036);
    box-sizing: content-box;
    cursor: pointer;
    touch-action: none;
    user-select: none;
  }
  .wf:focus-within .stage { outline: 2px solid var(--wf-played); outline-offset: 1px; }
  .stage.region-mode { cursor: crosshair; }
  .stage canvas { display: block; }
  .stage.empty { cursor: default; }
  .stage.skeleton {
    background: linear-gradient(90deg, var(--bg-primary, #14161a), var(--bg-secondary, #1d2025), var(--bg-primary, #14161a));
    background-size: 200% 100%;
    animation: wf-pulse 1.4s linear infinite;
    cursor: default;
  }
  .skel-note { position: absolute; inset: 0; display: flex; align-items: center; justify-content: center; font-size: 12px; color: var(--wf-text); }
  .empty-note { align-items: flex-end; padding: 0 8px 6px; text-align: center; pointer-events: none; }
  .spec-note { position: absolute; left: 0; right: 0; display: flex; align-items: center; justify-content: center; font-size: 12px; color: var(--wf-text); pointer-events: none; }
  .ruler { display: block; }
  .overview { display: block; cursor: pointer; touch-action: none; border-radius: 3px; }
  .tip {
    position: absolute;
    top: 4px;
    transform: translateX(6px);
    max-width: 280px;
    padding: 2px 6px;
    border-radius: 4px;
    background: var(--bg-secondary, #1d2025);
    border: 1px solid var(--border-color, #3a3f47);
    color: var(--text-primary, #e8eaed);
    font-size: 12px;
    font-variant-numeric: tabular-nums;
    pointer-events: none;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    z-index: 2;
  }
  .tip.flip { transform: translateX(calc(-100% - 6px)); }
  .seek { width: 100%; min-width: 0; }
  .visually-hidden {
    position: absolute;
    width: 1px;
    height: 1px;
    margin: -1px;
    padding: 0;
    overflow: hidden;
    clip: rect(0 0 0 0);
    white-space: nowrap;
    border: 0;
  }
  .note { margin: 0; font-size: 12px; color: var(--wf-text); }
  .tools { display: flex; align-items: center; gap: 6px; margin-top: 2px; flex-wrap: wrap; }
  .zoom { display: inline-flex; align-items: center; gap: 4px; margin-left: 6px; }
  .tool {
    padding: 2px 8px;
    border-radius: 6px;
    border: 1px solid var(--border-color, #3a3f47);
    background: var(--bg-secondary, #22262c);
    color: var(--text-primary, #c9d1d9);
    font: inherit;
    font-size: 12px;
    cursor: pointer;
  }
  .tool:hover:not(:disabled) { background: var(--bg-hover, #2c3036); }
  .tool:disabled { opacity: 0.5; cursor: default; }
  .tool.on { border-color: var(--wf-played); color: var(--wf-played); }
  .tool kbd { font-family: inherit; font-size: 11px; opacity: 0.7; margin-left: 2px; }
  .hint { font-size: 12px; color: var(--wf-text); }
  .tool.clip { color: #ff6b6b; border-color: rgba(255, 107, 107, 0.5); }
  @keyframes wf-pulse { from { background-position: 200% 0; } to { background-position: -200% 0; } }
</style>
