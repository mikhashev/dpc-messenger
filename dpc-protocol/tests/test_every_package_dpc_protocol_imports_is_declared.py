"""Every third-party package `dpc_protocol` imports is in its own `dependencies`.

`markdown_manager.py` imported yaml while the package declared only cryptography.
The client carried PyYAML only through its voice-memory and browser extras, so a base
install (the Linux node, 2026-12-14) could not load the personal context: "No module
named 'yaml'". CI had papered over it with `--with pyyaml`. An import guarded by
`except ImportError` is optional and is not asked about.
"""

import ast
import re
import sys
import tomllib
from importlib.metadata import packages_distributions
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
SOURCE = PACKAGE_ROOT / "dpc_protocol"


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def declared(pyproject_text: str) -> set:
    deps = tomllib.loads(pyproject_text)["project"].get("dependencies", [])
    return {_normalize(re.split(r"[\s<>=!~;\[]", d, maxsplit=1)[0]) for d in deps}


def _guarded(node: ast.AST, parents: dict) -> bool:
    """True when `node` sits in a try whose handlers catch ImportError."""
    while node in parents:
        node = parents[node]
        if isinstance(node, ast.Try):
            for handler in node.handlers:
                names = handler.type
                caught = names.elts if isinstance(names, ast.Tuple) else [names]
                if any(isinstance(n, ast.Name) and n.id in ("ImportError", "ModuleNotFoundError")
                       for n in caught):
                    return True
    return False


def required_imports(source: str) -> set:
    """Top-level names of the absolute imports `source` needs, without the optional ones."""
    tree = ast.parse(source)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            mods = [node.module]
        else:
            continue
        if _guarded(node, parents):
            continue
        names.update(m.split(".")[0] for m in mods)
    return names


def undeclared(sources, pyproject_text: str, dists=None) -> dict:
    """{import name: distributions it maps to} for every third-party import not declared."""
    dists = packages_distributions() if dists is None else dists
    have = declared(pyproject_text)
    missing = {}
    for source in sources:
        for name in required_imports(source):
            if name in sys.stdlib_module_names or name == "dpc_protocol":
                continue
            owners = {_normalize(d) for d in dists.get(name, [])}
            if not owners & have:
                missing[name] = sorted(owners) or ["<not installed>"]
    return missing


def test_the_package_declares_every_package_it_imports():
    sources = [p.read_text(encoding="utf-8") for p in sorted(SOURCE.rglob("*.py"))]
    pyproject = (PACKAGE_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert undeclared(sources, pyproject) == {}


def test_pyyaml_is_declared_for_markdown_manager():
    pyproject = (PACKAGE_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "pyyaml" in declared(pyproject)
    assert "yaml" in required_imports((SOURCE / "markdown_manager.py").read_text(encoding="utf-8"))


# -- the check itself, on toy input ------------------------------------------------------------

_PYPROJECT = '[project]\nname = "x"\ndependencies = ["cryptography>=50,<51"]\n'
_DISTS = {"yaml": ["PyYAML"], "cryptography": ["cryptography"]}


def test_a_top_level_import_of_an_undeclared_package_is_named():
    assert undeclared(["import yaml\n"], _PYPROJECT, _DISTS) == {"yaml": ["pyyaml"]}


def test_a_from_import_and_an_import_inside_a_function_are_named_too():
    src = "def f():\n    from yaml import safe_load\n"
    assert undeclared([src], _PYPROJECT, _DISTS) == {"yaml": ["pyyaml"]}


def test_an_import_guarded_by_import_error_is_optional():
    for exc in ("ImportError", "ModuleNotFoundError", "(ValueError, ImportError)"):
        src = f"try:\n    import yaml\nexcept {exc}:\n    yaml = None\n"
        assert undeclared([src], _PYPROJECT, _DISTS) == {}, exc


def test_a_guard_for_another_error_does_not_make_it_optional():
    src = "try:\n    import yaml\nexcept ValueError:\n    pass\n"
    assert undeclared([src], _PYPROJECT, _DISTS) == {"yaml": ["pyyaml"]}


def test_declared_names_match_whatever_their_spelling_and_specifier():
    for spec in ("PyYAML>=6", "pyyaml", "PyYaml ; python_version >= '3.12'", "pyyaml[libyaml]<7"):
        text = f'[project]\nname = "x"\ndependencies = ["{spec}"]\n'
        assert undeclared(["import yaml\n"], text, _DISTS) == {}, spec


def test_stdlib_relative_and_own_imports_are_not_asked_about():
    src = "import json, os.path\nfrom . import crypto\nfrom dpc_protocol import paths\n"
    assert undeclared([src], _PYPROJECT, _DISTS) == {}


def test_an_import_nothing_installed_provides_is_named():
    assert undeclared(["import nosuchpkg\n"], _PYPROJECT, _DISTS) == {"nosuchpkg": ["<not installed>"]}
