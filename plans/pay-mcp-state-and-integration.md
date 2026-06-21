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

## 4. Deployment into obol — inject by default (DONE)

obol-stack now **embeds** the plugin (vendored under `internal/embed/plugins/
pay_mcp/`) and seeds it onto every agent's PVC via `CopyPlugins`, exactly the
way `CopySkills` seeds skills. Both agent code paths are wired:

```
 obol stack up / agent reconcile
    │
    │  agent image (pinned, UPSTREAM):  nousresearch/hermes-agent:v2026.6.19
    │  env already on the agent:        REMOTE_SIGNER_URL=http://remote-signer:9000
    │
    │  MASTER agent (internal/hermes)            SELL sub-agent (serviceoffercontroller
    │   syncObolPlugins → CopyPlugins             + agentcrd) SeedHostPlugins → CopyPlugins
    │   generateConfig: plugins.enabled            renderHermesConfig: plugins.enabled
    │        │                                          │  (signer only if wallet-bearing)
    ├─ CopySkills   ──► /data/.hermes/obol-skills                      ✓ exists already
    └─ CopyPlugins  ──► /data/.hermes/plugins/pay_mcp/                 ◀── NEW (this change)
                                          │
                          agent boots → PluginManager scans ~/.hermes/plugins
                                          │ pay_mcp is source=user → gated by plugins.enabled
                                          │ config seeds plugins.enabled:[pay_mcp] → LOADS
                                          │ register() sees REMOTE_SIGNER_URL → builds rails
                                          │ stock image (no core seam) → recovery.install()
                                          ▼
                          every MCP tool call now auto-pays
                            • confirm mode  = default (in-chat approval)
                            • unattended    = opt-in (caps + asset/recipient allowlists)
                          the user's profile is untouched
```

Key subtlety closed by this change: a **user-seeded** plugin is opt-in via
`plugins.enabled` (a stock-image safety gate — `kind: backend` only auto-loads
when *bundled in the image*). So seeding the files is not enough; obol's
generated config also writes `plugins.enabled: [pay_mcp]`. And the plugin's
intra-package imports had to become **relative** (`from . import x402`) so it
loads under the synthetic `hermes_plugins.pay_mcp` package name a user-dir
plugin gets — an absolute `from plugins.pay_mcp import …` would ImportError on a
stock image that has no bundled `plugins.pay_mcp`.

---

## 5. Where each piece lives / status

| Piece | Where | Status |
|---|---|---|
| Plugin code (x402/rails/payment/recovery/__init__) | `plugins/pay_mcp/` | done · relative-import safe |
| Core seam (optional, upstream-mergeable) | `tools/payment_hook.py`, `tools/mcp_tool.py` | done |
| Config surface | `hermes_cli/config.py` (`pay_mcp.*`) | done (inert by default) |
| User-dir load regression test | `tests/plugins/test_pay_mcp_userdir_load.py` | done · 2 tests |
| Inject-by-default integration proof | `scripts/validate_pay_mcp_injection.py` | green (real PluginManager) |
| Smokes (crypto / autonomous / self-wire) | `scripts/smoke_pay_mcp_*.py` | 3 green, on-chain verified |
| Hermes branch | `bussyjd/hermes-agent : feat/pay-mcp-plugin` | pushed |
| **obol embed + `CopyPlugins` seeder** | `obol-stack : feat/pay-mcp-embed-default` | **done · Go tests green** |
| Image bump v2026.6.5→v2026.6.19 | folded into the same obol branch | committed |

Inject-by-default is now end-to-end: obol seeds the files **and** enables them in
config; the agent's existing `REMOTE_SIGNER_URL` activates the plugin on boot.
The remaining optional confirmation is a live spark1 master-agent redeploy with
the rebuilt obol binary (the runtime settlement itself is already proven by the
three on-chain smokes).
