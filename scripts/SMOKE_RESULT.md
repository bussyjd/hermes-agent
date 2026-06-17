# pay_mcp crypto smoke — GREEN (2026-06-17)

A real Base-Sepolia USDC payment settled end-to-end through the `pay_mcp` plugin's
own wire + rail code against a real `obol sell mcp` seller.

## Result

| | |
|---|---|
| Tool call | `echo` on a paid `obol sell mcp` server, $0.001 USDC, eip155:84532 |
| Buyer (signer) | Bob `0x57b0eF875DeB5A37301F1640E469a2129Da9490E` (obol `remote-signer:v0.4.0`) |
| Seller (payTo) | Alice `0xC0De030F6C37f490594F93fB99e2756703c4297E` |
| Facilitator | `https://x402.gcp.obol.tech` (obol hosted) |
| Settle tx | `0xba99dd88ccd80d9f75e7580a223635836f93a651bc76244013ba1fd9e73746e9` — status 1 |
| On-chain Transfer | Bob → Alice, **1000 atomic (0.001 USDC)** |
| Balance delta | Bob −1000, Alice +1000 (exact) |
| Receipt | `_meta["x402/payment-response"]` = `{success:true, payer:Bob, transaction:0xba99…, network:eip155:84532}` |

## What it proves (the design-doc open items, now closed)

1. **The voucher round-trips on the wire** — `mcp==1.26.0` serializes the
   slash-bearing `_meta["x402/payment"]` key onto JSON-RPC and the obol seller
   decodes it. (Was the one unverified link.)
2. **`ObolSignerRail` signs a valid EIP-3009 voucher** via the remote-signer with
   no private key in-process.
3. **Full verify → settle → receipt** against a real facilitator on a real chain.

The harness reuses the shipped `plugins/pay_mcp/x402.py` + `rails.py` **unmodified**
— a green run validates the real plugin logic, not a reimplementation. Only the
in-chat confirm is bypassed (smoke = auto-approve).

## Topology (spark1, DGX GB10)

```
 harness (.venv, mcp 1.26.0)
   │  SELLER_URL=http://localhost:4022/mcp
   │  SIGNER_URL=http://localhost:9000   (kubectl port-forward → remote-signer)
   ▼
 obol sell mcp  ──proxy POST──►  echo upstream :8088
   │  (tool=echo, $0.001 base-sepolia USDC, payTo=Alice)
   ▼
 https://x402.gcp.obol.tech  ──settle──►  Base Sepolia USDC
```

## Reproduce

Files: `scripts/smoke_pay_mcp_crypto.py`, `scripts/smoke_echo_upstream.py`.
Needs (on the runner): `mcp==1.26.0` + `httpx`; `plugins/pay_mcp/{x402,rails}.py`
importable; a reachable `obol sell mcp` seller and an obol remote-signer holding a
funded Base-Sepolia USDC wallet.

```bash
# upstream + seller (seller built from a branch with `obol sell mcp`, e.g. #651)
python3 smoke_echo_upstream.py 8088 &
obol sell mcp smoke --pay-to <ALICE> --price 0.001 --chain base-sepolia \
  --tool-name echo --upstream http://localhost:8088/ \
  --facilitator https://x402.gcp.obol.tech &
kubectl -n hermes-obol-agent port-forward svc/remote-signer 9000:9000 &

# buyer harness (reuses the real plugin code)
SELLER_URL=http://localhost:4022/mcp SIGNER_URL=http://localhost:9000 \
  TOOL_NAME=echo TOOL_ARGS='{"q":"smoke"}' \
  python3 smoke_pay_mcp_crypto.py
# exit 0 = full settle + receipt;  2 = voucher accepted, no on-chain settle;  1 = failure
```

Note: `obol sell mcp` advertises USDC (EIP-3009) on base-sepolia, which pay_mcp
settles natively. OBOL on base-sepolia is Permit2 and is NOT payable by pay_mcp today.

---

# pay_mcp AUTONOMOUS (agent-turn) smoke — GREEN (2026-06-17)

The same paid-MCP path settled **with no human confirm** — the capability a real
agent turn needs. Harness `scripts/smoke_pay_mcp_autonomous.py` drives the plugin's
REAL `payment.handle_payment(server, {"headers": {}, "body": <challenge>})` — the
exact call `tools/mcp_tool.py` makes on the in-band 402 path — in unattended mode,
with a guard that fails if `confirm_price` is ever invoked.

| Check | Result |
|---|---|
| [A] within cap + allowlisted asset + allowlisted payee | AUTO-APPROVED unattended → on-chain settle tx `0xb22f8d84…a1b5` (status 1), Bob→Alice 1000 atomic; receipt returned |
| [B] charge over the per-call cap | AUTO-DECLINED, no spend |
| confirm_price invoked? | never (guard armed) |

Balance delta (smoke #2): Bob 4,926,999 → 4,925,999 (−1000); Alice 1,181,600 → 1,182,600 (+1000).

## The unattended policy (safety model)

Unattended mode is DEFAULT-OFF and engages only with a COMPLETE, bounded policy
(fail-closed; a partial policy is ignored and confirmation is required):
`auto_approve_max_atomic > 0` (per-call cap) **and** `auto_approve_session_atomic > 0`
(finite cumulative cap) **and** non-empty `auto_approve_assets` (pins token by
chain+contract) **and** non-empty `auto_approve_recipients` (pins payee). A charge
auto-settles only when within both caps and paying an allowlisted asset to an
allowlisted recipient; the session-budget check-and-reserve is atomic under a lock,
and a failed settle rolls the reservation back. Every decision logs at WARNING
(`pay_mcp[auto]`). These five controls came out of an adversarial safety review that
flagged the original cap-only design as unsafe (asset-blind, recipient-blind,
unbounded cumulative, racy, burned budget on failed settle).

```bash
SELLER_URL=http://localhost:4022/mcp SIGNER_URL=http://localhost:9000 \
  TOOL_NAME=echo TOOL_ARGS='{"q":"agent-turn"}' AUTO_MAX_ATOMIC=2000 \
  AUTO_ASSETS=84532:0x036cbd53842c5426634e7929541ec2318f3dcf7e \
  AUTO_RECIPIENTS=0x<your-payee> \
  python3 smoke_pay_mcp_autonomous.py     # exit 0 = [A] settled unattended AND [B] declined over-cap
```

What this does NOT cover: a full hermes agent runtime turn (an LLM deciding to call
the tool). The payment-critical path — the real plugin entry point, autonomous
decision, live signing, on-chain settle — is exercised end-to-end; only the
agent-runtime wrapper that emits the tool call is simulated.
