"""
Device Context Collector

Automatically collects device and system information and stores it
in a separate device_context.json file with structured fields.
Supports Windows, Linux, and macOS.
"""

import platform
import sys
import os
import shutil
import re
import json
from typing import Dict, List, Optional, Any
from datetime import datetime, timezone
from pathlib import Path

try:
    import psutil
    PSUTIL_AVAILABLE = True
except ImportError:
    PSUTIL_AVAILABLE = False

from dpc_protocol.paths import dpc_home, resolve_module_home

_INITIAL_DPC_HOME = dpc_home()
DPC_HOME_DIR = _INITIAL_DPC_HOME
from dpc_protocol.pcm_core import (
    PersonalContext,
    Topic,
    KnowledgeEntry,
    KnowledgeSource,
)


# Linux only: the DRM cards the kernel exposes, read for `hardware.display`.
# A module global so a test can point it at a fake tree.
_DRM_ROOT = Path("/sys/class/drm")
_PCI_VENDORS = {"0x8086": "intel", "0x1002": "amd", "0x10de": "nvidia"}


def _read_sysfs_text(path: Path) -> Optional[str]:
    """The stripped text of a sysfs file; None when it cannot be read."""
    try:
        return path.read_text(encoding="ascii", errors="replace").strip()
    except OSError:
        return None


def _drm_card_driver(device: Path) -> Optional[str]:
    """The kernel driver bound to a DRM card's device (`i915`, `nvidia`, ...):
    the name `device/driver` links to, else the `DRIVER=` line of
    `device/uevent`; None when neither says."""
    try:
        name = Path(os.readlink(device / "driver")).name
        if name:
            return name
    except (OSError, ValueError, NotImplementedError):
        pass
    uevent = _read_sysfs_text(device / "uevent")
    for line in (uevent or "").splitlines():
        if line.startswith("DRIVER="):
            return line[len("DRIVER="):].strip() or None
    return None


def read_drm_cards(drm_root: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Each DRM card under `drm_root` (`/sys/class/drm`), in card order:
    its name, kernel driver, vendor, PCI vendor and device ids, and whether
    one of its connectors is connected (`drives_display`). A key whose value
    cannot be read is left out; no tree, or no card, is an empty list."""
    root = drm_root if drm_root is not None else _DRM_ROOT
    try:
        entries = [p.name for p in root.iterdir()]
    except OSError:
        return []
    card_names = sorted(
        (n for n in entries if re.fullmatch(r"card\d+", n)),
        key=lambda n: int(n[len("card"):]),
    )
    cards: List[Dict[str, Any]] = []
    for name in card_names:
        connectors = [n for n in entries if n.startswith(name + "-")]
        drives_display = any(
            _read_sysfs_text(root / c / "status") == "connected" for c in connectors
        )
        device = root / name / "device"
        card: Dict[str, Any] = {"card": name}
        driver = _drm_card_driver(device)
        if driver:
            card["driver"] = driver
        vendor_id = (_read_sysfs_text(device / "vendor") or "").lower()
        if vendor_id:
            card["vendor"] = _PCI_VENDORS.get(vendor_id, "other")
            card["pci_vendor_id"] = vendor_id
        device_id = (_read_sysfs_text(device / "device") or "").lower()
        if device_id:
            card["pci_device_id"] = device_id
        card["drives_display"] = drives_display
        cards.append(card)
    return cards


def parse_nvidia_display_active(stdout: str) -> List[Optional[bool]]:
    """`nvidia-smi --query-gpu=display_active --format=csv,noheader`, one
    entry per GPU line: True for Enabled, False for Disabled, None for
    anything else ([N/A], an error text)."""
    values: List[Optional[bool]] = []
    for line in stdout.splitlines():
        word = line.strip().lower()
        if not word:
            continue
        values.append(True if word == "enabled" else False if word == "disabled" else None)
    return values


def _device_probe(cmd, **kwargs):
    """`subprocess.run(cmd, capture_output=True, **kwargs)`, registered as a
    `device_probe` (ADR-046 point 5). Imported at the call: the tools package
    loads the whole agent package with it."""
    from .dpc_agent.tools.process import run_probe

    return run_probe(cmd, launcher="device_probe", **kwargs)


class DeviceContextCollector:
    """Collects device/system information and generates device_context.json."""

    SCHEMA_VERSION = "1.1"
    COLLECTOR_VERSION = "1.0"

    def __init__(self, settings=None, stop_event=None):
        self.settings = settings
        self.device_file = resolve_module_home(DPC_HOME_DIR, _INITIAL_DPC_HOME) / "device_context.json"
        # The backend's stop, when the collection runs beside a live backend:
        # once set, the probes left are skipped and nothing is written.
        self._stop_event = stop_event
        self._stopped = False

    def _probe(self, cmd, **kwargs):
        """`_device_probe`, refused once the backend's stop began. Every probe
        site swallows its exceptions, so the refusal is also remembered here:
        a collection that lost its probes to the stop must not be saved."""
        from .process_registry import ProcessRegistryClosed

        if self._stop_event is not None and self._stop_event.is_set():
            self._stopped = True
            raise ProcessRegistryClosed("the backend is stopping; it starts no new process")
        try:
            return _device_probe(cmd, **kwargs)
        except ProcessRegistryClosed:
            self._stopped = True
            raise

    def read_saved(self) -> Optional[Dict[str, Any]]:
        """device_context.json as the last collection left it; None when there
        is none yet. Raises when the file is there but is not a JSON object."""
        try:
            with open(self.device_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except FileNotFoundError:
            return None
        if not isinstance(data, dict):
            raise ValueError(f"{self.device_file.name} holds a {type(data).__name__}, not an object")
        return data

    def collect_and_save(self) -> Path:
        """Collect device info and save to device_context.json.

        The file is replaced in one step (a temp file and `os.replace`), so a
        reader sees the previous collection or this one, never half of it.
        Raises `ProcessRegistryClosed`, and writes nothing, when the backend's
        stop began while the probes ran.

        Returns:
            Path to device_context.json file
        """
        from .conversation_monitor import atomic_write_text
        from .process_registry import ProcessRegistryClosed

        device_context = self._generate_device_context()

        if self._stopped or (self._stop_event is not None and self._stop_event.is_set()):
            raise ProcessRegistryClosed(
                "the backend is stopping; device_context.json keeps the previous collection"
            )

        atomic_write_text(self.device_file, json.dumps(device_context, indent=2, ensure_ascii=False))

        return self.device_file

    def _generate_device_context(self) -> Dict[str, Any]:
        """Generate structured device context dictionary."""
        # Load existing file to preserve created_at
        created_at = None
        if self.device_file.exists():
            try:
                with open(self.device_file, 'r', encoding='utf-8') as f:
                    old_data = json.load(f)
                    created_at = old_data.get("created_at")
            except Exception:
                pass

        timestamp = datetime.now(timezone.utc).isoformat()

        device_context = {
            "schema_version": self.SCHEMA_VERSION,
            "created_at": created_at or timestamp,
            "last_updated": timestamp,
            "collection_timestamp": timestamp,
            "hardware": self._collect_hardware(),
            "software": self._collect_software(),
            "metadata": {
                "collector_version": self.COLLECTOR_VERSION,
                "auto_collected": True,
                "privacy_level": "detailed"
            },
            "special_instructions": self._generate_special_instructions()
        }

        return device_context

    def _generate_special_instructions(self) -> Dict[str, Any]:
        """Generate special instructions block for AI interpretation.

        Returns comprehensive rules for how AI systems should interpret
        and use the device context data, including privacy guidelines,
        capability inference rules, and platform-specific advice.
        """
        return {
            "interpretation": {
                "privacy_tiers": (
                    "ram_tier and free_tier are privacy-rounded values. "
                    "Use exact ram_gb/free_gb only when precise calculations are required. "
                    "Always present the tier value to users for privacy."
                ),
                "capability_inference": (
                    "Map GPU specifications to AI model capabilities using these guidelines: "
                    "<12GB VRAM → models up to 7B parameters, "
                    "12GB VRAM → models up to 13B parameters, "
                    "16GB VRAM → models up to 20B parameters, "
                    "24GB VRAM → models up to 70B parameters (with quantization). "
                    "Consider compute_capability for NVIDIA GPUs: "
                    ">=7.0 for modern frameworks, >=8.0 for advanced features."
                ),
                "version_compatibility": (
                    "Match CUDA version with PyTorch/TensorFlow requirements. "
                    "CUDA 11.x requires PyTorch <2.0, CUDA 12.x requires PyTorch >=2.0. "
                    "Warn about potential driver updates if model inference fails with compatibility errors."
                ),
                "platform_specificity": (
                    "Consider os.family when suggesting commands and tools: "
                    "Windows → PowerShell/cmd/winget, "
                    "Linux → bash/apt/yum, "
                    "Darwin (macOS) → zsh/brew. "
                    "If Windows has WSL detected (check dev_tools for 'wsl'), "
                    "suggest Linux commands as an option."
                )
            },
            "privacy": {
                "sensitive_paths": (
                    "Never share or suggest sharing full file paths for executables "
                    "(python.executable, shell paths, etc.). Only share version numbers and tool names. "
                    "File paths may reveal usernames, directory structures, or organizational information."
                ),
                "optional_fields": (
                    "The ai_models array requires explicit opt-in via collect_ai_models=true in [system] config. "
                    "If this array is empty or missing, DO NOT assume the user has no AI models installed—"
                    "they may have disabled collection for privacy. "
                    "Always check metadata.privacy_level and respect the user's choice."
                ),
                "default_sharing": (
                    "By default, only software.os and software.dev_tools should be shared with peers "
                    "unless explicit firewall allow rules exist. Hardware specifications (GPU, RAM, storage) "
                    "require explicit authorization via device_context.json:hardware.* = allow rules "
                    "in .dpc_access file."
                )
            },
            "update_protocol": {
                "auto_refresh": (
                    "Device context is automatically refreshed on every client startup. "
                    "If you detect an error related to outdated drivers, missing tools, or changed hardware, "
                    "suggest the user restart the DPC-Client service to refresh device context. "
                    "Major updates (OS upgrade, driver update, new GPU) should trigger manual recollection."
                ),
                "opt_in_features": (
                    "To enable AI model collection (ai_models array), users must set collect_ai_models=true "
                    "in the [system] section of config.ini. This is disabled by default for privacy. "
                    "Do not automatically enable this feature."
                ),
                "staleness_check": (
                    "If collection_timestamp is more than 7 days old, recommend restarting the client "
                    "to refresh device context. For hardware changes (new GPU, RAM upgrade), "
                    "context will remain stale until next restart."
                )
            },
            "usage_scenarios": {
                "local_inference": (
                    "When recommending local AI models, consider both GPU VRAM and the ai_models list (if present). "
                    "Prioritize models the user already has installed. For new model suggestions, "
                    "ensure VRAM requirements are met with 20% safety margin for OS overhead."
                ),
                "remote_inference": (
                    "When suggesting compute offloading to peers, match the peer's GPU VRAM to the model requirements. "
                    "Check both requester's and peer's device context. If a peer has superior hardware "
                    "(more VRAM, newer compute capability), suggest offloading. "
                    "If peer's hardware is similar or inferior, keep inference local."
                ),
                "dev_environment": (
                    "When suggesting package installations, check software.package_managers and prioritize "
                    "the user's available tools. Order of preference: poetry > pip for Python, "
                    "npm > yarn for JavaScript, cargo for Rust. "
                    "Provide fallback commands if the preferred manager isn't available."
                ),
                "cross_platform": (
                    "Detect the user's OS and provide platform-native instructions. "
                    "For Windows users with WSL (detected via dev_tools), offer both Windows-native and WSL/Linux commands. "
                    "For macOS, prefer Homebrew when available. "
                    "For Linux, detect package manager from package_managers list (apt, yum, pacman, etc.)."
                )
            }
        }

    def _collect_hardware(self) -> Dict[str, Any]:
        """Collect hardware information."""
        hardware = {}

        # CPU
        cpu_info = self._collect_cpu_info()
        if cpu_info:
            hardware["cpu"] = cpu_info

        # Memory
        memory_info = self._collect_memory_info()
        if memory_info:
            hardware["memory"] = memory_info

        # GPU
        gpu_info = self._collect_gpu_info()
        if gpu_info:
            hardware["gpu"] = gpu_info

        # Which adapter drives the screen (Linux only); the desktop shell
        # reads it before it creates the webview.
        display_info = self._collect_display_info()
        if display_info:
            hardware["display"] = display_info

        # Storage
        storage_info = self._collect_storage_info()
        if storage_info:
            hardware["storage"] = storage_info

        return hardware

    def _collect_software(self) -> Dict[str, Any]:
        """Collect software information."""
        software = {}

        # Operating System
        software["os"] = {
            "family": platform.system(),
            "version": platform.release(),
            "build": platform.version(),
            "platform": platform.platform(),
            "architecture": platform.architecture()[0]
        }

        # Runtime (version only - no executable paths for privacy and cross-platform compatibility)
        software["runtime"] = {
            "python": {
                "version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
                "major": sys.version_info.major,
                "minor": sys.version_info.minor,
                "patch": sys.version_info.micro
            }
        }

        # Shell
        shell_type = self._detect_shell()
        if shell_type:
            software["shell"] = {"type": shell_type}

        # Dev tools
        dev_tools = self._detect_dev_tools()
        if dev_tools:
            software["dev_tools"] = dev_tools

        # Package managers
        package_managers = self._detect_package_managers()
        if package_managers:
            software["package_managers"] = package_managers

        # AI models (opt-in)
        if self.settings and self.settings.get('system', 'collect_ai_models', 'false').lower() in ('true', '1', 'yes'):
            ai_models = self._scan_ai_models()
            if ai_models:
                software["ai_models"] = ai_models

        return software

    def _collect_cpu_info(self) -> Optional[Dict[str, Any]]:
        """Collect CPU information."""
        cpu_info = {
            "architecture": platform.machine(),
            "processor": platform.processor(),
        }

        if PSUTIL_AVAILABLE:
            try:
                cpu_info["cores_physical"] = psutil.cpu_count(logical=False)
                cpu_info["cores_logical"] = psutil.cpu_count(logical=True)
            except Exception:
                pass

        return cpu_info if cpu_info else None

    def _collect_memory_info(self) -> Optional[Dict[str, Any]]:
        """Collect memory (RAM) information."""
        if not PSUTIL_AVAILABLE:
            return None

        try:
            vm = psutil.virtual_memory()
            ram_gb = vm.total / (1024**3)

            # Determine tier (rounded to power of 2)
            ram_tiers = [4, 8, 16, 32, 64, 128, 256]
            ram_tier = min(ram_tiers, key=lambda x: abs(x - ram_gb))

            return {
                "ram_gb": round(ram_gb, 2),
                "ram_tier": f"{ram_tier}GB",
                "total_bytes": vm.total,
                "comment": "ram_tier rounded to nearest power-of-2 for privacy"
            }
        except Exception:
            return None

    def _collect_gpu_info(self) -> Optional[Dict[str, Any]]:
        """Collect GPU information (cross-platform)."""
        # Try NVIDIA first (Windows, Linux, macOS)
        nvidia_gpu = self._detect_nvidia_gpu()
        if nvidia_gpu:
            return nvidia_gpu

        # Try AMD (Linux)
        if platform.system() == "Linux":
            amd_gpu = self._detect_amd_gpu()
            if amd_gpu:
                return amd_gpu

        # Try Apple Silicon (macOS)
        if platform.system() == "Darwin":
            apple_gpu = self._detect_apple_gpu()
            if apple_gpu:
                return apple_gpu

        # Try Intel/Generic (Linux)
        if platform.system() == "Linux":
            generic_gpu = self._detect_generic_gpu_linux()
            if generic_gpu:
                return generic_gpu

        return None

    def _detect_nvidia_gpu(self) -> Optional[Dict[str, Any]]:
        """Detect NVIDIA GPU with detailed information."""
        if not shutil.which('nvidia-smi'):
            return None

        try:
            # Query GPU info: name, memory.total, driver_version
            result = self._probe(
                ['nvidia-smi', '--query-gpu=name,memory.total,driver_version',
                 '--format=csv,noheader,nounits'],
                text=True,
                timeout=5
            )

            if result.returncode == 0:
                # Parse output: "NVIDIA GeForce RTX 3060, 12288, 576.28"
                parts = [p.strip() for p in result.stdout.strip().split(',')]
                if len(parts) >= 3:
                    model = parts[0]
                    vram_mib = int(parts[1])
                    driver_version = parts[2]

                    gpu_info = {
                        "type": "nvidia",
                        "model": model,
                        "vram_mib": vram_mib,
                        "vram_gb": round(vram_mib / 1024, 1),
                        "driver_version": driver_version
                    }

                    # Try to get CUDA version
                    cuda_version = self._detect_cuda_version()
                    if cuda_version:
                        gpu_info["cuda_version"] = cuda_version

                    # Try to get compute capability
                    compute_cap = self._detect_nvidia_compute_capability()
                    if compute_cap:
                        gpu_info["compute_capability"] = compute_cap

                    return gpu_info
        except Exception:
            pass

        return None

    def _collect_display_info(self) -> Optional[Dict[str, Any]]:
        """`hardware.display` on Linux: the DRM cards and which of them has a
        connected connector, plus nvidia-smi's `display_active` per GPU when
        nvidia-smi answers. None on Windows and macOS, and when no card drives
        a display (no `/sys/class/drm`, nothing connected)."""
        if platform.system() != "Linux":
            return None
        try:
            cards = read_drm_cards()
            if not any(card.get("drives_display") for card in cards):
                return None
            display: Dict[str, Any] = {"cards": cards}
            active = self._detect_nvidia_display_active()
            if active:
                display["nvidia_display_active"] = active
            return display
        except Exception:
            return None

    def _detect_nvidia_display_active(self) -> Optional[List[Optional[bool]]]:
        """nvidia-smi's `display_active` per GPU; None without nvidia-smi or
        when it fails."""
        if not shutil.which('nvidia-smi'):
            return None
        try:
            result = self._probe(
                ['nvidia-smi', '--query-gpu=display_active', '--format=csv,noheader'],
                text=True,
                timeout=2
            )
            if result.returncode == 0:
                return parse_nvidia_display_active(result.stdout) or None
        except Exception:
            pass
        return None

    def _detect_cuda_version(self) -> Optional[str]:
        """Detect CUDA version if nvcc is available."""
        if not shutil.which('nvcc'):
            return None

        try:
            result = self._probe(
                ['nvcc', '--version'],
                text=True,
                timeout=2
            )
            # Look for "release 12.8" pattern
            match = re.search(r'release\s+(\d+\.\d+)', result.stdout)
            if match:
                return match.group(1)
        except Exception:
            pass

        return None

    def _detect_nvidia_compute_capability(self) -> Optional[str]:
        """Detect NVIDIA compute capability."""
        if not shutil.which('nvidia-smi'):
            return None

        try:
            result = self._probe(
                ['nvidia-smi', '--query-gpu=compute_cap', '--format=csv,noheader'],
                text=True,
                timeout=2
            )
            if result.returncode == 0:
                return result.stdout.strip()
        except Exception:
            pass

        return None

    def _detect_amd_gpu(self) -> Optional[Dict[str, Any]]:
        """Detect AMD GPU on Linux."""
        if not shutil.which('rocm-smi'):
            return None

        try:
            result = self._probe(
                ['rocm-smi', '--showproductname'],
                text=True,
                timeout=5
            )
            if result.returncode == 0:
                # Parse rocm-smi output
                lines = result.stdout.strip().split('\n')
                for line in lines:
                    if 'GPU' in line and 'Card series' in line:
                        parts = line.split(':')
                        if len(parts) >= 2:
                            return {
                                "type": "amd",
                                "model": parts[1].strip()
                            }
        except Exception:
            pass

        return None

    def _detect_apple_gpu(self) -> Optional[Dict[str, Any]]:
        """Detect Apple GPU on macOS."""
        if platform.machine() == "arm64":
            # Apple Silicon (M1, M2, M3, etc.)
            return {
                "type": "apple_silicon",
                "model": "Apple Silicon GPU (Metal)",
                "api": "Metal"
            }
        else:
            # Intel Mac
            return {
                "type": "intel",
                "model": "Intel Integrated GPU (Metal)",
                "api": "Metal"
            }

    def _detect_generic_gpu_linux(self) -> Optional[Dict[str, Any]]:
        """Detect GPU using lspci on Linux."""
        if not shutil.which('lspci'):
            return None

        try:
            result = self._probe(
                ['lspci'],
                text=True,
                timeout=5
            )
            if result.returncode == 0:
                # Look for VGA or 3D controller
                for line in result.stdout.split('\n'):
                    if 'VGA' in line or '3D controller' in line:
                        # Extract GPU model
                        parts = line.split(':')
                        if len(parts) >= 3:
                            model = parts[2].strip()
                            gpu_type = "unknown"
                            if 'Intel' in model:
                                gpu_type = "intel"
                            elif 'AMD' in model or 'ATI' in model:
                                gpu_type = "amd"
                            elif 'NVIDIA' in model:
                                gpu_type = "nvidia"

                            return {
                                "type": gpu_type,
                                "model": model
                            }
        except Exception:
            pass

        return None

    def _collect_storage_info(self) -> Optional[Dict[str, Any]]:
        """Collect storage (disk) information."""
        if not PSUTIL_AVAILABLE:
            return None

        try:
            disk = psutil.disk_usage('/')
            free_gb = disk.free / (1024**3)
            total_gb = disk.total / (1024**3)

            # Determine free space tier
            if free_gb < 10:
                free_tier = "<10GB"
            elif free_gb < 50:
                free_tier = "10-50GB"
            elif free_gb < 100:
                free_tier = "50-100GB"
            else:
                free_tier = "100GB+"

            storage_info = {
                "free_gb": round(free_gb, 2),
                "total_gb": round(total_gb, 2),
                "free_tier": free_tier,
                "used_percent": disk.percent
            }

            # Try to detect SSD vs HDD (platform-specific)
            disk_type = self._detect_disk_type()
            if disk_type:
                storage_info["type"] = disk_type

            return storage_info
        except Exception:
            return None

    def _detect_disk_type(self) -> Optional[str]:
        """Detect if disk is SSD or HDD (best effort)."""
        system = platform.system()

        if system == "Linux":
            # Check /sys/block for rotational flag
            try:
                # This is a simplified check - would need to map mount point to device
                result = self._probe(
                    ['lsblk', '-d', '-o', 'name,rota'],
                    text=True,
                    timeout=2
                )
                if result.returncode == 0:
                    # 0 = SSD, 1 = HDD
                    if ' 0' in result.stdout:
                        return "SSD"
                    elif ' 1' in result.stdout:
                        return "HDD"
            except Exception:
                pass
        elif system == "Darwin":
            # macOS - check if APFS (usually SSD)
            try:
                result = self._probe(
                    ['diskutil', 'info', '/'],
                    text=True,
                    timeout=2
                )
                if 'Solid State' in result.stdout:
                    return "SSD"
            except Exception:
                pass

        # Windows detection is complex, return generic
        if system == "Windows":
            return "SSD/HDD"

        return None

    def _detect_shell(self) -> Optional[str]:
        """Detect the current shell type."""
        shell = os.environ.get('SHELL', '')
        if shell:
            # Unix-like systems
            return Path(shell).name
        else:
            # Windows systems
            if os.environ.get('PSModulePath'):
                return 'powershell'
            else:
                return 'cmd'

    def _detect_dev_tools(self) -> Dict[str, str]:
        """Detect common dev tools (major.minor version only)."""
        tools = {}

        check_list = [
            ('git', ['git', '--version']),
            ('docker', ['docker', '--version']),
            ('node', ['node', '--version']),
            ('npm', ['npm', '--version']),
            ('rustc', ['rustc', '--version']),
            ('cargo', ['cargo', '--version']),
            ('go', ['go', 'version']),
            ('java', ['java', '-version']),
            ('gcc', ['gcc', '--version']),
            ('clang', ['clang', '--version']),
            ('make', ['make', '--version']),
            ('cmake', ['cmake', '--version']),
        ]

        for tool_name, version_cmd in check_list:
            if shutil.which(tool_name):
                try:
                    result = self._probe(
                        version_cmd,
                        text=True,
                        timeout=2
                    )
                    version_str = result.stdout + result.stderr
                    # Extract major.minor only
                    match = re.search(r'(\d+\.\d+)', version_str)
                    if match:
                        tools[tool_name] = match.group(1)
                    else:
                        tools[tool_name] = "installed"
                except Exception:
                    tools[tool_name] = "installed"

        return tools

    def _detect_package_managers(self) -> List[str]:
        """Detect installed package managers."""
        managers = []

        # Python
        if shutil.which('pip'): managers.append('pip')
        if shutil.which('pipenv'): managers.append('pipenv')
        if shutil.which('poetry'): managers.append('poetry')
        if shutil.which('conda'): managers.append('conda')

        # Node.js
        if shutil.which('npm'): managers.append('npm')
        if shutil.which('yarn'): managers.append('yarn')
        if shutil.which('pnpm'): managers.append('pnpm')

        # Rust
        if shutil.which('cargo'): managers.append('cargo')

        # System (Linux)
        if shutil.which('apt'): managers.append('apt')
        elif shutil.which('apt-get'): managers.append('apt-get')
        if shutil.which('yum'): managers.append('yum')
        if shutil.which('dnf'): managers.append('dnf')
        if shutil.which('pacman'): managers.append('pacman')
        if shutil.which('zypper'): managers.append('zypper')

        # System (macOS)
        if shutil.which('brew'): managers.append('brew')
        if shutil.which('port'): managers.append('port')

        # System (Windows)
        if shutil.which('choco'): managers.append('choco')
        if shutil.which('winget'): managers.append('winget')
        if shutil.which('scoop'): managers.append('scoop')

        return managers

    def _scan_ai_models(self) -> Optional[Dict[str, List[str]]]:
        """Scan for locally available AI models (opt-in)."""
        models = {}

        # Ollama
        ollama_models = self._scan_ollama_models()
        if ollama_models:
            models["ollama"] = ollama_models

        # Could add: LM Studio, GPT4All, etc.

        return models if models else None

    def _scan_ollama_models(self) -> List[str]:
        """Scan for locally available Ollama models."""
        if not shutil.which('ollama'):
            return []

        try:
            result = self._probe(
                ['ollama', 'list'],
                text=True,
                timeout=5
            )
            if result.returncode == 0:
                lines = result.stdout.strip().split('\n')
                if len(lines) > 1:
                    # Skip header line
                    models = []
                    for line in lines[1:]:
                        parts = line.split()
                        if parts:
                            models.append(parts[0])
                    return models
        except Exception:
            pass

        return []

    def update_personal_context_reference(self, context: PersonalContext) -> PersonalContext:
        """Update personal.json to reference device_context.json.

        Args:
            context: Existing PersonalContext object

        Returns:
            Updated PersonalContext with device_context reference
        """
        timestamp = datetime.now(timezone.utc).isoformat()

        # Add reference in metadata
        if not hasattr(context, 'metadata') or context.metadata is None:
            context.metadata = {}

        if "external_contexts" not in context.metadata:
            context.metadata["external_contexts"] = {}

        context.metadata["external_contexts"]["device_context"] = {
            "file": "device_context.json",
            "description": "Hardware and software environment context",
            "last_updated": timestamp
        }

        # Remove old device_system_info topic if it exists
        if hasattr(context, 'knowledge') and "device_system_info" in context.knowledge:
            # Create a minimal pointer entry
            entry = KnowledgeEntry(
                content=f"Device and system information is stored in device_context.json (structured format)",
                tags=["system", "device", "external-reference", "auto-collected"],
                source=KnowledgeSource(
                    type="import",
                    timestamp=timestamp,
                    sources_cited=["device_context_collector"],
                    confidence_score=1.0,
                ),
                confidence=1.0,
                last_updated=timestamp,
                usage_count=0,
                effectiveness_score=1.0,
            )

            topic = Topic(
                summary="Device context stored in device_context.json",
                entries=[entry],
                key_books=[],
                preferred_authors=[],
                mastery_level="beginner",
                learning_strategies=[],
                version=1,
                created_at=timestamp,
                last_modified=timestamp,
            )

            context.knowledge["device_system_info"] = topic

        return context


# Usage example for testing
if __name__ == "__main__":
    collector = DeviceContextCollector()
    device_file = collector.collect_and_save()

    print(f"=== Device context saved to {device_file} ===")

    # Display collected data
    with open(device_file, 'r', encoding='utf-8') as f:
        device_context = json.load(f)

    print(json.dumps(device_context, indent=2))
