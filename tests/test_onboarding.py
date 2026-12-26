"""Sign-in from a minimal installation and the read-only server option."""

import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from test_booking import ARGS

from uber_mcp import accounts, cli, server
from uber_mcp.errors import NEXT_STEP, UberError

LOGIN = 'uvx --from "uber-mcp[login]" uber-mcp login'


def test_missing_login_extra(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("UBER_STATE_DIR", str(tmp_path))
    monkeypatch.setitem(sys.modules, "patchright.async_api", None)
    assert cli.main(["login"]) == 2
    output = capsys.readouterr()
    assert LOGIN in output.err and "Install Google Chrome" not in output.err
    assert not output.out
    assert not (tmp_path / "browser").exists()


@pytest.mark.parametrize("code", ["not_signed_in", "session_expired", "connect_unavailable"])
def test_sign_in_recovery(code):
    assert LOGIN in NEXT_STEP[code] and "operator" in NEXT_STEP[code]


def test_registry_starts_read_only_without_an_input_prompt(monkeypatch, tmp_path):
    manifest = json.loads((Path(__file__).resolve().parents[1] / "server.json").read_text())
    (package,) = manifest["packages"]
    # A description or default on a valueless named flag triggers a value prompt in VS Code.
    assert package.get("packageArguments") == [{"type": "named", "name": "--read-only"}]
    monkeypatch.setenv("UBER_STATE_DIR", str(tmp_path))
    started = []
    monkeypatch.setattr(server, "serve_stdio", started.append)
    assert cli.main([arg["name"] for arg in package["packageArguments"]]) == 0
    assert started[0].read_only


@pytest.mark.parametrize("args", [[], ["serve"]])
def test_read_only_command(monkeypatch, tmp_path, args):
    monkeypatch.setenv("UBER_STATE_DIR", str(tmp_path))
    seen = []
    monkeypatch.setattr(server, "serve_http" if args else "serve_stdio", lambda settings, **kw: seen.append(settings))
    assert cli.main(["--read-only", *args]) == 0
    assert seen[0].read_only


def test_read_only_blocks_old_previews_and_all_accounts(booking_service, fake):
    token = booking_service.request_ride(*ARGS, None)["confirm_token"]
    before = fake.ops()
    settings = replace(booking_service.settings, read_only=True)
    registry = server.Accounts(server.UberService(settings, transport=booking_service.uber.transport))
    accounts.add(settings, "second")
    assert registry.get("second").booking.caps() == {"enabled": False, "read_only": True}
    accounts.set_caps(settings, "second", "XXD 80", "XXD 100")
    for svc in (registry.default, registry.get("second")):
        assert not svc.settings.booking_enabled
        assert svc.booking.caps()["per_ride"]
        for confirm in (None, token):
            for action, args in [
                (svc.request_ride, ARGS),
                (svc.reserve_ride, ()),
                (svc.cancel_ride, ()),
                (svc.cancel_reservation, ("reservation",)),
            ]:
                with pytest.raises(UberError) as caught:
                    action(*args, confirm=confirm)
                assert caught.value.code == "read_only"
    assert fake.ops() == before


def test_unfreezing_keeps_read_only_mode(booking_service, fake):
    svc = server.UberService(
        replace(booking_service.settings, read_only=True), transport=booking_service.uber.transport
    )
    svc.ledger.freeze("maintenance")
    svc.ledger.freeze(None)
    assert svc.status(False)["booking"]["enabled"] is False
    with pytest.raises(UberError) as caught:
        svc.cancel_ride(None)
    assert caught.value.code == "read_only"
    assert not fake.ops()
