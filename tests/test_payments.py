"""The Stripe stand-in behaves like Stripe where exactly-once depends on it, driven by the real stripe SDK."""

from __future__ import annotations

import uuid

import pytest

from unattended.payments import Permanent, Provider


@pytest.fixture
def pay(stripe):
    return Provider(stripe.ns(f"t{uuid.uuid4().hex[:8]}"))


def test_same_key_returns_the_same_object(pay):
    a = pay.charge("P-1", 2000, {})
    assert pay.charge("P-1", 2000, {}) == a
    assert pay.charge("P-2", 2000, {}) != a


def test_same_key_with_different_parameters_is_refused(pay):
    pay.charge("P-1", 2000, {})
    with pytest.raises(Permanent):
        pay.charge("P-1", 2500, {})


def test_refunds_cannot_exceed_the_charge(pay):
    pi = pay.charge("P-1", 2000, {})
    r = pay.refund("R-1", pi, 1500, {})
    assert pay.refund("R-1", pi, 1500, {}) == r  # a retry, not a second refund
    with pytest.raises(Permanent):
        pay.refund("R-2", pi, 1000, {})
    assert pay.find_refund(pi, "R-1") == r
    assert [x["amount"] for x in pay.refunds_for(pi)] == [1500]


def test_live_keys_are_refused(monkeypatch):
    with pytest.raises(SystemExit):
        Provider("", "sk_live_x")
