"""Host-side registry for an optional, protocol-agnostic payment-recovery plugin.

This is a generic framework surface (not pay_mcp- or x402-specific). Core
(``tools/mcp_tool.py``) detects a recoverable payment condition — a transport
HTTP 402, or an in-band MCP error result flagged by the registered
``detector`` — and delegates the parse/confirm/settle to the registered
``handler``. ALL payment-protocol specifics (challenge shape, voucher format,
header names) live in the plugin, never in core. A payment plugin installs both
in its ``register(ctx)`` via :func:`register_payment_recovery`.
"""

from __future__ import annotations

from typing import Callable, Optional

# handler(server_name: str, challenge: dict) -> dict
#   challenge: {"headers": dict, "body": str}
#   returns:   {"voucher_meta": {...}, "voucher_headers": {...}}  (settled)
#            | {"error": str, "declined": bool}                   (surfaced)
#            | {}                                                 (not handled)
_payment_handler: Optional[Callable] = None

# detector(structured_content, text) -> challenge_payload | None
#   Cheap and side-effect-free. Returns an opaque challenge payload when an
#   isError MCP result is a recoverable payment challenge, else None. Lets core
#   gate the in-band recovery path without knowing any payment-protocol shape.
_challenge_detector: Optional[Callable] = None


def register_payment_recovery(handler: Optional[Callable],
                              detector: Optional[Callable] = None) -> None:
    """Register (or clear, with None) the payment handler + optional detector."""
    global _payment_handler, _challenge_detector
    _payment_handler = handler
    _challenge_detector = detector


def get_payment_handler() -> Optional[Callable]:
    """Return the registered payment-recovery handler, or None."""
    return _payment_handler


def get_challenge_detector() -> Optional[Callable]:
    """Return the registered in-band challenge detector, or None."""
    return _challenge_detector


def set_payment_handler(fn: Optional[Callable]) -> None:
    """Back-compat: register just a handler (no in-band detector)."""
    register_payment_recovery(fn, None)
