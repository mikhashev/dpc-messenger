"""Offline CLI worker running inside DPC's isolated vocal-separator venv.

Invoked via `<venv>/python.exe vocal_separator_worker.py ...` (no imports from `dpc_client_core`).
Loads the local Mel-Band RoFormer checkpoint + YAML without hitting GitHub/HuggingFace at runtime,
splits the input audio into 44.1 kHz stereo `vocal.wav` and `accompaniment.wav`, and prints a final
`RESULT_JSON:{...}` line to stdout.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import pathlib
import shutil
import sys
import time
from typing import List, Optional


def _match_stem_path(paths: List[str], tmp_dir: pathlib.Path, stem: str) -> Optional[pathlib.Path]:
    for raw in paths:
        p = pathlib.Path(raw)
        if not p.is_absolute():
            p = tmp_dir / p.name
        if not p.is_file():
            continue
        low = p.name.lower()
        if stem == "accompaniment" and (
            "sep_inst" in low or "_(instrumental)" in low or "_(other)" in low or "_(no_vocals)" in low
        ):
            return p
        if stem == "vocal" and ("sep_vocal" in low or "_(vocals)" in low):
            return p
    return None


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Run local Mel-Band RoFormer vocal separation.")
    parser.add_argument("--input", required=True, help="Path to source audio file")
    parser.add_argument("--out-dir", required=True, help="Output directory for vocal.wav and accompaniment.wav")
    parser.add_argument("--models-dir", required=True, help="Folder containing the pinned .ckpt and .yaml")
    parser.add_argument("--model", default="vocals_mel_band_roformer.ckpt", help="Checkpoint filename")
    parser.add_argument("--yaml", default="vocals_mel_band_roformer.yaml", help="Model YAML filename")
    parser.add_argument("--device", default="auto", choices=["auto", "cuda", "gpu", "mps", "cpu"])
    args = parser.parse_args(argv)

    if args.device == "cpu":
        os.environ["CUDA_VISIBLE_DEVICES"] = "-1"

    import importlib.metadata as importlib_meta
    import torch
    from audio_separator.separator import Separator

    models_dir = pathlib.Path(args.models_dir)
    ckpt_path = models_dir / args.model
    yaml_path = models_dir / args.yaml
    if not ckpt_path.is_file():
        raise FileNotFoundError(f"Model checkpoint missing: {ckpt_path}")
    if not yaml_path.is_file():
        raise FileNotFoundError(f"Model YAML config missing: {yaml_path}")

    out_dir = pathlib.Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = out_dir / "_raw"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir, ignore_errors=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    use_cuda = args.device != "cpu" and torch.cuda.is_available()
    use_mps = args.device != "cpu" and not use_cuda and getattr(torch.backends, "mps", None) is not None and torch.backends.mps.is_available()
    if args.device in ("cuda", "gpu") and not use_cuda:
        raise RuntimeError("CUDA was requested for vocal separation, but torch.cuda.is_available() is False")

    if use_cuda:
        torch.cuda.reset_peak_memory_stats()

    t0 = time.perf_counter()
    sep = Separator(
        log_level=logging.INFO,
        model_file_dir=str(models_dir),
        output_dir=str(tmp_dir),
        output_format="WAV",
    )
    # Never let audio-separator reach GitHub for download_checks.json when our local files exist.
    sep.download_model_files = lambda _name: (
        args.model,
        "MDXC",
        "MelBand Roformer Kim",
        str(ckpt_path),
        str(yaml_path),
    )
    sep.load_model(model_filename=args.model)

    custom_names = {
        "Vocals": "sep_vocal",
        "vocals": "sep_vocal",
        "Instrumental": "sep_inst",
        "instrumental": "sep_inst",
        "Other": "sep_inst",
        "other": "sep_inst",
        "no_vocals": "sep_inst",
    }
    outputs = sep.separate(str(args.input), custom_output_names=custom_names)

    vocal_src = _match_stem_path(outputs, tmp_dir, "vocal")
    acc_src = _match_stem_path(outputs, tmp_dir, "accompaniment")
    if vocal_src is None or acc_src is None:
        raise RuntimeError(f"Expected both vocal and accompaniment stems, got: {outputs}")

    vocal_dst = out_dir / "vocal.wav"
    acc_dst = out_dir / "accompaniment.wav"
    shutil.move(str(vocal_src), str(vocal_dst))
    shutil.move(str(acc_src), str(acc_dst))
    shutil.rmtree(tmp_dir, ignore_errors=True)

    wall_s = round(time.perf_counter() - t0, 3)
    peak_vram_mib = round(torch.cuda.max_memory_reserved() / (1024 * 1024), 1) if use_cuda else 0.0
    device_used = "cuda" if use_cuda else ("mps" if use_mps else "cpu")
    try:
        as_ver = importlib_meta.version("audio-separator")
    except Exception:
        as_ver = "unknown"

    payload = {
        "vocal": str(vocal_dst),
        "accompaniment": str(acc_dst),
        "device_used": device_used,
        "audio_separator_version": as_ver,
        "torch_version": str(getattr(torch, "__version__", "unknown")),
        "wall_s": wall_s,
        "peak_vram_mib": peak_vram_mib,
    }
    print("RESULT_JSON:" + json.dumps(payload), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
