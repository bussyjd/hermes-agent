# Pay‑for‑MCP — Research + Plugin Architecture for hermes‑agent

> A modular plugin that lets hermes‑agent transact for paid MCP tools/servers. When an MCP call
> returns **HTTP 402 Payment Required** (or advertises a price), the agent surfaces an **in‑chat
> confirmation** (price + which MCP), the user confirms/pays, the plugin **settles** through a
> pluggable rail, then **retries** the original call.
>
> Rails (pluggable behind one interface): **x402** (crypto‑native, USDC/Base) · **obol‑stack
> credits** (a *pre‑funded x402 voucher pool*, used as the default source) · **MPP** (mpp.dev —
> the only fiat/credit‑card path, via Stripe).
>
> Status: **IMPLEMENTED v0.2 — dual‑transport, compliant, tested.** Files:
> `plugins/pay_mcp/{__init__,x402,rails,payment}.py` + `plugin.yaml`, `tools/payment_hook.py`, a
> generic seam in `tools/mcp_tool.py`, and `pay_mcp` in `DEFAULT_CONFIG`.
> **Two delivery channels** behind one rail: canonical paid‑MCP via the MCP request
> `_meta["x402/payment"]` (in‑band `CallToolResult` 402, the primary path — covers `@x402/mcp`,
> MCPay, and the coming obol‑sell‑mcp), and the HTTP `X‑PAYMENT` header (real httpx 402 / obol
> ForwardAuth). **Compliance:** the core seam is protocol‑agnostic — a generic
> `register_payment_recovery(handler, detector)` surface; all x402 specifics (challenge shape,
> voucher build, header names, confirm) live in the plugin. **Tested:** pytest unit suites + an
> end‑to‑end FastMCP in‑memory `_meta` round‑trip smoke test (no chain/deps); 339 tests green incl.
> MCP‑infra, zero regressions. Passed two adversarial review rounds (20 findings fixed).
> **Not yet run against a real on‑chain x402 server** (needs a live facilitator + funded
> wallet/remote‑signer). Enable with `pay_mcp.enabled: true` (or `HERMES_X402_SIGNER_URL` /
> `REMOTE_SIGNER_URL`); inert until a signer is configured. Rail interface:
> `plugins/pay_mcp/rails.py:SettlementRail`.
>
> **EIP‑712 domain trust hardened (`x402.eip3009_typed_data`).** The buyer now treats the
> known‑good per‑chain USDC domain table (`_USDC_DOMAIN`) as **authoritative over the
> seller‑advertised `extra.name`/`extra.version`** for known chains — mirroring obol
> `buy.py::_resolve_eip3009_domain`. Precedence: (1) an explicit full domain object
> `extra.eip712Domain{name,version}` (Obol convention) ▸ (2) the per‑chain table for a known
> chainId ▸ (3) advertised `extra.name`/`version` only for unknown chains ▸ (4) else refuse to
> sign. `extra.name` mirrors the contract `name()` getter, a human‑readable display string that
> diverges from the EIP‑712 signing domain (e.g. base‑sepolia USDC advertises "USD Coin" but
> signs under "USDC" — ObolNetwork/obol‑stack#612). This closes the prior
> "favorable‑by‑coincidence" domain‑trust gap where a seller advertising a wrong `extra.name`
> would have made the buyer sign the wrong domain and the facilitator would reject it.
> **Open item:** consuming the settlement receipt (`_meta["x402/payment-response"]`) on the
> retried call — surface/log the on‑chain settle proof to the user — remains a separate TODO.

---

## 0. TL;DR — the five decisions that shape everything

1. **Your three rails are really 2.5.** obol‑stack "credits" are not fungible money — they are a
   finite pool of **pre‑signed x402 vouchers** (ERC‑3009 `TransferWithAuthorization`) cached in a
   Kubernetes ConfigMap. So **obol and x402 share one wire format**; obol is just *"x402 where the
   signature comes from a pre‑funded pool instead of a live wallet."* **MPP is the genuinely
   separate rail** (HTTP standard‑auth headers, out‑of‑band settle, fiat via Stripe). Model the
   abstraction around **one x402 rail with a pluggable *signer* (obol‑pool ▸ live‑wallet), plus a
   distinct MPP rail.**

2. **hermes already has the exact retry template — for 401, not 402.** Every MCP tool call funnels
   through one chokepoint that already does *catch → recover → retry* for OAuth 401s. Adding 402 is
   a near‑mechanical clone of that helper. (`tools/mcp_tool.py:2704`, retry at `:2198`.)

3. **The confirm primitive already exists and is chat‑safe.** `clarify_gateway.register()` +
   `wait_for_response()` blocks the agent heartbeat‑safely across CLI **and** Telegram/Discord/Slack
   — exactly the surface for "here's the price, confirm?". (`tools/clarify_gateway.py:78,103`.)

4. **Official prior art exists and is the strongest signal.** Coinbase/x402 ships
   **`@x402/mcp`** (`createPaymentWrapper`) + **`@x402/axios`** (`wrapAxiosWithPayment`) at v2.14.0,
   which wire 402→sign→retry into the MCP tool‑call lifecycle. **But the reference flow pays
   automatically with no confirmation** — your in‑chat confirm is an *addition* the plugin inserts
   between "detect 402" and "sign payment." Other prior art: `microchipgnu/MCPay`, `PayMCP/paymcp`,
   `AgentlyHQ/aixyz`, Vercel's `x402-mcp`.

5. **Don't build a money concept in core.** hermes has **zero** payment/wallet code today
   (`budget_config` is a *char* budget, not money). Add a **thin extension point** in the MCP
   except‑block and keep all payment logic in a self‑contained `plugins/pay_mcp/` plugin.

---

## 1. The landscape (cited)

### 1.1 HTTP 402 is the shared trigger; three standards revive it differently

| | **x402** | **MPP (Machine Payments Protocol)** | **L402 / LSAT** |
|---|---|---|---|
| Maintainer | x402 Foundation (orig. Coinbase) | Tempo Labs + Stripe | Lightning Labs |
| Settlement | On‑chain stablecoin (USDC/EURC) | **Fiat (Stripe), Tempo, ACH** | Bitcoin Lightning |
| Headers | `PAYMENT-REQUIRED`/`-SIGNATURE`/`-RESPONSE` (v2); `X-PAYMENT` (v1) | Standard `WWW-Authenticate: Payment` → `Authorization: Payment` → `Payment-Receipt` | `WWW-Authenticate: LSAT` (macaroon + invoice) |
| Settle timing | Server settles via **facilitator** | **Out‑of‑band**, credential proves it | Pay invoice, present preimage |
| Wallet needed | Yes (or pre‑signed pool) | **No** (card via Stripe) | Lightning node/wallet |
| Maturity | Live; v1 May 2025, v2 Dec 2025 | IETF Internet‑Draft, Mar 2026 | Stable, niche |

All three are **young and fast‑moving** — treat wire formats as versioned, not fixed.

### 1.2 x402 — the crypto‑native rail (HIGH confidence, primary sources)

**Four‑step flow** [[x402 spec v1]]: client requests → server returns **402 + `PaymentRequirements`**
→ client retries with a **signed payment authorization** → server **settles on‑chain**.

**402 body fields you render as a confirmation card** (v1): `x402Version`, `error`, and an
`accepts[]` array of `PaymentRequirements`, each with:
- `scheme` (e.g. `"exact"`) · `network` (e.g. `base-sepolia`) · `maxAmountRequired` (atomic units)
  · `asset` (token contract) · `payTo` (recipient wallet). [[x402 spec v1]]

> **Version drift (must handle both):** v2 renames `maxAmountRequired → amount`, uses **CAIP‑2**
> network ids (`eip155:8453`), `x402Version: 2`, and moves requirements out of the JSON body into a
> base64 **`PAYMENT-REQUIRED`** header. [[x402 v2 HTTP transport]] The plugin's parser must normalize v1 **and** v2.

**The `exact` scheme = gasless EIP‑3009.** `transferWithAuthorization(from,to,value,validAfter,
validBefore,nonce)` — the user **signs an authorization** (no gas, no tx broadcast by them); the
facilitator broadcasts. The **`nonce` + `validBefore` window is your built‑in replay bound.**
Canonical asset: USDC on Base mainnet `0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913` (chain 8453;
Sepolia 84532). [[x402 spec v1]] [[x402 network support]]

**Facilitator = the pluggable settlement seam.** A non‑custodial service exposing **`POST /verify`**
(validate a payment payload, no broadcast) and **`POST /settle`** (broadcast + confirm). Sellers run
no chain infra; many independent facilitators exist (Coinbase/CDP hosted, OpenZeppelin, Stellar,
Cronos, Cloudflare). **This `/verify`+`/settle` contract is the model for your rail interface.**
[[x402 facilitator]]

**Official MCP packages (the key prior art).** `@x402/mcp` `createPaymentWrapper` + `@x402/axios`
`wrapAxiosWithPayment`/`x402Client` (v2.14.0, Apache‑2.0). An **axios interceptor inside the MCP
server** detects a downstream 402, auto‑signs with `EVM_PRIVATE_KEY`/`SVM_PRIVATE_KEY`
(`registerExactEvmScheme`/`...Svm...`), and returns paid data. **Caveat (from the research):** the
402 is detected at the **axios/HTTP layer inside the MCP server acting as a paying bridge**, *not*
by the MCP protocol layer, and the default flow is **fully automatic (no user confirm).**
[[x402 MCP guide]] [[@x402/mcp]] [[@x402/axios]]

### 1.3 MPP — the fiat/card rail (HIGH confidence, primary sources)

**Machine Payments Protocol**, `mpp.dev`, co‑authored by **Tempo Labs + Stripe**; submitted to IETF
as **`draft-ryan-httpauth-payment`** (a `Payment` HTTP auth scheme, ~Mar 2026). SDKs: **`mppx`**
(TypeScript, by Wevm — the viem/wagmi org), **`pympp`** (Python), **`mpp-rs`** (Rust). [[MPP overview]] [[mpp-specs]] [[Stripe MPP blog]]

**Flow uses standard HTTP auth headers** (not custom `X-*`): 402 with
**`WWW-Authenticate: Payment`** challenge (id/realm/method/intent/request → cost, methods, expiry)
→ client pays **out‑of‑band** → retries with **`Authorization: Payment`** credential →
server returns **`Payment-Receipt`**. Because it reuses `WWW-Authenticate`/`Authorization`,
**MPP and x402 can coexist on the same server** without header conflicts. [[MPP protocol]] [[Cloudflare MPP]]

**The fiat bridge (your requirement (c)).** Via **Stripe Shared Payment Tokens (SPT)** — Visa,
Mastercard, wallets, Klarna/Affirm — **no stablecoin wallet required.** Client mints an SPT from a
saved card → server consumes it to create a Stripe **PaymentIntent** → settles on card rails. Stripe
lists this at **Production** status (`paymentMethodTypes: ['card','link']`, $0.50 card minimum).
**This is the rail that lets the user pay by card in the chat session.** [[MPP Stripe method]] [[Stripe MPP docs]]

**Pluggability blueprint.** MPP layers a method‑agnostic **Core** (402 semantics, headers, IANA
registries) + **Intents** (charge/authorize/subscription) + **Methods** (Tempo, Stripe, ACH) +
**Extensions** (discovery, identity). It explicitly maps **x402's `exact` ⇄ MPP `charge` intent**,
so one abstraction can target both. [[mpp-specs]] [[MPP vs x402]]

### 1.4 obol‑stack "credits" = a pre‑funded x402 voucher pool (from the code, not the web)

From reading `/Users/bussyjd/Development/Obol_Workbench/obol-stack`:

- **What it is:** a Go/k3d framework for agents to run infra locally with **x402 payment gateways**.
  (`README.md`)
- **"Credits / auth‑pool" = pre‑signed vouchers.** The agent pre‑signs a bounded batch of
  ERC‑3009 (USDC) / Permit2 (OBOL) authorizations and stores them in a ConfigMap; the
  **`x402-buyer` sidecar** pops one per paid request and has **zero signer access**. *"Spending is
  bounded by design: max loss = N × price."* (`internal/x402/buyer/proxy.go`,
  `cmd/x402-buyer/main.go`.) **Balance = number of unspent vouchers.**
- **Debit semantics:** two‑phase **Hold → Confirm → Release** FIFO pop
  (`internal/x402/buyer/signer.go:210`; durable consumed‑nonce ledger in `state.go`).
- **Read balance:** `GET http://<sidecar>:8402/status` → `{remaining, spent}` per upstream
  (**unauthenticated, in‑cluster only**), or the `PurchaseRequest` CRD `.status.remaining`
  (`internal/monetizeapi/types.go:574`).
- **Settlement path:** facilitator `POST /verify` + `POST /settle`
  (`internal/x402/forwardauth.go:242,290`), facilitator image built from **`ObolNetwork/x402-rs`**.
  Key custody via an out‑of‑process **remote‑signer** (`internal/erc8004/signer.go`).
- **No MPP, no Stripe, no fiat** anywhere. Settlement is 100% on‑chain USDC/OBOL.

> **The load‑bearing constraint:** a voucher is bound to an **exact** `(network, payTo, asset,
> price)` tuple (strict `CanSign`, `signer.go:156`). A voucher minted to pay Seller A at $0.01
> **cannot** settle a charge to Seller B. So "use obol credits for *any* paid MCP" only works when
> either **(a)** the MCP seller is **pre‑registered** as an x402 upstream with matching vouchers, or
> **(b)** you **mint a fresh single voucher per charge** via the remote‑signer (obol's own
> `buy.py cmd_pay` one‑off model — "max loss = one price").

### 1.5 The other standards (LOWER confidence — flagged by the research as unverified)

The verification pass did **not** confirm detailed claims for these; treat as orientation, confirm
before building.

- **L402 / LSAT (Lightning):** `WWW-Authenticate: LSAT` returns a **macaroon** (capability token) +
  a **Lightning invoice**; client pays the invoice, gets a **preimage**, presents
  `Authorization: LSAT <macaroon>:<preimage>`. A viable **fourth rail** for Bitcoin micropayments;
  reverse‑proxy reference impl is `lightninglabs/aperture`. [[L402 spec]]
- **AP2 (Google Agent Payments Protocol):** about **mandates/intents** — a user‑signed authorization
  delegating bounded spend to the agent (stronger per‑call *authorization* than a single chat
  confirm). Has an `a2a-x402` extension. Relevant if you later want spend mandates/limits, not for
  settlement mechanics. [[AP2 spec]]
- **ERC‑8004 (agent identity/trust):** on‑chain identity/reputation/validation registries. Relevant
  for **trusting which seller you pay** and for the agent's own identity (obol already uses a
  remote‑signer + `internal/erc8004/`), **not** for moving the money. [[ERC‑8004]]
- **Coinbase AgentKit / Commerce Payments Protocol:** wallet/commerce framework; an alternative
  live‑signing backend for the x402 rail. [[AgentKit commerce]]

### 1.6 Prior art to study before writing code

| Repo / pkg | What it gives you |
|---|---|
| `@x402/mcp`, `@x402/axios` (npm v2.14.0) | Official 402→sign→retry **interceptor** for MCP; the pattern to port to Python/httpx — minus its auto‑pay default. [[@x402/mcp]] |
| `microchipgnu/MCPay` | MCP + x402 infrastructure / gateway. |
| `PayMCP/paymcp`, `blustAI/paymcp-ts` | MCP‑payments middleware; how payment wraps the tool‑call lifecycle. |
| `AgentlyHQ/aixyz` | Payment‑native SDK combining **MCP + x402 + ERC‑8004**. |
| Vercel `x402-mcp` blog | Productized MCP‑tool payments write‑up. |
| `wevm/mppx`, `tempoxyz/mpp-specs` | MPP TS SDK + CC0 spec for the fiat rail. |

---

## 2. How this maps onto hermes‑agent's real code (grounded)

**The chokepoint.** Every MCP tool registers `_make_tool_handler` (`tools/mcp_tool.py:3414`); the
actual invoke is `session.call_tool` inside `_call_once` (`:2639/:2687`). All errors land in one
except block (`:2704`). Today **only 401** is special‑cased (`_is_auth_error`, `:2087`); a **402
`httpx.HTTPStatusError` falls straight through to a generic `{"error": "MCP call failed…"}` string
at `:2730`.** That is precisely where 402 currently dies — and where the interceptor goes.

**The template to clone.** `_handle_auth_error_and_retry` (`:2106–2226`):
detect → `manager.handle_401` → rebuild session w/ creds → `_await_ready` →
**`result = retry_call()`** (`:2198`, the same zero‑arg `_call_once`) → return, or a structured
`{"error":…, "needs_reauth": True}`. Your `_handle_payment_required_and_retry` is the same shape,
keyed on `status_code == 402`, where "recovery" = **prompt → settle → inject proof → retry.**

**The confirm primitive.** `tools/clarify_gateway.py` — `register(clarify_id, session_key,
question, choices)` (`:78`) + `wait_for_response(clarify_id, timeout)` (`:103`, polls in 1s slices so
the inactivity watchdog won't kill the agent while the user pays) + `resolve_gateway_clarify` (`:150`).
Works on CLI **and** every chat platform. (CLI‑only fallback: `approval.prompt_dangerous_approval`,
`tools/approval.py:775`.)

**The plugin seam.** `plugins/<name>/` with `plugin.yaml` + `__init__.py:register(ctx)`
(`hermes_cli/plugins.py:290`). `PluginContext` offers `register_tool`, `register_hook("pre_tool_call"
| "post_tool_call")` (`:128`, **`pre_tool_call` can block a call**), and
`register_middleware("tool_execution")` (`hermes_cli/middleware.py:192`, wraps the real callback).
Minimal example: `plugins/spotify/__init__.py:56`.

**Why a tiny core edit beats middleware‑only.** By the time `tool_execution` middleware sees the
result, the `httpx.HTTPStatusError` has already been flattened to a generic error **string**
(`:2730`) — you'd be regex‑matching "402" and you'd have lost the structured `PAYMENT-REQUIRED` /
`WWW-Authenticate` headers. So the recommendation is a **~5‑line extension point** in the except
block that hands the **raw exception** to a plugin‑registered handler.

---

## 3. Proposed architecture

### 3.1 The collapse: rails behind one interface, x402 with pluggable signers

```
                       ┌──────────────────────────────────────────────┐
                       │            SettlementRail (interface)         │
                       │  can_settle(challenge) -> Quote | None        │
                       │  settle(quote, ctx)    -> PaymentProof        │
                       │  name, priority                               │
                       └──────────────────────────────────────────────┘
                          ▲                 ▲                      ▲
          ┌───────────────┘                 │                      └───────────────┐
   ObolCreditsRail                    X402LiveRail                            MppFiatRail
   (default, priority 0)              (priority 1)                            (priority 2)
   ─────────────────────             ─────────────────────                   ─────────────────────
   x402 wire format.                 x402 wire format.                       MPP wire format.
   Signer = pop a matching           Signer = mint EIP‑3009 live             Method = Stripe SPT
   pre‑signed voucher from the       via wallet / obol remote‑signer.        (card) → PaymentIntent.
   obol sidecar pool (:8402).        Facilitator /verify+/settle.            Out‑of‑band receipt.
   can_settle iff a voucher          can_settle iff wallet funded for        can_settle iff a card /
   matches (payTo,asset,amount).     (asset, amount) on that network.        SPT source is configured.
            └──────── share the x402 PaymentProof shape ────────┘
```

`ObolCreditsRail` and `X402LiveRail` are two **signers** behind the same x402 wire format — obol is
just the *pre‑funded, bounded‑loss* signer that fails over to live signing when no matching voucher
exists. `MppFiatRail` is the separate one and the only fiat path.

### 3.2 The state machine: `402 → confirm → pay → retry`

```
 MCP tool call ──▶ session.call_tool ──▶ httpx 402  (tools/mcp_tool.py:2639)
                                            │
                  except block (:2704) ─────┤  _is_payment_required(exc)?  (mirror _is_auth_error :2087)
                                            ▼
   ┌──────────────────── _handle_payment_required_and_retry(server, exc, retry_call) ───────────────────┐
   │ 1. PARSE     ChallengeParser(exc) → PaymentChallenge{amount,asset,recipient,desc,expiry,rail_hint}  │
   │              (normalize x402 v1/v2 body+headers AND MPP WWW-Authenticate)                           │
   │ 2. SELECT    for rail in sorted(rails, key=priority): q = rail.can_settle(challenge); first match.  │
   │              collect alternatives (e.g. "credits" vs "card") to offer as choices.                  │
   │ 3. CONFIRM   clarify_gateway.register(card="Pay {amount} to {recipient} for {server}.{tool}?",      │
   │              choices=["Pay from obol credits","Pay by card","Cancel"]); wait_for_response(timeout). │
   │              ── ALWAYS prompt (policy). Cancel → return structured {"error":…, "payment_declined"}. │
   │ 4. SETTLE    proof = selected_rail.settle(quote, ctx)   # x402: signed payload | MPP: credential    │
   │              guardrail: assert settled amount == confirmed amount (anti‑bait‑and‑switch).           │
   │ 5. INJECT    payment_header_store[server] = proof.header   # one‑shot, cleared after next request   │
   │ 6. RETRY     result = retry_call()    # same _call_once; PaymentInjectingAuth attaches the header   │
   │              success → reset circuit breaker, return result; else → structured error, no loop.      │
   └────────────────────────────────────────────────────────────────────────────────────────────────────┘
```

### 3.3 The header‑injection problem (the one genuinely tricky seam)

`retry_call` re‑enters the MCP SDK's `session.call_tool`, which uses an internal `httpx` client — you
can't trivially pass a per‑call header through `call_tool`. Two clean options, both mirroring how
`mcp_oauth` injects bearer tokens:

- **(A) One‑shot httpx `Auth` / request event‑hook** attached when the server connects: it reads
  `payment_header_store[server]` on the *next* outgoing request, sets `X-PAYMENT` /
  `PAYMENT-SIGNATURE` (x402) or `Authorization: Payment` (MPP), then clears it. This is the
  Python/httpx analogue of `@x402/axios`'s interceptor and the recommended path.
- **(B) obol‑style proxy route:** send the paid call through the obol sidecar
  `http://<sidecar>:8402/upstream/<name>/…`, which adds the payment header itself — only viable when
  the seller is a pre‑registered obol upstream.

### 3.4 Two entry points (reactive + proactive)

- **Reactive (the core path):** the 402 interceptor above. Catches *any* paid MCP, even ones that
  don't advertise price.
- **Proactive:** a `pre_tool_call` hook that reads a **price annotation** from the tool schema (MCP
  servers may advertise cost) and shows the confirmation **before** the first call — cheaper UX, no
  failed round‑trip. Falls back to reactive if no annotation.

### 3.5 Packaging — `plugins/pay_mcp/`

```
plugins/pay_mcp/
  plugin.yaml          kind: backend; provides_hooks: [pre_tool_call]; config: rails, caps, default_rail
  __init__.py          register(ctx): set_payment_handler(handler); ctx.register_hook("pre_tool_call", gate)
  challenge.py         ChallengeParser: x402 v1/v2 + MPP → PaymentChallenge (the normalizer)
  rails/
    base.py            SettlementRail ABC (can_settle/settle), Quote, PaymentProof
    obol_credits.py    GET :8402/status to read pool; route/settle via sidecar; remote-signer one-off mint
    x402_live.py       EIP-3009 sign (wallet or remote-signer) + facilitator /verify,/settle
    mpp_fiat.py        Stripe SPT → PaymentIntent; Authorization: Payment credential
  confirm.py           build card + clarify_gateway.register/wait_for_response
  inject.py            PaymentInjectingAuth (one-shot httpx header on retry)
```

Core change is **one** extension point (`tools/mcp_tool.py`): in the `:2704` except block, after the
existing auth/session retries, `if _is_payment_required(exc) and (h := get_payment_handler()):
return h(server_name, exc, _call_once)`. Everything else lives in the plugin.

---

## 4. Security & correctness

- **Replay / double‑charge.** x402's **EIP‑3009 `nonce` + `validBefore`** makes a signed
  authorization single‑settle and time‑boxed; MPP's **`Payment-Receipt`** / SPT is single‑use. So a
  cached proof **cannot** be re‑settled. Still: **never persist a reusable bearer** — `inject.py`
  holds the proof only for the one retry and clears it.
- **Idempotency of the *call*.** Derive an idempotency key from
  `(server, tool, sha256(args), challenge.id)` so a settle‑then‑retry reuses the same logical
  request. 402 is (by convention) returned **before** the server does work, so a single retry won't
  double‑execute; guard against a server that prices *after* side effects by treating non‑idempotent
  tools conservatively (confirm + single retry, never auto‑loop).
- **Bait‑and‑switch.** Show the recipient/amount **parsed from the challenge**, and after settle
  **assert settled == confirmed**. Reject if the post‑confirm requirement changed.
- **Bounded loss.** obol's design already caps exposure (`max loss = N × price`). Mirror it: a
  per‑session spend cap and an optional `max_auto_price: 0` (your chosen policy = always confirm).
- **Custody.** Prefer the **remote‑signer** (obol already runs one) over a raw `EVM_PRIVATE_KEY` in
  the agent env; the x402‑buyer's "zero signer access" model is the right default.
- **Confirmation integrity across platforms.** `clarify_gateway` ties the prompt to the
  `session_key`, so the *paying* user is the *confirming* user — important for multi‑user chat
  deployments.

---

## 5. Phased build plan

1. **Skeleton + reactive x402 (live wallet), no obol/MPP.** Add the core extension point; build
   `ChallengeParser` (x402 v1+v2), `X402LiveRail` against a testnet facilitator (Base Sepolia),
   `confirm.py`, `inject.py` (option A). Acceptance: a 402 from a test MCP → confirm card → pay on
   Sepolia → retry returns data.
2. **obol‑credits rail (the default).** `obol_credits.py`: read pool via `:8402/status`,
   `can_settle` matches voucher tuple; settle by routing through the sidecar (pre‑provisioned) **or**
   minting one‑off via remote‑signer (`cmd_pay` model). Fall through to `X402LiveRail` on no match.
3. **MPP fiat rail.** `mpp_fiat.py` using `mppx`/Stripe SPT; parse `WWW-Authenticate: Payment`; "Pay
   by card" choice in the confirm card. Validate against the MPP draft + Stripe test mode.
4. **Proactive pricing + policy.** `pre_tool_call` price‑annotation gate; per‑session caps;
   allow/deny lists per MCP. (Even with "always confirm", caps prevent runaway sessions.)
5. **Hardening.** v1/v2 drift tests, idempotency‑key dedupe, anti‑bait‑and‑switch assertion, remove
   any persisted proof, audit log of paid calls.

---

## 6. Open questions / risks

- **Protocol volatility.** x402 v1↔v2 header/field drift; MPP is an **unendorsed IETF draft** —
  pin SDK versions and isolate wire formats in `ChallengeParser`/rails so a spec bump is a one‑file
  change.
- **obol reachability.** The sidecar `:8402` and remote‑signer are **in‑cluster + unauthenticated**.
  Using obol from a hermes plugin outside the cluster needs a **port‑forward / Service / authn
  boundary** — a real ops task, not just code. The honest read: obol has **no generic
  "debit credits" API** today; you either pre‑provision upstreams or mint one‑off vouchers.
- **Authorization model.** Is in‑chat confirm enough, or do you want **AP2 mandates** (signed spend
  limits) / **ERC‑8004** seller‑trust checks before paying? Not needed for v1, but the rail
  interface should leave room for an `authorize(challenge)` pre‑hook.
- **L402 as a 4th rail?** Only if Lightning matters to you — it slots in as another `SettlementRail`,
  but the research didn't verify its details; do a focused spike first.
- **Under‑verified in the research pass:** L402 mechanics, AP2/AgentKit/ERC‑8004 per‑call
  authorization specifics, and formal retry‑idempotency guidance — confirm these against primary
  sources before depending on them.

---

## Sources

**x402** — [[x402 spec v1]] https://github.com/x402-foundation/x402/blob/main/specs/x402-specification-v1.md ·
[[x402 v2 HTTP transport]] https://github.com/coinbase/x402/blob/main/specs/transports-v2/http.md ·
foundation repo https://github.com/x402-foundation/x402 ·
[[x402 facilitator]] https://docs.x402.org/core-concepts/facilitator ·
http‑402 https://docs.x402.org/core-concepts/http-402 ·
Coinbase docs https://docs.cdp.coinbase.com/x402/welcome ·
[[x402 network support]] https://docs.cdp.coinbase.com/x402/network-support ·
[[x402 MCP guide]] https://docs.x402.org/guides/mcp-server-with-x402 · https://docs.cdp.coinbase.com/x402/mcp-server ·
[[@x402/mcp]] https://www.npmjs.com/package/@x402/mcp · [[@x402/axios]] https://www.npmjs.com/package/@x402/axios

**MPP** — [[MPP overview]] https://mpp.dev/overview · [[MPP protocol]] https://mpp.dev/protocol ·
https://mpp.dev/protocol/http-402 · [[MPP Stripe method]] https://mpp.dev/payment-methods/stripe ·
[[MPP vs x402]] https://mpp.dev/mpp-vs-x402 · [[mpp-specs]] https://github.com/tempoxyz/mpp-specs ·
[[Stripe MPP blog]] https://stripe.com/blog/machine-payments-protocol ·
[[Stripe MPP docs]] https://docs.stripe.com/payments/machine/mpp ·
[[Cloudflare MPP]] https://developers.cloudflare.com/agents/agentic-payments/mpp/ ·
SDK https://github.com/wevm/mppx

**Prior art (paid MCP)** — https://github.com/microchipgnu/MCPay · https://github.com/PayMCP/paymcp ·
https://github.com/blustAI/paymcp-ts · https://github.com/AgentlyHQ/aixyz ·
https://vercel.com/blog/introducing-x402-mcp-open-protocol-payments-for-mcp-tools

**Other standards** — [[L402 spec]] https://github.com/lightninglabs/L402/blob/master/protocol-specification.md ·
aperture https://github.com/lightninglabs/aperture ·
[[AP2 spec]] https://ap2-protocol.org/specification/ · https://ap2-protocol.org/ap2/agent_authorization/ ·
[[AgentKit commerce]] https://docs.cdp.coinbase.com/commerce/accepting-payment/agentkit-commerce ·
[[ERC‑8004]] https://github.com/erc-8004/erc-8004-contracts · https://eips.ethereum.org/EIPS/eip-8004

**Code grounding (read directly):**
- hermes‑agent: `tools/mcp_tool.py:2639,2687,2704,2087,2106‑2226(:2198),2730,3414` ·
  `tools/mcp_oauth_manager.py:506` · `tools/clarify_gateway.py:78,103,150` · `tools/approval.py:775` ·
  `hermes_cli/plugins.py:128,290,939,958` · `hermes_cli/middleware.py:192` ·
  `model_tools.py:1018,1116,1135` · `plugins/spotify/__init__.py:56` · `tools/budget_config.py`
- obol‑stack: `internal/x402/buyer/proxy.go:175,307,792` · `signer.go:156,210,337` · `state.go` ·
  `internal/monetizeapi/types.go:477,574` · `internal/x402/forwardauth.go:242,290` ·
  `internal/erc8004/signer.go` · `internal/embed/skills/buy-x402/scripts/buy.py` · `go.mod:7`
