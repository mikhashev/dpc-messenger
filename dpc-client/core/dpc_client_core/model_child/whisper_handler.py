"""Child-side Whisper inference handler for ADR-055 S2.

Strict ADR-055 D1 import isolation: this module imports ONLY Python stdlib
and `.errors` at import time. Heavy ML packages (`torch`, `transformers`,
`librosa`, `mlx_whisper`) are imported lazily inside handlers, and
`dpc_client_core.providers` / `dpc_client_core.dpc_agent` / `settings` are
never imported here.
"""

from __future__ import annotations

import gc
import importlib
import importlib.util
import math
import os
import platform
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

from .errors import (
    ChildInvalidRequestError,
    ChildLoadError,
    ChildMissingExtraError,
    ChildNotCachedError,
    ChildOomError,
)

VOICE_MEMORY_HINT = (
    "local Whisper transcription needs the voice-memory extra (not installed); "
    "from dpc-client/core run: uv sync --extra voice-memory --inexact"
)

MUSIC_HALLUCINATION_SILENCE_S = 2.0
OPEN_WORD_DEFAULT_S = 0.5
OPEN_WORD_MIN_S = 0.2
OPEN_WORD_MAX_S = 1.5
OPEN_SEGMENT_PER_WORD_S = 0.5
OPEN_SEGMENT_MIN_S = 1.0
OPEN_SEGMENT_MAX_S = 6.0

BATCH_DESCENT = ((180.0, 8), (120.0, 4), (60.0, 2))


def _a_positive(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def open_segment_end(start: float, text: str, duration_seconds: float) -> float:
    """Estimate end time for an open last segment from its word count."""
    length = min(max(OPEN_SEGMENT_PER_WORD_S * len(text.split()), OPEN_SEGMENT_MIN_S), OPEN_SEGMENT_MAX_S)
    return max(start, min(start + length, duration_seconds))


def segments_from_chunks(
    chunks: Any,
    duration_seconds: float,
    bounded_last: bool = False,
) -> List[Dict[str, Any]]:
    """Normalise HF pipeline chunks into {start, end, text} segments."""
    segments: List[Dict[str, Any]] = []
    if not chunks:
        return segments
    for chunk in chunks:
        if not isinstance(chunk, dict):
            continue
        timestamp = chunk.get("timestamp") or (None, None)
        try:
            start, end = timestamp[0], timestamp[1]
        except (TypeError, IndexError):
            start, end = None, None
        if start is None:
            start = segments[-1]["end"] if segments else 0.0
        text = (chunk.get("text") or "").strip()
        if not text:
            continue
        if end is None:
            end = (
                open_segment_end(float(start), text, duration_seconds)
                if bounded_last
                else duration_seconds
            )
        segments.append({"start": float(start), "end": float(end), "text": text})
    return segments


# transformers' `TO_LANGUAGE_CODE` (4.57.6), copied: this module imports no heavy package at import time (ADR-055 D1).
_WHISPER_LANGUAGE_CODES = {
    "english": "en", "chinese": "zh", "german": "de", "spanish": "es", "russian": "ru", "korean": "ko",
    "french": "fr", "japanese": "ja", "portuguese": "pt", "turkish": "tr", "polish": "pl", "catalan": "ca",
    "dutch": "nl", "arabic": "ar", "swedish": "sv", "italian": "it", "indonesian": "id", "hindi": "hi",
    "finnish": "fi", "vietnamese": "vi", "hebrew": "he", "ukrainian": "uk", "greek": "el", "malay": "ms",
    "czech": "cs", "romanian": "ro", "danish": "da", "hungarian": "hu", "tamil": "ta", "norwegian": "no",
    "thai": "th", "urdu": "ur", "croatian": "hr", "bulgarian": "bg", "lithuanian": "lt", "latin": "la",
    "maori": "mi", "malayalam": "ml", "welsh": "cy", "slovak": "sk", "telugu": "te", "persian": "fa",
    "latvian": "lv", "bengali": "bn", "serbian": "sr", "azerbaijani": "az", "slovenian": "sl", "kannada": "kn",
    "estonian": "et", "macedonian": "mk", "breton": "br", "basque": "eu", "icelandic": "is", "armenian": "hy",
    "nepali": "ne", "mongolian": "mn", "bosnian": "bs", "kazakh": "kk", "albanian": "sq", "swahili": "sw",
    "galician": "gl", "marathi": "mr", "punjabi": "pa", "sinhala": "si", "khmer": "km", "shona": "sn",
    "yoruba": "yo", "somali": "so", "afrikaans": "af", "occitan": "oc", "georgian": "ka", "belarusian": "be",
    "tajik": "tg", "sindhi": "sd", "gujarati": "gu", "amharic": "am", "yiddish": "yi", "lao": "lo",
    "uzbek": "uz", "faroese": "fo", "haitian creole": "ht", "pashto": "ps", "turkmen": "tk", "nynorsk": "nn",
    "maltese": "mt", "sanskrit": "sa", "luxembourgish": "lb", "myanmar": "my", "tibetan": "bo",
    "tagalog": "tl", "malagasy": "mg", "assamese": "as", "tatar": "tt", "hawaiian": "haw", "lingala": "ln",
    "hausa": "ha", "bashkir": "ba", "javanese": "jw", "sundanese": "su", "cantonese": "yue", "burmese": "my",
    "valencian": "ca", "flemish": "nl", "haitian": "ht", "letzeburgesch": "lb", "pushto": "ps",
    "panjabi": "pa", "moldavian": "ro", "moldovan": "ro", "sinhalese": "si", "castilian": "es",
    "mandarin": "zh",
}


def asks_language(call_language: Any) -> bool:
    """True when this call's language is open (None, "" or "auto"), so the pipeline is asked which one it heard."""
    return call_language is None or str(call_language).strip().lower() in ("", "auto")


def language_code(value: Any) -> str:
    """The language the way DPC passes it on: Whisper's own full name ("russian", what the HF pipeline's
    `return_language` answers, `tokenization_whisper._decode_asr`) becomes its code ("ru", what mlx_whisper answers
    and `music.vocal_language.code_of` reads); a code stays; nothing named is "unknown"."""
    if not isinstance(value, str) or value.strip().lower() in ("", "unknown", "auto", "none"):
        return "unknown"
    name = value.strip().lower()
    return _WHISPER_LANGUAGE_CODES.get(name, name)


def language_of_run(call_language: Any, result: Any, chunks: Any) -> str:
    """The language of one HF-pipeline run: the one the call fixed, else the first chunk's `language` (asked for
    with `return_language`), else the result's own, else "unknown"."""
    if not asks_language(call_language):
        return language_code(str(call_language))
    for chunk in chunks or []:
        if isinstance(chunk, dict) and language_code(chunk.get("language")) != "unknown":
            return language_code(chunk["language"])
    if isinstance(result, dict):
        return language_code(result.get("language"))
    return "unknown"


def words_from_chunks(chunks: Any, duration_seconds: float) -> List[Dict[str, Any]]:
    """Normalise HF pipeline word chunks (`return_timestamps='word'`) into {word, start, end}."""
    parsed: List[tuple] = []
    for chunk in chunks or []:
        if not isinstance(chunk, dict):
            continue
        text = (chunk.get("text") or "").strip()
        timestamp = chunk.get("timestamp") or (None, None)
        try:
            start, end = timestamp[0], timestamp[1]
        except (TypeError, IndexError):
            start, end = None, None
        if not text or start is None:
            continue
        parsed.append((text, float(start), None if end is None else float(end)))
    known = sorted(end - start for _, start, end in parsed if end is not None and end > start)
    if known:
        middle = len(known) // 2
        median = known[middle] if len(known) % 2 else (known[middle - 1] + known[middle]) / 2
        open_s = min(max(median, OPEN_WORD_MIN_S), OPEN_WORD_MAX_S)
    else:
        open_s = OPEN_WORD_DEFAULT_S
    words: List[Dict[str, Any]] = []
    for text, start, end in parsed:
        if end is None:
            end = max(start, min(start + open_s, duration_seconds))
        words.append({"word": text, "start": start, "end": end})
    return words


def segments_from_mlx(
    raw_segments: Any,
    duration_seconds: float,
    detail: bool = False,
) -> List[Dict[str, Any]]:
    """Normalise mlx_whisper segments into {start, end, text} shape."""
    segments: List[Dict[str, Any]] = []
    if not raw_segments:
        return segments
    for segment in raw_segments:
        if not isinstance(segment, dict):
            continue
        text = (segment.get("text") or "").strip()
        if not text:
            continue
        start = segment.get("start")
        end = segment.get("end")
        if start is None:
            start = segments[-1]["end"] if segments else 0.0
        if end is None:
            end = duration_seconds
        item: Dict[str, Any] = {"start": float(start), "end": float(end), "text": text}
        if detail:
            for key in ("no_speech_prob", "avg_logprob", "compression_ratio"):
                figure = segment.get(key)
                if isinstance(figure, (int, float)) and not isinstance(figure, bool):
                    item[key] = float(figure)
            words = []
            for w in segment.get("words") or []:
                if (
                    isinstance(w, dict)
                    and isinstance(w.get("start"), (int, float))
                    and isinstance(w.get("end"), (int, float))
                    and str(w.get("word") or "").strip()
                ):
                    words.append(
                        {
                            "word": str(w["word"]).strip(),
                            "start": float(w["start"]),
                            "end": float(w["end"]),
                        }
                    )
            if words:
                item["words"] = words
        segments.append(item)
    return segments


class _WhisperState:
    def __init__(self) -> None:
        self.pipeline: Any = None
        self.loaded: bool = False
        self.model_name: str = ""
        self.device: Optional[str] = None
        self.batch_size: int = 16
        self.language: str = "auto"
        self.task: str = "transcribe"
        self.compile_skipped_logged: bool = False


_STATE = _WhisperState()


def _log_child(message: str) -> None:
    sys.stderr.write(f"[whisper_child] {message}\n")
    sys.stderr.flush()


def _default_hf_cache_dir() -> str:
    try:
        from huggingface_hub.constants import HF_HUB_CACHE
        return HF_HUB_CACHE
    except Exception:
        return os.path.expanduser("~/.cache/huggingface/hub")


def _detect_device() -> str:
    if platform.system() == "Darwin" and platform.machine() == "arm64":
        try:
            importlib.import_module("mlx.core")
            return "mlx"
        except ImportError:
            pass
    try:
        torch = importlib.import_module("torch")
        if torch.cuda.is_available():
            return "cuda"
        if platform.system() == "Darwin" and torch.backends.mps.is_available():
            return "mps"
    except (ImportError, AttributeError):
        pass
    return "cpu"


def _is_oom_error(exc: BaseException) -> bool:
    name = type(exc).__name__
    msg = str(exc).lower()
    return "OutOfMemoryError" in name or "cuda out of memory" in msg


def _is_cache_miss_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return "local_files_only" in str(exc) or "offline mode" in msg or "cannot find the requested files" in msg


def _torch_compile_blocker() -> Optional[str]:
    try:
        importlib.import_module("torch._dynamo.backends.debugging")
        if importlib.util.find_spec("triton") is None:
            return "Triton is not installed, which torch.compile's CUDA backend needs on first use"
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
    return None


def _reconstruct_generate_kwargs(raw: Any) -> Dict[str, Any]:
    kwargs = dict(raw or {}) if isinstance(raw, dict) else {}
    temp = kwargs.get("temperature")
    if isinstance(temp, list):
        kwargs["temperature"] = tuple(temp)
    return kwargs


def _handle_load(params: Dict[str, Any]) -> Dict[str, Any]:
    model_name = params.get("model_name")
    if not isinstance(model_name, str) or not model_name.strip():
        raise ChildInvalidRequestError("load requires a non-empty 'model_name'")
    model_name = model_name.strip()

    if _STATE.loaded and _STATE.model_name == model_name:
        return {
            "loaded": True,
            "device": _STATE.device,
            "load_s": 0.0,
            "already_loaded": True,
            "fell_back_to_cpu": False,
        }

    requested_device = str(params.get("device") or "auto")
    compile_model = bool(params.get("compile_model", True))
    use_flash_attention = bool(params.get("use_flash_attention", False))
    chunk_length_s = int(params.get("chunk_length_s", 30))
    batch_size = int(params.get("batch_size", 16))
    language = str(params.get("language") or "auto")
    task = str(params.get("task") or "transcribe")
    allow_cpu_fallback = bool(params.get("allow_cpu_fallback", True))
    cpu_ram_reason = str(params.get("cpu_ram_reason") or "insufficient host RAM")
    cache_dir = str(params.get("cache_dir") or _default_hf_cache_dir())

    start_time = time.monotonic()
    device = _detect_device() if requested_device == "auto" else requested_device
    fell_back_to_cpu = False

    if device == "mlx":
        try:
            importlib.import_module("mlx_whisper")
            _STATE.pipeline = "mlx"
            _STATE.loaded = True
            _STATE.model_name = model_name
            _STATE.device = "mlx"
            _STATE.batch_size = batch_size
            _STATE.language = language
            _STATE.task = task
            elapsed = max(0.0, time.monotonic() - start_time)
            return {
                "loaded": True,
                "device": "mlx",
                "load_s": elapsed,
                "already_loaded": False,
                "fell_back_to_cpu": False,
            }
        except ImportError as exc:
            _log_child(f"MLX not available ({exc}); falling back to CPU PyTorch")
            device = "cpu"
            fell_back_to_cpu = True

    try:
        torch = importlib.import_module("torch")
        transformers = importlib.import_module("transformers")
        auto_model_cls = transformers.AutoModelForSpeechSeq2Seq
        auto_proc_cls = transformers.AutoProcessor
        hf_pipeline = transformers.pipeline
    except ImportError as exc:
        raise ChildMissingExtraError(f"{VOICE_MEMORY_HINT} ({exc})") from exc

    os.makedirs(cache_dir, exist_ok=True)
    torch_dtype = torch.float16 if device in ("cuda", "mps") else torch.float32
    model_kwargs: Dict[str, Any] = {}
    if device == "cuda":
        model_kwargs["attn_implementation"] = "flash_attention_2" if use_flash_attention else "sdpa"

    try:
        model = auto_model_cls.from_pretrained(
            model_name,
            torch_dtype=torch_dtype,
            low_cpu_mem_usage=True,
            use_safetensors=True,
            cache_dir=cache_dir,
            local_files_only=True,
            **model_kwargs,
        )
    except OSError as exc:
        if _is_cache_miss_error(exc):
            raise ChildNotCachedError(
                f"Whisper model '{model_name}' not found in cache",
                model_name=model_name,
                details={"cache_path": cache_dir},
            ) from exc
        raise ChildLoadError(f"Failed to read Whisper model '{model_name}': {exc}") from exc
    except Exception as exc:
        if _is_oom_error(exc):
            raise ChildOomError(str(exc)) from exc
        raise ChildLoadError(f"Failed to load Whisper model '{model_name}': {exc}") from exc

    try:
        model.to(device)
    except (RuntimeError, AssertionError) as exc:
        msg = str(exc)
        if "NVIDIA" in msg or "CUDA" in msg or "not compiled" in msg.lower():
            if not allow_cpu_fallback:
                raise ChildLoadError(
                    f"the load on {device} failed and the CPU cannot take the model instead ({cpu_ram_reason}): {exc}"
                ) from exc
            _log_child(f"Failed to initialize {device} ({exc}); falling back to CPU")
            device = "cpu"
            torch_dtype = torch.float32
            fell_back_to_cpu = True
            try:
                model.to("cpu")
            except Exception as cpu_exc:
                if _is_oom_error(cpu_exc):
                    raise ChildOomError(str(cpu_exc)) from cpu_exc
                raise ChildLoadError(f"Failed to move Whisper model to CPU: {cpu_exc}") from cpu_exc
        elif _is_oom_error(exc):
            raise ChildOomError(str(exc)) from exc
        else:
            raise ChildLoadError(f"Failed to move Whisper model to {device}: {exc}") from exc
    except Exception as exc:
        if _is_oom_error(exc):
            raise ChildOomError(str(exc)) from exc
        raise ChildLoadError(f"Failed to move Whisper model to {device}: {exc}") from exc

    try:
        processor = auto_proc_cls.from_pretrained(
            model_name,
            cache_dir=cache_dir,
            local_files_only=True,
        )
        gen_kwargs = _reconstruct_generate_kwargs(params.get("generate_kwargs"))
        asr_pipe = hf_pipeline(
            "automatic-speech-recognition",
            model=model,
            tokenizer=processor.tokenizer,
            feature_extractor=processor.feature_extractor,
            chunk_length_s=chunk_length_s,
            batch_size=batch_size,
            dtype=torch_dtype,
            device=device,
            generate_kwargs=gen_kwargs,
            ignore_warning=True,
        )
    except OSError as exc:
        if _is_cache_miss_error(exc):
            raise ChildNotCachedError(
                f"Whisper model '{model_name}' processor not found in cache",
                model_name=model_name,
                details={"cache_path": cache_dir},
            ) from exc
        raise ChildLoadError(f"Failed to build Whisper pipeline: {exc}") from exc
    except Exception as exc:
        if _is_oom_error(exc):
            raise ChildOomError(str(exc)) from exc
        raise ChildLoadError(f"Failed to build Whisper pipeline: {exc}") from exc

    if compile_model and device == "cuda":
        blocker = _torch_compile_blocker()
        if blocker:
            if not _STATE.compile_skipped_logged:
                _STATE.compile_skipped_logged = True
                _log_child(f"Whisper runs without torch.compile ({blocker})")
        else:
            try:
                asr_pipe.model = torch.compile(asr_pipe.model)
            except Exception as compile_err:
                if not _STATE.compile_skipped_logged:
                    _STATE.compile_skipped_logged = True
                    _log_child(f"Whisper runs without torch.compile (torch.compile failed: {compile_err})")

    _STATE.pipeline = asr_pipe
    _STATE.loaded = True
    _STATE.model_name = model_name
    _STATE.device = device
    _STATE.batch_size = batch_size
    _STATE.language = language
    _STATE.task = task
    elapsed = max(0.0, time.monotonic() - start_time)
    return {
        "loaded": True,
        "device": device,
        "load_s": elapsed,
        "already_loaded": False,
        "fell_back_to_cpu": fell_back_to_cpu,
    }


def _handle_transcribe(params: Dict[str, Any]) -> Dict[str, Any]:
    if not _STATE.loaded or _STATE.pipeline is None:
        raise ChildLoadError("Whisper model is not loaded in child")

    audio_path = params.get("audio_path")
    if not isinstance(audio_path, str) or not audio_path:
        raise ChildInvalidRequestError("transcribe requires a non-empty 'audio_path'")

    language = params.get("language")
    task = params.get("task")
    audio_s = _a_positive(params.get("audio_s"))
    with_detail = bool(params.get("with_detail", False))

    call_language = _STATE.language if language is None else str(language)
    call_task = _STATE.task if task is None else str(task)
    call_generate_kwargs: Dict[str, Any] = {}
    if language is not None:
        call_generate_kwargs["language"] = None if call_language == "auto" else call_language
    if task is not None:
        call_generate_kwargs["task"] = call_task

    try:
        librosa = importlib.import_module("librosa")
    except ImportError as exc:
        raise ChildMissingExtraError(f"{VOICE_MEMORY_HINT} ({exc})") from exc

    if _STATE.pipeline == "mlx":
        mlx_whisper = importlib.import_module("mlx_whisper")
        try:
            audio_array, sample_rate = librosa.load(audio_path, sr=16000)
        except Exception as exc:
            raise ChildInvalidRequestError(
                f"Failed to load audio file '{audio_path}'. The file may be corrupted or in an unsupported format: {exc}"
            ) from exc
        duration_seconds = float(len(audio_array) / sample_rate) if sample_rate else 0.0
        if duration_seconds == 0.0:
            raise ChildInvalidRequestError(
                f"Audio file '{audio_path}' appears to be empty or corrupted. "
                f"Loaded {len(audio_array)} samples at {sample_rate}Hz."
            )
        detail_options = (
            {
                "word_timestamps": True,
                "condition_on_previous_text": False,
                "hallucination_silence_threshold": MUSIC_HALLUCINATION_SILENCE_S,
            }
            if with_detail
            else {}
        )
        t0 = time.monotonic()
        try:
            raw = mlx_whisper.transcribe(
                audio_path,
                path_or_hf_repo=_STATE.model_name,
                language=call_language if call_language != "auto" else None,
                task=call_task,
                **detail_options,
            )
        except Exception as exc:
            if _is_oom_error(exc):
                raise ChildOomError(str(exc), details={"duration_seconds": duration_seconds}) from exc
            raise ChildLoadError(f"MLX Whisper transcription failed: {exc}") from exc
        elapsed = max(0.0, time.monotonic() - t0)
        return {
            "text": (raw.get("text") or "").strip(),
            "language": language_code(raw.get("language")),
            "duration": duration_seconds,
            "provider": "local_whisper_mlx",
            "segments": segments_from_mlx(raw.get("segments"), duration_seconds, detail=with_detail),
            "elapsed_s": elapsed,
        }

    try:
        torch = importlib.import_module("torch")
    except ImportError:
        torch = None

    if torch is not None and torch.cuda.is_available():
        torch.cuda.empty_cache()

    try:
        audio_array, sample_rate = librosa.load(audio_path, sr=16000)
    except Exception as exc:
        raise ChildInvalidRequestError(
            f"Failed to load audio file '{audio_path}'. The file may be corrupted or in an unsupported format: {exc}"
        ) from exc

    duration_seconds = float(len(audio_array) / sample_rate) if sample_rate else 0.0
    if duration_seconds == 0.0:
        raise ChildInvalidRequestError(
            f"Audio file '{audio_path}' appears to be empty or corrupted. "
            f"Loaded {len(audio_array)} samples at {sample_rate}Hz."
        )

    run_s = audio_s or duration_seconds
    adaptive_batch_size = _STATE.batch_size
    for over, divisor in BATCH_DESCENT:
        if run_s > over:
            adaptive_batch_size = max(1, _STATE.batch_size // divisor)
            break

    word_mode = bool(with_detail)
    words_unavailable = False
    pipeline_kwargs: Dict[str, Any] = (
        {"generate_kwargs": call_generate_kwargs} if call_generate_kwargs else {}
    )
    if asks_language(call_language):
        pipeline_kwargs["return_language"] = True

    t0 = time.monotonic()
    try:
        try:
            result = _STATE.pipeline(
                audio_array,
                batch_size=adaptive_batch_size,
                return_timestamps="word" if word_mode else True,
                **pipeline_kwargs,
            )
        except Exception as word_error:
            if not word_mode or _is_oom_error(word_error):
                raise
            _log_child(
                f"word timestamps failed ({word_error}); falling back to segment timestamps"
            )
            word_mode, words_unavailable = False, True
            result = _STATE.pipeline(
                audio_array,
                batch_size=adaptive_batch_size,
                return_timestamps=True,
                **pipeline_kwargs,
            )
    except Exception as exc:
        if _is_oom_error(exc):
            raise ChildOomError(str(exc), details={"duration_seconds": duration_seconds}) from exc
        raise ChildLoadError(f"Local Whisper transcription failed: {exc}") from exc

    elapsed = max(0.0, time.monotonic() - t0)
    text = (result.get("text") or "").strip()
    chunks = result.get("chunks")
    chunks_list: List[Any] = []
    if chunks:
        chunks_list = list(chunks) if hasattr(chunks, "__iter__") else [chunks]
    detected_language = language_of_run(call_language, result, chunks_list)

    words: List[Dict[str, Any]] = []
    if word_mode:
        words = words_from_chunks(chunks_list, duration_seconds)
        segments: List[Dict[str, Any]] = []
    else:
        segments = segments_from_chunks(chunks_list, duration_seconds, bounded_last=with_detail)

    if torch is not None and torch.cuda.is_available():
        torch.cuda.empty_cache()
    gc.collect()

    answer: Dict[str, Any] = {
        "text": text,
        "language": detected_language,
        "duration": duration_seconds,
        "provider": "local_whisper",
        "segments": segments,
        "elapsed_s": elapsed,
    }
    if word_mode:
        answer["words"] = words
    if words_unavailable:
        answer["words_unavailable"] = True
    return answer


def handle(op: str, params: Dict[str, Any], payload: bytes) -> Tuple[Dict[str, Any], bytes]:
    """Dispatch one framed request inside the Whisper model_child worker."""
    del payload
    if op == "ping":
        return (
            {
                "pong": True,
                "loaded": _STATE.loaded,
                "device": _STATE.device,
                "model": _STATE.model_name,
            },
            b"",
        )
    if op == "load":
        return (_handle_load(params), b"")
    if op == "transcribe":
        return (_handle_transcribe(params), b"")
    raise ChildInvalidRequestError(f"unknown op: {op!r}")
