"""pay_mcp — settle paid MCP tools (HTTP 402) via pluggable x402 rails.

When a paid MCP server returns HTTP 402, the core interceptor in
``tools/mcp_tool.py`` calls this plugin's handler, which shows an in-chat price
confirmation, settles through a configured rail (the obol-agent wallet today),
and hands back an x402 voucher for the core to inject and retry.
"""

from __future__ import annotations

import logging

from plugins.pay_mcp import payment, rails, x402

logger = logging.getLogger(__name__)


def register(ctx) -> None:
    """Activate the pay-for-MCP settlement handler.

    Builds the configured settlement rails and registers the 402 payment
    handler. Stays inert (handler not registered) when no rail is configured,
    so it is harmless to bundle and only acts where a signer is available.
    """
    config = payment.load_config()
    built = rails.build_rails(config)
    if not built:
        logger.info("pay_mcp: no settlement rails configured — inactive")
        return

    payment.configure(
        built, config["payment_headers"],
        auto_max_atomic=config.get("auto_approve_max_atomic", 0),
        auto_session_atomic=config.get("auto_approve_session_atomic", 0),
        auto_assets=config.get("auto_approve_assets", []),
        auto_recipients=config.get("auto_approve_recipients", []),
    )
    from tools.payment_hook import register_payment_recovery
    register_payment_recovery(payment.handle_payment, detector=x402.detect_challenge)
    unattended = (
        f"<= {payment._AUTO_MAX_ATOMIC} atomic/call, session <= "
        f"{payment._AUTO_SESSION_ATOMIC}, {len(payment._AUTO_ASSETS)} asset(s)/"
        f"{len(payment._AUTO_RECIPIENTS)} payee(s) allowlisted"
        if payment._auto_enabled()
        else ("off — confirm required"
              + (" (incomplete unattended policy ignored)"
                 if config.get("auto_approve_max_atomic", 0) else ""))
    )
    logger.info("pay_mcp: active with rails: %s (headers: %s; unattended: %s)",
                ", ".join(r.name for r in built),
                ", ".join(config["payment_headers"]), unattended)
