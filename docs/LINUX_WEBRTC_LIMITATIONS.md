# Linux: microphone and audio in the desktop window

The file name is historical. The desktop app does not use the web engine's WebRTC, for the
microphone or for peers.

## What records and what plays

| What | How on Linux |
|---|---|
| Recording a voice message in the desktop app | Rust, through `cpal` (ALSA): [`audio_recorder.rs`](../dpc-client/ui/src-tauri/src/audio_recorder.rs), called by [`VoiceRecorder.svelte`](../dpc-client/ui/src/lib/components/VoiceRecorder.svelte). It writes a WAV file to `~/.dpc/temp` |
| Playing voice messages and music | WebKitGTK, the web engine of the Tauri window, through GStreamer |
| WebRTC connections to peers | the Python backend (`aiortc`), not the window |

`navigator.mediaDevices.getUserMedia()` is only the recorder's path outside Tauri, when the
page is opened in a browser. The desktop app never calls it, so WebKitGTK's limited support for
it does not matter, and recording shows no browser permission dialog. The browser is not a way
to use DPC: a page outside Tauri cannot read the local API token, so it does not connect to the
backend.

## Packages (Ubuntu/Debian)

The full list for building the app is in [QUICK_START.md](../QUICK_START.md#linux). The ones that
matter for audio:

```bash
# Recording: needed to build the Rust recorder
sudo apt install libasound2-dev pkg-config

# Playback in the window
sudo apt install gstreamer1.0-plugins-good gstreamer1.0-plugins-bad gstreamer1.0-pulseaudio
```

Restart the app after installing the playback plugins.

## The microphone does not record

The recorder takes the system's default input device. A failed start is shown in the window as
`Failed to start recording: …`; an error during recording is printed in the terminal of
`npm run tauri dev` as `Audio input error: …`.

1. See whether the sound server runs and which input is the default:
   ```bash
   pactl info        # "Default Source" is the microphone
   ```
2. Record through ALSA, the same way the app does (`alsa-utils` package):
   ```bash
   arecord -l                        # capture devices ALSA sees
   arecord -d 3 -f cd test.wav && aplay test.wav
   ```
   If this fails, the problem is in the system and not in DPC.
3. `No audio input device found` means ALSA has no default input. On a PulseAudio or PipeWire
   desktop, the ALSA default is routed to the sound server by `libasound2-plugins` (PulseAudio)
   or `pipewire-alsa` (PipeWire).
4. `Unsupported sample format` means the input's default format is neither 16-bit integer nor
   32-bit float; choose another input device.

## Sound does not play in the window

Check that GStreamer has its plugins:

```bash
gst-inspect-1.0 autoaudiosink
gst-inspect-1.0 pulsesink
```

"GStreamer element fakevideosink not found" or "WebKit wasn't able to find a WebVTT encoder" in
the terminal means the playback packages above are missing.

Debug output of the web engine and its media pipelines:

```bash
export GST_DEBUG=3
export WEBKIT_DEBUG=all     # prints only in a WebKitGTK build with logging compiled in
npm run tauri dev
```

These variables say nothing about recording, which does not go through GStreamer.

A window that aborts or stays blank is a different matter: see "When the window renders on the
CPU" in [QUICK_START.md](../QUICK_START.md#linux).

## Reporting an issue

Please include:

1. The distribution and version: `lsb_release -a`
2. The desktop environment: `echo $XDG_CURRENT_DESKTOP`
3. For recording: the output of `pactl info` and `arecord -l`, and whether `arecord` records
4. For playback: `pkg-config --modversion webkit2gtk-4.1` and the terminal output with `GST_DEBUG=3`
5. The text of the error in the window, and the terminal output of `npm run tauri dev`

## References

- [cpal](https://github.com/RustAudio/cpal)
- [GStreamer plugins](https://gstreamer.freedesktop.org/documentation/plugins_doc.html)
- [Tauri 2 prerequisites](https://v2.tauri.app/start/prerequisites/)
