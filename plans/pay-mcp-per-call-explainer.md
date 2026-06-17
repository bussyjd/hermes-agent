# Paying for a specific MCP tool — worked example + the work to finish it

Scope: an agent paying **per MCP tool call** (NOT per inference turn). This is the
case `pay_mcp` was built for and is closest to done. Diagrams are ASCII.

---

## The example

The Hermes agent is mid-task ("find recent coverage of <topic>"). It decides to
call a tool on a **paid** MCP server:

- Seller runs `obol sell mcp premium-search --pay-to 0xSELLER --price 0.01
  --chain base-sepolia --tool-name search --upstream https://internal/search`
- The tool `search` costs **$0.01 USDC** per call. The seller's own API key for the
  real search backend is injected server-side; the buyer never sees it.
- The agent's wallet lives in the **obol remote-signer** (no private key in the
  Hermes process).

Goal: the agent calls `search(...)`, the server says "pay first", the user approves
once in chat, the plugin pays, and the call returns results — all inside the single
`tools/call`.

---

## Who's who (components)

```
┌──────────────────────────── HERMES AGENT  (the buyer) ─────────────────────────┐
│                                                                                │
│   LLM turn ──calls──►  MCP tool dispatch  ───────►  pay_mcp plugin             │
│                        tools/mcp_tool.py            plugins/pay_mcp/           │
│                        (_handler = the seam)        • parse 402     x402.py    │
│                            │   ▲                     • pick a rail   rails.py   │
│                            │   │  generic hook       • confirm+settle payment. │
│                            │   │  tools/payment_hook.py        │               │
│                            ▼   │                               │ sign (httpx)  │
│                   in-chat confirm  (Pay / Cancel)              │               │
│                   tools/clarify_gateway                        ▼               │
└────────────────────────────────────────────────┬──────────────────────────────┘
                          MCP wire                │ httpx  (no key in-process)
                   (voucher in params._meta)      │
                                ▼                 ▼
            ┌────────────────────────────┐   ┌──────────────────────────┐
            │  obol sell mcp  (SELLER)   │   │   obol remote-signer     │
            │  tool: search   $0.01      │   │   holds the agent wallet │
            │  verify → run → settle     │   │   signs EIP-3009 / USDC  │
            │  (all inside the call)     │   └──────────────────────────┘
            └─────────────┬──────────────┘
                          │ verify / settle (HTTP)
                          ▼
                  ┌────────────────┐
                  │ x402           │
                  │ facilitator    │
                  └────────────────┘
```

Key idea: a **paid MCP server signals 402 IN-BAND** — not as an HTTP 402, but as a
normal `tools/call` result with `isError=true` carrying the x402 challenge. The
voucher goes back in the next request's `params._meta["x402/payment"]`. That is the
whole reason this needs plugin support and not just an HTTP header.

---

## The flow that works TODAY (crypto rail)

Each step is `FROM → TO : message`. Everything here is already implemented and passes
the in-memory end-to-end test.

```
[1]  LLM        → dispatch   : call search(query="...")
[2]  dispatch   → seller     : tools/call search           (HTTP 200, MCP)
[3]  seller     → dispatch   : CallToolResult(isError=true)
                               { x402Version:2, accepts:[ exact, $0.01 USDC,
                                 asset=0xUSDC, payTo=0xSELLER, network=base-sepolia ] }
        ── core seam sees isError, asks the registered detector ──
[4]  dispatch   → pay_mcp    : detect_challenge(result)  → yes, it's an x402 402
[5]  pay_mcp    → pay_mcp    : parse_challenge → Quote(amount, asset, payTo, chain)
[6]  pay_mcp    → pay_mcp    : select_rail(Quote) → ObolSignerRail (scheme=exact, chain ok)
        ── confirmation gate ──
[7]  pay_mcp    → user       : "premium-search wants $0.01 USDC (≈10000 atomic).
                               Token 0xUSDC, recipient 0xSELLER. Approve?"  [Pay/Cancel]
[8]  user       → pay_mcp    : Pay
        ── sign with NO key in-process ──
[9]  pay_mcp    → signer     : GET /api/v1/keys            → 0xAGENT
[10] pay_mcp    → signer     : POST /sign/0xAGENT/typed-data  (EIP-3009 TransferWithAuth)
[11] signer     → pay_mcp    : signature
[12] pay_mcp    → dispatch   : voucher_meta = { "x402/payment": PaymentPayload
                               { x402Version:2, accepted, payload:{signature, authorization} } }
        ── retry the SAME tool call, now carrying the voucher ──
[13] dispatch   → seller     : tools/call search   params._meta["x402/payment"] = voucher
[14] seller     → facilitator: verify(voucher)     → valid
[15] seller     → seller     : run search() against the upstream API
[16] seller     → facilitator: settle(voucher)     → tx hash        (only AFTER success)
[17] seller     → dispatch   : CallToolResult(ok)
                               result._meta["x402/payment-response"] = { tx hash, ... }
[18] dispatch   → LLM        : search results
```

Money-safety properties already baked in:

- **Verify→run→settle is inside the tool call** (seller side): a failed tool is never
  settled, so you never pay for nothing.
- **One-shot voucher**: the `_meta` voucher is armed for exactly the retried
  `tools/call` and cleared after — an SSE keepalive or reconnect can't burn it.
- **Per-server reject cooldown + decline-aware breaker** (buyer side): a repeat-402 or
  ambiguous post-charge failure won't double-charge; a user "Cancel" isn't treated as a
  server fault.

---

## What is DONE vs the work to FINISH it (crypto × MCP)

```
 DONE (code-complete, unit + in-memory e2e green)        |  STATUS
 ───────────────────────────────────────────────────────┼─────────
 generic core seam  (payment_hook.py + mcp_tool.py)      |  ✓ built, AGENTS.md-compliant
 in-band 402 detect (detect_challenge)                   |  ✓
 parse challenge → Quote (header + accepts[] body)       |  ✓
 in-chat confirm   (clarify gateway + CLI fallback)      |  ✓
 ObolSignerRail    (remote-signer EIP-3009, no key)      |  ✓
 voucher via _meta + one-shot retry                      |  ✓
 FastMCP in-memory round-trip test                       |  ✓ green
```

```
 WORK TO FINISH  (mostly VALIDATION, little new code)              |  TYPE        SIZE
 ─────────────────────────────────────────────────────────────────┼───────────────────
 1. On-chain smoke: real `obol sell mcp` + real facilitator +      |  validation  —
    funded wallet on Base-Sepolia; confirm verify/settle round-trip|
 2. Confirm mcp==1.26.0 serializes the slash key                   |  validation  —
    `_meta["x402/payment"]` onto the wire (capture raw tools/call) |
 3. Consume the receipt: read result._meta["x402/payment-response"]|  code        ~10 LOC
    for the tx hash (defined today but never read → loses receipt) |
 4. Regression test: base-sepolia USDC EIP-712 domain name =       |  test        small
    "USDC" not "USD Coin" (the silent-reject landmine)             |
 5. Commit the plugin (uncommitted in this worktree) + hermes PR   |  process     —
```

Bottom line for **crypto MCP**: this is *validation + 2 small polish items*, not new
architecture. PR #651 (Stripe/Tempo) does **not** touch this path and does not break
it — the crypto MCP 402/voucher flow is byte-identical with or without #651.

---

## If you want to pay for an MCP tool with a CARD (fiat)

This is NOT enabled by PR #651. #651 added Stripe/Tempo to the **HTTP** verifier only
(`obol sell inference` / `obol sell http`). The **MCP** seller (`obol sell mcp`) is
crypto-only, and `pay_mcp` has no card rail. So card-per-MCP-call is net-new on BOTH
sides:

```
                      CRYPTO (today)              CARD  (work needed)
                  ─────────────────────       ─────────────────────────────
 SELLER  obol     sell mcp  → x402mcp.Serve    + add --pay-with card to sell mcp
                  crypto Options only            + card challenge in the MCP wrapper
                                                 + Stripe authorize/capture in-tool
                                                 (port internal/x402/card.go to the
                                                  MCP transport)

 BUYER   pay_mcp  ObolSignerRail (EIP-3009)     + StripeRail / MPP rail
                  reads accepts[scheme=exact]     + read the card challenge
                                                 + mint SPT (reuse stripe-link-cli
                                                   skill as the credential source)
                                                 + deliver as Authorization: Payment
                                                   or X-PAYMENT {spt}
```

Two design forks to decide before building the card path:

- **Approval model**: `pay_mcp` confirms in chat; the `stripe-link-cli` skill approves
  in the external Stripe Link app. Card-via-`pay_mcp` would fork that — decide which is
  the source of truth.
- **Overlap**: hermes already ships buyer-side card/Tempo as skills (`stripe-link-cli`,
  `mpp-agent`). A card rail in `pay_mcp` should *call those* to mint the token, not
  re-implement Stripe signing.

---

## Recommendation

For "an agent pays for a specific MCP tool," finish the **crypto** path — it's one
smoke run + ~2 small items away from real-world ready, and it's the only path where the
plugin's in-chat confirm + automatic settle already works end-to-end. Treat card-per-
MCP-call as a separate, larger initiative (seller + buyer) to open only if a real seller
prices an MCP tool in fiat.
