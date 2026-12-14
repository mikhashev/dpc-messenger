"""`install_optional_extra`: an optional extra (voice-memory, graph-ner) added by uv after the owner agrees.

The command raises the model download consent dialog under the extra's own name; the confirm
(`download_model`) runs `uv sync --frozen --extra <name> --inexact --no-dev` in dpc-client/core
through `run_supervised` as the subsystem `uv_sync`. Where DPC cannot run uv, or the dry run
would replace a package the running backend may hold, the answer is a refusal carrying the
terminal command. No real `uv sync` runs here: every uv call is a fake runner, and the one real
spawn is the current interpreter given uv's arguments (it fails at once, and is registered).
"""

import asyncio
import sys
from types import SimpleNamespace

import pytest

from dpc_client_core import process_registry
from dpc_client_core.local_api import ALLOWED_COMMANDS
from dpc_client_core.managers import optional_extra_fetcher as fetcher
from dpc_client_core.model_download_service import (
    GRAPH_NER_COMMAND,
    VOICE_MEMORY_COMMAND,
    ModelDownloadService,
    _OTHER_DOWNLOADS,
)
from dpc_client_core.service import CoreService
from dpc_client_core.settings import Settings

EXTRAS = ["voice-memory", "graph-ner"]

PLAN_ADDS = """Would use project environment at: .venv
Found up-to-date lockfile at: uv.lock
Would download 2 packages
Would install 3 packages
 + torch==2.11.0+cu128
 + faiss-cpu==1.14.3
 + six==1.17.0
"""

PLAN_REPLACES = """Would uninstall 1 package
Would install 2 packages
 - idna==3.18
 + idna==3.6
 + torch==2.11.0+cu128
"""

INSTALL_LINES = [
    "Resolved 182 packages in 1ms",
    "Downloading torch (2.5GiB)",
    "Downloading faiss-cpu (16.0MiB)",
    " Downloaded faiss-cpu",
    " Downloaded torch",
    "Prepared 3 packages in 40s",
    "Installed 3 packages in 9s",
]


class FakeApi:
    def __init__(self):
        self.events = []

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))

    def named(self, name):
        return [p for n, p in self.events if n == name]


class FakeRunner:
    """Stands in for `run_supervised`: records each call, answers the dry run with `plan` and the
    install with `install_rc`, feeding `lines` to the install's stderr reader."""

    def __init__(self, plan=PLAN_ADDS, plan_rc=0, install_rc=0, lines=INSTALL_LINES, install_stderr=""):
        self.calls = []
        self.plan, self.plan_rc, self.install_rc = plan, plan_rc, install_rc
        self.lines, self.install_stderr = lines, install_stderr

    def __call__(self, cmd, **kwargs):
        self.calls.append((list(cmd), kwargs))
        if "--dry-run" in cmd:
            return SimpleNamespace(returncode=self.plan_rc, stdout="", stderr=self.plan, timed_out=False, killed="")
        reader = kwargs.get("on_stderr")
        for line in self.lines:
            if reader:
                reader(line)
        return SimpleNamespace(returncode=self.install_rc, stdout="", stderr=self.install_stderr,
                               timed_out=False, killed="")


LOCK = """version = 1

[[package]]
name = "dpc-client-core"
version = "0.1.0"
source = { editable = "." }

[[package]]
name = "torch"
version = "2.11.0+cu128"
source = { registry = "https://download.pytorch.org/whl/cu128" }
wheels = [
    { url = "https://example.invalid/torch-2.11.0%2Bcu128-cp312-cp312-win_amd64.whl", hash = "sha256:00" },
    { url = "https://example.invalid/torch-2.11.0%2Bcu128-cp312-cp312-manylinux_2_28_x86_64.whl", hash = "sha256:01" },
]

[[package]]
name = "faiss-cpu"
version = "1.14.3"
source = { registry = "https://pypi.org/simple" }
wheels = [
    { url = "https://example.invalid/faiss_cpu-1.14.3-cp312-cp312-win_amd64.whl", hash = "sha256:02", size = 16000000 },
    { url = "https://example.invalid/faiss_cpu-1.14.3-cp312-cp312-manylinux_2_28_x86_64.whl", hash = "sha256:03", size = 17000000 },
]

[[package]]
name = "six"
version = "1.17.0"
source = { registry = "https://pypi.org/simple" }
sdist = { url = "https://example.invalid/six-1.17.0.tar.gz", hash = "sha256:04", size = 34000 }
wheels = [
    { url = "https://example.invalid/six-1.17.0-py2.py3-none-any.whl", hash = "sha256:05", size = 11000 },
]
"""

WIN_RANKS = {"cp312-cp312-win_amd64": 0, "py3-none-any": 5}
LINUX_RANKS = {"cp312-cp312-manylinux_2_28_x86_64": 0, "py3-none-any": 5}


@pytest.fixture(autouse=True)
def environment(tmp_path, monkeypatch):
    """The extras' environment is a folder under tmp_path: the install marker never lands in the
    real venv."""
    folder = tmp_path / "venv"
    folder.mkdir()
    for extra in fetcher.EXTRAS.values():
        monkeypatch.setattr(extra, "location", lambda: str(folder))
    return folder


@pytest.fixture
def checkout(tmp_path):
    """A fake dpc-client/core: pyproject naming the project, uv.lock with sized wheels."""
    project = tmp_path / "core"
    project.mkdir()
    (project / "pyproject.toml").write_text('[project]\nname = "dpc-client-core"\n', encoding="utf-8")
    (project / "uv.lock").write_text(LOCK, encoding="utf-8")
    return project


@pytest.fixture
def placed(checkout, monkeypatch):
    """`where_to_install` answers the fake checkout with a uv that is there."""
    place = fetcher.Place(uv="/opt/uv/bin/uv", project=checkout, environment=checkout / ".venv")
    monkeypatch.setattr(fetcher, "where_to_install", lambda command, **kw: place)
    return place


class TestOnlyTheKnownExtrasReachUv:
    @pytest.mark.parametrize("name", EXTRAS)
    def test_a_known_extra_is_found(self, name):
        assert fetcher.for_name(name).EXTRA == name

    @pytest.mark.parametrize("name", ["torch", "voice-memory; rm -rf /", " voice-memory", "VOICE-MEMORY",
                                      "", None, 3, "browser", "graph-grafeo"])
    def test_anything_else_is_refused_as_unknown(self, name):
        with pytest.raises(fetcher.InstallRefused) as refused:
            fetcher.for_name(name)
        assert refused.value.code == "unknown_extra"

    @pytest.mark.asyncio
    async def test_the_command_refuses_an_unknown_extra_without_running_anything(self, monkeypatch):
        ran = []
        monkeypatch.setattr(fetcher, "_run_supervised", lambda *a, **k: ran.append(a))
        host = SimpleNamespace(model_download_service=None)
        answer = await CoreService.install_optional_extra(host, "torch==2.0")
        assert answer["status"] == "error" and answer["code"] == "unknown_extra"
        assert ran == []

    def test_the_terminal_commands_are_the_extras_own(self):
        assert VOICE_MEMORY_COMMAND == fetcher.VOICE_MEMORY.COMMAND == "uv sync --extra voice-memory --inexact"
        assert GRAPH_NER_COMMAND == fetcher.GRAPH_NER.COMMAND == "uv sync --extra graph-ner --inexact"

    def test_both_extras_are_download_modules_under_their_own_names(self):
        for name in EXTRAS:
            assert _OTHER_DOWNLOADS[name] is fetcher.EXTRAS[name]

    def test_the_command_is_a_slow_local_api_command(self):
        assert "install_optional_extra" in ALLOWED_COMMANDS
        assert getattr(CoreService.install_optional_extra, "dpc_slow", False)

    def test_uv_sync_is_a_subsystem_of_the_registry(self):
        assert fetcher.LAUNCHER in process_registry.SUBSYSTEMS


class TestTheUvCommand:
    @pytest.mark.parametrize("name", EXTRAS)
    def test_the_install_keeps_the_lock_removes_nothing_and_skips_the_dev_group(self, name):
        assert fetcher.for_name(name).uv_args("uv", dry_run=False) == [
            "uv", "sync", "--frozen", "--extra", name, "--inexact", "--no-dev", "--color", "never"]

    @pytest.mark.parametrize("name", EXTRAS)
    def test_the_terminal_command_has_no_frozen_and_the_app_command_has_it(self, name):
        extra = fetcher.for_name(name)
        assert extra.COMMAND == f"uv sync --extra {name} --inexact"
        app = extra.uv_args("uv", dry_run=False)
        assert "--frozen" in app and "--no-dev" in app
        assert "--frozen" not in extra.COMMAND.split() and "--no-dev" not in extra.COMMAND.split()

    @pytest.mark.parametrize("name", EXTRAS)
    def test_the_plan_is_the_same_command_as_a_dry_run(self, name):
        extra = fetcher.for_name(name)
        assert extra.uv_args("uv", dry_run=True) == extra.uv_args("uv", dry_run=False) + ["--dry-run"]


class TestWhereItCanRun:
    def test_uv_run_names_its_binary_in_UV(self, tmp_path):
        binary = tmp_path / "uv.exe"
        binary.write_bytes(b"")
        assert fetcher.find_uv({"UV": str(binary)}, which=lambda n: "/elsewhere/uv") == str(binary)

    def test_a_UV_that_names_no_file_falls_back_to_PATH(self, tmp_path):
        assert fetcher.find_uv({"UV": str(tmp_path / "gone")}, which=lambda n: "/usr/bin/uv") == "/usr/bin/uv"

    def test_no_uv_anywhere_is_none(self):
        assert fetcher.find_uv({}, which=lambda n: None) is None

    def test_the_project_is_the_directory_the_package_sits_in(self):
        project = fetcher.project_dir()
        assert (project / "dpc_client_core" / "managers" / "optional_extra_fetcher.py").is_file()
        assert (project / "pyproject.toml").is_file()

    def test_a_checkout_with_uv_and_its_own_environment_is_a_place(self, checkout):
        place = fetcher.where_to_install("CMD", environ={}, which=lambda n: "/usr/bin/uv",
                                         project=checkout, prefix=str(checkout / ".venv"))
        assert place.uv == "/usr/bin/uv" and place.project == checkout

    def test_uv_absent_is_refused_with_the_terminal_command(self, checkout):
        with pytest.raises(fetcher.InstallRefused) as refused:
            fetcher.where_to_install(VOICE_MEMORY_COMMAND, environ={}, which=lambda n: None,
                                     project=checkout, prefix=str(checkout / ".venv"))
        assert refused.value.code == "uv_missing"
        assert VOICE_MEMORY_COMMAND in refused.value.message

    def test_an_installed_package_without_uv_lock_is_refused(self, checkout):
        (checkout / "uv.lock").unlink()
        with pytest.raises(fetcher.InstallRefused) as refused:
            fetcher.where_to_install("CMD", environ={}, which=lambda n: "/usr/bin/uv",
                                     project=checkout, prefix=str(checkout / ".venv"))
        assert refused.value.code == "not_this_environment"

    def test_another_project_with_a_lock_is_refused(self, checkout):
        (checkout / "pyproject.toml").write_text('[project]\nname = "dpc-hub"\n', encoding="utf-8")
        with pytest.raises(fetcher.InstallRefused) as refused:
            fetcher.where_to_install("CMD", environ={}, which=lambda n: "/usr/bin/uv",
                                     project=checkout, prefix=str(checkout / ".venv"))
        assert refused.value.code == "not_this_environment"

    def test_a_backend_running_from_another_environment_is_refused(self, checkout, tmp_path):
        with pytest.raises(fetcher.InstallRefused) as refused:
            fetcher.where_to_install("CMD", environ={}, which=lambda n: "/usr/bin/uv",
                                     project=checkout, prefix=str(tmp_path / "other-venv"))
        assert refused.value.code == "not_this_environment"
        assert "other-venv" in refused.value.message

    def test_UV_PROJECT_ENVIRONMENT_relative_to_the_project_is_the_target(self, checkout):
        place = fetcher.where_to_install("CMD", environ={"UV_PROJECT_ENVIRONMENT": "envs/dpc"},
                                         which=lambda n: "uv", project=checkout,
                                         prefix=str(checkout / "envs" / "dpc"))
        assert place.environment == checkout / "envs" / "dpc"

    def test_UV_PROJECT_ENVIRONMENT_set_elsewhere_refuses_the_default_venv(self, checkout, tmp_path):
        with pytest.raises(fetcher.InstallRefused):
            fetcher.where_to_install("CMD", environ={"UV_PROJECT_ENVIRONMENT": str(tmp_path / "x")},
                                     which=lambda n: "uv", project=checkout, prefix=str(checkout / ".venv"))


class TestThePlan:
    def test_additions_only(self):
        plan = fetcher.parse_plan(PLAN_ADDS)
        assert plan.adds == (("torch", "2.11.0+cu128"), ("faiss-cpu", "1.14.3"), ("six", "1.17.0"))
        assert plan.replaces == ()

    def test_a_replacement_is_named_and_not_an_addition(self):
        plan = fetcher.parse_plan(PLAN_REPLACES)
        assert plan.replaces == ("idna",)
        assert plan.adds == (("torch", "2.11.0+cu128"),)

    def test_a_reinstall_is_a_replacement(self):
        assert fetcher.parse_plan(" ~ numpy==2.2.6\n").replaces == ("numpy",)

    def test_a_removal_alone_is_a_replacement(self):
        assert fetcher.parse_plan(" - six==1.17.0\n").replaces == ("six",)

    def test_an_editable_package_of_the_checkout_is_exempt(self):
        text = " ~ dpc-client-core==0.1.0 (from file:///x)\n ~ dpc_protocol==0.2.0\n + six==1.17.0\n"
        plan = fetcher.parse_plan(text, exempt=["dpc-client-core", "dpc-protocol"])
        assert plan.replaces == () and plan.adds == (("six", "1.17.0"),)

    def test_tabs_and_no_leading_space_parse_alike(self):
        assert fetcher.parse_plan("+\tsix==1.17.0\n-  idna==3.18\n") == fetcher.Plan(
            adds=(("six", "1.17.0"),), replaces=("idna",))

    def test_nothing_to_do(self):
        assert fetcher.parse_plan("Checked 130 packages in 66ms\nWould make no changes\n") == fetcher.Plan((), ())

    def test_the_editable_names_come_from_the_lock(self, checkout):
        assert fetcher.editable_names(fetcher.read_lock(checkout)) == ["dpc-client-core"]


class TestThePlanRun:
    @pytest.mark.parametrize("name", EXTRAS)
    def test_the_dry_run_goes_through_run_supervised_as_uv_sync_in_the_project(self, name, placed):
        runner = FakeRunner()
        plan = fetcher.for_name(name).plan(runner=runner)
        (cmd, kw), = runner.calls
        assert cmd == fetcher.for_name(name).uv_args(placed.uv, dry_run=True)
        assert kw["cwd"] == str(placed.project)
        assert kw["launcher"] == "uv_sync" and kw["launcher_kind"] == "subsystem"
        assert kw["timeout"] == fetcher.PLAN_TIMEOUT_S
        assert len(plan.adds) == 3

    def test_a_plan_that_replaces_is_refused_naming_the_package(self, placed):
        with pytest.raises(fetcher.InstallRefused) as refused:
            fetcher.VOICE_MEMORY.plan(runner=FakeRunner(plan=PLAN_REPLACES))
        assert refused.value.code == "would_replace"
        assert "idna" in refused.value.message and VOICE_MEMORY_COMMAND in refused.value.message
        assert "stop DPC" in refused.value.message

    @pytest.mark.parametrize("said", [
        "Would install 3 packages\n  * torch 2.11.0+cu128\n",   # a plan line in a form this does not read
        "",
        "Resolved 182 packages in 1ms\nAudited 130 packages\n",
    ])
    def test_a_dry_run_it_cannot_read_is_refused(self, said, placed):
        with pytest.raises(fetcher.InstallRefused) as refused:
            fetcher.VOICE_MEMORY.plan(runner=FakeRunner(plan=said))
        assert refused.value.code == "uv_failed"
        assert VOICE_MEMORY_COMMAND in refused.value.message

    def test_nothing_to_do_is_a_plan(self, placed):
        plan = fetcher.GRAPH_NER.plan(runner=FakeRunner(plan="Checked 130 packages in 66ms\nWould make no changes\n"))
        assert plan == fetcher.Plan((), ())

    def test_a_plan_of_only_exempt_lines_is_read(self, placed):
        plan = fetcher.VOICE_MEMORY.plan(runner=FakeRunner(plan=" ~ dpc-client-core==0.1.0 (from file:///x)\n"))
        assert plan == fetcher.Plan((), ()) and plan.lines == 1

    def test_a_failed_dry_run_is_refused_with_uvs_words(self, placed):
        runner = FakeRunner(plan="error: the lockfile at uv.lock needs to be updated\n", plan_rc=2)
        with pytest.raises(fetcher.InstallRefused) as refused:
            fetcher.GRAPH_NER.plan(runner=runner)
        assert refused.value.code == "uv_failed"
        assert "needs to be updated" in refused.value.message


class TestTheSize:
    ADDS = (("torch", "2.11.0+cu128"), ("faiss-cpu", "1.14.3"), ("six", "1.17.0"))

    def test_the_lock_size_of_the_wheel_for_these_tags_and_a_head_for_an_unsized_one(self, checkout):
        asked = []

        def head(url):
            asked.append(url)
            return 2_753_189_216 if "win_amd64" in url else 820_326_880

        packages = fetcher.read_lock(checkout)
        assert fetcher.download_bytes(self.ADDS, packages, WIN_RANKS, head) == 2_753_189_216 + 16_000_000 + 11_000
        assert asked == ["https://example.invalid/torch-2.11.0%2Bcu128-cp312-cp312-win_amd64.whl"]

    def test_another_platform_picks_its_own_wheels(self, checkout):
        packages = fetcher.read_lock(checkout)
        size = fetcher.download_bytes(self.ADDS, packages, LINUX_RANKS, lambda url: 820_326_880)
        assert size == 820_326_880 + 17_000_000 + 11_000

    def test_one_unknown_size_makes_the_whole_unknown(self, checkout):
        assert fetcher.download_bytes(self.ADDS, fetcher.read_lock(checkout), WIN_RANKS, lambda url: None) is None

    def test_a_package_the_lock_does_not_hold_is_unknown(self, checkout):
        assert fetcher.download_bytes((("nothere", "1.0"),), fetcher.read_lock(checkout), WIN_RANKS) is None

    def test_no_wheel_for_these_tags_takes_the_sdist(self, checkout):
        six = [p for p in fetcher.read_lock(checkout) if p["name"] == "six"][0]
        assert fetcher.package_bytes(six, {"cp312-cp312-win_amd64": 0}) == 34_000

    def test_nothing_to_add_downloads_nothing(self, checkout):
        assert fetcher.download_bytes((), fetcher.read_lock(checkout), WIN_RANKS) == 0

    def test_without_packaging_the_size_is_unknown(self, checkout):
        assert fetcher.download_bytes(self.ADDS, fetcher.read_lock(checkout), None) is None


class TestTheInstall:
    @pytest.mark.parametrize("name", EXTRAS)
    def test_it_plans_again_then_runs_uv_with_progress(self, name, placed, monkeypatch):
        extra = fetcher.for_name(name)
        monkeypatch.setattr(extra, "missing_imports", lambda: [])
        monkeypatch.setattr(extra, "_plan", (extra._clock(), fetcher.parse_plan(PLAN_ADDS), 2_700_000_000))
        runner, reports = FakeRunner(), []
        extra.download(lambda done, total: reports.append((done, total)), runner=runner)
        (plan_cmd, _), (cmd, kw) = runner.calls
        assert "--dry-run" in plan_cmd
        assert cmd == extra.uv_args(placed.uv, dry_run=False)
        assert kw["launcher"] == "uv_sync" and kw["launcher_kind"] == "subsystem"
        assert kw["cwd"] == str(placed.project)
        assert kw["timeout"] == fetcher.INSTALL_TIMEOUT_S and 3600 <= fetcher.INSTALL_TIMEOUT_S <= 24 * 3600
        assert kw["ceiling_mb"] == 0
        faiss, torch = 16 * (1 << 20), int(2.5 * (1 << 30))
        whole = faiss + torch  # the announced sum is larger than the planned size, so the bar takes it
        assert reports == [(faiss, whole), (whole, whole), (whole, whole)]

    def test_a_replacement_found_at_the_confirm_runs_nothing(self, placed):
        runner = FakeRunner(plan=PLAN_REPLACES)
        with pytest.raises(fetcher.InstallRefused):
            fetcher.VOICE_MEMORY.download(runner=runner)
        assert len(runner.calls) == 1

    def test_a_failed_uv_names_its_error(self, placed):
        runner = FakeRunner(install_rc=2, lines=[], install_stderr=(
            "Resolved 182 packages\nerror: Failed to install: torch-2.11.0\n  Caused by: Access is denied. (os error 5)\n"))
        with pytest.raises(RuntimeError) as failed:
            fetcher.VOICE_MEMORY.download(runner=runner)
        assert "exit 2" in str(failed.value) and "Access is denied" in str(failed.value)

    def test_uv_ending_well_with_the_packages_still_missing_is_a_failure(self, placed, monkeypatch):
        monkeypatch.setattr(fetcher.GRAPH_NER, "missing_imports", lambda: ["gliner"])
        with pytest.raises(RuntimeError, match="gliner"):
            fetcher.GRAPH_NER.download(runner=FakeRunner())

    def test_a_second_install_while_one_runs_is_refused(self, placed):
        assert fetcher._INSTALL_LOCK.acquire(blocking=False)
        try:
            with pytest.raises(fetcher.InstallRefused) as refused:
                fetcher.GRAPH_NER.download(runner=FakeRunner())
            assert refused.value.code == "already_downloading"
        finally:
            fetcher._INSTALL_LOCK.release()

    def test_progress_without_a_known_size_counts_up(self):
        reports = []
        tracker = fetcher._Tracker(None, lambda d, t: reports.append((d, t)))
        for line in ("Downloading numpy (12.0MiB)", " Downloaded numpy", "Downloading x (512KiB)", "Downloaded x"):
            tracker.feed(line)
        assert reports == [(12 * (1 << 20), None), (12 * (1 << 20) + 512 * 1024, None)]

    def test_progress_ignores_a_finish_it_never_saw_start(self):
        reports = []
        tracker = fetcher._Tracker(100, lambda d, t: reports.append((d, t)))
        tracker.feed(" Downloaded six")
        assert reports == [(0, 100)]


def test_the_dry_run_is_a_registered_uv_sync_subsystem(checkout, monkeypatch):
    """The real `run_supervised`, with the current interpreter in uv's place: it fails at once
    (no script called `sync`), and the registry holds it as `uv_sync`."""
    place = fetcher.Place(uv=sys.executable, project=checkout, environment=checkout / ".venv")
    monkeypatch.setattr(fetcher, "where_to_install", lambda command, **kw: place)
    with pytest.raises(fetcher.InstallRefused) as refused:
        fetcher.VOICE_MEMORY.plan()
    assert refused.value.code == "uv_failed"
    entries = [e for e in process_registry.get_registry().entries() if e.launcher == "uv_sync"]
    assert len(entries) == 1
    assert entries[0].launcher_kind == "subsystem" and entries[0].exit_reason == "exited"
    assert "sync --frozen --extra voice-memory" in entries[0].command


@pytest.fixture
def host(tmp_path):
    settings = Settings(tmp_path / "home")
    api = FakeApi()
    service = ModelDownloadService(llm_manager=None, settings=settings, local_api=api)
    return SimpleNamespace(settings=settings, model_download_service=service, api=api)


@pytest.fixture
def missing(monkeypatch):
    for extra in fetcher.EXTRAS.values():
        monkeypatch.setattr(extra, "missing_imports", lambda: ["torch"])
        monkeypatch.setattr(extra, "_plan", None)


class TestTheCommandAndTheDialog:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", EXTRAS)
    async def test_the_press_raises_the_dialog_with_the_lock_size(self, name, host, placed, missing, monkeypatch,
                                                                  environment):
        runner = FakeRunner()
        monkeypatch.setattr(fetcher, "_run_supervised", runner)
        monkeypatch.setattr(fetcher, "_tag_ranks", lambda: WIN_RANKS)
        monkeypatch.setattr(fetcher, "head_bytes", lambda url: 2_753_189_216)
        answer = await CoreService.install_optional_extra(host, name)
        assert answer == {"status": "success", "asked": True, "installed": False, "extra": name,
                          "command": fetcher.for_name(name).COMMAND}
        (required,) = host.api.named("model_download_required")
        assert required["model_name"] == name
        assert required["purpose"] == fetcher.for_name(name).PURPOSE
        assert required["size_bytes"] == 2_753_189_216 + 16_000_000 + 11_000
        assert required["cache_path"] == str(environment)
        size = 2_753_189_216 + 16_000_000 + 11_000
        assert required["installed_bytes"] == int(size * fetcher.INSTALLED_PER_DOWNLOADED)
        assert len(runner.calls) == 1, "the dialog's size read reuses the press's plan"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", EXTRAS)
    async def test_uv_absent_is_refused_with_the_command_and_no_dialog(self, name, host, missing, monkeypatch,
                                                                       checkout):
        # A toy checkout: uv.lock is not tracked, so the real one may be absent on a fresh clone.
        monkeypatch.setattr(fetcher, "project_dir", lambda: checkout)
        monkeypatch.setattr(fetcher, "find_uv", lambda *a, **k: None)
        monkeypatch.setattr(fetcher, "_run_supervised", FakeRunner())
        answer = await CoreService.install_optional_extra(host, name)
        assert answer["status"] == "error" and answer["code"] == "uv_missing"
        assert answer["command"] == fetcher.for_name(name).COMMAND
        assert host.api.events == []

    @pytest.mark.asyncio
    async def test_a_plan_that_replaces_is_refused_and_asks_nothing(self, host, placed, missing, monkeypatch):
        monkeypatch.setattr(fetcher, "_run_supervised", FakeRunner(plan=PLAN_REPLACES))
        answer = await CoreService.install_optional_extra(host, "voice-memory")
        assert answer["code"] == "would_replace" and "idna" in answer["message"]
        assert host.api.events == []

    @pytest.mark.asyncio
    async def test_an_installed_extra_is_answered_at_once(self, host, placed, monkeypatch):
        monkeypatch.setattr(fetcher.VOICE_MEMORY, "missing_imports", lambda: [])
        answer = await CoreService.install_optional_extra(host, "voice-memory")
        assert answer["asked"] is False and answer["installed"] is True and "restart DPC" in answer["message"]
        assert host.api.events == []

    @pytest.mark.asyncio
    async def test_the_press_clears_an_earlier_dont_remind_me(self, host, placed, missing, monkeypatch):
        monkeypatch.setattr(fetcher, "_run_supervised", FakeRunner())
        monkeypatch.setattr(fetcher, "_tag_ranks", lambda: None)
        host.model_download_service.decline("graph-ner", remember=True)
        answer = await CoreService.install_optional_extra(host, "graph-ner")
        assert answer["asked"] is True
        required = host.api.named("model_download_required")[0]
        assert required["size_bytes"] is None and required["installed_bytes"] is None

    @pytest.mark.asyncio
    async def test_the_confirm_installs_with_started_progress_and_completed(self, host, placed, missing, monkeypatch):
        runner = FakeRunner()
        monkeypatch.setattr(fetcher, "_run_supervised", runner)
        monkeypatch.setattr(fetcher, "_tag_ranks", lambda: WIN_RANKS)
        monkeypatch.setattr(fetcher, "head_bytes", lambda url: 1_000)  # never short of space on a runner
        await CoreService.install_optional_extra(host, "voice-memory")
        monkeypatch.setattr(fetcher.VOICE_MEMORY, "missing_imports", lambda: [])
        result = await host.model_download_service.download_model("voice-memory")
        await asyncio.sleep(0.05)  # the progress reports are sent from the install's thread
        assert result == {"status": "success", "model_name": "voice-memory"}
        names = [n for n, _ in host.api.events]
        assert names[:2] == ["model_download_required", "model_download_started"]
        assert host.api.named("model_download_completed") == [{"model_name": "voice-memory"}]
        assert host.api.named("model_download_progress"), "uv's Downloaded lines reach the bar"
        assert sum(1 for c, _ in runner.calls if "--dry-run" not in c) == 1

    @pytest.mark.asyncio
    async def test_a_failed_install_is_the_failed_event_with_uvs_words(self, host, placed, missing, monkeypatch):
        monkeypatch.setattr(fetcher, "_run_supervised", FakeRunner(
            install_rc=1, lines=[], install_stderr="error: Failed to download `torch`: network unreachable\n"))
        monkeypatch.setattr(fetcher, "_tag_ranks", lambda: None)
        result = await host.model_download_service.download_model("graph-ner")
        assert result["status"] == "error"
        (failed,) = host.api.named("model_download_failed")
        assert failed["model_name"] == "graph-ner" and "network unreachable" in failed["error"]
        assert "extra" not in failed, "a real failure is red, not the missing-extra notice"
        assert failed["command"] == GRAPH_NER_COMMAND, "the notice offers the install again with the command"
        assert GRAPH_NER_COMMAND not in failed["error"], "uv started: the way out is to install again, not the terminal"
        assert "install again" in failed["error"]

    @pytest.mark.asyncio
    async def test_too_little_space_for_what_it_occupies_is_refused_with_the_command(
            self, host, placed, missing, monkeypatch):
        """The download alone would fit; with what it occupies installed it does not."""
        from dpc_client_core import model_download_service as mds

        runner = FakeRunner()
        monkeypatch.setattr(fetcher, "_run_supervised", runner)
        monkeypatch.setattr(fetcher, "_tag_ranks", lambda: WIN_RANKS)
        monkeypatch.setattr(fetcher, "head_bytes", lambda url: 2_753_189_216)
        await CoreService.install_optional_extra(host, "voice-memory")
        download = 2_753_189_216 + 16_000_000 + 11_000
        monkeypatch.setattr(mds, "_free_bytes", lambda path: int(download * 1.5))
        result = await host.model_download_service.download_model("voice-memory")
        assert result["status"] == "error" and "not enough free disk space" in result["error"]
        (failed,) = host.api.named("model_download_failed")
        assert failed["command"] == VOICE_MEMORY_COMMAND
        assert sum(1 for c, _ in runner.calls if "--dry-run" not in c) == 0, "uv never ran"

    @pytest.mark.asyncio
    async def test_room_for_both_downloads_and_installs(self, host, placed, missing, monkeypatch):
        from dpc_client_core import model_download_service as mds

        monkeypatch.setattr(fetcher, "_run_supervised", FakeRunner())
        monkeypatch.setattr(fetcher, "_tag_ranks", lambda: WIN_RANKS)
        monkeypatch.setattr(fetcher, "head_bytes", lambda url: 2_753_189_216)
        await CoreService.install_optional_extra(host, "voice-memory")
        download = 2_753_189_216 + 16_000_000 + 11_000
        monkeypatch.setattr(mds, "_free_bytes", lambda path: int(download * 3.0))
        monkeypatch.setattr(fetcher.VOICE_MEMORY, "missing_imports", lambda: [])
        result = await host.model_download_service.download_model("voice-memory")
        assert result["status"] == "success"

    @pytest.mark.asyncio
    async def test_an_unfinished_install_is_offered_again_and_says_so(self, host, placed, monkeypatch, environment):
        monkeypatch.setattr(fetcher, "_run_supervised", FakeRunner())
        monkeypatch.setattr(fetcher, "_tag_ranks", lambda: None)
        monkeypatch.setattr(fetcher.VOICE_MEMORY, "missing_imports", lambda: [])
        (environment / fetcher.INSTALL_MARKER).write_text("voice-memory", encoding="utf-8")
        answer = await CoreService.install_optional_extra(host, "voice-memory")
        assert answer["asked"] is True and answer["installed"] is False
        assert "previous install of voice-memory did not finish" in answer["message"]
        assert host.api.named("model_download_required")


class TestACutInstallIsNotAnInstall:
    def test_a_folder_without_init_is_not_a_package(self, tmp_path, monkeypatch):
        (tmp_path / "half_installed_pkg_x1").mkdir()
        monkeypatch.syspath_prepend(str(tmp_path))
        extra = fetcher.OptionalExtra(name="voice-memory", purpose="", consequence="",
                                      imports=("half_installed_pkg_x1",))
        assert extra.missing_imports() == ["half_installed_pkg_x1"]

    def test_the_same_folder_with_its_init_is_found(self, tmp_path, monkeypatch):
        (tmp_path / "whole_pkg_x1").mkdir()
        (tmp_path / "whole_pkg_x1" / "__init__.py").write_text("", encoding="utf-8")
        monkeypatch.syspath_prepend(str(tmp_path))
        extra = fetcher.OptionalExtra(name="voice-memory", purpose="", consequence="",
                                      imports=("whole_pkg_x1", "json"))
        assert extra.missing_imports() == []

    def test_a_single_module_file_is_found(self, tmp_path, monkeypatch):
        (tmp_path / "single_mod_x1.py").write_text("", encoding="utf-8")
        monkeypatch.syspath_prepend(str(tmp_path))
        extra = fetcher.OptionalExtra(name="graph-ner", purpose="", consequence="", imports=("single_mod_x1",))
        assert extra.missing_imports() == []

    @pytest.mark.parametrize("name", EXTRAS)
    def test_while_its_own_marker_is_there_the_extra_is_not_installed(self, name, environment, monkeypatch):
        extra = fetcher.for_name(name)
        monkeypatch.setattr(extra, "missing_imports", lambda: [])
        assert extra.is_present() and extra.unfinished_install() is None
        (environment / fetcher.INSTALL_MARKER).write_text(name, encoding="utf-8")
        assert not extra.is_present()
        assert extra.unfinished_install() == name

    def test_a_cut_graph_ner_leaves_voice_memory_installed(self, environment, monkeypatch):
        monkeypatch.setattr(fetcher.VOICE_MEMORY, "missing_imports", lambda: [])
        (environment / fetcher.INSTALL_MARKER).write_text("graph-ner", encoding="utf-8")
        assert fetcher.VOICE_MEMORY.is_present() and fetcher.VOICE_MEMORY.unfinished_install() is None

    def test_a_cut_voice_memory_holds_graph_ner_back_which_carries_its_stack(self, environment, monkeypatch):
        monkeypatch.setattr(fetcher.GRAPH_NER, "missing_imports", lambda: [])
        (environment / fetcher.INSTALL_MARKER).write_text("voice-memory", encoding="utf-8")
        assert not fetcher.GRAPH_NER.is_present()
        assert fetcher.GRAPH_NER.unfinished_install() == "voice-memory"

    @pytest.mark.parametrize("name", EXTRAS)
    @pytest.mark.parametrize("content", ["", "   \n", "something-else"])
    def test_a_marker_naming_no_known_extra_counts_against_every_extra(self, name, content, environment, monkeypatch):
        extra = fetcher.for_name(name)
        monkeypatch.setattr(extra, "missing_imports", lambda: [])
        (environment / fetcher.INSTALL_MARKER).write_text(content, encoding="utf-8")
        assert not extra.is_present()

    def test_the_marker_is_written_before_uv_and_removed_after_a_good_end(self, placed, environment, monkeypatch):
        marker = environment / fetcher.INSTALL_MARKER
        seen = []

        class Watching(FakeRunner):
            def __call__(self, cmd, **kwargs):
                if "--dry-run" not in cmd:
                    seen.append(marker.read_text(encoding="utf-8") if marker.exists() else None)
                return super().__call__(cmd, **kwargs)

        monkeypatch.setattr(fetcher.VOICE_MEMORY, "missing_imports", lambda: [])
        fetcher.VOICE_MEMORY.download(runner=Watching())
        assert seen == ["voice-memory"]
        assert not marker.exists()

    def test_a_failed_uv_leaves_the_marker(self, placed, environment, monkeypatch):
        with pytest.raises(RuntimeError) as failed:
            fetcher.VOICE_MEMORY.download(runner=FakeRunner(install_rc=1, lines=[], install_stderr="error: cut\n"))
        assert (environment / fetcher.INSTALL_MARKER).read_text(encoding="utf-8") == "voice-memory"
        assert "install again" in str(failed.value)
        assert VOICE_MEMORY_COMMAND not in str(failed.value), "uv started: no terminal advice"

    @pytest.mark.parametrize("what", ["uv_exit", "still_missing", "timeout"])
    def test_every_failure_after_uv_started_says_install_again_and_not_the_terminal(self, what, placed, monkeypatch):
        if what == "still_missing":
            monkeypatch.setattr(fetcher.VOICE_MEMORY, "missing_imports", lambda: ["torch"])
            runner = FakeRunner()
        elif what == "timeout":
            runner = FakeRunner()
            base = runner.__call__

            def timed_out(cmd, **kw):
                run = base(cmd, **kw)
                if "--dry-run" not in cmd:
                    run.timed_out, run.killed = True, "tree"
                return run
            runner = timed_out
        else:
            runner = FakeRunner(install_rc=2, lines=[], install_stderr="error: x\n")
        with pytest.raises(RuntimeError) as failed:
            fetcher.VOICE_MEMORY.download(runner=runner)
        assert "install again" in str(failed.value)
        assert "uv sync" not in str(failed.value)

    def test_a_refusal_before_uv_still_offers_the_terminal(self, placed):
        with pytest.raises(fetcher.InstallRefused) as refused:
            fetcher.VOICE_MEMORY.download(runner=FakeRunner(plan=PLAN_REPLACES))
        assert VOICE_MEMORY_COMMAND in refused.value.message

    def test_packages_still_missing_after_uv_leave_the_marker(self, placed, environment, monkeypatch):
        monkeypatch.setattr(fetcher.GRAPH_NER, "missing_imports", lambda: ["gliner"])
        with pytest.raises(RuntimeError):
            fetcher.GRAPH_NER.download(runner=FakeRunner())
        assert (environment / fetcher.INSTALL_MARKER).exists()

    def test_a_refusal_before_uv_writes_no_marker(self, placed, environment):
        with pytest.raises(fetcher.InstallRefused):
            fetcher.VOICE_MEMORY.download(runner=FakeRunner(plan=PLAN_REPLACES))
        assert not (environment / fetcher.INSTALL_MARKER).exists()


class TestEveryReaderUsesTheSameCheck:
    """`voice_memory_installed` (the status the toggles read) and `_missing_package` (the
    missing-extra notice) read packages as the fetcher does: the origin rule and the marker."""

    @pytest.fixture
    def all_found(self, monkeypatch):
        import importlib.util

        monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a, **k: SimpleNamespace(origin="installed"))

    def test_the_status_is_installed_with_every_package_and_no_marker(self, all_found):
        from dpc_client_core.model_download_service import voice_memory_installed

        assert voice_memory_installed() is True

    def test_the_status_is_not_installed_while_its_own_marker_is_there(self, all_found, environment):
        from dpc_client_core.model_download_service import voice_memory_installed

        (environment / fetcher.INSTALL_MARKER).write_text("voice-memory", encoding="utf-8")
        assert voice_memory_installed() is False

    def test_the_status_ignores_a_marker_of_a_cut_graph_ner(self, all_found, environment):
        from dpc_client_core.model_download_service import voice_memory_installed

        (environment / fetcher.INSTALL_MARKER).write_text("graph-ner", encoding="utf-8")
        assert voice_memory_installed() is True

    def test_the_status_is_not_installed_with_a_folder_without_init(self, tmp_path, monkeypatch):
        from dpc_client_core.model_download_service import voice_memory_installed

        (tmp_path / "half_installed_pkg_s1").mkdir()
        monkeypatch.syspath_prepend(str(tmp_path))
        monkeypatch.setattr(fetcher.VOICE_MEMORY, "IMPORTS", ("json", "half_installed_pkg_s1"))
        assert voice_memory_installed() is False

    def _service(self, tmp_path):
        return ModelDownloadService(llm_manager=None, settings=Settings(tmp_path / "home"), local_api=FakeApi())

    def test_the_notice_reader_finds_nothing_missing_with_every_package_and_no_marker(self, all_found, tmp_path):
        assert self._service(tmp_path)._missing_package("BAAI/bge-m3") is None

    def test_the_notice_reader_names_the_package_while_the_marker_is_there(self, all_found, environment, tmp_path):
        (environment / fetcher.INSTALL_MARKER).write_text("voice-memory", encoding="utf-8")
        service = self._service(tmp_path)
        assert service._missing_package("BAAI/bge-m3") == "sentence_transformers"
        assert service._missing_package("urchade/gliner_multi-v2.1") == "gliner"
        assert service._missing_package("not/a-checked-model") is None

    def test_a_cut_graph_ner_holds_back_its_own_model_but_not_the_voice_memory_ones(
            self, all_found, environment, tmp_path, monkeypatch):
        from dpc_client_core import model_download_service as mds

        (environment / fetcher.INSTALL_MARKER).write_text("graph-ner", encoding="utf-8")
        service = self._service(tmp_path)
        monkeypatch.setattr(service, "_provider_alias_for", lambda name: "some-alias")
        assert service._missing_package("urchade/gliner_multi-v2.1") == "gliner"
        assert service._missing_package("BAAI/bge-m3") is None
        assert service._missing_package("openai/whisper-large-v3-turbo") is None
        assert service._missing_package("some/provider-model") is None, "a provider model needs transformers"
        assert "transformers" not in mds._GRAPH_NER_PACKAGE.values()

    def test_a_cut_voice_memory_holds_back_a_provider_model_through_transformers(
            self, all_found, environment, tmp_path, monkeypatch):
        (environment / fetcher.INSTALL_MARKER).write_text("voice-memory", encoding="utf-8")
        service = self._service(tmp_path)
        monkeypatch.setattr(service, "_provider_alias_for", lambda name: "some-alias")
        assert service._missing_package("some/provider-model") == "transformers"

    def test_the_notice_reader_names_a_folder_without_init(self, tmp_path, monkeypatch):
        from dpc_client_core import model_download_service as mds

        (tmp_path / "half_installed_pkg_n1").mkdir()
        (tmp_path / "whole_pkg_n1").mkdir()
        (tmp_path / "whole_pkg_n1" / "__init__.py").write_text("", encoding="utf-8")
        monkeypatch.syspath_prepend(str(tmp_path))
        monkeypatch.setitem(mds._VOICE_MEMORY_PACKAGE, "test/half-model", "half_installed_pkg_n1")
        monkeypatch.setitem(mds._VOICE_MEMORY_PACKAGE, "test/whole-model", "whole_pkg_n1")
        service = self._service(tmp_path)
        assert service._missing_package("test/half-model") == "half_installed_pkg_n1"
        assert service._missing_package("test/whole-model") is None

    def test_asking_loads_no_package(self, tmp_path, monkeypatch):
        (tmp_path / "loud_pkg_n1").mkdir()
        (tmp_path / "loud_pkg_n1" / "__init__.py").write_text("raise RuntimeError('imported')\n", encoding="utf-8")
        monkeypatch.syspath_prepend(str(tmp_path))
        assert fetcher.package_missing("loud_pkg_n1") is False
        assert "loud_pkg_n1" not in sys.modules


class TestAStaleMarkerIsClearedWhenThePackagesAreWhole:
    """A cut install repaired from a terminal leaves the marker; the next dry run that finds nothing
    to do, with every import found, removes it."""

    NOTHING = "Would use project environment at: .venv\nWould make no changes\n"

    def _marker(self, environment, name):
        marker = environment / fetcher.INSTALL_MARKER
        marker.write_text(name, encoding="utf-8")
        return marker

    def test_nothing_to_do_and_every_import_found_removes_its_own_marker(self, placed, environment, monkeypatch):
        monkeypatch.setattr(fetcher.VOICE_MEMORY, "missing_imports", lambda: [])
        marker = self._marker(environment, "voice-memory")
        fetcher.VOICE_MEMORY.check(runner=FakeRunner(plan=self.NOTHING))
        assert not marker.exists() and fetcher.VOICE_MEMORY.is_present()

    def test_a_missing_import_keeps_the_marker(self, placed, environment, monkeypatch):
        monkeypatch.setattr(fetcher.VOICE_MEMORY, "missing_imports", lambda: ["torch"])
        marker = self._marker(environment, "voice-memory")
        fetcher.VOICE_MEMORY.check(runner=FakeRunner(plan=self.NOTHING))
        assert marker.exists()

    def test_a_plan_with_additions_keeps_the_marker(self, placed, environment, monkeypatch):
        monkeypatch.setattr(fetcher.VOICE_MEMORY, "missing_imports", lambda: [])
        marker = self._marker(environment, "voice-memory")
        fetcher.VOICE_MEMORY.check(runner=FakeRunner(plan=PLAN_ADDS))
        assert marker.exists()

    def test_the_marker_of_another_extra_is_not_removed(self, placed, environment, monkeypatch):
        monkeypatch.setattr(fetcher.VOICE_MEMORY, "missing_imports", lambda: [])
        marker = self._marker(environment, "graph-ner")
        fetcher.VOICE_MEMORY.check(runner=FakeRunner(plan=self.NOTHING))
        assert marker.exists(), "a graph-ner dry run decides about a graph-ner marker"

    def test_graph_ner_clears_the_marker_of_the_voice_memory_stack_it_carries(self, placed, environment, monkeypatch):
        monkeypatch.setattr(fetcher.GRAPH_NER, "missing_imports", lambda: [])
        marker = self._marker(environment, "voice-memory")
        fetcher.GRAPH_NER.check(runner=FakeRunner(plan=self.NOTHING))
        assert not marker.exists()

    def test_no_marker_is_no_error(self, placed, environment, monkeypatch):
        monkeypatch.setattr(fetcher.VOICE_MEMORY, "missing_imports", lambda: [])
        fetcher.VOICE_MEMORY.check(runner=FakeRunner(plan=self.NOTHING))
        assert not (environment / fetcher.INSTALL_MARKER).exists()

    @pytest.mark.asyncio
    async def test_a_stale_marker_with_whole_packages_answers_installed_without_the_dialog(
            self, host, placed, environment, monkeypatch):
        monkeypatch.setattr(fetcher, "_run_supervised", FakeRunner(plan=self.NOTHING))
        monkeypatch.setattr(fetcher.VOICE_MEMORY, "missing_imports", lambda: [])
        marker = self._marker(environment, "voice-memory")
        answer = await CoreService.install_optional_extra(host, "voice-memory")
        assert answer["installed"] is True and answer["asked"] is False
        assert not marker.exists() and not host.api.named("model_download_required")

    @pytest.mark.asyncio
    async def test_a_marker_with_missing_imports_still_asks(self, host, placed, environment, monkeypatch):
        monkeypatch.setattr(fetcher, "_run_supervised", FakeRunner(plan=self.NOTHING))
        monkeypatch.setattr(fetcher, "_tag_ranks", lambda: None)
        monkeypatch.setattr(fetcher.VOICE_MEMORY, "missing_imports", lambda: ["torch"])
        marker = self._marker(environment, "voice-memory")
        answer = await CoreService.install_optional_extra(host, "voice-memory")
        assert answer["asked"] is True and answer["installed"] is False
        assert "did not finish" in answer["message"] and marker.exists()
        assert host.api.named("model_download_required")

    @pytest.mark.asyncio
    async def test_a_marker_with_a_plan_that_adds_still_asks(self, host, placed, environment, monkeypatch):
        monkeypatch.setattr(fetcher, "_run_supervised", FakeRunner(plan=PLAN_ADDS))
        monkeypatch.setattr(fetcher, "_tag_ranks", lambda: None)
        monkeypatch.setattr(fetcher.VOICE_MEMORY, "missing_imports", lambda: [])
        self._marker(environment, "voice-memory")
        answer = await CoreService.install_optional_extra(host, "voice-memory")
        assert answer["asked"] is True and "did not finish" in answer["message"]

    @pytest.mark.asyncio
    async def test_the_install_press_reaches_it(self, host, placed, environment, monkeypatch):
        monkeypatch.setattr(fetcher, "_run_supervised", FakeRunner(plan=self.NOTHING))
        monkeypatch.setattr(fetcher.VOICE_MEMORY, "missing_imports", lambda: [])
        marker = self._marker(environment, "voice-memory")
        await CoreService.install_optional_extra(host, "voice-memory")
        assert not marker.exists()
