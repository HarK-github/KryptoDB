"""Which names are treated as the same, which are compared, and which never are."""

from __future__ import annotations

import pytest

from kryptodb.core.memory.entity_names import (
    fuller_name, may_be_same, names_something, same_by_rule, similarity, versions,
)


@pytest.mark.parametrize("a, b", [
    ("the Checkout API", "Checkout API"), ("Checkout-API", "checkout  api"), ("Acme Inc.", "Acme"),
    ("Acme, Inc.", "ACME"), ("Acme Corp", "Acme Corporation"), ("Stripe-v2", "stripe v2"),
])
def test_same_without_asking(a, b):
    assert same_by_rule(a, b) and same_by_rule(b, a)


@pytest.mark.parametrize("a, b", [
    ("Stripe-v2", "Stripe-v3"), ("Kubernetes 1.30", "Kubernetes 1.31"), ("Acme Inc.", "Acme Ltd."), ("The Who", "WHO"),
    ("Acme", "Acme Bank"), ("Bob", "Bob Smith"), ("Postgres", "PostgreSQL"), ("Team A", "Team B"),
])
def test_not_the_same_by_rule(a, b):
    assert not same_by_rule(a, b) and not same_by_rule(b, a)


@pytest.mark.parametrize("new, known, reason", [
    ("K8s", "Kubernetes", "short form"), ("K8s", "Kubernetes 1.31", "short form"), ("i18n", "internationalization", "short form"),
    ("AWS", "Amazon Web Services", "short form"), ("DoJ", "Department of Justice", "short form"),
    ("Bob", "Bob Smith", "part of the name"), ("Bob Smith", "Bob", "part of the name"), ("Acme", "Acme Bank", "part of the name"),
    ("Postgres", "PostgreSQL", "spelling"), ("Postgres", "PostgreSQL 16", "spelling"), ("Harshi", "Harshit Kandpal", "spelling"),
    ("Edwin Aldrin", "Buzz Aldrin", "shared surname"),
])
def test_close_enough_to_look_at(new, known, reason):
    assert similarity(new, known, rare_ending=True).reason == reason


@pytest.mark.parametrize("new, known", [
    ("Stripe-v3", "Stripe-v2"), ("Kubernetes 1.31", "Kubernetes 1.30"),
    ("PostgreSQL 16", "PostgreSQL"),  # the version would be lost
    ("Java", "JavaScript"), ("MySQL", "PostgreSQL"), ("Bob Smith", "Bob Jones"), ("Robert", "Bob"), ("Tool1", "Tool2"),
])
def test_never_compared(new, known):
    assert similarity(new, known, rare_ending=True) is None


def test_meaning_cannot_override_a_version():
    assert similarity("Acme Payments", "Acme Billing", meaning=0.75).reason == "meaning"
    assert similarity("Stripe-v3", "Stripe-v2", meaning=0.93) is None


def test_versions():
    assert versions("Kubernetes 1.31") == {"1.31"} and versions("Stripe-v3") == {"3"} and versions("K8s") == frozenset()
    assert may_be_same("K8s", "Kubernetes 1.31") and not may_be_same("Kubernetes 1.31", "K8s")


def test_fuller_name():
    assert fuller_name("K8s", "Kubernetes") == fuller_name("Kubernetes", "K8s") == "Kubernetes"
    assert fuller_name("Bob Smith", "Bob") == "Bob Smith"
    assert fuller_name("Bob", "Robert") == "Bob"


def test_values_are_not_names():
    assert not any(map(names_something, ("45ms", "2026-12-07", "a@b.co", "https://x.y", "C", "We agreed to ship it on Friday then")))
    assert all(map(names_something, ("K8s", "Bob", "AWS us-east-1", "Checkout API")))
