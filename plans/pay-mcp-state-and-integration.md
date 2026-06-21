# pay_mcp — state & integration (2026-06-21)

Where the plugin is, and how it wires into a hermes agent now.

---

## 1. Anatomy — what's in the plugin

```
┌──────────────────────────── plugins/pay_mcp/  (the plugin) ─────────────────────────┐
│  __init__.py   register(ctx): build rails from config, PICK WIRING, activate         │
│  x402.py       wire — parse 402 → Quote, EIP-712 typed-data, build voucher           │
│  rails.py      SettlementRail ABC + ObolSignerRail (sign via remote-signer)          │
│  payment.py    handle_payment: parse → approve → settle → voucher; unattended policy  │
│  recovery.py   self-wire: wrap mcp ClientSession.call_tool   ◀────────────────── NEW  │
│  plugin.yaml   kind: backend (auto-loads)                                            │
│                                                                                      │
│  runtime deps: httpx + mcp SDK only.  No eth_account/web3 (signs remotely).          │
│  No hermes-core edit REQUIRED to run (it can self-wire).                              │
└──────────────────────────────────────────────────────────────────────────────────┘

OPTIONAL — a hermes build that carries the upstream-mergeable seam (preferred):
   tools/payment_hook.py    generic registry  (register_payment_recovery)
   tools/mcp_tool.py        interceptor calls the registered handler

CONFIG  hermes_cli/config.py → pay_mcp.{ signer_url, payment_headers,
        auto_approve_max_atomic, _session_atomic, _assets, _recipients }   (default: inert)

STATUS  60 unit tests green · 3 live on-chain smokes green (crypto, autonomous, self-wire)
        committed → bussyjd/hermes-agent : feat/pay-mcp-plugin
```

---

## 2. Two wiring modes — register() adapts to the image

```
  register(ctx)  ── runs at agent startup ──
       │
       ├─ build rails from config (REMOTE_SIGNER_URL / pay_mcp.signer_url)
       │      └─ none configured? ─────────────► INERT  (safe to bundle anywhere)
       │
       └─ can it import tools.payment_hook ?
              │
              ├─ YES  (hermes build WITH the seam) ─────► CORE-SEAM mode
              │        core mcp_tool.py interceptor → calls handle_payment      (cleanest)
              │
              └─ NO   (stock upstream image) ───────────► SELF-WIRE mode
                       recovery.install() wraps ClientSession.call_tool         (no image change)
```

The same plugin file works either way. "Inject by default on a stock image" uses the
SELF-WIRE branch.

---

## 3. Runtime — the self-wire path (how it works now on a stock image)

```
 agent turn
    │  calls a priced MCP tool
    ▼
 ClientSession.call_tool(name, args)          ◀── wrapped by recovery.install()
    │
    │ (1) orig call_tool ───────────────────►  obol sell mcp ──402──► CallToolResult
    │                                            (seller)             isError + x402 challenge
    │                                                                 (in-band, over HTTP 200)
    │ (2) detect x402 in the RAW result  (exact amount / asset / payTo)
    │
    │ (3) settle OFF-LOOP (run_in_executor, doesn't block the MCP loop):
    │        payment.handle_payment → approve (confirm OR unattended policy) → ObolSignerRail
    │                                                            │ sign EIP-3009 (no key in-proc)
    │                                                            ▼
    │                                                   obol remote-signer  (agent wallet)
    │
    │ (4) orig call_tool(name, args, meta={"x402/payment": voucher})
    │                    ───────────────────►  seller: verify → run → settle
    │                                              │ facilitator → Base Sepolia (USDC)
    │                    ◀───────────────────────  paid result + receipt in _meta
    ▼
 paid result returned to the turn       (a 402 never surfaces to the agent)
```

Only an unpaid `isError` result carrying an x402 challenge is recovered; every other
call passes straight through untouched.

---

## 4. Deployment into obol — inject by default

```
 obol stack up / obol agent sync
    │
    │  agent image (pinned, UPSTREAM):  nousresearch/hermes-agent:v2026.6.19
    │  env already on the agent:        REMOTE_SIGNER_URL=http://remote-signer:9000
    │
    ├─ CopySkills   ──► seed skills  → /data/.hermes/obol-skills        ✓ exists today
    └─ CopyPlugins  ──► seed plugin  → ~/.hermes/plugins/pay_mcp/       ◀── TODO (obol side)
                                          │
                          agent boots → plugin manager auto-loads (kind: backend)
                                          │ register() sees REMOTE_SIGNER_URL → builds rails
                                          │ stock image (no seam) → recovery.install()
                                          ▼
                          every MCP tool call now auto-pays
                            • confirm mode  = default (in-chat approval)
                            • unattended    = opt-in (caps + asset/recipient allowlists)
                          the user's profile is untouched
```

---

## 5. Where each piece lives / status

| Piece | Where | Status |
|---|---|---|
| Plugin code (x402/rails/payment/recovery/__init__) | `plugins/pay_mcp/` | done · 60 tests |
| Core seam (optional, upstream-mergeable) | `tools/payment_hook.py`, `tools/mcp_tool.py` | done |
| Config surface | `hermes_cli/config.py` (`pay_mcp.*`) | done (inert by default) |
| Smokes (crypto / autonomous / self-wire) | `scripts/smoke_pay_mcp_*.py` | 3 green, on-chain verified |
| Hermes branch | `bussyjd/hermes-agent : feat/pay-mcp-plugin` | pushed |
| Image bump v2026.6.5→v2026.6.19 | `bussyjd obol : chore/bump-hermes-v2026.6.19` | committed |
| **obol `CopyPlugins` seeder** | obol-stack (mirror `CopySkills`) | **TODO — the only gap to inject-by-default** |

The hermes side is stock-image-ready. The one remaining piece is the obol-side
`CopyPlugins` that seeds the plugin into the agent's PVC the way `CopySkills` seeds
skills; after that, the existing `REMOTE_SIGNER_URL` env activates it on boot.
