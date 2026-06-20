#!/usr/bin/env python3
"""Self-wire smoke: a PLAIN ClientSession.call_tool auto-pays a priced MCP tool.

This is the "injected by default on a stock image" path. It validates
plugins.pay_mcp.recovery end-to-end against a live `obol sell mcp` seller:
`recovery.install()` wraps ClientSession.call_tool, then an ORDINARY
`session.call_tool(tool, args)` transparently detects the 402, settles via the
remote-signer, retries with the _meta voucher, and returns the paid result —
no core seam, no manual handle_payment call. A guard fails if confirm_price runs
(unattended mode must settle without a human).

Usage:
  SELLER_URL=http://localhost:4022/mcp SIGNER_URL=http://localhost:9000 \
  TOOL_NAME=echo TOOL_ARGS='{"q":"selfwire"}' AUTO_MAX_ATOMIC=2000 \
  python3 smoke_pay_mcp_selfwire.py
Exit 0 = plain call_tool auto-settled + receipt; 2 = paid but no receipt; 1 = failure.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

try:
    from plugins.pay_mcp import payment, rails as rails_mod, recovery, x402
except ImportError:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from plugins.pay_mcp import payment, rails as rails_mod, recovery, x402  # type: ignore

try:
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
except ImportError:
    sys.exit("FATAL: `mcp` SDK not installed. Run: pip install 'mcp>=1.26,<1.27' httpx")


def _log(tag, msg):
    print(f"[{tag}] {msg}", flush=True)


def _guard_no_confirm(*_a, **_k):
    raise AssertionError("confirm_price ran — self-wire unattended mode must not prompt a human")


def _text(result):
    return "\n".join(b.text for b in (getattr(result, "content", None) or [])
                     if isinstance(getattr(b, "text", None), str))


def _meta(result):
    for attr in ("meta", "_meta"):
        m = getattr(result, attr, None)
        if isinstance(m, dict):
            return m
    return {}


async def run(seller, signer, tool, args, cap, session_atomic, assets, recipients):
    payment.confirm_price = _guard_no_confirm
    rail = rails_mod.ObolSignerRail(signer_url=signer)
    payment.configure([rail], ["X-PAYMENT"], auto_max_atomic=cap,
                      auto_session_atomic=session_atomic, auto_assets=assets,
                      auto_recipients=recipients)
    assert payment._auto_enabled(), "unattended policy incomplete — refusing to run"
    assert recovery.install(), "self-wire install failed"
    _log("cfg", f"seller={seller} signer={signer} tool={tool} per-call-cap={cap} "
                f"assets={assets} recipients={recipients}; SELF-WIRED patch installed")

    async with streamablehttp_client(seller) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            _log("step", "ORDINARY call_tool() — no manual payment; the patch must auto-settle")
            result = await session.call_tool(tool, args)

            if getattr(result, "isError", False):
                _log("FAIL", f"call came back isError (not settled): {_text(result)[:300]}")
                return 1
            body = _text(result)
            receipt = _meta(result).get(x402.MCP_PAYMENT_RESPONSE_META_KEY)
            _log("out", body[:200] or "(no text)")
            if not receipt:
                _log("PARTIAL", "plain call returned a paid result but no receipt in _meta")
                return 2
            _log("PASS", "self-wired: a PLAIN call_tool auto-detected the 402, settled, and "
                         f"returned the paid result. receipt: {json.dumps(receipt)[:300]}")
            return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seller-url", default=os.environ.get("SELLER_URL", "http://localhost:4022/mcp"))
    ap.add_argument("--signer-url", default=os.environ.get("SIGNER_URL", "http://localhost:9000"))
    ap.add_argument("--tool", default=os.environ.get("TOOL_NAME", "echo"))
    ap.add_argument("--args", default=os.environ.get("TOOL_ARGS", '{"q":"selfwire"}'))
    ap.add_argument("--cap", type=int, default=int(os.environ.get("AUTO_MAX_ATOMIC", "2000")))
    ap.add_argument("--session", type=int, default=int(os.environ.get("AUTO_SESSION_ATOMIC", "100000")))
    ap.add_argument("--assets", default=os.environ.get(
        "AUTO_ASSETS", "84532:0x036cbd53842c5426634e7929541ec2318f3dcf7e"))
    ap.add_argument("--recipients", default=os.environ.get(
        "AUTO_RECIPIENTS", "0xc0de030f6c37f490594f93fb99e2756703c4297e"))
    ns = ap.parse_args()
    try:
        arguments = json.loads(ns.args)
        assert isinstance(arguments, dict)
    except Exception as exc:
        _log("FATAL", f"--args must be a JSON object: {exc}")
        return 1
    assets = [s.strip() for s in ns.assets.split(",") if s.strip()]
    recipients = [s.strip() for s in ns.recipients.split(",") if s.strip()]
    try:
        return asyncio.run(run(ns.seller_url, ns.signer_url, ns.tool, arguments,
                               ns.cap, ns.session, assets, recipients))
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        _log("FATAL", f"{type(exc).__name__}: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
