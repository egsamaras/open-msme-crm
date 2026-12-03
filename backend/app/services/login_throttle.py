"""Failed sign-in throttling, per email and per client address (SPEC 8, LOGIN_* settings).

In memory and per process: with several workers each limit applies per worker, and a restart
clears every count. The documented shape is one worker. Keys (`email:<address>`, `ip:<scope>`)
are never logged. An address is counted by `address_scope`: an IPv4 address on its own, an IPv6
address by its /64 (one client normally holds a whole /64, so counting each address apart would let
it take a fresh count for every few attempts), an IPv4-mapped IPv6 address as its IPv4 address.
Only failures count. A success clears that email's count but not the address's, so one valid
account can't reset an attacker's count.

Concurrency: the route awaits the database between its check and its verdict, so a check alone
would let a burst of simultaneous attempts all through before the first failure is counted.
`begin` therefore reserves the attempt in the same synchronous step as the check: attempts in
flight count against the limits like failures, and one that could reach a limit is refused
(429, a short Retry-After) until the ones ahead of it settle. Every `begin` that returned None
is settled exactly once, by `record_failure`, `record_success` or `release`.

Trade-offs, on purpose:
- A locked email refuses even the right password (checking it would let whoever is guessing
  carry on). So anyone who knows a user's email can keep that user out of password sign-in, an
  approver included, one lockout at a time; one address can do it to about
  `max_per_ip / max_per_email` accounts per window before its own lock stops it. A lower
  LOGIN_LOCKOUT_SECONDS shortens it; only a restart lifts a lock early.
- Behind a proxy that hides client addresses (the Vite dev proxy, or many browsers behind one
  NAT) every client shares one address count. The demo reset (`POST /api/dev/reset`) clears
  every count and lock.
- Memory is bounded by `max_keys` per store. Past it, the failure counts with the fewest
  failures (then the oldest) are dropped first, so a spray of random emails (one failure each)
  can't push out an account's count; the locks closest to expiry are dropped first. Dropping a
  real count or lock early takes more than `max_keys` newer ones within one window: thousands of
  client addresses, a distributed attacker this in-process throttle doesn't claim to stop.
"""

import heapq
import ipaddress
import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

Scope = Literal["email", "ip"]

# Seconds a request refused because attempts ahead of it are still in flight is told to wait.
IN_FLIGHT_RETRY_S = 1
# An IPv6 client is counted by its network of this size: the usual end-site allocation.
IPV6_PREFIX = 64


def address_scope(ip: str) -> str:
    """What one client address counts against: an IPv4 address as is, an IPv4-mapped IPv6
    address (`::ffff:a.b.c.d`) as its IPv4 address, any other IPv6 address as its /64 network.
    A value that is not an address (`"unknown"`) is kept as given."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network(f"{addr}/{IPV6_PREFIX}", strict=False))
    return str(addr)


@dataclass(frozen=True)
class Refused:
    """`begin`'s answer when an attempt may not go ahead: wait `seconds`. `locked` is True for a
    lock on the email or address, False when attempts still in flight could reach a limit (no
    lock: the wait is `IN_FLIGHT_RETRY_S`)."""

    seconds: int
    locked: bool


@dataclass(frozen=True)
class Lock:
    """A lock that started on this failure: audited once, as `auth.locked`."""

    scope: Scope
    failures: int
    seconds: int


class LoginThrottle:
    def __init__(
        self,
        *,
        max_per_email: int,
        max_per_ip: int,
        window_s: int,
        lockout_s: int,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = 10_000,
    ) -> None:
        self.limits: dict[Scope, int] = {"email": max_per_email, "ip": max_per_ip}
        self.window_s = window_s
        self.lockout_s = lockout_s
        self.clock = clock
        self.max_keys = max_keys
        self.failures: dict[str, deque[float]] = {}
        self.locked_until: dict[str, float] = {}
        # Attempts `begin` let through that have not settled yet (bounded by concurrency).
        self.in_flight: dict[str, int] = {}

    @staticmethod
    def _keys(email: str, ip: str) -> list[tuple[Scope, str]]:
        return [
            ("email", f"email:{email.strip().lower()}"),
            ("ip", f"ip:{address_scope(ip)}"),
        ]

    def _prune(self, now: float) -> None:
        """Forget expired locks and failures older than the window; past `max_keys`, drop the
        counts with the fewest failures (then the oldest) and the locks closest to expiry."""
        self.locked_until = {k: t for k, t in self.locked_until.items() if t > now}
        for key in list(self.failures):
            times = self.failures[key]
            while times and times[0] <= now - self.window_s:
                times.popleft()
            if not times:
                del self.failures[key]
        extra = len(self.failures) - self.max_keys
        if extra > 0:
            failures = self.failures
            for key in heapq.nsmallest(
                extra, failures, key=lambda k: (len(failures[k]), failures[k][-1])
            ):
                del failures[key]
        extra = len(self.locked_until) - self.max_keys
        if extra > 0:
            for key in heapq.nsmallest(extra, self.locked_until, key=self.locked_until.__getitem__):
                del self.locked_until[key]

    def _wait(self, email: str, ip: str, now: float) -> int | None:
        left = [
            self.locked_until[k] - now for _, k in self._keys(email, ip) if k in self.locked_until
        ]
        return math.ceil(max(left)) if left else None

    def retry_after(self, email: str, ip: str) -> int | None:
        """Whole seconds left on the longest lock on this email or address, or None."""
        now = self.clock()
        self._prune(now)
        return self._wait(email, ip, now)

    def begin(self, email: str, ip: str) -> Refused | None:
        """Check and reserve one attempt in one step (no await between them). Returns why and
        how long to wait when refused (a lock, or attempts in flight that could reach a limit),
        else None: the attempt is reserved and must be settled once."""
        now = self.clock()
        self._prune(now)
        wait = self._wait(email, ip, now)
        if wait is not None:
            return Refused(seconds=wait, locked=True)
        keys = self._keys(email, ip)
        for scope, key in keys:
            used = len(self.failures.get(key, ())) + self.in_flight.get(key, 0)
            if used >= self.limits[scope]:
                return Refused(seconds=IN_FLIGHT_RETRY_S, locked=False)
        for _, key in keys:
            self.in_flight[key] = self.in_flight.get(key, 0) + 1
        return None

    def _settle(self, email: str, ip: str) -> None:
        for _, key in self._keys(email, ip):
            n = self.in_flight.get(key, 0) - 1
            if n > 0:
                self.in_flight[key] = n
            else:
                self.in_flight.pop(key, None)

    def release(self, email: str, ip: str) -> None:
        """Settle a reserved attempt that ended without a verdict (an error)."""
        self._settle(email, ip)

    def record_failure(self, email: str, ip: str) -> list[Lock]:
        """Count a failed sign-in, settling its reservation. Returns the locks it started, each
        one once: a key already locked isn't counted again, so a lock never restarts."""
        self._settle(email, ip)
        now = self.clock()
        self._prune(now)
        locks = []
        for scope, key in self._keys(email, ip):
            if key in self.locked_until:
                continue
            times = self.failures.setdefault(key, deque())
            times.append(now)
            if len(times) >= self.limits[scope]:
                self.locked_until[key] = now + self.lockout_s
                locks.append(Lock(scope=scope, failures=len(times), seconds=self.lockout_s))
                del self.failures[key]
        return locks

    def record_success(self, email: str, ip: str) -> None:
        """A sign-in that passed, settling its reservation: the email's count starts over."""
        self._settle(email, ip)
        now = self.clock()
        self._prune(now)
        self.failures.pop(self._keys(email, ip)[0][1], None)

    def clear(self) -> None:
        """Forget every count, lock and reservation (the demo reset)."""
        self.failures.clear()
        self.locked_until.clear()
        self.in_flight.clear()
