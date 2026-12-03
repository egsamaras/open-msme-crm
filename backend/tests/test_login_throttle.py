"""Failed sign-ins: the throttle (`services/login_throttle.py`), its audit events and the 429."""

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routes import auth
from app.core.config import get_settings
from app.core.security import hash_password
from app.main import create_app
from app.models import AuditEvent, User
from app.models.enums import Role
from app.services import audit
from app.services.login_throttle import (
    IN_FLIGHT_RETRY_S,
    Lock,
    LoginThrottle,
    Refused,
    address_scope,
)
from tests.conftest import login, rendered_logs

SENTINEL_PASSWORD = "SENTINEL-pw-0042"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _throttle(clock: Clock, **kw: int) -> LoginThrottle:
    args = {"max_per_email": 3, "max_per_ip": 5, "window_s": 60, "lockout_s": 120} | kw
    return LoginThrottle(clock=clock, **args)


# ---------- the throttle ----------


def test_the_email_limit_locks_on_the_nth_failure_and_counts_down() -> None:
    clock = Clock()
    t = _throttle(clock)
    assert t.record_failure("A@x.test", "1.1.1.1") == []
    assert t.record_failure("a@x.test", "1.1.1.2") == []
    assert t.retry_after("a@x.test", "9.9.9.9") is None
    assert t.record_failure("a@x.test ", "1.1.1.3") == [Lock("email", 3, 120)]
    assert t.retry_after("a@x.test", "9.9.9.9") == 120
    clock.now += 30.5
    assert t.retry_after("A@X.TEST", "9.9.9.9") == 90
    assert t.retry_after("b@x.test", "9.9.9.9") is None


def test_old_failures_are_forgotten_after_the_window() -> None:
    clock = Clock()
    t = _throttle(clock)
    t.record_failure("a@x.test", "1.1.1.1")
    t.record_failure("a@x.test", "1.1.1.1")
    clock.now += 61
    assert t.record_failure("a@x.test", "1.1.1.1") == []
    assert t.retry_after("a@x.test", "1.1.1.1") is None


def test_the_lockout_expires() -> None:
    clock = Clock()
    t = _throttle(clock)
    for _ in range(3):
        t.record_failure("a@x.test", "1.1.1.1")
    clock.now += 119
    assert t.retry_after("a@x.test", "2.2.2.2") == 1
    clock.now += 1
    assert t.retry_after("a@x.test", "2.2.2.2") is None
    assert t.record_failure("a@x.test", "2.2.2.2") == []  # counting starts over


def test_a_success_clears_the_email_count_but_not_the_address_count() -> None:
    clock = Clock()
    t = _throttle(clock)
    for i in range(4):
        t.record_failure(f"user{i}@x.test" if i else "a@x.test", "1.1.1.1")
    t.record_failure("a@x.test", "2.2.2.2")
    t.record_success("a@x.test", "2.2.2.2")
    assert t.record_failure("a@x.test", "3.3.3.3") == []  # the email starts over
    assert t.record_failure("b@x.test", "1.1.1.1") == [Lock("ip", 5, 120)]


def test_the_address_limit_spans_different_emails() -> None:
    clock = Clock()
    t = _throttle(clock)
    locks = [t.record_failure(f"u{i}@x.test", "6.6.6.6") for i in range(5)]
    assert locks == [[], [], [], [], [Lock("ip", 5, 120)]]
    assert t.retry_after("someone-new@x.test", "6.6.6.6") == 120
    assert t.retry_after("someone-new@x.test", "7.7.7.7") is None


def test_both_limits_can_lock_on_one_failure_and_each_lock_is_returned_once() -> None:
    clock = Clock()
    t = _throttle(clock, max_per_email=2, max_per_ip=2)
    assert t.record_failure("a@x.test", "1.1.1.1") == []
    assert t.record_failure("a@x.test", "1.1.1.1") == [Lock("email", 2, 120), Lock("ip", 2, 120)]
    clock.now += 121
    assert t.record_failure("a@x.test", "1.1.1.1") == []


def test_memory_is_bounded_by_max_keys() -> None:
    clock = Clock()
    t = _throttle(clock, max_per_email=50, max_per_ip=50)
    t.max_keys = 10
    for i in range(100):
        clock.now += 0.01
        t.record_failure(f"random{i}@x.test", f"10.0.0.{i}")
    # Pruned before each failure adds its two keys.
    assert len(t.failures) == t.max_keys + 2
    assert "email:random99@x.test" in t.failures and "email:random0@x.test" not in t.failures


def test_a_spray_of_random_emails_cant_push_out_an_accounts_count() -> None:
    clock = Clock()
    t = _throttle(clock, max_per_email=5, max_per_ip=1000)
    t.max_keys = 50
    for _ in range(4):
        t.record_failure("victim@x.test", "1.1.1.1")
    for i in range(500):
        clock.now += 0.01
        t.record_failure(f"random{i}@x.test", f"10.0.{i // 250}.{i % 250}")
    assert len(t.failures["email:victim@x.test"]) == 4
    assert t.record_failure("victim@x.test", "2.2.2.2") == [Lock("email", 5, 120)]


def test_the_lock_store_is_bounded_dropping_the_locks_closest_to_expiry() -> None:
    clock = Clock()
    t = _throttle(clock, max_per_email=1, max_per_ip=1000)
    t.max_keys = 5
    for i in range(10):
        clock.now += 1
        assert t.record_failure(f"u{i}@x.test", "1.1.1.1") == [Lock("email", 1, 120)]
    assert len(t.locked_until) <= t.max_keys + 1
    clock.now += 1
    t.retry_after("anyone@x.test", "9.9.9.9")  # prunes
    assert set(t.locked_until) == {f"email:u{i}@x.test" for i in range(5, 10)}


def test_begin_reserves_so_attempts_in_flight_count_against_the_limits() -> None:
    clock = Clock()
    t = _throttle(clock)  # 3 per email, 5 per address
    assert [t.begin("a@x.test", f"1.1.1.{i}") for i in range(3)] == [None, None, None]
    in_flight = Refused(seconds=IN_FLIGHT_RETRY_S, locked=False)
    assert t.begin("a@x.test", "1.1.1.9") == in_flight  # a 4th could pass the limit
    t.release("a@x.test", "1.1.1.0")  # one ended in an error: its place is free again
    assert t.begin("A@x.test", "1.1.1.9") is None
    t.record_success("a@x.test", "1.1.1.9")
    assert t.record_failure("a@x.test", "1.1.1.1") == []
    assert t.record_failure("a@x.test", "1.1.1.2") == []
    assert t.in_flight == {}
    assert t.begin("a@x.test", "1.1.1.3") is None
    assert t.begin("a@x.test", "1.1.1.4") == in_flight  # 2 failures + 1 in flight
    assert t.record_failure("a@x.test", "1.1.1.3") == [Lock("email", 3, 120)]
    assert t.begin("a@x.test", "1.1.1.4") == Refused(seconds=120, locked=True)


@pytest.mark.parametrize(
    ("ip", "scope"),
    [
        ("10.1.2.3", "10.1.2.3"),
        ("2001:db8:1:2:aaaa:bbbb:cccc:dddd", "2001:db8:1:2::/64"),
        ("2001:db8:1:2::1", "2001:db8:1:2::/64"),
        ("::ffff:10.1.2.3", "10.1.2.3"),
        ("::1", "::/64"),
        ("unknown", "unknown"),
    ],
)
def test_an_address_counts_as_itself_or_its_ipv6_64(ip: str, scope: str) -> None:
    assert address_scope(ip) == scope


def test_an_ipv6_client_cycling_through_its_64_hits_the_address_limit() -> None:
    """One client normally holds a whole /64: changing only the low 64 bits must not buy a
    fresh address count."""
    clock = Clock()
    t = _throttle(clock, max_per_email=100, max_per_ip=5)
    locks = [t.record_failure(f"u{i}@x.test", f"2001:db8:0:7::{i + 1:x}") for i in range(5)]
    assert locks == [[], [], [], [], [Lock("ip", 5, 120)]]
    assert t.retry_after("new@x.test", "2001:db8:0:7:ffff:ffff:ffff:ffff") == 120
    assert t.retry_after("new@x.test", "2001:db8:0:8::1") is None  # the next /64 is someone else


def test_an_ipv4_mapped_address_shares_its_ipv4_count() -> None:
    clock = Clock()
    t = _throttle(clock, max_per_email=100, max_per_ip=2)
    t.record_failure("a@x.test", "10.0.0.5")
    assert t.record_failure("b@x.test", "::ffff:10.0.0.5") == [Lock("ip", 2, 120)]
    assert t.retry_after("c@x.test", "10.0.0.5") == 120


def test_a_locked_key_is_not_counted_again_so_its_lock_never_restarts() -> None:
    clock = Clock()
    t = _throttle(clock, max_per_email=2, max_per_ip=100)
    t.record_failure("a@x.test", "1.1.1.1")
    assert t.record_failure("a@x.test", "1.1.1.1") == [Lock("email", 2, 120)]
    clock.now += 60
    assert t.record_failure("a@x.test", "1.1.1.1") == []
    assert t.record_failure("a@x.test", "1.1.1.1") == []
    assert t.retry_after("a@x.test", "2.2.2.2") == 60


def test_clear_forgets_counts_locks_and_reservations() -> None:
    clock = Clock()
    t = _throttle(clock, max_per_email=1)
    t.record_failure("a@x.test", "1.1.1.1")
    t.begin("b@x.test", "1.1.1.1")
    t.clear()
    assert t.retry_after("a@x.test", "1.1.1.1") is None
    assert t.failures == {} and t.in_flight == {}


# ---------- the API ----------


async def _events(session: AsyncSession, action: str, after: int) -> list[AuditEvent]:
    rows = await session.scalars(
        select(AuditEvent)
        .where(AuditEvent.action == action, AuditEvent.seq > after)
        .order_by(AuditEvent.seq)
    )
    return list(rows)


async def _last_seq(session: AsyncSession) -> int:
    seq = await session.scalar(select(AuditEvent.seq).order_by(AuditEvent.seq.desc()).limit(1))
    return seq or 0


async def _rm(session: AsyncSession) -> User:
    rm = await session.scalar(select(User).where(User.email == "rm@demo.local"))
    assert rm is not None
    return rm


async def test_five_wrong_passwords_lock_the_email_and_are_audited(
    client: AsyncClient, session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    rm = await _rm(session)
    before = await _last_seq(session)
    wrong = {"email": "rm@demo.local", "password": SENTINEL_PASSWORD}
    for _ in range(5):
        r = await client.post("/api/auth/login", json=wrong)
        assert r.status_code == 401 and r.json()["detail"] == "Wrong email or password"
    r = await client.post("/api/auth/login", json=wrong)
    assert r.status_code == 429
    assert int(r.headers["retry-after"]) > 0
    assert r.json()["detail"] == "Too many failed sign-ins. Try again in 15 minutes."
    # The right password is refused too while the lock lasts.
    r = await client.post(
        "/api/auth/login", json={"email": "RM@demo.local", "password": "demo1234"}
    )
    assert r.status_code == 429

    failed = await _events(session, "auth.login_failed", before)
    assert len(failed) == 5
    for e in failed:
        assert e.entity_id == str(rm.id) and e.actor_user_id is None
        assert e.payload["reason"] == "wrong_password" and "password" not in e.payload
        assert SENTINEL_PASSWORD not in json.dumps(e.payload)
    [locked] = await _events(session, "auth.locked", before)
    assert locked.entity_id == str(rm.id)
    assert locked.payload["scope"] == "email" and locked.payload["failures"] == 5
    assert await _events(session, "auth.login", before) == []
    logs = rendered_logs(caplog)
    assert "auth.login_failed" in logs and str(rm.id) in logs  # the fields are rendered
    assert SENTINEL_PASSWORD not in logs and "rm@demo.local" not in logs.lower()
    assert (await audit.verify_chain(session)).ok

    # Another app (a restart) starts with no counts.
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as c:
        await login(c, "rm@demo.local")


async def test_an_unknown_email_is_audited_without_the_email(
    client: AsyncClient, session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    before = await _last_seq(session)
    typed = "maybe-a-password@nowhere.test"
    r = await client.post("/api/auth/login", json={"email": typed, "password": SENTINEL_PASSWORD})
    assert r.status_code == 401 and r.json()["detail"] == "Wrong email or password"
    [e] = await _events(session, "auth.login_failed", before)
    assert e.entity_id is None and e.payload["reason"] == "unknown_email"
    assert typed not in json.dumps(e.payload) and SENTINEL_PASSWORD not in json.dumps(e.payload)
    assert set(e.payload) == {"reason", "client_ref"}
    logs = rendered_logs(caplog)
    assert "unknown_email" in logs  # the fields are rendered
    assert typed not in logs and SENTINEL_PASSWORD not in logs
    assert (await audit.verify_chain(session)).ok


async def test_an_inactive_user_is_refused_with_the_reason_audited(
    client: AsyncClient, session: AsyncSession
) -> None:
    user = User(
        id=uuid.uuid4(),
        email="gone@demo.local",
        full_name="Former Staff",
        role=Role.RM,
        password_hash=hash_password("pw-for-test"),
        is_active=False,
    )
    session.add(user)
    await session.commit()
    user_id = user.id
    before = await _last_seq(session)
    try:
        r = await client.post(
            "/api/auth/login", json={"email": "gone@demo.local", "password": "pw-for-test"}
        )
        assert r.status_code == 401
        [e] = await _events(session, "auth.login_failed", before)
        assert e.entity_id == str(user_id) and e.payload["reason"] == "inactive"
    finally:
        await session.execute(delete(User).where(User.id == user_id))
        await session.commit()


async def test_the_address_limit_locks_across_emails(
    client: AsyncClient, session: AsyncSession
) -> None:
    before = await _last_seq(session)
    for i in range(20):
        r = await client.post(
            "/api/auth/login", json={"email": f"probe{i}@nowhere.test", "password": "x"}
        )
        assert r.status_code == 401
    r = await client.post("/api/auth/login", json={"email": "rm@demo.local", "password": "x"})
    assert r.status_code == 429
    [locked] = await _events(session, "auth.locked", before)
    assert locked.entity_id is None and locked.payload["scope"] == "ip"


@pytest.fixture
async def unthrottled() -> AsyncIterator[AsyncClient]:
    s = get_settings().model_copy(update={"login_throttle_enabled": False})
    async with AsyncClient(transport=ASGITransport(app=create_app(s)), base_url="http://test") as c:
        yield c


async def test_a_disabled_throttle_never_answers_429(unthrottled: AsyncClient) -> None:
    for _ in range(8):
        r = await unthrottled.post(
            "/api/auth/login", json={"email": "rm@demo.local", "password": "wrong"}
        )
        assert r.status_code == 401
    await login(unthrottled, "rm@demo.local")


async def test_a_burst_of_simultaneous_wrong_passwords_gets_only_the_limit_checked(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check and the reservation happen before the route's first await, so a burst can't
    all pass the check before the first failure is counted: exactly the email limit (5) of
    password checks, one lock, one `auth.locked`."""
    checked = 0
    real_verify = auth.verify_password

    def counting_verify(password: str, hashed: str) -> bool:
        nonlocal checked
        checked += 1
        return real_verify(password, hashed)

    monkeypatch.setattr(auth, "verify_password", counting_verify)
    before = await _last_seq(session)
    wrong = {"email": "rm@demo.local", "password": SENTINEL_PASSWORD}
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as c:
        answers = await asyncio.gather(*(c.post("/api/auth/login", json=wrong) for _ in range(30)))
        codes = sorted(r.status_code for r in answers)
        assert checked == 5
        assert codes == [401] * 5 + [429] * 25
        # The 25 were refused while the 5 were in flight: no lock yet, so a short wait and no
        # "locked" wording.
        for r in (r for r in answers if r.status_code == 429):
            assert r.headers["retry-after"] == str(IN_FLIGHT_RETRY_S)
            assert r.json()["detail"] == auth.IN_PROGRESS
        assert len(await _events(session, "auth.login_failed", before)) == 5
        assert len(await _events(session, "auth.locked", before)) == 1
        r = await c.post("/api/auth/login", json={"email": "rm@demo.local", "password": "demo1234"})
        assert r.status_code == 429


async def test_the_demo_reset_clears_every_lock(client: AsyncClient) -> None:
    for _ in range(5):
        r = await client.post("/api/auth/login", json={"email": "rm@demo.local", "password": "x"})
        assert r.status_code == 401
    locked = await client.post(
        "/api/auth/login", json={"email": "rm@demo.local", "password": "demo1234"}
    )
    assert locked.status_code == 429
    await login(client, "credit@demo.local")
    assert (await client.post("/api/dev/reset")).status_code == 200
    client.cookies.clear()
    await login(client, "rm@demo.local")


@pytest.mark.parametrize(
    ("peer", "real"),
    [("10.1.2.3", True), ("::1", True), ("10.0.0.1, 10.9.9.9", False), ("x", False)],
)
async def test_only_a_real_address_is_the_throttle_key_and_the_audited_ref(
    session: AsyncSession, peer: str, real: bool
) -> None:
    """Defence in depth behind FORWARDED_ALLOW_IPS: a peer value that isn't one IP address (a
    forwarded list, a name) is stored and counted as "unknown", never as typed."""
    before = await _last_seq(session)
    app = create_app()
    transport = ASGITransport(app=app, client=(peer, 1234))
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.post("/api/auth/login", json={"email": "nobody@nowhere.test", "password": "x"})
    assert r.status_code == 401
    [e] = await _events(session, "auth.login_failed", before)
    assert e.payload["client_ref"] == (auth.client_ref(peer) if real else "unknown")
    assert peer.split(",")[0] not in json.dumps(e.payload)
    counted = {k for k in app.state.login_throttle.failures if k.startswith("ip:")}
    assert counted == {f"ip:{address_scope(peer) if real else 'unknown'}"}


def test_the_audited_client_ref_is_a_keyed_hash_of_the_network_never_the_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ref = auth.client_ref("203.0.113.7")
    assert len(ref) == 16 and "203.0.113" not in ref
    assert auth.client_ref("203.0.113.200") == ref  # the same /24 matches
    assert auth.client_ref("::ffff:203.0.113.9") == ref
    assert auth.client_ref("203.0.114.7") != ref
    v6 = auth.client_ref("2001:db8:aa:1::1")
    assert auth.client_ref("2001:db8:aa:ffff::9") == v6  # the same /48
    assert auth.client_ref("2001:db8:ab::1") != v6
    # Keyed: another server secret gives unrelated refs.
    other = get_settings().model_copy(update={"jwt_secret": "another-secret-" + "x" * 32})
    monkeypatch.setattr(auth, "get_settings", lambda: other)
    assert auth.client_ref("203.0.113.7") != ref


@pytest.mark.parametrize(
    ("refused", "detail"),
    [
        (Refused(seconds=IN_FLIGHT_RETRY_S, locked=False), auth.IN_PROGRESS),
        (Refused(seconds=1, locked=True), "Too many failed sign-ins. Try again in 1 second."),
        (Refused(seconds=45, locked=True), "Too many failed sign-ins. Try again in 45 seconds."),
        (Refused(seconds=60, locked=True), "Too many failed sign-ins. Try again in 1 minute."),
        (Refused(seconds=61, locked=True), "Too many failed sign-ins. Try again in 2 minutes."),
    ],
)
def test_the_429_says_what_the_retry_after_says(refused: Refused, detail: str) -> None:
    e = auth._too_many(refused)
    assert e.status_code == 429 and e.detail == detail
    assert e.headers == {"Retry-After": str(refused.seconds)}


@pytest.mark.usefixtures("server_errors_answer_500")
async def test_an_attempt_that_errors_gives_its_reservation_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every reserved attempt is settled, an error too: more errors than the email limit leave
    nothing in flight, and the right password still signs in."""

    def broken(password: str, hashed: str) -> bool:
        raise RuntimeError("hashing backend unavailable")

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        monkeypatch.setattr(auth, "verify_password", broken)
        for _ in range(6):
            r = await c.post("/api/auth/login", json={"email": "rm@demo.local", "password": "x"})
            assert r.status_code == 500
        assert app.state.login_throttle.in_flight == {}
        monkeypatch.undo()
        await login(c, "rm@demo.local")


async def test_a_cancelled_attempt_gives_its_reservation_back(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()
    real_scalar = AsyncSession.scalar

    async def stuck(self: AsyncSession, *args: object, **kwargs: object) -> object:
        started.set()
        await asyncio.Event().wait()  # never set: only a cancellation ends it
        return await real_scalar(self, *args, **kwargs)  # type: ignore[arg-type]

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        monkeypatch.setattr(AsyncSession, "scalar", stuck)
        task = asyncio.create_task(
            c.post("/api/auth/login", json={"email": "rm@demo.local", "password": "x"})
        )
        await started.wait()
        assert app.state.login_throttle.in_flight != {}
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        monkeypatch.undo()
        assert app.state.login_throttle.in_flight == {}
        await login(c, "rm@demo.local")
