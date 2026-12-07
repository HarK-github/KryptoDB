"""Credentials are never stored; health and identity facts need a person's approval."""

from __future__ import annotations

import pytest

from kryptodb.core.memory.sensitive import REMOVED, Sensitivity, classify, contains_credential, without_credentials


@pytest.mark.parametrize("text, secret", [
    ("my password is hunter2", "hunter2"),
    ("The wifi password is swordfish.", "swordfish"),
    ("the password for staging is 'open sesame'", "open sesame"),
    ("I changed my password to Tr0ub4dor", "Tr0ub4dor"),
    ("PIN: 4821", "4821"),
    ("api key = abcd1234efgh", "abcd1234efgh"),
    ("card 4111 1111 1111 1111 exp 12/29", "4111 1111 1111 1111"),
    ("5500-0000-0000-0004", "5500-0000-0000-0004"),
    ("use postgres://bob:secret@db/x", "bob:secret"),
    ("AKIAIOSFODNN7EXAMPLE", "AKIAIOSFODNN7EXAMPLE"),
    ("token sk-proj-abcdefghijklmnop1234", "sk-proj-abcdefghijklmnop1234"),
])
def test_credentials_are_found_and_removed(text, secret):
    assert contains_credential(text)
    assert without_credentials(text) == text.replace(secret, REMOVED)


@pytest.mark.parametrize("text", [
    "The password is stored in Vault", "The password is required", "Bob forgot his password",
    "The API key rotation is weekly", "Password resets are handled by Okta", "We moved the credentials to Vault",
    "order 1234567890123456", "call +44 20 7946 0958", "ISBN 9783161484100", "API keys are stored in 1Password",
    "Access token lifetime is 15 minutes", "The pin is red", "meeting on 2026-12-07 10:00",
    "Bob's password was changed yesterday",
])
def test_talking_about_credentials_is_fine(text):
    assert without_credentials(text) == text


@pytest.mark.parametrize("fact, expected", [
    (("User", "HAS_PASSWORD", "swordfish"), Sensitivity.CREDENTIAL),
    (("Wifi password", "IS", "swordfish"), Sensitivity.CREDENTIAL),
    (("Bob", "DIAGNOSED_WITH", "flu"), Sensitivity.HEALTH),
    (("Bob", "allergic to", "nuts"), Sensitivity.HEALTH),
    (("Dana", "IS", "allergic to peanuts"), Sensitivity.HEALTH),
    (("Bob", "HAS_SSN", "123-45-6789"), Sensitivity.IDENTITY),
    (("Acme", "IS_A", "medical company"), Sensitivity.NONE),
    (("Vault", "STORES_PASSWORDS", "everyone"), Sensitivity.NONE),
])
def test_classification_without_a_model(fact, expected):
    assert classify(*fact) == expected


def test_the_model_can_only_make_it_stricter():
    assert classify("Bob", "HAS", "diabetes", marked="health") == Sensitivity.HEALTH
    assert classify("Bob", "DIAGNOSED_WITH", "flu", marked="none") == Sensitivity.HEALTH
    assert classify("Bob", "HAS_PASSWORD", "x1", marked="health") == Sensitivity.CREDENTIAL
    assert classify("Bob", "OWNS", "Falcon", marked="nonsense") == Sensitivity.NONE
