"""Tests for the generic payment-recovery registry."""

from __future__ import annotations

import tools.payment_hook as ph


def test_register_and_get_handler_and_detector():
    ph.register_payment_recovery(None, None)
    assert ph.get_payment_handler() is None
    assert ph.get_challenge_detector() is None

    def handler(server, challenge):
        return {}

    def detector(structured, text):
        return None

    ph.register_payment_recovery(handler, detector)
    assert ph.get_payment_handler() is handler
    assert ph.get_challenge_detector() is detector


def test_register_clears_with_none():
    ph.register_payment_recovery(lambda s, c: {}, lambda s, t: None)
    ph.register_payment_recovery(None, None)
    assert ph.get_payment_handler() is None
    assert ph.get_challenge_detector() is None


def test_set_payment_handler_backcompat_sets_handler_only():
    def handler(server, challenge):
        return {}

    ph.register_payment_recovery(None, lambda s, t: "stale")
    ph.set_payment_handler(handler)
    assert ph.get_payment_handler() is handler
    assert ph.get_challenge_detector() is None   # detector cleared
