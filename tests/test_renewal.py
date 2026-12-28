"""The sign-in renews itself: Uber's own single sign-on gives fresh site cookies to a still valid sign-in."""

from __future__ import annotations

import time

import pytest
from conftest import COOKIES, Response, make_service
from fixtures import uber as fx

from uber_mcp import server, session, uber
from uber_mcp.errors import UberError

DAY = 86400
SITES = ("m.uber.com", "riders.uber.com")


class SignOn:
    """Uber's pages: auth.uber.com passes a known sign-in straight back, with a new csid for the site."""

    def __init__(self, fake) -> None:
        self.fake, self.visited, self.known, self.answers = fake, [], True, {}
        self.rider = fx.RIDER

    def __call__(self, jar):
        inner, outer = self.fake.opener(jar), self

        class Opener:
            def open(self, req, timeout=0):
                if req.data is not None:
                    return inner.open(req, timeout)
                return outer.page(jar, req)

        return Opener()

    def page(self, jar, req):
        host, path = req.host, req.selector.split("?")[0]
        self.visited.append(host + path)
        if host in self.answers:
            return self.answers[host](req)
        names = {(c.domain.lstrip("."), c.name) for c in jar}
        if host == "auth.uber.com":
            if not self.known or ("auth.uber.com", "csid") not in names:
                return Response(200, b"<!doctype html>sign in")
            site = req.selector.split("site=")[1]
            put(jar, site, int(time.time()) + 30 * DAY)
            return Response(302, b"", {"Location": f"https://{site}/{'go/home' if site[0] == 'm' else 'trips'}"})
        if (host, "csid") not in names:
            return Response(302, b"", {"Location": f"https://auth.uber.com/v2/?site={host}"})
        return Response(200, b"<!doctype html>home")


def put(jar, site, expires):
    for c in session.to_jar([cookie("csid", "." + site, expires, f"new-{expires}")]):
        jar.set_cookie(c)


def cookie(name, domain, expires, value="v"):
    return {"name": name, "value": value, "domain": domain, "path": "/", "secure": True, "expires": int(expires)}


def signed_in(tmp_path, fake, *, days=2.0, riders=None, auth=150.0, sid=150.0):
    svc = make_service(tmp_path, fake)
    now = time.time()
    cookies = [c for c in COOKIES if c["name"] == "jwt-session"]
    cookies += [cookie("sid", ".uber.com", now + sid * DAY), cookie("csid", ".auth.uber.com", now + auth * DAY),
                cookie("csid", ".payments.uber.com", now + DAY), cookie("csid", ".m.uber.com", now + days * DAY),
                cookie("csid", ".riders.uber.com", now + (days if riders is None else riders) * DAY)]  # fmt: skip
    svc.session.write({"uuid": fx.RIDER, "name": "Alex"}, "Mozilla/5.0 (test)", cookies)
    sign_on = SignOn(fake)
    svc.uber.transport._opener = svc.uber.transport._visitor = sign_on
    return svc, sign_on


def days_left(svc, site):
    svc.session.status()
    ends = [c["expires"] for c in svc.session._held.cookies if c["name"] == "csid" and c["domain"].endswith(site)]
    return (ends[0] - time.time()) / DAY


def round_of(svc):
    server._keepalive_round(server.Accounts(svc), {})


def test_a_sign_in_near_its_end_is_renewed_and_saved(tmp_path, fake):
    svc, _ = signed_in(tmp_path, fake)
    assert svc.status(False)["sign_in_expiry"]["soon"] is True
    generation = svc.session.status()["generation"]
    round_of(svc)
    out = svc.status(False)
    assert out["sign_in_expiry"]["soon"] is False and out["sign_in_renewed_at"] and out["signed_in"] is True
    restarted = make_service(tmp_path, fake, signed_in=False)
    assert all(days_left(restarted, site) > 29 for site in SITES)
    assert restarted.session.status()["generation"] == generation  # the same sign-in, not a new one
    assert not {"TripRequest", "TripCancel"} & set(fake.ops())


def test_only_the_site_that_needs_it_is_visited_and_only_in_time(tmp_path, fake):
    svc, sign_on = signed_in(tmp_path, fake, days=25, riders=3)
    round_of(svc)
    assert {v.split("/")[0] for v in sign_on.visited} == {"riders.uber.com", "auth.uber.com"}
    sign_on.visited.clear()
    round_of(svc)
    assert sign_on.visited == []


def test_an_expired_site_cookie_is_renewed_before_a_question_is_lost(tmp_path, fake):
    svc, _ = signed_in(tmp_path, fake, days=-1)
    assert svc.ride_status()["active"] is False
    assert svc.session.status()["state"] != "dead" and days_left(svc, "m.uber.com") > 29


def test_when_uber_wants_a_person_nothing_changes_and_it_is_not_asked_again_soon(tmp_path, fake):
    svc, sign_on = signed_in(tmp_path, fake)
    sign_on.known = False
    before = svc.session.path.read_bytes()
    round_of(svc)
    assert svc.session.path.read_bytes() == before and svc.status(False)["signed_in"] is True
    assert svc.status(False)["sign_in_expiry"]["soon"] is True
    count = len(sign_on.visited)
    round_of(svc)
    assert len(sign_on.visited) == count
    now = svc.state.now()
    svc.state._clock = lambda: now + server.RENEW_RETRY + 1
    round_of(svc)
    assert len(sign_on.visited) > count


@pytest.mark.parametrize("answer", ["other_rider", "rides_down", "no_cookie"])
def test_an_unproven_renewal_is_thrown_away(tmp_path, fake, answer):
    svc, sign_on = signed_in(tmp_path, fake)
    svc.keepalive()
    before = svc.session.path.read_bytes()
    if answer == "other_rider":
        user = fx.user()
        user["currentUser"]["uuid"] = "00000000-0000-4000-8000-0000000000ff"
        fake.override["CurrentUserRidersWeb"] = {"data": user}
    elif answer == "rides_down":
        fake.override["GetStatus"] = lambda _: (503, "down")
    else:
        sign_on.answers["m.uber.com"] = lambda req: Response(200, b"home")
    svc.renew_sign_in()
    assert svc.session.path.read_bytes() == before and svc.session.status()["state"] == "live"


@pytest.mark.parametrize(
    "location",
    ["https://evil.example/", "http://m.uber.com/go/home", "https://uber.com.evil.example/", "https://m.uber.com:444/"],
)
def test_the_way_never_leaves_ubers_three_sites(tmp_path, fake, location):
    svc, sign_on = signed_in(tmp_path, fake)
    sign_on.answers["m.uber.com"] = lambda req: Response(302, b"", {"Location": location})
    svc.renew_sign_in()
    assert sign_on.visited == ["m.uber.com/go/login-redirect"]
    assert days_left(svc, "m.uber.com") < 3


def test_a_redirect_loop_ends(tmp_path, fake):
    svc, sign_on = signed_in(tmp_path, fake)
    sign_on.answers["m.uber.com"] = lambda req: Response(302, b"", {"Location": "https://m.uber.com/go/home"})
    svc.renew_sign_in()
    assert len(sign_on.visited) <= uber.MAX_HOPS + 1


def test_pushback_pauses_and_a_dead_or_unrenewable_sign_in_is_left_to_the_person(tmp_path, fake):
    svc, sign_on = signed_in(tmp_path / "a", fake)
    sign_on.answers["m.uber.com"] = lambda req: Response(429, b"")
    svc.renew_sign_in()
    assert svc.state.snapshot()["paused_until"]
    for name, kwargs in (("b", {"auth": -1}), ("c", {"sid": -1})):
        svc, sign_on = signed_in(tmp_path / name, fake, **kwargs)
        svc.renew_sign_in()
        assert sign_on.visited == []
    svc, sign_on = signed_in(tmp_path / "d", fake)
    svc.session.status()
    svc.session.mark("dead", 2)
    svc.renew_sign_in()
    assert sign_on.visited == []


def test_a_renewal_that_cannot_be_saved_is_not_repeated_every_round(tmp_path, fake, monkeypatch):
    svc, sign_on = signed_in(tmp_path, fake)
    monkeypatch.setattr(svc.session, "save_renewed", lambda *a, **k: "failed")
    for _ in range(3):
        svc.renew_sign_in()
    assert sign_on.visited.count("m.uber.com/go/login-redirect") == 1


def test_a_new_sign_in_during_a_renewal_wins(tmp_path, fake):
    svc, sign_on = signed_in(tmp_path, fake)
    page = sign_on.page

    def meanwhile(jar, req):
        if req.host == "riders.uber.com" and svc.session.status()["generation"] == 2:
            svc.session.write({"uuid": fx.RIDER, "name": "Alex"}, "UA", COOKIES)
        return page(jar, req)

    sign_on.page = meanwhile
    svc.renew_sign_in()
    svc.session.status()
    assert svc.session._held.generation == 3
    assert {c["value"] for c in svc.session._held.cookies if c["name"] == "csid"} == {"c1", "c2"}


def test_a_ride_request_never_starts_a_renewal(tmp_path, fake):
    svc, sign_on = signed_in(tmp_path, fake, days=-1)
    svc.uber.graphql("TripRequest", {}, money=True)
    assert sign_on.visited == []


# -- several processes, slow or hostile answers ------------------------------------------------------------------


def second(tmp_path, fake, sign_on):
    """Another process's server on the same state."""
    svc = make_service(tmp_path, fake, signed_in=False)
    svc.uber.transport._opener = svc.uber.transport._visitor = sign_on
    return svc


def store(svc, days):
    svc.session.status()
    cookies = [{**c, "value": f"other-{days}", "expires": int(time.time() + days * DAY)}
               if c["name"] == "csid" and c["domain"].lstrip(".") in SITES else c
               for c in svc.session._held.cookies]  # fmt: skip
    svc.session.store_jar(session.to_jar(cookies), svc.session._held.generation)


def test_another_process_with_newer_cookies_wins(tmp_path, fake):
    svc, sign_on = signed_in(tmp_path, fake)
    other = second(tmp_path, fake, sign_on)

    def last_proof(_):
        store(other, 35)
        return {"data": fx.status()}

    fake.override["GetStatus"] = last_proof
    svc.renew_sign_in()
    del fake.override["GetStatus"]
    for reader in (svc, second(tmp_path, fake, sign_on)):
        assert all(days_left(reader, site) > 34 for site in SITES)


def test_a_late_refusal_of_old_cookies_does_not_end_a_renewed_sign_in(tmp_path, fake):
    svc, sign_on = signed_in(tmp_path, fake)
    other = second(tmp_path, fake, sign_on)

    def refused(_):
        store(other, 30)
        return (401, "{}")

    fake.override["GetStatus"] = refused
    with pytest.raises(UberError) as exc:
        svc.ride_status()
    assert exc.value.code == "upstream_error"  # ask again, not: sign in again
    del fake.override["GetStatus"]
    assert svc.ride_status()["active"] is False


def test_an_outage_is_tried_once_for_everyone_and_ends_nothing(tmp_path, fake):
    svc, sign_on = signed_in(tmp_path, fake, days=-1)

    def timeout(req):
        raise TimeoutError

    sign_on.answers["auth.uber.com"] = timeout
    round_of(svc)
    other = second(tmp_path, fake, sign_on)
    for reader in (svc, svc, other):
        with pytest.raises(UberError) as exc:
            reader.ride_status()
        assert exc.value.code == "upstream_error"
    assert sign_on.visited.count("m.uber.com/go/login-redirect") == 1 and "GetStatus" not in fake.ops()
    del sign_on.answers["auth.uber.com"]
    now = svc.state.now()
    svc.state._clock = lambda: now + server.RENEW_RETRY_ENDED + 1
    assert svc.ride_status()["active"] is False


def test_an_ended_sign_in_uber_no_longer_knows_needs_the_person(tmp_path, fake):
    svc, sign_on = signed_in(tmp_path, fake, days=-1)
    sign_on.known = False
    for _ in range(2):
        with pytest.raises(UberError) as exc:
            svc.ride_status()
        assert exc.value.code == "session_expired"
    assert sign_on.visited.count("auth.uber.com/v2/") == 1 and svc.status(False)["signed_in"] is False


def test_a_full_disk_is_not_a_renewal(tmp_path, fake, monkeypatch):
    svc, _ = signed_in(tmp_path, fake)

    def full(*args, **kwargs):
        raise OSError(28, "no space left")

    monkeypatch.setattr(session, "atomic_write_bytes", full)
    svc.renew_sign_in()
    out = svc.status(False)
    assert "sign_in_renewed_at" not in out and out["sign_in_expiry"]["soon"] is True


def test_other_questions_get_their_turn_between_pages(tmp_path, fake):
    svc, sign_on = signed_in(tmp_path, fake)
    transport, page = svc.uber.transport, sign_on.page
    real, turns, pages = transport._lock, [], []

    class Turns:
        def acquire(self, timeout):
            turns.append(len(pages))
            return real.acquire(timeout=timeout)

        def release(self):
            real.release()

    def look(jar, req):
        pages.append(req.host)
        return page(jar, req)

    transport._lock, sign_on.page = Turns(), look
    svc.renew_sign_in()
    assert len(pages) == 6 and turns[:6] == [0, 1, 2, 3, 4, 5]  # a turn of its own for every page


def test_a_question_with_little_time_does_not_wait_for_a_renewal(tmp_path, fake):
    svc, sign_on = signed_in(tmp_path, fake, days=-1)

    class Clock:
        now = 1000.0

    svc.uber.transport._monotonic = lambda: Clock.now
    svc.uber.transport._last = 0.0
    page = sign_on.page

    def slow(jar, req):
        Clock.now += 0.6
        return page(jar, req)

    sign_on.page = slow
    with pytest.raises(UberError) as exc:
        svc.uber.graphql("GetStatus", {"latitude": 0, "longitude": 0}, limit=1)
    assert exc.value.code in {"busy", "upstream_error"} and Clock.now - 1000 <= 1.3


def test_a_challenge_on_the_way_pauses_everything(tmp_path, fake):
    svc, sign_on = signed_in(tmp_path, fake)
    sign_on.answers["auth.uber.com"] = lambda req: Response(403, b"captcha")
    round_of(svc)
    assert svc.state.snapshot()["paused_until"] and fake.ops() == []


def test_a_missing_site_cookie_is_announced(tmp_path, fake):
    svc, sign_on = signed_in(tmp_path, fake, days=25)
    svc.session.status()
    cookies = [c for c in svc.session._held.cookies if c["domain"] != ".riders.uber.com"]
    svc.session.write({"uuid": fx.RIDER, "name": "Alex"}, "UA", cookies)
    sign_on.known = False
    svc.renew_sign_in()
    assert svc.status(False)["sign_in_expiry"]["soon"] is True


@pytest.mark.parametrize("meanwhile", ["new_sign_in", "other_process"])
def test_a_request_for_the_person_does_not_end_what_replaced_it(tmp_path, fake, meanwhile):
    svc, sign_on = signed_in(tmp_path, fake, days=-1)
    other = second(tmp_path, fake, sign_on)

    def sign_in_page(req):
        if meanwhile == "new_sign_in":
            other.session.write({"uuid": fx.RIDER, "name": "Alex"}, "UA", COOKIES)
        else:
            store(other, 30)
        return Response(200, b"<!doctype html>sign in")

    sign_on.answers["auth.uber.com"] = sign_in_page
    with pytest.raises(UberError) as exc:
        svc.ride_status()
    assert exc.value.code == "upstream_error"
    assert svc.ride_status()["active"] is False


def test_a_late_refusal_after_a_new_sign_in_is_not_about_it(tmp_path, fake):
    svc, sign_on = signed_in(tmp_path, fake, days=25)
    other = second(tmp_path, fake, sign_on)

    def refused(_):
        other.session.write({"uuid": fx.RIDER, "name": "Alex"}, "UA", COOKIES)
        return (401, "{}")

    fake.override["GetStatus"] = refused
    with pytest.raises(UberError) as exc:
        svc.ride_status()
    assert exc.value.code == "upstream_error"


@pytest.mark.parametrize("end", ["disconnected", "dead"])
def test_a_renewal_overtaken_by_the_end_of_the_sign_in_is_no_success(tmp_path, fake, end):
    svc, _ = signed_in(tmp_path, fake)

    def meanwhile(_):
        if end == "disconnected":
            svc.session.connection.disconnect(svc.session)
        else:
            svc.session.mark("dead", 2)
        return {"data": fx.status()}

    fake.override["GetStatus"] = meanwhile
    assert svc.renew_sign_in() == "failed"
    assert "sign_in_renewed_at" not in svc.status(False)


def test_a_new_sign_in_does_not_inherit_the_renewal_of_the_last(tmp_path, fake):
    svc, _ = signed_in(tmp_path, fake)
    assert svc.renew_sign_in() == "ok" and svc.status(False)["sign_in_renewed_at"]
    svc.session.write({"uuid": fx.RIDER, "name": "Alex"}, "UA", COOKIES)
    assert "sign_in_renewed_at" not in svc.status(False)


def test_a_late_answer_that_clears_the_old_cookie_leaves_the_new_one(tmp_path, fake):
    svc, sign_on = signed_in(tmp_path, fake, days=25)
    svc.session.status()
    before = svc.session._held.cookies
    store(second(tmp_path, fake, sign_on), 30)
    cleared = [c for c in before if c["domain"] != ".m.uber.com"]
    svc.session.store_jar(session.to_jar(cleared), 2, baseline=before)
    assert days_left(second(tmp_path, fake, sign_on), "m.uber.com") > 29


def test_early_warning_surfaces_person_while_live_and_not_soon(tmp_path, fake):
    unauthenticated = make_service(tmp_path / "empty", fake, signed_in=False)
    empty_status = unauthenticated.status(False)
    assert "renewal_status" in empty_status and empty_status["renewal_status"] is None

    svc, sign_on = signed_in(tmp_path / "live", fake, days=8)
    before_status = svc.status(False)
    assert "renewal_status" in before_status and before_status["renewal_status"] is None

    sign_on.known = False
    round_of(svc)
    sent_before = len(fake.sent)
    out = svc.status(False)
    assert len(fake.sent) == sent_before  # passive status makes no network calls
    assert out["signed_in"] is True and out["state"] == "live"
    assert out["sign_in_expiry"]["soon"] is False
    assert out["renewal_status"]["result"] == "person"
    assert isinstance(out["renewal_status"]["at"], str) and "T" in out["renewal_status"]["at"]


def test_person_is_preserved_through_inconclusive_retries_until_success_or_new_generation(tmp_path, fake):
    svc, sign_on = signed_in(tmp_path, fake, days=8)
    sign_on.known = False
    round_of(svc)
    first = svc.status(False)["renewal_status"]
    assert first is not None and first["result"] == "person"

    # Inconclusive retry (timeout / upstream_error) must preserve person both in-flight and after failure.
    now = svc.state.now()
    svc.state._clock = lambda: now + server.RENEW_RETRY + 1
    seen_during_retry: list[dict | None] = []

    def failing_auth(req):
        seen_during_retry.append(svc.status(False)["renewal_status"])
        raise TimeoutError

    sign_on.answers["auth.uber.com"] = failing_auth
    round_of(svc)
    assert seen_during_retry and seen_during_retry[0] == first
    assert svc.status(False)["renewal_status"] == first

    # Subsequent successful renewal clears person to ok.
    del sign_on.answers["auth.uber.com"]
    sign_on.known = True
    svc.state._clock = lambda: now + 2 * server.RENEW_RETRY + 2
    round_of(svc)
    after_ok = svc.status(False)["renewal_status"]
    assert after_ok is not None and after_ok["result"] == "ok"

    # A new sign-in clears renewal_status for the new generation.
    svc.session.write({"uuid": fx.RIDER, "name": "Alex"}, "UA", COOKIES)
    assert svc.status(False)["renewal_status"] is None


def test_renewal_status_distinguishes_pending_from_failed(tmp_path, fake):
    svc, sign_on = signed_in(tmp_path, fake, days=8)
    seen_in_flight: list[dict | None] = []

    def slow_fail(req):
        seen_in_flight.append(svc.status(False)["renewal_status"])
        raise TimeoutError

    sign_on.answers["auth.uber.com"] = slow_fail
    assert svc.renew_sign_in() == "failed"
    assert seen_in_flight and seen_in_flight[0]["result"] == "pending"
    assert isinstance(seen_in_flight[0]["at"], str)
    after = svc.status(False)["renewal_status"]
    assert after is not None and after["result"] == "failed"


def test_late_renewal_completion_does_not_overwrite_newer_attempt_or_generation(tmp_path, fake):
    svc, sign_on = signed_in(tmp_path, fake, days=8)
    other = second(tmp_path, fake, sign_on)
    base_now = svc.state.now()

    def superseded_auth(req):
        # While svc's attempt is still in-flight, another process claims and completes a newer renewal.
        other.state._clock = lambda: base_now + server.RENEW_RETRY + 5
        del sign_on.answers["auth.uber.com"]
        assert other.renew_sign_in() == "ok"
        return Response(200, b"<!doctype html>sign in")

    sign_on.answers["auth.uber.com"] = superseded_auth
    svc.renew_sign_in()
    out = other.status(False)
    assert out["renewal_status"] is not None and out["renewal_status"]["result"] == "ok"
    assert svc.status(False)["renewal_status"]["result"] == "ok"


def test_expired_sign_on_person_records_sign_on_person_refusal_across_restart(tmp_path, fake):
    svc, sign_on = signed_in(tmp_path, fake, days=-1)
    sign_on.known = False
    with pytest.raises(UberError) as exc:
        svc.ride_status()
    assert exc.value.code == "session_expired"
    out = svc.status(False)
    assert out["state"] == "dead" and out["dead_reason"] == "sign_on_person" and out["dead_at"] is not None
    restarted = make_service(tmp_path, fake, signed_in=False)
    out2 = restarted.status(False)
    assert out2["state"] == "dead" and out2["dead_reason"] == "sign_on_person" and out2["dead_at"] == out["dead_at"]


def test_prior_person_warning_cannot_turn_an_inconclusive_retry_into_refusal(tmp_path, fake):
    svc, sign_on = signed_in(tmp_path, fake, days=-1)
    sign_on.known = False
    assert svc.renew_sign_in() == "person"
    warning = svc.status(False)["renewal_status"]
    now = svc.state.now()
    svc.state._clock = lambda: now + server.RENEW_RETRY_ENDED + 1

    def timeout(req):
        raise TimeoutError

    sign_on.answers["auth.uber.com"] = timeout
    assert svc.renew_sign_in() == "failed"
    with pytest.raises(UberError) as exc:
        svc.ride_status()
    assert exc.value.code == "upstream_error"
    assert svc.status(False)["state"] != "dead"
    assert svc.status(False)["renewal_status"] == warning


def test_superseded_person_does_not_end_access_after_a_newer_failed_try(tmp_path, fake):
    svc, sign_on = signed_in(tmp_path, fake, days=-1)
    other = second(tmp_path, fake, sign_on)
    other.state._clock = lambda: svc.state.now() + server.RENEW_RETRY_ENDED + 5

    def timeout(req):
        raise TimeoutError

    def late_person(req):
        sign_on.answers["auth.uber.com"] = timeout
        assert other.renew_sign_in() == "failed"
        return Response(200, b"<!doctype html>sign in")

    sign_on.answers["auth.uber.com"] = late_person
    with pytest.raises(UberError) as exc:
        svc.ride_status()
    assert exc.value.code == "upstream_error"
    assert other.status(False)["state"] != "dead"
    assert other.status(False)["renewal_status"]["result"] == "failed"


def test_refusal_that_clears_cookie_is_not_a_concurrent_renewal(tmp_path, fake):
    svc, sign_on = signed_in(tmp_path, fake, days=25)
    original = svc.uber.transport._opener

    def clear_cookie(jar):
        jar.clear(".m.uber.com", "/", "csid")
        return original(jar)

    svc.uber.transport._opener = clear_cookie
    fake.override["GetStatus"] = lambda _: (401, "{}")
    with pytest.raises(UberError) as exc:
        svc.ride_status()
    assert exc.value.code == "session_expired"
    assert second(tmp_path, fake, sign_on).status(False)["dead_reason"] == "http_401"
