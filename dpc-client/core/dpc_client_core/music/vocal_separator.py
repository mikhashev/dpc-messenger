"""Short-lived isolated Mel-Band RoFormer vocal separator under DPC's card lease (ADR-051/052)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, Optional

from .. import process_registry as _procreg
from ..managers.card_lease import CardLease, YieldOutcome
from .capabilities import EngineStatus
from .engine_base import CREATION_NEW_PROCESS_GROUP, HashCache as _HashCache, MusicEngineError, SettingsReader, sha256_file


def _now_text() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _rotate_log(path: Path, max_bytes: int = 2 * 1024 * 1024) -> None:
    try:
        if path.is_file() and path.stat().st_size > max_bytes:
            backup = path.with_name(path.name + ".1")
            if backup.is_file():
                backup.unlink()
            path.rename(backup)
    except OSError:
        pass

logger = logging.getLogger(__name__)

KEY = "vocal_separator"
ENGINE_ID = "audio-separator"
ENGINE_NAME = "audio-separator (Mel-Band RoFormer, MIT)"
DISPLAY = "Vocal separator (Mel-Band RoFormer)"
PROCESS_LAUNCHER = "model_child"
LOG_NAME = "vocal-separator.log"
IDENTITY_CACHE = "vocal_separator_identity_cache.json"
VRAM_ESTIMATE_MIB = 4000
EXPECTED_DURATION_S = 20.0
POLL_CANCEL_S = 0.25

MODEL_FILENAME = "vocals_mel_band_roformer.ckpt"
YAML_FILENAME = "vocals_mel_band_roformer.yaml"
MODEL_REPO = "KimberleyJSN/melbandroformer"
MODEL_REVISION = "ac9b0614ab3cd7f77219e18ba494dfd93956c348"
MODEL_SIZE = 913106900
MODEL_SHA256 = "87201f4d31afb5bc79993230fc49446918425574db48c01c405e44f365c7559e"
MODEL_SOURCE_URL = f"https://huggingface.co/{MODEL_REPO}/blob/{MODEL_REVISION}/MelBandRoformer.ckpt"
MODEL_LICENCE = "mit"
MODEL_LICENCE_URL = f"https://huggingface.co/{MODEL_REPO}/blob/{MODEL_REVISION}/README.md"

VALID_DEVICES = frozenset({"auto", "cuda", "gpu", "mps", "cpu"})

MODEL_YAML_TEXT = "\n".join([
    "audio:",
    "  chunk_size: 352800",
    "  dim_f: 1024",
    "  dim_t: 256",
    "  hop_length: 441",
    "  n_fft: 2048",
    "  num_channels: 2",
    "  sample_rate: 44100",
    "  min_mean_abs: 0.001",
    "model:",
    "  dim: 384",
    "  depth: 6",
    "  stereo: true",
    "  num_stems: 1",
    "  time_transformer_depth: 1",
    "  freq_transformer_depth: 1",
    "  num_bands: 60",
    "  dim_head: 64",
    "  heads: 8",
    "  attn_dropout: 0",
    "  ff_dropout: 0",
    "  flash_attn: True",
    "  dim_freqs_in: 1025",
    "  sample_rate: 44100",
    "  stft_n_fft: 2048",
    "  stft_hop_length: 441",
    "  stft_win_length: 2048",
    "  stft_normalized: False",
    "  mask_estimator_depth: 2",
    "  multi_stft_resolution_loss_weight: 1.0",
    "  multi_stft_resolutions_window_sizes: !!python/tuple",
    "  - 4096",
    "  - 2048",
    "  - 1024",
    "  - 512",
    "  - 256",
    "  multi_stft_hop_size: 147",
    "  multi_stft_normalized: False",
    "training:",
    "  instruments:",
    "  - vocals",
    "  - other",
    "  target_instrument: vocals",
    "inference:",
    "  dim_t: 1101",
    "  num_overlap: 1",
    "  chunk_size: 352800",
    "",
])


@dataclass(frozen=True)
class VocalSeparatorConfig:
    python: Path
    models_dir: Path
    device: str = "auto"
    log_path: Optional[Path] = None


@dataclass(frozen=True)
class SeparationResult:
    vocal_wav: Path
    accompaniment_wav: Path
    device_used: str
    engine_version: str
    torch_version: str
    wall_s: float
    peak_vram_mib: float
    model_file: str
    model_bytes: int
    model_sha256: str
    yaml_file: str
    yaml_sha256: str


def default_venv_python(dpc_home: Path) -> Path:
    venv = Path(dpc_home) / "engines" / "vocal-separator" / ".venv"
    return (venv / "Scripts" / "python.exe") if sys.platform == "win32" else (venv / "bin" / "python")


def default_models_dir(dpc_home: Path) -> Path:
    return Path(dpc_home) / "models" / "music" / "vocal-separator"


def worker_script_path() -> Path:
    return Path(__file__).resolve().with_name("vocal_separator_worker.py")


def read_config(get: Callable[[str, str, str], Any], dpc_home: Path) -> VocalSeparatorConfig:
    home = Path(dpc_home)
    s = SettingsReader(get)
    python = s.path("vocal_separator_python") or default_venv_python(home)
    models_dir = s.path("vocal_separator_models_dir") or default_models_dir(home)
    dev_raw = (s.text("vocal_separator_device") or "auto").strip().lower()
    if dev_raw not in VALID_DEVICES:
        logger.warning("[music] vocal_separator_device %r is not one of %s; using 'auto'",
                       dev_raw, sorted(VALID_DEVICES))
        dev_raw = "auto"
    return VocalSeparatorConfig(
        python=python,
        models_dir=models_dir,
        device=dev_raw,
        log_path=home / "logs" / LOG_NAME,
    )


def ensure_model_yaml(models_dir: Path) -> Path:
    models_dir.mkdir(parents=True, exist_ok=True)
    yaml_path = models_dir / YAML_FILENAME
    if not yaml_path.is_file() or yaml_path.stat().st_size == 0:
        yaml_path.write_text(MODEL_YAML_TEXT, encoding="utf-8")
    return yaml_path


def _kill_process_tree(pid: int) -> None:
    try:
        from ..dpc_agent.tools import process as _proc_tool
        _proc_tool.kill_pid_tree(pid)
    except Exception:
        logger.debug("vocal_separator: kill_pid_tree(%s) failed", pid, exc_info=True)


class VocalSeparator:
    """Runs isolated Mel-Band RoFormer separation jobs one at a time under `CardLease`."""

    KEY = KEY
    ENGINE = ENGINE_ID
    DISPLAY = DISPLAY
    NAME = ENGINE_NAME
    PROCESS_LAUNCHER = PROCESS_LAUNCHER

    def __init__(
        self,
        config: VocalSeparatorConfig,
        dpc_home: Path,
        *,
        config_source: Optional[Callable[[], VocalSeparatorConfig]] = None,
        card_lease: Optional[CardLease] = None,
    ):
        self.config = config
        self.dpc_home = Path(dpc_home)
        self._config_source = config_source
        self._proc: Optional[subprocess.Popen] = None
        self._busy = False
        self._hashes = _HashCache(self.dpc_home / "music" / IDENTITY_CACHE)
        self.card_lease = card_lease or CardLease(
            f"music:{KEY}",
            kind="music",
            engine=ENGINE_ID,
            display=DISPLAY,
            vram_mib=VRAM_ESTIMATE_MIB,
            yield_cost="cheap",
            on_yield=self._on_yield,
            waits_for_engines=True,
            yield_bound_s=5.0,
        )

    def reload_config(self) -> None:
        if self._config_source is not None and not self.alive():
            try:
                self.config = self._config_source()
            except Exception:
                logger.exception("vocal_separator: reading [music] settings failed; keeping previous")

    @property
    def log_path(self) -> Path:
        return self.config.log_path or (self.dpc_home / "logs" / LOG_NAME)

    def uses_gpu(self) -> bool:
        if not self.alive():
            self.reload_config()
        return (self.config.device or "auto").strip().lower() != "cpu"

    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def model_files_present(self) -> bool:
        return (self.config.models_dir / MODEL_FILENAME).is_file()

    def installed_problem(self) -> Optional[str]:
        if not self.alive():
            self.reload_config()
        problems: List[str] = []
        py = self.config.python
        if not py.is_file():
            problems.append(
                f"the vocal separator Python venv is missing ({py}); run tools/music/install_vocal_separator.py"
            )
        elif os.name != "nt" and not os.access(py, os.X_OK):
            problems.append(f"{py} is not executable")
        ckpt = self.config.models_dir / MODEL_FILENAME
        if not ckpt.is_file():
            problems.append(f"model file missing in {self.config.models_dir}: {MODEL_FILENAME}")
        return "; ".join(problems) if problems else None

    def install_info(self) -> Dict[str, Any]:
        from ..managers import music_model_fetcher

        if not self.alive():
            self.reload_config()
        py = self.config.python
        return {
            "binary_present": py.is_file() and (os.name == "nt" or os.access(py, os.X_OK)),
            "model_files_present": self.model_files_present(),
            "download_name": music_model_fetcher.for_engine(self.KEY).DOWNLOAD_NAME,
        }

    def status(self) -> EngineStatus:
        if self.alive() or self._busy:
            return EngineStatus(
                state="running",
                reason="Vocal separator worker is running",
                engine_id=self.ENGINE,
                name=self.NAME,
                key=self.KEY,
                supervised=True,
                models={"separator": MODEL_FILENAME},
            )
        problem = self.installed_problem()
        if problem:
            return EngineStatus(
                state="not_installed",
                reason=problem,
                engine_id=self.ENGINE,
                name=self.NAME,
                key=self.KEY,
                supervised=True,
                models={"separator": MODEL_FILENAME},
            )
        return EngineStatus(
            state="stopped",
            reason="Vocal separator ready (starts per job and releases GPU immediately)",
            engine_id=self.ENGINE,
            name=self.NAME,
            key=self.KEY,
            supervised=True,
            models={"separator": MODEL_FILENAME},
        )

    @contextlib.asynccontextmanager
    async def in_use(
        self,
        contender: str,
        *,
        wait_s: Optional[float] = None,
        check: Optional[Callable[[], Awaitable[None]]] = None,
        on_wait: Optional[Callable[[Dict[str, Any]], None]] = None,
        expected_s: Optional[float] = None,
    ) -> AsyncIterator[None]:
        """Hold `CardLease` when on GPU; no-op context when configured for `cpu`."""
        if not self.uses_gpu():
            if check is not None:
                await check()
            yield
            return
        try:
            async with self.card_lease.use(
                contender,
                wait_s=wait_s,
                check=check,
                on_wait=on_wait,
                expected_s=expected_s or EXPECTED_DURATION_S,
            ):
                yield
        finally:
            self.card_lease.release_when_empty("vocal separation ended", holds=self.alive)

    async def _on_yield(self, why: str) -> YieldOutcome:
        if self._busy or self.alive():
            return "refused"
        return "nothing_to_give"

    async def stop(self, why: str = "ui_stop") -> bool:
        proc = self._proc
        if proc is None or proc.poll() is not None:
            self.card_lease.release(why)
            return False
        pid = proc.pid
        logger.info("vocal_separator: stopping worker pid %s (%s)", pid, why)
        _procreg.get_registry().note_stop_sent(pid, "stopped", why)
        await asyncio.to_thread(_kill_process_tree, pid)
        try:
            await asyncio.to_thread(proc.wait, 5.0)
        except Exception:
            pass
        if proc.returncode is not None:
            _procreg.get_registry().end(pid, proc.returncode)
        self._proc = None
        self.card_lease.release(why)
        return True

    async def shutdown(self) -> None:
        try:
            await self.stop("shutdown")
        except Exception:
            logger.exception("vocal_separator: error during shutdown")

    async def separate(
        self,
        input_path: Path,
        out_dir: Path,
        *,
        check: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> SeparationResult:
        """Run isolated Mel-Band RoFormer separation inside the caller's lease/CPU slot."""
        problem = self.installed_problem()
        if problem:
            raise MusicEngineError("not_installed", problem)
        ckpt_path = self.config.models_dir / MODEL_FILENAME
        yaml_path = ensure_model_yaml(self.config.models_dir)
        model_sha = self._file_sha256(ckpt_path)
        yaml_sha = hashlib.sha256(yaml_path.read_bytes()).hexdigest()
        model_bytes = ckpt_path.stat().st_size

        out_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            str(self.config.python),
            str(worker_script_path()),
            "--input", str(input_path),
            "--out-dir", str(out_dir),
            "--models-dir", str(self.config.models_dir),
            "--model", MODEL_FILENAME,
            "--yaml", YAML_FILENAME,
            "--device", self.config.device or "auto",
        ]

        log_path = self.log_path
        log_path.parent.mkdir(parents=True, exist_ok=True)
        _rotate_log(log_path)

        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        if (self.config.device or "").lower() == "cpu":
            env["CUDA_VISIBLE_DEVICES"] = "-1"

        self._busy = True
        stdout_lines: List[str] = []
        stderr_tail: List[str] = []
        try:
            if check is not None:
                await check()
            creation = CREATION_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                creationflags=creation,
            )
            self._proc = proc
            reg = _procreg.get_registry()
            try:
                reg.register(
                    proc.pid,
                    launcher=self.PROCESS_LAUNCHER,
                    launcher_kind="subsystem",
                    command=cmd,
                    log=logger,
                    detail=KEY,
                    log_paths=[log_path],
                )
            except _procreg.ProcessRegistryClosed as exc:
                _kill_process_tree(proc.pid)
                raise MusicEngineError("backend_stopping", f"the backend is stopping: {exc}") from None

            def _drain() -> int:
                assert proc.stdout is not None
                with open(log_path, "ab") as lf:
                    lf.write(f"\n--- {_now_text()} vocal_separator: {' '.join(cmd)}\n".encode("utf-8"))
                    for line in proc.stdout:
                        lf.write(line.encode("utf-8", errors="replace"))
                        lf.flush()
                        s = line.rstrip("\r\n")
                        stdout_lines.append(s)
                        if len(stderr_tail) >= 12:
                            stderr_tail.pop(0)
                        if s.strip():
                            stderr_tail.append(s.strip())
                return proc.wait()

            drain_task = asyncio.create_task(asyncio.to_thread(_drain))
            while not drain_task.done():
                if check is not None:
                    try:
                        await check()
                    except BaseException:
                        reg.note_stop_sent(proc.pid, "cancelled", "job cancelled")
                        await asyncio.to_thread(_kill_process_tree, proc.pid)
                        try:
                            await asyncio.wait_for(drain_task, timeout=3.0)
                        except Exception:
                            drain_task.cancel()
                        # Whoever sees the child gone reports its end; here that is this cancel.
                        reg.end(proc.pid, proc.poll())
                        raise
                await asyncio.sleep(POLL_CANCEL_S)

            rc = await drain_task
            reg.end(proc.pid, rc)
            if rc != 0:
                tail = " | ".join(stderr_tail[-3:])
                raise MusicEngineError(
                    "engine_failed",
                    f"vocal separator exited with code {rc}" + (f": {tail}" if tail else ""),
                )
        finally:
            self._proc = None
            self._busy = False

        payload = _parse_result_json(stdout_lines)
        vocal_wav = Path(payload.get("vocal") or (out_dir / "vocal.wav"))
        acc_wav = Path(payload.get("accompaniment") or (out_dir / "accompaniment.wav"))
        if not vocal_wav.is_file() or not acc_wav.is_file():
            raise MusicEngineError("engine_failed", "vocal separator finished without vocal/accompaniment WAV files")

        return SeparationResult(
            vocal_wav=vocal_wav,
            accompaniment_wav=acc_wav,
            device_used=str(payload.get("device_used") or self.config.device or "auto"),
            engine_version=str(payload.get("audio_separator_version") or "0.49.1"),
            torch_version=str(payload.get("torch_version") or "unknown"),
            wall_s=float(payload.get("wall_s") or 0.0),
            peak_vram_mib=float(payload.get("peak_vram_mib") or 0.0),
            model_file=MODEL_FILENAME,
            model_bytes=int(model_bytes),
            model_sha256=model_sha,
            yaml_file=YAML_FILENAME,
            yaml_sha256=yaml_sha,
        )

    def _file_sha256(self, path: Path) -> str:
        st = path.stat()
        cached = self._hashes.lookup(path, st.st_size, st.st_mtime_ns)
        if cached:
            return cached
        digest = sha256_file(path)
        self._hashes.store(path, st.st_size, st.st_mtime_ns, digest)
        return digest


def _parse_result_json(lines: List[str]) -> Dict[str, Any]:
    for line in reversed(lines):
        if line.startswith("RESULT_JSON:"):
            try:
                data = json.loads(line[len("RESULT_JSON:"):])
                if isinstance(data, dict):
                    return data
            except ValueError as exc:
                raise MusicEngineError("engine_failed", f"vocal separator returned bad RESULT_JSON: {exc}") from None
    raise MusicEngineError("engine_failed", "vocal separator exited without RESULT_JSON output")
