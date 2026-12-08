"""Several secrets per caller name, so a caller's secret rotates without a gap.

The rules pinned here: a name maps to one secret (the original form) or to a
list of them; every listed secret names that caller; an empty or blank secret
anywhere, or an empty list, is refused when the credentials are built; no
secret names two callers, whichever list it sits in; and resolution compares
every configured secret, never stopping at the first match.
"""

from __future__ import annotations

import hmac

import pytest

from service_toolkit.grpc import authorization
from service_toolkit.grpc.authorization import (
    CallerCredentials,
    CallerIdentity,
    CallerPolicyError,
)
from service_toolkit.settings.config import InternalSettings


def test_a_caller_named_by_a_list_is_resolved_by_every_secret_in_it() -> None:
    callers = CallerCredentials({"panel-api": ["new", "old"], "control-service": "c"})
    assert callers.resolve("new") == CallerIdentity("panel-api")
    assert callers.resolve("old") == CallerIdentity("panel-api")
    assert callers.resolve("c") == CallerIdentity("control-service")
    assert callers.resolve("other") is None
    assert callers.resolve(None) is None
    assert callers.names == frozenset({"panel-api", "control-service"})


def test_the_single_secret_form_is_unchanged() -> None:
    callers = CallerCredentials({"control-service": "s3cret"})
    assert callers.resolve("s3cret") == CallerIdentity("control-service")
    assert callers.resolve("") is None
    assert "s3cret" not in repr(callers)


@pytest.mark.parametrize(
    "secrets",
    [
        ["new", ""],
        ["", "old"],
        ["new", "   "],
        ["new", " old"],
        ["new\t"],
        [],
        "   ",
    ],
)
def test_an_empty_blank_or_padded_secret_anywhere_is_refused(
    secrets: str | list[str],
) -> None:
    with pytest.raises(CallerPolicyError) as refused:
        CallerCredentials({"panel-api": secrets})
    assert "panel-api" in str(refused.value)


def test_a_secret_shared_across_callers_is_refused_whichever_list_holds_it() -> None:
    with pytest.raises(CallerPolicyError) as refused:
        CallerCredentials({"panel-api": ["new", "dup"], "control-service": "dup"})
    message = str(refused.value)
    assert "dup" not in message.replace("share", "")
    assert "panel-api" in message and "control-service" in message
    with pytest.raises(CallerPolicyError):
        CallerCredentials({"panel-api": ["a", "b"], "control-service": ["c", "b"]})


def test_a_secret_repeated_in_one_list_is_refused() -> None:
    with pytest.raises(CallerPolicyError):
        CallerCredentials({"panel-api": ["same", "same"]})


def test_a_secret_that_is_not_a_string_is_refused() -> None:
    with pytest.raises(CallerPolicyError):
        CallerCredentials({"panel-api": ["new", 5]})  # type: ignore[list-item]


def test_resolution_compares_every_secret_without_stopping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    compared: list[bytes] = []
    compare = hmac.compare_digest

    def counting(a: bytes, b: bytes) -> bool:
        compared.append(b)
        return compare(a, b)

    callers = CallerCredentials(
        {"panel-api": ["new", "old"], "control-service": ["c1", "c2"]}
    )
    monkeypatch.setattr(authorization.hmac, "compare_digest", counting)
    for presented in ("new", "old", "c2", "nobody", None):
        compared.clear()
        callers.resolve(presented)
        assert sorted(compared) == [b"c1", b"c2", b"new", b"old"], presented


def test_a_list_of_secrets_loads_from_the_environment() -> None:
    settings = InternalSettings.load(
        prefix="INTERNAL_",
        env={
            "INTERNAL_CALLER_TOKENS": (
                '{"panel-api": ["new", "old"], "control-service": "c"}'
            )
        },
        env_file=None,
    )
    assert settings.caller_tokens == {
        "panel-api": ["new", "old"],
        "control-service": "c",
    }
    callers = CallerCredentials(settings.caller_tokens)
    assert callers.resolve("old") == CallerIdentity("panel-api")
    shown = repr(settings)
    assert "new" not in shown and "old" not in shown and "panel-api" in shown
