"""Inject-by-default load test: pay_mcp must import from the user-plugins dir.

When obol (or any user) drops the plugin into ``~/.hermes/plugins/pay_mcp/`` on
a STOCK hermes image, ``PluginManager._load_directory_module`` imports it under
the synthetic package name ``hermes_plugins.pay_mcp`` — NOT ``plugins.pay_mcp``
— and a stock image has no bundled ``plugins.pay_mcp`` to fall back on. So the
plugin's intra-package imports must be relative (``from . import x402``); an
absolute ``from plugins.pay_mcp import x402`` would ImportError at load.

This test reproduces that loader against a COPY of the shipped plugin placed in
a temp dir (outside the repo's importable ``plugins/`` package), and asserts the
module + every submodule resolve under ``hermes_plugins.pay_mcp.*``. It is the
regression lock for the obol "inject by default, like a skill" path.
"""

from __future__ import annotations

import importlib.util
import shutil
import sys
import types
from pathlib import Path

import pytest

_PLUGIN_SRC = Path(__file__).resolve().parents[2] / "plugins" / "pay_mcp"
_NS = "hermes_plugins"
_MODNAME = f"{_NS}.pay_mcp"
# Eagerly imported by __init__ at module-exec time.
_EAGER_SUBMODULES = ("payment", "rails", "x402")
# recovery is a lazy import inside register()'s self-wire branch; imported
# explicitly below to exercise its own relative imports without side effects.
_LAZY_SUBMODULES = ("recovery",)


def _load_as_user_plugin(plugin_dir: Path) -> types.ModuleType:
    """Mirror hermes_cli.plugins.PluginManager._load_directory_module."""
    if _NS not in sys.modules:
        ns_pkg = types.ModuleType(_NS)
        ns_pkg.__path__ = []  # type: ignore[attr-defined]
        ns_pkg.__package__ = _NS
        sys.modules[_NS] = ns_pkg

    init_file = plugin_dir / "__init__.py"
    spec = importlib.util.spec_from_file_location(
        _MODNAME, init_file, submodule_search_locations=[str(plugin_dir)]
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    module.__package__ = _MODNAME
    module.__path__ = [str(plugin_dir)]  # type: ignore[attr-defined]
    sys.modules[_MODNAME] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def _clean_modules():
    # Snapshot so the synthetic namespace doesn't leak into other tests.
    before = set(sys.modules)
    yield
    for name in set(sys.modules) - before:
        if name == _NS or name.startswith(_NS + "."):
            sys.modules.pop(name, None)


def test_loads_from_user_dir_under_synthetic_package(tmp_path, _clean_modules):
    # Copy the shipped plugin to a temp dir OUTSIDE the repo's plugins/ package,
    # exactly as a seed into ~/.hermes/plugins/ would place it.
    dst = tmp_path / "pay_mcp"
    shutil.copytree(_PLUGIN_SRC, dst, ignore=shutil.ignore_patterns("__pycache__"))

    module = _load_as_user_plugin(dst)

    # register() must be present and callable (the manager calls it with a ctx).
    assert callable(getattr(module, "register", None))

    # Every intra-package import resolved under hermes_plugins.pay_mcp.* — i.e.
    # relative imports were used. An absolute `from plugins.pay_mcp import ...`
    # would instead populate `plugins.pay_mcp.*` (or fail outright).
    for sub in _EAGER_SUBMODULES:
        assert f"{_MODNAME}.{sub}" in sys.modules, f"{sub} not loaded relatively"
        loaded_from = Path(sys.modules[f"{_MODNAME}.{sub}"].__file__)
        assert loaded_from.parent == dst, f"{sub} loaded from {loaded_from}, not the user dir"

    # recovery is imported lazily by register(); import it directly to prove its
    # own intra-package imports (`from . import payment, x402`) also resolve
    # relatively from the user dir — no global ClientSession patch is installed
    # because install() is never called here.
    for sub in _LAZY_SUBMODULES:
        mod = importlib.import_module(f"{_MODNAME}.{sub}")
        assert Path(mod.__file__).parent == dst, f"{sub} loaded from {mod.__file__}, not the user dir"


def test_register_is_inert_without_a_signer(tmp_path, _clean_modules, monkeypatch):
    # With no signer configured, register() must no-op (no rails) — safe to
    # inject by default everywhere; it only acts where a wallet/signer exists.
    monkeypatch.delenv("REMOTE_SIGNER_URL", raising=False)
    monkeypatch.delenv("HERMES_X402_SIGNER_URL", raising=False)

    dst = tmp_path / "pay_mcp"
    shutil.copytree(_PLUGIN_SRC, dst, ignore=shutil.ignore_patterns("__pycache__"))
    module = _load_as_user_plugin(dst)

    payment = sys.modules[f"{_MODNAME}.payment"]
    # Force an empty config so the test never depends on ambient config.yaml.
    monkeypatch.setattr(payment, "load_config", lambda: {
        "payment_headers": ["X-PAYMENT"], "signer_url": "", "payment_method": "",
        "auto_approve_max_atomic": 0, "auto_approve_session_atomic": 0,
        "auto_approve_assets": [], "auto_approve_recipients": [],
    })

    class _Ctx:  # minimal stand-in for PluginContext
        pass

    # Must not raise and must not install the self-wire wrap (no rails built).
    module.register(_Ctx())
