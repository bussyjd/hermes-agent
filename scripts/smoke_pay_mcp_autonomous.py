#!/usr/bin/env python3
"""Autonomous (no-confirm) agent-turn smoke for the pay_mcp plugin.

Where `smoke_pay_mcp_crypto.py` validated the wire/rail path with the confirm
bypassed, THIS harness drives the plugin's REAL entry point
`payment.handle_payment(server, {"headers": {}, "body": <challenge json>})` — the
exact call `tools/mcp_tool.py` makes on the in-band MCP 402 path — in UNATTENDED
mode (a per-call auto-approve cap is configured). It proves an agent turn can
consume a signed authorization with no human in the loop, bounded by policy.

Two checks against a live `obol sell mcp` seller:
  [A] charge within the per-call cap → auto-approved (no confirm) → on-chain settle + receipt
  [B] charge over a tiny cap        → auto-DECLINED (declined=True) → no settle  (the safety bound)

A guard replaces confirm_price so the run FAILS LOUDLY if anything tries to prompt
a human — that would mean autonomous mode didn't engage.

Usage:
  SELLER_URL=http://localhost:4022/mcp SIGNER_URL=http://localhost:9000 \
  TOOL_NAME=echo TOOL_ARGS='{"q":"turn"}' AUTO_MAX_ATOMIC=2000 \
  python3 smoke_pay_mcp_autonomous.py

Exit 0 = [A] settled unattended AND [B] declined over-cap; 1 = otherwise.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

try:
    from plugins.pay_mcp import payment, rails as rails_mod, x402
except ImportError:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from plugins.pay_mcp import payment, rails as rails_mod, x402  # type: ignore

try:
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
except ImportError:
    sys.exit("FATAL: `mcp` SDK not installed. Run: pip install 'mcp>=1.26,<1.27' httpx")

SERVER_LABEL = "smoke-autonomous-seller"


def _log(tag, msg):
    print(f"[{tag}] {msg}", flush=True)


def _guard_no_confirm(*_a, **_k):
    raise AssertionError(
        "confirm_price was invoked — autonomous mode must settle without prompting a human")


def _extract_text(result):
    return "\n".join(
        b.text for b in (getattr(result, "content", None) or [])
        if isinstance(getattr(b, "text", None), str))


def _result_meta(result):
    for attr in ("meta", "_meta"):
        m = getattr(result, attr, None)
        if isinstance(m, dict):
            return m
    md = getattr(result, "model_dump", None)
    if callable(md):
        try:
            d = md(by_alias=True)
            if isinstance(d.get("_meta"), dict):
                return d["_meta"]
        except Exception:
            pass
    return {}


def _detect(result):
    return x402.detect_challenge(getattr(result, "structuredContent", None), _extract_text(result))


async def _call(session, tool, arguments, meta=None):
    if meta is None:
        return await session.call_tool(tool, arguments)
    try:
        return await session.call_tool(tool, arguments, meta=meta)
    except TypeError:
        return await session.call_tool(name=tool, arguments=arguments, meta=meta)


async def _challenge_dict(session, tool, arguments):
    """Trip the in-band 402 and build the EXACT dict core hands handle_payment."""
    result = await _call(session, tool, arguments)
    doc = _detect(result)
    if doc is None:
        raise AssertionError("expected an in-band x402 challenge; got none")
    return {"headers": {}, "body": json.dumps(doc)}


def _policy(rail, cap, assets, recipients, session):
    """Configure a COMPLETE unattended policy (autonomy only engages with all four)."""
    payment.configure([rail], ["X-PAYMENT"], auto_max_atomic=cap,
                      auto_session_atomic=session, auto_assets=assets,
                      auto_recipients=recipients)
    assert payment._auto_enabled(), "unattended policy incomplete — refusing to run"


async def run(seller_url, signer_url, tool, arguments, cap, assets, recipients, session_atomic):
    rail = rails_mod.ObolSignerRail(signer_url=signer_url)
    # Guard: prove the human-confirm path is never taken.
    payment.confirm_price = _guard_no_confirm

    async with streamablehttp_client(seller_url) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            _log("cfg", f"seller={seller_url} signer={signer_url} tool={tool} "
                        f"per-call-cap={cap} session-cap={session_atomic} "
                        f"assets={assets} recipients={recipients}")

            # ---- [A] within-cap, allowlisted asset+payee → autonomous settle ----
            _log("A", f"[1] unpaid call to trip 402; auto-approve cap = {cap} atomic")
            _policy(rail, cap, assets, recipients, session_atomic)
            challenge = await _challenge_dict(session, tool, arguments)
            quote = x402.parse_challenge({}, challenge["body"])
            _log("A", f"[2] challenge = {quote.human_amount()} ({quote.amount} atomic) → "
                      f"handle_payment() UNATTENDED")
            outcome = payment.handle_payment(SERVER_LABEL, challenge)
            if "voucher_meta" not in outcome:
                _log("FAIL", f"[A] expected unattended auto-approve, got: {outcome}")
                return 1
            _log("A", "[3] auto-APPROVED with no confirm; retrying with _meta voucher")
            paid = await _call(session, tool, arguments, outcome["voucher_meta"])
            if _detect(paid) is not None or getattr(paid, "isError", False):
                _log("FAIL", f"[A] retry not settled: {_extract_text(paid)[:300]}")
                return 1
            receipt = _result_meta(paid).get(x402.MCP_PAYMENT_RESPONSE_META_KEY)
            _log("A", f"[4] result: {_extract_text(paid)[:200]}")
            if not receipt:
                _log("FAIL", "[A] settled but no receipt in _meta")
                return 1
            _log("A-PASS", f"unattended settle + receipt: {json.dumps(receipt)[:300]}")

            # ---- [B] over-cap → autonomous decline (no spend) ----
            tiny = 1  # 1 atomic, far below the price → must decline on the per-call cap
            _log("B", f"[1] re-configure per-call cap = {tiny} atomic (below price) → expect DECLINE")
            _policy(rail, tiny, assets, recipients, session_atomic)
            challenge2 = await _challenge_dict(session, tool, arguments)
            decline = payment.handle_payment(SERVER_LABEL, challenge2)
            if not decline.get("declined") or "voucher_meta" in decline:
                _log("FAIL", f"[B] over-cap charge was NOT safely declined: {decline}")
                return 1
            _log("B-PASS", f"over-cap auto-declined, no spend: {decline.get('error')}")

            _log("PASS", "autonomous mode: settles within budget unattended, declines over-budget, "
                         "never prompts a human")
            return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seller-url", default=os.environ.get("SELLER_URL", "http://localhost:4022/mcp"))
    ap.add_argument("--signer-url", default=os.environ.get("SIGNER_URL", "http://localhost:9000"))
    ap.add_argument("--tool", default=os.environ.get("TOOL_NAME", "echo"))
    ap.add_argument("--args", default=os.environ.get("TOOL_ARGS", '{"q":"turn"}'))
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
                               ns.cap, assets, recipients, ns.session))
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        _log("FATAL", f"{type(exc).__name__}: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
