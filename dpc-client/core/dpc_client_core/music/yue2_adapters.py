"""YuE2 LoRA adapter helpers and constants shared across music engines (ADR-058).

Pure extraction from `music/yue2.py` with zero behavior change so `audio.cpp`,
`commands.py`, and `runner.py` no longer depend on the legacy `yue2.cpp`
supervisor module.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import struct
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from . import job_schemas as js

LORAS_SUBDIR = Path("loras")
DEFAULT_ADAPTERS_SUBDIR = LORAS_SUBDIR / "ruach-voices" / "voices"

PURPOSE_INSTRUMENTAL = "instrumental"
DEFAULT_INSTRUMENTAL_ADAPTER = "YuE2-instrumental-cot-full-loras"
INSTRUMENTAL_ADAPTER_SCALE = 1.0
INSTRUMENTAL_LYRICS = js.YUE2_INSTRUMENTAL_LYRICS

ADAPTER_NOTE = ("Voice adapters are trained on real readers' voices without stated consent: "
                "for local listening only.")

# AI-Toolkit voice adapters combine AR (text_encoders.*) and NAR (diffusion_model.*) in one
# file; DPC splits them into <name>-music.safetensors and <name>-sound.safetensors with
# tensor bytes unchanged, keyed by source sha256/size in manifest.json.
HALF_PREFIXES = (("music", "text_encoders."), ("sound", "diffusion_model."))
SPLIT_DIRNAME = ".split"
SPLIT_MANIFEST = "manifest.json"
SPLIT_SCHEMA = "dpc.yue2-adapter-split/1"
AUDIOCPP_SPLIT_DIRNAME = ".split-audiocpp"
AUDIOCPP_SPLIT_SCHEMA = "dpc.audiocpp-yue2-adapter-split/1"
_HEADER_MAX = 64 * 1024 * 1024
_AUDIOCPP_NAR_LAYER_RE = re.compile(r"^(?:model\.)?layers\.([0-9]+)\.(?!nar_)(.+)$")


def remap_audiocpp_nar_key(key: str) -> str:
    """Rewrite a YuE2 NAR safetensors tensor key into audio.cpp's binding name.

    audio.cpp's `weight_adapter.cpp` does not strip `diffusion_model.` and
    `src/models/yue2/lora.cpp` binds NAR projections as `model.layers.<L>.nar_<proj>`.
    AR keys (`text_encoders.*` or bare `layers.<L>.<proj>`) and already-`nar_`-prefixed
    keys are left unchanged."""
    if key.startswith("diffusion_model."):
        key = key[len("diffusion_model."):]
    m = _AUDIOCPP_NAR_LAYER_RE.match(key)
    if m:
        return f"model.layers.{m.group(1)}.nar_{m.group(2)}"
    return key


def read_safetensors_header(path: Path) -> Tuple[Dict[str, Any], int]:
    """`(header, data_start)` of a safetensors file: the JSON header and the offset where
    tensor data begins. Raises ValueError on a file that is not safetensors."""
    with open(path, "rb") as f:
        head = f.read(8)
        if len(head) != 8:
            raise ValueError("shorter than a safetensors header")
        n = struct.unpack("<Q", head)[0]
        if not 0 < n <= _HEADER_MAX:
            raise ValueError(f"header length {n} is not plausible")
        raw = f.read(n)
    if len(raw) != n:
        raise ValueError("the header is cut short")
    header = json.loads(raw.decode("utf-8"))
    if not isinstance(header, dict):
        raise ValueError("the header is not a JSON object")
    return header, 8 + n


def adapter_halves(header: Mapping[str, Any]) -> Tuple[List[str], Optional[str]]:
    """The halves an AI-Toolkit adapter header carries (`music`, `sound`), or `([], why)`
    when its keys are in another layout."""
    keys = [k for k in header if k != "__metadata__"]
    if not keys:
        return [], "no tensors"
    prefixes = tuple(p for _h, p in HALF_PREFIXES)
    odd = [k for k in keys if not k.startswith(prefixes)]
    if odd:
        return [], f"key {odd[0]!r} is not text_encoders.* or diffusion_model.* (a layout DPC cannot split)"
    return [h for h, p in HALF_PREFIXES if any(k.startswith(p) for k in keys)], None


_ROLE_SUFFIXES = (
    (".lora_A.weight", "lora", False), (".lora_B.weight", "lora", False),
    (".lora_down.weight", "lora", False), (".lora_up.weight", "lora", False),
    (".lora_A", "lora", False), (".lora_B", "lora", False), (".alpha", "alpha", False),
    (".diff_b", "diff", True), (".diff", "diff", False), (".weight", "full", False), (".bias", "full", True),
)
_SITES = ("self_attn.q_proj", "self_attn.k_proj", "self_attn.v_proj", "self_attn.o_proj", "mlp.gate_proj",
          "mlp.up_proj", "mlp.down_proj", "self_attn.qkv_proj", "mlp.gate_up_proj")
_LAYER_RE = re.compile(r"[0-9]+")


def adapter_key_half(key: str) -> Optional[str]:
    """The half an adapter key changes, `music` (AR) or `sound` (NAR), read as yue2.cpp
    e646d52 reads it (`src/adapter.h` adapter_parse_key), or None for a key the server
    refuses (which makes it refuse the whole adapter)."""
    role = bias = None
    for suffix, r, b in _ROLE_SUFFIXES:
        if len(key) > len(suffix) and key.endswith(suffix):
            key, role, bias = key[:-len(suffix)], r, b
            break
    if role is None:
        return None
    hint = None
    if key.startswith("text_encoders."):
        key, hint = key[len("text_encoders."):], "music"
    elif key.startswith("diffusion_model."):
        key, hint = key[len("diffusion_model."):], "sound"
    elif key.startswith("adapters."):
        key = key[len("adapters."):].replace("-", ".")
    elif key.startswith("companion."):
        key = key[len("companion."):]
    elif key.startswith("io."):
        key = key[len("io."):]
    if key in ("vae2llm", "llm2vae"):
        return None if hint == "music" else "sound"
    if bias or role in ("full", "diff"):
        return None
    if key.startswith("layers."):
        key = "model." + key
    if not key.startswith("model.layers."):
        return None
    tail = key[len("model.layers."):]
    layer, _, site = tail.partition(".")
    if not site or not _LAYER_RE.fullmatch(layer):
        return None
    nar = site.startswith("nar_")
    if nar:
        site = site[len("nar_"):]
        if hint == "music":
            return None
    if site not in _SITES:
        return None
    return "sound" if nar or hint == "sound" else "music"


def adapter_layout(header: Mapping[str, Any]) -> Tuple[Optional[str], List[str], Optional[str]]:
    """How DPC offers an adapter, from its header: `("split", halves, None)` for AI-Toolkit
    keys (split into one file per half), `("whole", [half], None)` for one half in a native
    layout audio.cpp reads (used as it is), or `(None, [], why)`."""
    halves, _why = adapter_halves(header)
    if halves:
        return "split", halves, None
    keys = [k for k in header if k != "__metadata__"]
    if not keys:
        return None, [], "no tensors"
    found = set()
    for k in keys:
        half = adapter_key_half(k)
        if half is None:
            return None, [], f"key {k!r} is not one audio.cpp reads (it would refuse the adapter)"
        found.add(half)
    if len(found) > 1:
        return None, [], ("it changes both halves in a layout DPC cannot split into one file per half "
                          "(text_encoders.* / diffusion_model.*)")
    return "whole", sorted(found), None


def copy_adapter(source: Path, name: str, half: str, dest_dir: Path, *,
                 remap_nar: bool = False) -> Dict[str, Dict[str, Any]]:
    """Copy a one-half adapter as `dest_dir/<name>-<half>.safetensors` (temp file then rename).
    When `remap_nar=True` and `half == "sound"`, rewrites only the JSON header tensor keys for
    audio.cpp (`remap_audiocpp_nar_key`) while copying tensor bytes verbatim.
    Returns `{half: {file, bytes, sha256, tensors}}`. Blocking."""
    header, data_start = read_safetensors_header(source)
    keys = [k for k in header if k != "__metadata__"]
    tensors = len(keys)
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / split_name(name, half)
    tmp = target.with_name(f".{target.name}.tmp")
    h = hashlib.sha256()
    size = 0
    needs_remap = remap_nar and half == "sound" and any(remap_audiocpp_nar_key(k) != k for k in keys)
    try:
        if needs_remap:
            meta = header.get("__metadata__") or {}
            new: Dict[str, Any] = {"__metadata__": dict(meta, part=half, derived_from=source.name)}
            ranges = []
            off = 0
            for k in keys:
                a, b = header[k]["data_offsets"]
                rk = remap_audiocpp_nar_key(k)
                new[rk] = dict(dtype=header[k]["dtype"], shape=header[k]["shape"], data_offsets=[off, off + b - a])
                off += b - a
                ranges.append((a, b))
            hb = json.dumps(new, separators=(",", ":")).encode("utf-8")
            hb += b" " * ((8 - len(hb) % 8) % 8)
            with open(source, "rb") as src, open(tmp, "wb") as o:
                for chunk in (struct.pack("<Q", len(hb)), hb):
                    o.write(chunk)
                    h.update(chunk)
                    size += len(chunk)
                for a, b in ranges:
                    src.seek(data_start + a)
                    left = b - a
                    while left > 0:
                        chunk = src.read(min(4 * 1024 * 1024, left))
                        if not chunk:
                            raise ValueError(f"{source.name} ends inside tensor data")
                        o.write(chunk)
                        h.update(chunk)
                        size += len(chunk)
                        left -= len(chunk)
                o.flush()
                os.fsync(o.fileno())
        else:
            with open(source, "rb") as src, open(tmp, "wb") as o:
                while True:
                    chunk = src.read(4 * 1024 * 1024)
                    if not chunk:
                        break
                    o.write(chunk)
                    h.update(chunk)
                    size += len(chunk)
                o.flush()
                os.fsync(o.fileno())
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, target)
    return {half: {"file": target.name, "bytes": size, "sha256": "sha256:" + h.hexdigest(), "tensors": tensors}}


def split_stem(name: str) -> str:
    return name[:-len(".safetensors")] if name.endswith(".safetensors") else name


def split_name(name: str, half: str) -> str:
    """The file (and request name) of one half of adapter `name`."""
    return f"{split_stem(name)}-{half}.safetensors"


def split_adapter(source: Path, name: str, dest_dir: Path, *,
                  remap_nar: bool = False) -> Dict[str, Dict[str, Any]]:
    """Write each half of `source` as `dest_dir/<name>-<half>.safetensors` (tensor bytes
    copied as they are; temp file then rename). When `remap_nar=True`, the `sound` half's
    JSON header keys are rewritten for audio.cpp (`remap_audiocpp_nar_key`).
    Returns `{half: {file, bytes, sha256, tensors}}`. Blocking."""
    header, data_start = read_safetensors_header(source)
    halves, why = adapter_halves(header)
    if not halves:
        raise ValueError(why or "nothing to split")
    meta = header.get("__metadata__") or {}
    out: Dict[str, Dict[str, Any]] = {}
    dest_dir.mkdir(parents=True, exist_ok=True)
    with open(source, "rb") as src:
        for half, prefix in HALF_PREFIXES:
            if half not in halves:
                continue
            keys = [k for k in header if k != "__metadata__" and k.startswith(prefix)]
            new: Dict[str, Any] = {"__metadata__": dict(meta, part=half, derived_from=source.name)}
            ranges = []
            off = 0
            for k in keys:
                a, b = header[k]["data_offsets"]
                out_key = remap_audiocpp_nar_key(k) if (remap_nar and half == "sound") else k
                new[out_key] = dict(dtype=header[k]["dtype"], shape=header[k]["shape"], data_offsets=[off, off + b - a])
                off += b - a
                ranges.append((a, b))
            hb = json.dumps(new, separators=(",", ":")).encode("utf-8")
            hb += b" " * ((8 - len(hb) % 8) % 8)
            target = dest_dir / split_name(name, half)
            tmp = target.with_name(f".{target.name}.tmp")
            h = hashlib.sha256()
            size = 0
            with open(tmp, "wb") as o:
                for chunk in (struct.pack("<Q", len(hb)), hb):
                    o.write(chunk)
                    h.update(chunk)
                    size += len(chunk)
                for a, b in ranges:
                    src.seek(data_start + a)
                    left = b - a
                    while left > 0:
                        chunk = src.read(min(4 * 1024 * 1024, left))
                        if not chunk:
                            raise ValueError(f"{source.name} ends inside tensor data")
                        o.write(chunk)
                        h.update(chunk)
                        size += len(chunk)
                        left -= len(chunk)
                o.flush()
                os.fsync(o.fileno())
            os.replace(tmp, target)
            out[half] = {"file": target.name, "bytes": size, "sha256": "sha256:" + h.hexdigest(), "tensors": len(keys)}
    return out


def scan_adapters(folder: Optional[Path]) -> List[Dict[str, Any]]:
    """The adapters of the source folder, read the way `yue-server --adapters` reads a folder
    (`src/adapter.h`): names sorted, dot entries skipped; a `.safetensors` file is an
    adapter by its file name, a folder holding one by the folder's name (its first
    `.safetensors`, sorted). Each entry: `{name, path, kind, layout, halves, problem}`: `kind`
    `voice` for the Ruach voices (`voice-*`); `layout` `split` or `whole` (`adapter_layout`);
    `halves` what it changes; `problem` why it is not offered (None when it is)."""
    if folder is None or not folder.is_dir():
        return []
    out = []
    try:
        names = sorted(p.name for p in folder.iterdir() if not p.name.startswith("."))
    except OSError:
        return []
    for name in names:
        path = folder / name
        if path.is_dir():
            try:
                inner = sorted(c for c in path.iterdir() if c.is_file() and c.name.endswith(".safetensors")
                               and not c.name.startswith("."))
            except OSError:
                continue
            if not inner:
                continue
            path = inner[0]
        elif not name.endswith(".safetensors"):
            continue
        halves: List[str] = []
        layout: Optional[str] = None
        try:
            layout, halves, problem = adapter_layout(_cached_header(path))
        except Exception as exc:
            problem = f"not a readable safetensors file: {type(exc).__name__}: {exc}"
        if layout == "whole" and (path.parent / "adapter_config.json").is_file():
            layout, halves, problem = None, [], ("an adapter_config.json beside it sets its alpha, which DPC's "
                                                 "cache copy would not carry")
        out.append({"name": name, "path": path, "kind": "voice" if name.startswith("voice-") else "other",
                    "layout": layout, "halves": halves, "problem": problem})
    return out


_HEADER_CACHE: Dict[Tuple[str, int, int], Dict[str, Any]] = {}


def _cached_header(path: Path) -> Dict[str, Any]:
    st = path.stat()
    key = (str(path), st.st_size, st.st_mtime_ns)
    header = _HEADER_CACHE.get(key)
    if header is None:
        header, _ = read_safetensors_header(path)
        header = {k: (v if k == "__metadata__" else None) for k, v in header.items()}
        if len(_HEADER_CACHE) > 256:
            _HEADER_CACHE.clear()
        _HEADER_CACHE[key] = header
    return header
