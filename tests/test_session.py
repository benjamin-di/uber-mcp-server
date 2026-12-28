"""The saved session: generations, sealing, write-back of renewed cookies, and what is kept out of it."""

from __future__ import annotations

import base64
import json
import os

import pytest
from conftest import COOKIES

from uber_mcp.errors import UberError
from uber_mcp.session import Session, clean_cookies, from_jar

ACCOUNT = {"uuid": "00000000-0000-4000-8000-000000000001", "name": "Alex"}
KEY = base64.b64decode(base64.b64encode(b"k" * 32))


def test_generations_rise_with_each_sign_in(tmp_path):
    s = Session(tmp_path / "session.json")
    assert s.write(ACCOUNT, "UA", COOKIES) == 1
    assert s.write(ACCOUNT, "UA", COOKIES) == 2
    assert s.status()["generation"] == 2 and s.status()["account"] == "A•••"


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_the_file_is_private(tmp_path):
    Session(tmp_path / "session.json").write(ACCOUNT, "UA", COOKIES)
    assert (os.stat(tmp_path / "session.json").st_mode & 0o077) == 0


def test_sealed_sessions(tmp_path):
    path = tmp_path / "session.bin"
    Session(path, KEY).write(ACCOUNT, "UA", COOKIES)
    raw = path.read_bytes()
    assert raw.startswith(b"UBERS1") and b"jwt-session" not in raw
    assert Session(path, KEY).checkout()[0] == 1
    with pytest.raises(UberError) as exc:
        Session(path, b"x" * 32).checkout()
    assert exc.value.code == "session_invalid"
    with pytest.raises(UberError) as exc:
        Session(path).checkout()  # an unsealed reader of a sealed file
    assert exc.value.code == "session_invalid"


def test_missing_and_damaged(tmp_path):
    with pytest.raises(UberError) as exc:
        Session(tmp_path / "session.json").checkout()
    assert exc.value.code == "not_signed_in"
    (tmp_path / "session.json").write_text("{not json")
    with pytest.raises(UberError) as exc:
        Session(tmp_path / "session.json").checkout()
    assert exc.value.code == "session_invalid"


def test_renewed_cookies_are_written_back_to_the_same_generation(tmp_path):
    s = Session(tmp_path / "session.json")
    s.write(ACCOUNT, "UA", COOKIES)
    generation, jar, _ = s.checkout()
    for c in jar:
        if c.name == "jwt-session":
            c.value = "j2"
    s.store_jar(jar, generation)
    saved = json.loads((tmp_path / "session.json").read_text())
    assert saved["generation"] == 1 and {c["name"]: c["value"] for c in saved["cookies"]}["jwt-session"] == "j2"


def test_a_write_back_never_overwrites_a_newer_sign_in(tmp_path):
    s = Session(tmp_path / "session.json")
    s.write(ACCOUNT, "UA", COOKIES)
    generation, jar, _ = s.checkout()
    Session(tmp_path / "session.json").write(ACCOUNT, "UA2", COOKIES)  # a sign-in from another process
    for c in jar:
        c.value = "stale"
    s.store_jar(jar, generation)
    saved = json.loads((tmp_path / "session.json").read_text())
    assert saved["generation"] == 2 and "stale" not in json.dumps(saved)
    assert s.checkout()[0] == 2


def test_only_ubers_cookies_are_kept():
    kept = clean_cookies(
        [
            *COOKIES,
            {"name": "x", "value": "1", "domain": ".example.com"},
            {"name": "y", "value": "1", "domain": "eviluber.com"},
            {"name": "bad name", "value": "1", "domain": ".uber.com"},
            {"name": "z", "value": "line\nbreak", "domain": ".uber.com"},
        ]
    )
    assert {c["name"] for c in kept} == {"sid", "csid", "jwt-session"}


def test_the_jar_round_trip(tmp_path):
    s = Session(tmp_path / "session.json")
    s.write(ACCOUNT, "UA", COOKIES)
    _, jar, ua = s.checkout()
    assert ua == "UA" and sorted(c["name"] for c in from_jar(jar)) == sorted(c["name"] for c in COOKIES)


def test_refusal_persists_first_reason_across_restart_and_never_retries(tmp_path, fake):
    from conftest import make_service
    from fixtures import uber as fx

    svc = make_service(tmp_path, fake)
    t0 = 1_800_000_000.0
    svc.session._clock = lambda: t0
    svc.keepalive()
    assert svc.status(False)["dead_at"] is None and svc.status(False)["dead_reason"] is None

    fake.override["GetStatus"] = lambda _: (401, "{}")
    with pytest.raises(UberError) as exc:
        svc.ride_status()
    assert exc.value.code == "session_expired"

    first_status = svc.status(False)
    assert first_status["state"] == "dead" and first_status["signed_in"] is False
    assert first_status["dead_at"] == "2027-01-15T08:00:00+00:00"
    assert first_status["dead_reason"] == "http_401"

    # A second refusal with a different reason and later clock must not overwrite the first.
    svc.session._clock = lambda: t0 + 3600
    svc.session.mark("dead", first_status["generation"], reason="http_403")
    assert svc.status(False)["dead_at"] == first_status["dead_at"]
    assert svc.status(False)["dead_reason"] == "http_401"

    # Across a full restart, the refused generation stays dead and is never retried against Uber.
    del fake.override["GetStatus"]
    fake.sent.clear()
    restarted = make_service(tmp_path, fake, signed_in=False)
    after_restart = restarted.status(False)
    assert after_restart["state"] == "dead" and after_restart["signed_in"] is False
    assert after_restart["dead_at"] == first_status["dead_at"]
    assert after_restart["dead_reason"] == "http_401"
    for fn in (restarted.ride_status, restarted.keepalive):
        with pytest.raises(UberError) as exc2:
            fn()
        assert exc2.value.code == "session_expired"
    assert restarted.renew_sign_in() == "ok"  # sites_to_renew is empty for a dead session
    assert fake.sent == []

    # A new sign-in clears dead_at and dead_reason for the new generation.
    new_gen = restarted.session.write({"uuid": fx.RIDER, "name": "Alex"}, "UA", COOKIES)
    fresh = restarted.status(False)
    assert fresh["generation"] == new_gen and fresh["state"] == "unverified"
    assert fresh["dead_at"] is None and fresh["dead_reason"] is None
    assert restarted.ride_status()["active"] is False


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("401", "http_401"),
        ("403", "http_403"),
        ("riders_404", "riders_404"),
        ("redirect_auth", "redirect_auth"),
        ("graphql", "graphql_unauthenticated"),
    ],
)
def test_refusal_categories_are_finite_and_specific(tmp_path, fake, kind, expected):
    from conftest import make_service

    svc = make_service(tmp_path, fake)
    if kind == "401":
        fake.override["GetStatus"] = lambda _: (401, "{}")
        call = svc.ride_status
    elif kind == "403":
        fake.override["GetStatus"] = lambda _: (403, '{"message":"denied"}')
        call = svc.ride_status
    elif kind == "riders_404":
        fake.override["CurrentUserRidersWeb"] = lambda _: (404, "{}")
        call = svc.account_summary
    elif kind == "redirect_auth":

        def raise_redirect(_):
            raise UberError("session_expired", log_detail="302 to auth")

        fake.override["GetStatus"] = raise_redirect
        call = svc.ride_status
    else:
        fake.override["GetStatus"] = {"errors": [{"extensions": {"code": "UNAUTHENTICATED"}}]}
        call = svc.ride_status

    with pytest.raises(UberError) as exc:
        call()
    assert exc.value.code == "session_expired"
    out = svc.status(False)
    assert out["state"] == "dead" and out["dead_reason"] == expected and out["dead_at"] is not None


def test_refusal_is_isolated_per_account_not_shared_transport_state(tmp_path, fake):
    from conftest import make_service
    from fixtures import uber as fx

    from uber_mcp import accounts
    from uber_mcp.server import Accounts

    default = make_service(tmp_path, fake, UBER_DEFAULT_ACCOUNT="main")
    accounts.add(default.settings, "second")
    second_settings = accounts.settings_for(default.settings, "second")
    Session(second_settings.session_path, second_settings.session_key).write(
        {"uuid": fx.RIDER, "name": "Sam"}, "Mozilla/5.0 (test)", COOKIES
    )
    registry = Accounts(default)
    main, second = registry.get("main"), registry.get("second")
    assert second.uber.transport.state is main.state  # transport.state is shared

    fake.override["GetStatus"] = lambda _: (401, "{}")
    with pytest.raises(UberError) as exc:
        second.ride_status()
    assert exc.value.code == "session_expired"

    assert second.status(False)["state"] == "dead"
    assert second.status(False)["dead_reason"] == "http_401"
    assert main.status(False)["state"] != "dead"
    assert main.status(False)["dead_at"] is None and main.status(False)["dead_reason"] is None

    # After restart, only second is dead and main still works.
    del fake.override["GetStatus"]
    restarted_registry = Accounts(make_service(tmp_path, fake, signed_in=False, UBER_DEFAULT_ACCOUNT="main"))
    assert restarted_registry.get("second").status(False)["state"] == "dead"
    assert restarted_registry.get("second").status(False)["dead_reason"] == "http_401"
    assert restarted_registry.get("main").ride_status()["active"] is False


def test_cross_process_refusal_and_non_effective_refusal_races(tmp_path, fake):
    from conftest import make_service
    from fixtures import uber as fx

    svc_a = make_service(tmp_path, fake)
    svc_b = make_service(tmp_path, fake, signed_in=False)
    svc_a.keepalive()
    svc_b.keepalive()

    # Non-effective refusal (new generation written before refusal lands) must not persist or mark dead.
    def new_gen_then_401(_):
        svc_b.session.write({"uuid": fx.RIDER, "name": "Alex"}, "UA", COOKIES)
        return (401, "{}")

    fake.override["GetStatus"] = new_gen_then_401
    with pytest.raises(UberError) as exc:
        svc_a.ride_status()
    assert exc.value.code == "upstream_error"
    assert svc_b.status(False)["dead_at"] is None and svc_b.status(False)["dead_reason"] is None

    # Effective refusal in Process A is immediately observed by Process B without hitting Uber.
    del fake.override["GetStatus"]
    svc_a.keepalive()
    svc_b.keepalive()
    fake.override["GetStatus"] = lambda _: (401, "{}")
    with pytest.raises(UberError) as exc2:
        svc_a.ride_status()
    assert exc2.value.code == "session_expired"
    del fake.override["GetStatus"]
    fake.sent.clear()
    assert svc_b.status(False)["state"] == "dead" and svc_b.status(False)["dead_reason"] == "http_401"
    with pytest.raises(UberError) as exc3:
        svc_b.ride_status()
    assert exc3.value.code == "session_expired" and fake.sent == []


def test_diagnostic_io_error_preserves_refusal_and_booking_semantics(tmp_path, fake, monkeypatch):
    from conftest import make_service

    svc = make_service(tmp_path, fake)

    def broken_io(*args, **kwargs):
        raise OSError("read-only state dir")

    monkeypatch.setattr(svc.state, "record_session_refusal", broken_io)
    fake.override["GetStatus"] = lambda _: (401, "{}")
    with pytest.raises(UberError) as exc:
        svc.ride_status()
    assert exc.value.code == "session_expired"
    out = svc.status(False)
    assert out["state"] == "dead" and out["dead_reason"] == "http_401" and out["dead_at"] is not None


def test_refusal_sanitizes_untrusted_graphql_codes_and_tampered_state(tmp_path, fake, caplog):
    import logging

    from conftest import make_service

    svc = make_service(tmp_path, fake)
    fake.override["GetStatus"] = {
        "errors": [
            {"message": "raw secret message", "extensions": {"code": "UNAUTHENTICATED"}},
            {"message": "other", "extensions": {"code": "UNTRUSTED_DETAIL\nforged_line"}},
        ]
    }
    with caplog.at_level(logging.DEBUG), pytest.raises(UberError) as exc:
        svc.ride_status()
    assert exc.value.code == "session_expired"
    detail = exc.value.log_detail or ""
    logs = caplog.text
    state_text = (tmp_path / "state.json").read_text()
    for secret in ("UNTRUSTED_DETAIL", "forged_line", "raw secret message"):
        assert secret not in detail
        assert secret not in logs
        assert secret not in state_text
    assert svc.status(False)["dead_reason"] == "graphql_unauthenticated"

    # Tampering state.json with an untrusted reason must sanitize to "unknown" on reload.
    persisted = json.loads(state_text)
    persisted["session_refusal"]["reason"] = "untrusted_raw_value"
    (tmp_path / "state.json").write_text(json.dumps(persisted))
    reloaded = make_service(tmp_path, fake, signed_in=False)
    assert reloaded.status(False)["dead_reason"] == "unknown"


@pytest.mark.parametrize("mode", ["429", "403_challenge", "html_challenge", "budget"])
def test_blocked_and_capacity_errors_never_mark_session_dead(tmp_path, fake, mode):
    from conftest import make_service

    env = {"UBER_DAILY_BUDGET": "1"} if mode == "budget" else {}
    svc = make_service(tmp_path, fake, **env)
    if mode == "budget":
        svc.ride_status()  # spends the 1-request budget
        expected = "budget_exhausted"
    elif mode == "429":
        fake.override["GetStatus"] = lambda _: (429, "{}")
        expected = "blocked"
    elif mode == "403_challenge":
        fake.override["GetStatus"] = lambda _: (403, "<!doctype html>cf-chl")
        expected = "blocked"
    else:
        fake.override["GetStatus"] = lambda _: (200, "<!doctype html>captcha")
        expected = "blocked"

    with pytest.raises(UberError) as exc:
        svc.ride_status()
    assert exc.value.code == expected
    out = svc.status(False)
    assert out["state"] != "dead" and out["dead_at"] is None and out["dead_reason"] is None
    restarted = make_service(tmp_path, fake, signed_in=False)
    out2 = restarted.status(False)
    assert out2["state"] != "dead" and out2["dead_at"] is None and out2["dead_reason"] is None


def test_old_refusal_cannot_poison_recreated_account_directory(tmp_path, fake):
    from conftest import make_service

    path = tmp_path / "slot"
    original = make_service(path, fake)

    def replace_slot(_):
        path.rename(tmp_path / "retired")
        make_service(path, fake)
        return 401, "{}"

    fake.override["GetStatus"] = replace_slot
    with pytest.raises(UberError) as exc:
        original.ride_status()
    assert exc.value.code == "upstream_error"
    assert make_service(path, fake, signed_in=False).status(False)["state"] == "unverified"


def test_named_account_refusal_checks_instance_even_if_directory_inode_reused(tmp_path, fake, monkeypatch):
    from conftest import make_service

    from uber_mcp import accounts
    from uber_mcp.server import Accounts

    default = make_service(tmp_path, fake)
    registry = Accounts(default)
    directory = accounts.add(default.settings, "second")
    make_service(directory, fake)
    original = registry.get("second")
    monkeypatch.setattr(original.session, "_dir_ino", lambda: 1)

    def replace(_):
        accounts.remove(default.settings, "second")
        accounts.add(default.settings, "second")
        make_service(directory, fake)
        return 401, "{}"

    fake.override["GetStatus"] = replace
    with pytest.raises(UberError) as exc:
        original.ride_status()
    assert exc.value.code == "upstream_error"
    assert registry.get("second").status(False)["state"] == "unverified"


@pytest.mark.skipif(os.name == "nt", reason="POSIX advisory locking")
def test_account_removal_is_excluded_until_refusal_is_recorded(tmp_path, fake, monkeypatch):
    import fcntl

    from conftest import make_service

    from uber_mcp import accounts
    from uber_mcp.server import Accounts

    default = make_service(tmp_path, fake)
    directory = accounts.add(default.settings, "second")
    make_service(directory, fake)
    second = Accounts(default).get("second")
    record = second.state.record_session_refusal
    observed = []

    def check_locked(*args):
        with (tmp_path / ".connections-adoption.lock").open("a") as handle:
            with pytest.raises(BlockingIOError):
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            observed.append(True)
        return record(*args)

    monkeypatch.setattr(second.state, "record_session_refusal", check_locked)
    fake.override["GetStatus"] = lambda _: (401, "{}")
    with pytest.raises(UberError) as exc:
        second.ride_status()
    assert exc.value.code == "session_expired"
    assert observed == [True]
