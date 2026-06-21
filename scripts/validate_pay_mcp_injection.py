#!/usr/bin/env python3
"""End-to-end validation of the obol "inject pay_mcp by default" path.

This drives the REAL hermes ``PluginManager`` against an agent home seeded
exactly the way obol-stack seeds it (``CopyPlugins`` + ``plugins.enabled:
[pay_mcp]`` in config.yaml), while simulating a STOCK upstream image:

  * the bundled-plugins dir is pointed at an EMPTY temp dir (a stock image has
    no in-image pay_mcp), so the only pay_mcp is the user-seeded one; and
  * ``tools.payment_hook`` is hidden (the upstream-mergeable core seam is absent
    on a stock image), forcing register() down the self-wire branch.

It then asserts the manager discovered, ENABLED, and LOADED pay_mcp, and that
the self-wire actually patched the MCP SDK's ClientSession.call_tool. This is
the integration claim behind obol's CopyPlugins: seed files + config.yaml +
REMOTE_SIGNER_URL -> the agent auto-pays priced MCP tools, no image rebuild.

Run: .venv/bin/python scripts/validate_pay_mcp_injection.py   (exit 0 = green)
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))


def _log(tag, msg):
    print(f"[{tag}] {msg}", flush=True)


def main() -> int:
    # 1. Seed an obol-style agent home: $HERMES_HOME/plugins/pay_mcp + config.yaml.
    #    This mirrors obol's CopyPlugins (seed dir) + renderHermesConfig
    #    (plugins.enabled) exactly.
    home = Path(tempfile.mkdtemp(prefix="obol-agent-home-"))
    seeded = home / "plugins" / "pay_mcp"
    shutil.copytree(REPO / "plugins" / "pay_mcp", seeded,
                    ignore=shutil.ignore_patterns("__pycache__"))
    (home / "config.yaml").write_text(
        "plugins:\n  enabled:\n    - pay_mcp\n", encoding="utf-8")
    os.environ["HERMES_HOME"] = str(home)
    # A signer URL so register() builds rails and activates (no network is
    # touched at register time — signing only happens on an actual 402).
    os.environ["REMOTE_SIGNER_URL"] = "http://127.0.0.1:9/remote-signer"
    _log("seed", f"HERMES_HOME={home}  (plugins/pay_mcp seeded, plugins.enabled=[pay_mcp])")

    import hermes_cli.plugins as P

    # 2. Simulate a STOCK upstream image:
    #    (a) empty bundled-plugins dir — no in-image pay_mcp to auto-load, so the
    #        user-seeded copy is the only one and must pass the plugins.enabled gate.
    empty_bundled = Path(tempfile.mkdtemp(prefix="stock-bundled-"))
    P.get_bundled_plugins_dir = lambda: empty_bundled
    #    (b) no core seam — block tools.payment_hook so register() self-wires.
    import importlib.abc  # noqa: E402
    import importlib.machinery  # noqa: E402

    class _BlockSeam(importlib.abc.MetaPathFinder):
        def find_spec(self, fullname, path=None, target=None):
            if fullname == "tools.payment_hook":
                raise ModuleNotFoundError("tools.payment_hook blocked (simulated stock image)")
            return None

    sys.modules.pop("tools.payment_hook", None)
    sys.meta_path.insert(0, _BlockSeam())
    try:
        import tools.payment_hook  # noqa: F401
        _log("FAIL", "could not hide tools.payment_hook — core seam still importable")
        return 1
    except ModuleNotFoundError:
        pass
    _log("stock", "bundled-plugins dir emptied + tools.payment_hook blocked (self-wire path)")

    # 3. Run the REAL discovery/load.
    from mcp.client.session import ClientSession  # noqa: E402
    pre_call_tool = ClientSession.call_tool
    P.discover_plugins(force=True)
    mgr = P.get_plugin_manager()

    # 4. Assert: discovered, enabled, loaded, no error.
    loaded = mgr._plugins.get("pay_mcp")
    if loaded is None:
        _log("FAIL", f"pay_mcp not discovered. seen: {sorted(mgr._plugins)}")
        return 1
    _log("found", f"source={loaded.manifest.source} kind={loaded.manifest.kind} "
                  f"enabled={loaded.enabled} error={loaded.error!r}")
    if loaded.manifest.source != "user":
        _log("FAIL", f"winner is source={loaded.manifest.source}, expected the user-seeded copy")
        return 1
    if not loaded.enabled or loaded.error:
        _log("FAIL", f"pay_mcp did not load cleanly: enabled={loaded.enabled} error={loaded.error!r}")
        return 1

    # 5. Assert the self-wire actually patched the MCP SDK (active, not inert).
    #    Use the ACTUAL loaded module instances (the plugin loaded under
    #    hermes_plugins.pay_mcp.*, not the repo's plugins.pay_mcp.*).
    recovery = sys.modules.get("hermes_plugins.pay_mcp.recovery")
    payment = sys.modules.get("hermes_plugins.pay_mcp.payment")
    if recovery is None or payment is None:
        _log("FAIL", "loaded plugin submodules not found under hermes_plugins.pay_mcp.*")
        return 1
    if ClientSession.call_tool is pre_call_tool or not recovery._installed:
        _log("FAIL", "register() did not install the self-wire ClientSession.call_tool wrap")
        return 1
    if not payment._RAILS:
        _log("FAIL", "no settlement rails built — plugin would be inert")
        return 1
    _log("wire", f"self-wired: ClientSession.call_tool wrapped ({ClientSession.call_tool.__name__}), "
                 f"rails={[r.name for r in payment._RAILS]}")

    _log("PASS", "obol-seeded layout -> PluginManager discovered + ENABLED + LOADED pay_mcp "
                 "(source=user, gated by plugins.enabled), built rails, and self-wired "
                 "ClientSession.call_tool on a simulated stock image. Inject-by-default works.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
