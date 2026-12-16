"""Create (or rebuild) the isolated Python venv for DPC's Mel-Band RoFormer vocal separator.

Windows venvs embed the creator path inside `.exe` shims, so a venv is always built in place
under `<DPC home>/engines/vocal-separator/.venv` rather than moved from another folder. The
worker is also invoked via `python.exe <script>` (never via `.exe` console wrappers).

Usage:
    python tools/music/install_vocal_separator.py
    python tools/music/install_vocal_separator.py --cpu
    python tools/music/install_vocal_separator.py --cuda --dpc-home ~/.dpc
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

DEFAULT_PYTHON_VERSION = "3.12"
TORCH_PIN = "torch==2.13.0"
ORT_GPU_PIN = "onnxruntime-gpu==1.32.0"
CUDA_TORCH_INDEX = "https://download.pytorch.org/whl/cu130"


def _default_dpc_home() -> Path:
    env = os.environ.get("DPC_HOME") or os.environ.get("DPC_HOME_DIR")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".dpc"


def _venv_python(venv_dir: Path) -> Path:
    if sys.platform == "win32":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _has_nvidia_gpu() -> bool:
    nvsmi = shutil.which("nvidia-smi")
    if not nvsmi:
        return False
    try:
        res = subprocess.run([nvsmi, "-L"], capture_output=True, text=True, timeout=5)
        return res.returncode == 0 and "GPU" in (res.stdout or "")
    except Exception:
        return False


def build_install_commands(
    venv_dir: Path,
    requirements_file: Path,
    *,
    cuda: bool,
    python_version: str = DEFAULT_PYTHON_VERSION,
) -> List[List[str]]:
    py = _venv_python(venv_dir)
    venv_cmd = ["uv", "venv", "--python", python_version, "--clear", str(venv_dir)]
    pip_cmd = ["uv", "pip", "install", "--python", str(py)]
    if cuda:
        pip_cmd += ["--extra-index-url", CUDA_TORCH_INDEX]
    pip_cmd += [TORCH_PIN]
    if cuda:
        pip_cmd += [ORT_GPU_PIN]
    pip_cmd += ["-r", str(requirements_file)]
    return [venv_cmd, pip_cmd]


def install_vocal_separator(
    dpc_home: Optional[Path] = None,
    *,
    venv_dir: Optional[Path] = None,
    cuda: Optional[bool] = None,
    python_version: str = DEFAULT_PYTHON_VERSION,
) -> Path:
    home = Path(dpc_home) if dpc_home else _default_dpc_home()
    target_venv = Path(venv_dir) if venv_dir else (home / "engines" / "vocal-separator" / ".venv")
    req_file = Path(__file__).resolve().with_name("vocal-separator-requirements.txt")
    if not req_file.is_file():
        raise FileNotFoundError(f"Requirements file not found: {req_file}")
    if shutil.which("uv") is None:
        raise RuntimeError("`uv` is required on PATH to build the isolated vocal-separator venv")

    use_cuda = _has_nvidia_gpu() if cuda is None else cuda
    target_venv.parent.mkdir(parents=True, exist_ok=True)
    for cmd in build_install_commands(target_venv, req_file, cuda=use_cuda, python_version=python_version):
        subprocess.run(cmd, check=True)
    return _venv_python(target_venv)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Install DPC's isolated vocal-separator venv.")
    parser.add_argument("--dpc-home", type=Path, default=None, help="Target DPC home directory (default: ~/.dpc)")
    parser.add_argument("--venv-dir", type=Path, default=None, help="Override target .venv directory")
    parser.add_argument("--python", default=DEFAULT_PYTHON_VERSION, help="Python version passed to `uv venv`")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--cuda", action="store_true", help="Install CUDA 13 PyTorch + onnxruntime-gpu wheels")
    mode.add_argument("--cpu", action="store_true", help="Install CPU-only PyTorch wheels")
    args = parser.parse_args(argv)

    cuda_flag: Optional[bool] = True if args.cuda else (False if args.cpu else None)
    py = install_vocal_separator(args.dpc_home, venv_dir=args.venv_dir, cuda=cuda_flag, python_version=args.python)
    print(f"Vocal separator venv ready: {py}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
