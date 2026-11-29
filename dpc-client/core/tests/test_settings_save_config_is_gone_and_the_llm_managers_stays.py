"""`Settings.save_config` is gone; `LLMManager.save_config` stays.

Variant B has one writer for every change to an existing file (`Settings._rewrite`),
so the method that wrote all of memory over the file had no caller left: the voice
form's `save_config()` call (voice_service.py) was the one place that used it, and
each `set()` there already writes. The LLMManager method of the same name is another
class's, with its own callers and tests — it must not move.
"""

import ast
from pathlib import Path

CORE = Path(__file__).resolve().parents[1]


def _method_names(path: Path, class_name: str) -> set:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            return {item.name for item in node.body if isinstance(item, ast.FunctionDef)}
    raise AssertionError(f"class {class_name} not found in {path.name}")


def test_settings_has_no_save_config():
    assert "save_config" not in _method_names(CORE / "dpc_client_core" / "settings.py", "Settings")


def test_voice_service_does_not_call_it():
    source = (CORE / "dpc_client_core" / "voice_service.py").read_text(encoding="utf-8")
    assert ".save_config()" not in source, "voice_service still calls a whole-file rewrite"


def test_the_llm_managers_save_config_stays():
    names = _method_names(CORE / "dpc_client_core" / "llm_manager.py", "LLMManager")
    assert "save_config" in names, "LLMManager.save_config is a different class's method"
