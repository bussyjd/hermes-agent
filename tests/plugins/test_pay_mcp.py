"""Tests for the pay_mcp plugin (x402 wire, rails, payment orchestration)."""

from __future__ import annotations

import base64
import json

import pytest

from plugins.pay_mcp import payment, rails, x402


# --------------------------------------------------------------------------- #
# x402 wire helpers
# --------------------------------------------------------------------------- #

def _challenge_body(amount="300", network="eip155:84532"):
    return json.dumps({"accepts": [{
        "scheme": "exact", "network": network, "amount": amount,
        "asset": "0x036CbD53842c5426634e7929541eC2318f3dCF7e",
        "payTo": "0x209693Bc6afc0C5328bA36FaF03C514EF312287C",
        "maxTimeoutSeconds": 60, "extra": {"name": "USDC", "version": "2"},
    }]})


def test_parse_challenge_from_payment_required_header():
    doc = {"x402Version": 2, "accepts": [{
        "scheme": "exact", "network": "eip155:84532", "amount": "300",
        "asset": "0xA", "payTo": "0xP", "maxTimeoutSeconds": 60,
        "extra": {"name": "USDC", "version": "2"}}]}
    hdr = base64.b64encode(json.dumps(doc).encode()).decode()
    q = x402.parse_challenge({"payment-required": hdr}, "")
    assert q is not None
    assert q.scheme == "exact" and q.amount == "300" and q.chain_id == 84532
    assert q.pay_to == "0xP" and q.max_timeout == 60


def test_parse_challenge_from_body_with_v1_max_amount():
    body = json.dumps({"accepts": [{
        "scheme": "exact", "network": "base-sepolia",
        "maxAmountRequired": "500", "asset": "0xa", "payTo": "0xd",
        "maxTimeoutSeconds": 120}]})
    q = x402.parse_challenge({}, body)
    assert q is not None and q.amount == "500" and q.chain_id == 84532
    assert q.max_timeout == 120


def test_parse_challenge_rejects_non_exact_and_empty():
    assert x402.parse_challenge({}, "") is None
    assert x402.parse_challenge({}, json.dumps({"accepts": [{"scheme": "upto"}]})) is None
    assert x402.parse_challenge({}, "not json") is None


def test_chain_id_resolution():
    assert x402.chain_id_of("eip155:8453") == 8453
    assert x402.chain_id_of("base-sepolia") == 84532
    assert x402.chain_id_of("eip155:bogus") == 0
    assert x402.chain_id_of("unknownnet") == 0


def test_human_amount_is_six_decimal_best_effort():
    assert x402.human_amount("300", {"name": "USDC"}) == "0.0003 USDC"
    assert x402.human_amount("1000000", {}) == "1 USDC"
    assert "atomic" in x402.human_amount("notanumber", {})


def test_build_payload_and_header_round_trip():
    q = x402.Quote(scheme="exact", network="eip155:84532", amount="300",
                   asset="0xA", pay_to="0xP",
                   extra={"name": "USDC", "version": "2"},
                   accepted={"scheme": "exact", "amount": "300"})
    auth = {"from": "0xF", "to": "0xP", "value": "300",
            "validAfter": "0", "validBefore": "1", "nonce": "0x" + "0" * 64}
    payload = x402.build_payment_payload(q, auth, "0xSIG")
    assert payload["x402Version"] == 2
    assert payload["payload"] == {"signature": "0xSIG", "authorization": auth}
    assert payload["accepted"] == q.accepted
    # header is base64 of the exact same payload
    decoded = json.loads(base64.b64decode(x402.encode_header(payload)))
    assert decoded == payload


def test_eip3009_typed_data_table_wins_over_advertised_name_on_known_chain():
    # base-sepolia (84532): a seller that advertises the wrong human-readable
    # extra.name ("USD Coin", the contract name() getter — obol-stack#612) must
    # NOT make us sign that name. The known-good per-chain table is authoritative
    # for known chains; extra.name/version are display-only there.
    q = x402.Quote(scheme="exact", network="eip155:84532", amount="1",
                   asset="0xUSDC", pay_to="0xP",
                   extra={"name": "USD Coin", "version": "9"})
    td = x402.eip3009_typed_data(q, {})
    assert td["primaryType"] == "TransferWithAuthorization"
    assert td["domain"] == {"name": "USDC", "version": "2",
                            "chainId": 84532, "verifyingContract": "0xUSDC"}

    # base (8453): table value ("USD Coin", "2") wins even when extra is bogus.
    base = x402.Quote(scheme="exact", network="eip155:8453", amount="1",
                      asset="0xUSDC", pay_to="0xP",
                      extra={"name": "MyToken", "version": "7"})
    assert x402.eip3009_typed_data(base, {})["domain"] == {
        "name": "USD Coin", "version": "2",
        "chainId": 8453, "verifyingContract": "0xUSDC"}

    # known chain with no extra advertised still resolves from the table.
    bare = x402.Quote(scheme="exact", network="eip155:8453", amount="1",
                      asset="0xUSDC", pay_to="0xP", extra={})
    assert x402.eip3009_typed_data(bare, {})["domain"]["name"] == "USD Coin"


def test_eip3009_typed_data_explicit_eip712_domain_is_authoritative():
    # An explicit full domain object (Obol convention) wins over everything,
    # including the known-chain table — the seller knows its own contract domain.
    q = x402.Quote(scheme="exact", network="eip155:84532", amount="1",
                   asset="0xUSDC", pay_to="0xP",
                   extra={"name": "USD Coin", "version": "2",
                          "eip712Domain": {"name": "Custom Token", "version": "5"}})
    td = x402.eip3009_typed_data(q, {})
    assert td["domain"]["name"] == "Custom Token"
    assert td["domain"]["version"] == "5"


def test_eip3009_typed_data_unknown_chain_uses_advertised_name():
    # Unknown chain: no trusted table entry, so fall back to advertised
    # extra.name/version (the only signal we have).
    q = x402.Quote(scheme="exact", network="eip155:999999", amount="1",
                   asset="0xA", pay_to="0xB",
                   extra={"name": "MyToken", "version": "7"})
    td = x402.eip3009_typed_data(q, {})
    assert td["domain"] == {"name": "MyToken", "version": "7",
                            "chainId": 999999, "verifyingContract": "0xA"}


def test_eip3009_typed_data_refuses_unknown_chain_without_domain():
    # Unknown chain AND nothing advertised → refuse to sign.
    q = x402.Quote(scheme="exact", network="eip155:999999", amount="1",
                   asset="0xA", pay_to="0xB", extra={})
    with pytest.raises(ValueError):
        x402.eip3009_typed_data(q, {})


def test_detect_challenge_structured_text_and_negatives():
    assert x402.detect_challenge({"x402Version": 2}, "") == {"x402Version": 2}
    assert x402.detect_challenge(None, json.dumps({"accepts": []})) == {"accepts": []}
    assert x402.detect_challenge({"foo": 1}, "plain error") is None
    assert x402.detect_challenge(None, "") is None


# --------------------------------------------------------------------------- #
# rails
# --------------------------------------------------------------------------- #

def _quote(network="eip155:8453", pay_to="0xPAYEE"):
    return x402.Quote(scheme="exact", network=network, amount="300",
                      asset="0xA", pay_to=pay_to,
                      extra={"name": "USDC", "version": "2"},
                      accepted={"scheme": "exact", "amount": "300"})


def test_obol_rail_chain_gate():
    rail = rails.ObolSignerRail("http://signer:9000")
    assert rail.can_settle(_quote("eip155:8453")) is True
    assert rail.can_settle(_quote("eip155:84532")) is True
    assert rail.can_settle(_quote("eip155:1")) is True
    assert rail.can_settle(_quote("eip155:137")) is False        # polygon excluded
    assert rail.can_settle(_quote(pay_to="")) is False           # no recipient


def test_select_rail_picks_first_capable():
    rail = rails.ObolSignerRail("http://signer:9000")
    assert rails.select_rail(_quote(), [rail]) is rail
    assert rails.select_rail(_quote("eip155:137"), [rail]) is None
    assert rails.select_rail(_quote(), []) is None


def test_obol_rail_settle_signs_via_remote_signer(monkeypatch):
    rail = rails.ObolSignerRail("http://signer:9000")
    monkeypatch.setattr(rail, "_signer_address", lambda: "0xWALLET")
    monkeypatch.setattr(rail, "_sign", lambda addr, td: "0xSIGNATURE")
    payload = rail.settle(_quote())
    assert payload["payload"]["signature"] == "0xSIGNATURE"
    auth = payload["payload"]["authorization"]
    assert auth["from"] == "0xWALLET" and auth["to"] == "0xPAYEE"
    assert auth["value"] == "300" == payload["accepted"]["amount"]   # value==amount
    assert auth["validAfter"] == "0" and auth["nonce"].startswith("0x")


def test_obol_rail_settle_raises_x402error_when_signer_unreachable(monkeypatch):
    rail = rails.ObolSignerRail("http://signer:9000")

    def _boom(*a, **k):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(rails.httpx, "get", _boom)
    with pytest.raises(rails.X402Error):
        rail.settle(_quote())


# --------------------------------------------------------------------------- #
# payment orchestration
# --------------------------------------------------------------------------- #

class _FakeRail(rails.SettlementRail):
    name = "fake"

    def can_settle(self, quote):
        return True

    def settle(self, quote):
        auth = {"from": "0xF", "to": quote.pay_to, "value": quote.amount,
                "validAfter": "0", "validBefore": "1", "nonce": "0x" + "0" * 64}
        return x402.build_payment_payload(quote, auth, "0xSIG")


@pytest.fixture
def paid(monkeypatch):
    payment.configure([_FakeRail()], ["X-PAYMENT", "PAYMENT-SIGNATURE"])
    monkeypatch.setattr(payment, "confirm_price", lambda *a, **k: "Pay")
    return {"headers": {}, "body": _challenge_body()}


def test_handle_payment_settles_to_both_channels(paid):
    out = payment.handle_payment("paidmcp", paid)
    assert set(out) == {"voucher_meta", "voucher_headers"}
    pp = out["voucher_meta"]["x402/payment"]
    assert pp["x402Version"] == 2 and pp["payload"]["signature"] == "0xSIG"
    # header channel encodes the SAME payload under each configured name
    assert set(out["voucher_headers"]) == {"X-PAYMENT", "PAYMENT-SIGNATURE"}
    decoded = json.loads(base64.b64decode(out["voucher_headers"]["X-PAYMENT"]))
    assert decoded == pp
    # displayed vs signed: value == amount
    assert pp["payload"]["authorization"]["value"] == pp["accepted"]["amount"]


def test_handle_payment_decline_is_tagged(monkeypatch, paid):
    monkeypatch.setattr(payment, "confirm_price", lambda *a, **k: "Cancel")
    out = payment.handle_payment("paidmcp", paid)
    assert out.get("declined") is True and "declined" in out["error"].lower()
    assert "voucher_meta" not in out


def test_handle_payment_no_rail_is_declined(monkeypatch, paid):
    payment.configure([], ["X-PAYMENT"])
    out = payment.handle_payment("paidmcp", paid)
    assert out.get("declined") is True and "No settlement rail" in out["error"]


def test_handle_payment_unparseable_falls_through(paid):
    assert payment.handle_payment("paidmcp", {"headers": {}, "body": ""}) == {}


def test_handle_payment_settle_failure_is_not_declined(monkeypatch):
    class _BadRail(_FakeRail):
        def settle(self, quote):
            raise rails.X402Error("signer down")

    payment.configure([_BadRail()], ["X-PAYMENT"])
    monkeypatch.setattr(payment, "confirm_price", lambda *a, **k: "Pay")
    out = payment.handle_payment("paidmcp", {"headers": {}, "body": _challenge_body()})
    assert "error" in out and not out.get("declined")   # genuine fault → breaker may trip


# --------------------------------------------------------------------------- #
# unattended (autonomous) settlement
# --------------------------------------------------------------------------- #

# allowlist entries matching _challenge_body()'s asset/payTo (chain eip155:84532)
_AUTO_ASSET = "84532:0x036cbd53842c5426634e7929541ec2318f3dcf7e"
_AUTO_PAYTO = "0x209693bc6afc0c5328ba36faf03c514ef312287c"


def _no_confirm(monkeypatch):
    """Guard: confirm_price must NEVER run on the autonomous path."""
    monkeypatch.setattr(payment, "confirm_price",
                        lambda *a, **k: pytest.fail("confirm_price ran in autonomous mode"))


def _auto_cfg(rail_list, max_atomic, session_atomic=100000,
              assets=(_AUTO_ASSET,), recipients=(_AUTO_PAYTO,)):
    """Configure a COMPLETE unattended policy (the only way autonomy engages)."""
    payment.configure(rail_list, ["X-PAYMENT"], auto_max_atomic=max_atomic,
                      auto_session_atomic=session_atomic,
                      auto_assets=list(assets), auto_recipients=list(recipients))


def test_auto_approve_within_cap_settles_without_confirm(monkeypatch):
    _no_confirm(monkeypatch)
    _auto_cfg([_FakeRail()], 1000)
    out = payment.handle_payment("paidmcp", {"headers": {}, "body": _challenge_body("300")})
    assert set(out) == {"voucher_meta", "voucher_headers"}
    assert out["voucher_meta"]["x402/payment"]["payload"]["signature"] == "0xSIG"


def test_auto_approve_boundary_amount_equals_cap_settles(monkeypatch):
    _no_confirm(monkeypatch)
    _auto_cfg([_FakeRail()], 300)  # amount == cap must settle (0 < amt <= cap)
    out = payment.handle_payment("paidmcp", {"headers": {}, "body": _challenge_body("300")})
    assert "voucher_meta" in out


def test_auto_approve_over_cap_declines(monkeypatch):
    _no_confirm(monkeypatch)
    _auto_cfg([_FakeRail()], 100)
    out = payment.handle_payment("paidmcp", {"headers": {}, "body": _challenge_body("300")})
    assert out.get("declined") is True and "voucher_meta" not in out
    assert "unattended payment policy" in out["error"]


def test_auto_approve_session_budget_exhausts(monkeypatch):
    _no_confirm(monkeypatch)
    _auto_cfg([_FakeRail()], 1000, session_atomic=500)
    first = payment.handle_payment("paidmcp", {"headers": {}, "body": _challenge_body("300")})
    second = payment.handle_payment("paidmcp", {"headers": {}, "body": _challenge_body("300")})
    assert "voucher_meta" in first            # 300 <= 500
    assert second.get("declined") is True     # 300 + 300 > 500


def test_auto_approve_asset_not_allowlisted_declines(monkeypatch):
    _no_confirm(monkeypatch)
    _auto_cfg([_FakeRail()], 1000, assets=("84532:0xdeadbeef",))
    out = payment.handle_payment("paidmcp", {"headers": {}, "body": _challenge_body("300")})
    assert out.get("declined") is True and "voucher_meta" not in out


def test_auto_approve_recipient_not_allowlisted_declines(monkeypatch):
    _no_confirm(monkeypatch)
    _auto_cfg([_FakeRail()], 1000, recipients=("0x000000000000000000000000000000000000dead",))
    out = payment.handle_payment("paidmcp", {"headers": {}, "body": _challenge_body("300")})
    assert out.get("declined") is True and "voucher_meta" not in out


def test_auto_approve_nonpositive_and_unparseable_decline(monkeypatch):
    _no_confirm(monkeypatch)
    _auto_cfg([_FakeRail()], 1000)
    assert payment.handle_payment(
        "paidmcp", {"headers": {}, "body": _challenge_body("abc")}).get("declined") is True
    assert payment.handle_payment(
        "paidmcp", {"headers": {}, "body": _challenge_body("0")}).get("declined") is True


def test_auto_failed_settle_releases_budget():
    class _BadRail(_FakeRail):
        def settle(self, quote):
            raise rails.X402Error("signer down")
    _auto_cfg([_BadRail()], 1000, session_atomic=1000)
    out = payment.handle_payment("paidmcp", {"headers": {}, "body": _challenge_body("300")})
    assert "error" in out and not out.get("declined")   # genuine fault, not policy decline
    assert payment._auto_spent_atomic == 0              # reservation rolled back, budget intact


def test_auto_incomplete_policy_refuses_and_falls_back(monkeypatch):
    # per-call cap set but NO session cap / asset / recipient allowlist → autonomy
    # must NOT engage; the interactive confirm path is used instead.
    payment.configure([_FakeRail()], ["X-PAYMENT"], auto_max_atomic=1000)
    assert payment._auto_enabled() is False
    used = {"confirm": False}
    def _fake_confirm(*a, **k):
        used["confirm"] = True
        return "Cancel"
    monkeypatch.setattr(payment, "confirm_price", _fake_confirm)
    out = payment.handle_payment("paidmcp", {"headers": {}, "body": _challenge_body("300")})
    assert used["confirm"] is True and out.get("declined") is True


def test_auto_disabled_still_uses_confirm(monkeypatch):
    # cap 0 (default) → interactive confirm path is used unchanged.
    payment.configure([_FakeRail()], ["X-PAYMENT"], auto_max_atomic=0)
    monkeypatch.setattr(payment, "confirm_price", lambda *a, **k: "Cancel")
    out = payment.handle_payment("paidmcp", {"headers": {}, "body": _challenge_body("300")})
    assert out.get("declined") is True and "voucher_meta" not in out


def test_load_config_reads_auto_approve(monkeypatch):
    monkeypatch.setenv("HERMES_X402_AUTO_MAX_ATOMIC", "1500")
    monkeypatch.setenv("HERMES_X402_AUTO_SESSION_ATOMIC", "5000")
    monkeypatch.setenv("HERMES_X402_AUTO_ASSETS", "84532:0xabc, 84532:0xdef")
    monkeypatch.setenv("HERMES_X402_AUTO_RECIPIENTS", "0xpayee")
    monkeypatch.setenv("REMOTE_SIGNER_URL", "http://signer:9000")
    cfg = payment.load_config()
    assert cfg["auto_approve_max_atomic"] == 1500
    assert cfg["auto_approve_session_atomic"] == 5000
    assert cfg["auto_approve_assets"] == ["84532:0xabc", "84532:0xdef"]
    assert cfg["auto_approve_recipients"] == ["0xpayee"]


def test_load_config_malformed_cap_does_not_crash(monkeypatch):
    monkeypatch.setenv("HERMES_X402_AUTO_MAX_ATOMIC", "not-a-number")
    monkeypatch.setenv("REMOTE_SIGNER_URL", "http://signer:9000")
    cfg = payment.load_config()  # must not raise — degrades to autonomy-off
    assert cfg["auto_approve_max_atomic"] == 0


# --------------------------------------------------------------------------- #
# config + confirm
# --------------------------------------------------------------------------- #

def test_load_config_defaults_are_inert(monkeypatch):
    for var in ("HERMES_X402_SIGNER_URL", "REMOTE_SIGNER_URL", "HERMES_X402_AUTH_TTL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(payment, "load_config",
                        payment.load_config)  # ensure real impl
    cfg = payment.load_config()
    assert cfg["signer_url"] is None              # inert unless opted in
    assert cfg["payment_headers"] == ["X-PAYMENT"]
    assert isinstance(cfg["auth_ttl"], int)


def test_load_config_env_opts_in(monkeypatch):
    monkeypatch.setenv("REMOTE_SIGNER_URL", "http://signer:9000")
    cfg = payment.load_config()
    assert cfg["signer_url"] == "http://signer:9000"


def test_confirm_price_gateway_path(monkeypatch):
    from tools import clarify_gateway
    import tools.approval as approval

    monkeypatch.setattr(approval, "get_current_session_key", lambda: "sess:1")
    monkeypatch.setattr(clarify_gateway, "get_notify", lambda key: (lambda entry: None))
    monkeypatch.setattr(clarify_gateway, "register",
                        lambda **kw: type("E", (), {})())
    monkeypatch.setattr(clarify_gateway, "get_clarify_timeout", lambda: 60)
    monkeypatch.setattr(clarify_gateway, "wait_for_response", lambda cid, timeout: "Pay")
    assert payment.confirm_price("0.0003 USDC", "srv", asset="0xA", atomic="300") == "Pay"

    monkeypatch.setattr(clarify_gateway, "wait_for_response", lambda cid, timeout: "")
    assert payment.confirm_price("0.0003 USDC", "srv") == ""


def test_confirm_price_cli_fallback(monkeypatch):
    import tools.approval as approval

    monkeypatch.setattr(approval, "get_current_session_key", lambda: "")
    from tools import clarify_gateway
    monkeypatch.setattr(clarify_gateway, "get_notify", lambda key: None)
    monkeypatch.setattr(approval, "prompt_dangerous_approval",
                        lambda **kw: "once")
    assert payment.confirm_price("0.0003 USDC", "srv") == "Pay"
    monkeypatch.setattr(approval, "prompt_dangerous_approval",
                        lambda **kw: "deny")
    assert payment.confirm_price("0.0003 USDC", "srv") == "Cancel"


# --------------------------------------------------------------------------- #
# registration wiring
# --------------------------------------------------------------------------- #

def test_register_installs_recovery_when_signer_configured(monkeypatch):
    import plugins.pay_mcp as plugin
    import tools.payment_hook as ph

    ph.register_payment_recovery(None, None)
    monkeypatch.setattr(plugin.payment, "load_config", lambda: {
        "signer_url": "http://signer:9000", "auth_ttl": 600,
        "payment_headers": ["X-PAYMENT"]})
    plugin.register(ctx=object())
    assert ph.get_payment_handler() is plugin.payment.handle_payment
    assert ph.get_challenge_detector() is plugin.x402.detect_challenge


def test_register_inert_without_signer(monkeypatch):
    import plugins.pay_mcp as plugin
    import tools.payment_hook as ph

    ph.register_payment_recovery(None, None)
    monkeypatch.setattr(plugin.payment, "load_config", lambda: {
        "signer_url": None, "auth_ttl": 600, "payment_headers": ["X-PAYMENT"]})
    plugin.register(ctx=object())
    assert ph.get_payment_handler() is None
    assert ph.get_challenge_detector() is None
