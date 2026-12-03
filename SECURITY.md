# Security policy

## Supported versions

| Version | Supported |
|---|---|
| `main` | Yes |
| The latest release | Yes |
| Older releases | No |

## Reporting a vulnerability

Please report it privately, not in a public issue or pull request. Use GitHub's private
vulnerability reporting: open the repository's **Security** tab and press
**Report a vulnerability**, or go straight to
<https://github.com/egsamaras/open-msme-crm/security/advisories/new>.

If that button or link is not available, open a public issue titled "Security contact request"
that says only that you have a report, with no details of the problem. The maintainer then opens
a draft security advisory, which only you and the maintainers can see, and invites you to it.

Include what you found, how to reproduce it and the version or commit. A short proof of concept
helps. Please use only the synthetic demo data, never real customer data.

## What to expect

- We acknowledge the report as soon as we can.
- This is a volunteer project, so fixes are best effort. We will keep you told how it is going.
- Once a fix is released, we publish an advisory and credit you if you wish.
- There is no bug bounty.

## Scope

In scope: the code in this repository, the Docker images built from it and its CI workflows.

Not a vulnerability, by design:

- **The one-command demo signs anyone in without a password.** It runs with
  `ENVIRONMENT=development`, the development JWT secret and plain HTTP, and its ports are bound to
  127.0.0.1. The released api image starts in production mode instead, needs your own
  `JWT_SECRET` and creates no demo users.
- **The demo users share one password.** They exist only for the demo.
- **Mock model output.** The mock provider answers from fixed rules. It is not evidence of how a
  real model behaves (see [`docs/real-models.md`](docs/real-models.md)).

## Known limits

This is a reference implementation, not a hardened deployment
([SPEC section 9](SPEC.md#9-non-goals)):

- The sign-in limits are kept in memory in each worker process. With several workers each limit is
  higher, and a restart clears them ([SPEC 8.1](SPEC.md#81-operations)).
- A locked email refuses even the right password, so anyone who knows a user's email can keep
  that user (an approver included) out of password sign-in, one lockout at a time. One address
  can do this to about `LOGIN_MAX_FAILURES_PER_IP / LOGIN_MAX_FAILURES_PER_EMAIL` accounts per
  window. A shorter `LOGIN_LOCKOUT_SECONDS` shortens it; only a restart (or the demo's reset) lifts
  a lock early.
- A burst of simultaneous attempts is refused with a short 429 rather than checked past the
  limit. The failure counts are bounded in memory; pushing an account's count out needs a
  distributed attacker.
- The client address comes from `X-Forwarded-For` only when the direct peer is in
  `FORWARDED_ALLOW_IPS` (the image defaults to itself). Behind a proxy, set it to the proxy's
  address and make the proxy overwrite the header, never append to it; otherwise a client can
  pick the address the limits count. Behind a proxy that hides client addresses (NAT, the Vite
  dev proxy) every client shares one address count. An IPv6 client is counted per /64, so one
  host cannot spread its attempts across the addresses of its own network.
- The audit trail cannot forget a row, so sign-in failures and locks record `client_ref`, a keyed
  hash (HMAC with `JWT_SECRET`) of the client's /24 or /48 network, never the address itself.
  Changing `JWT_SECRET` unlinks earlier refs.
- There is no SSO, no multi-factor sign-in, no WAF and no distributed rate limiting.
- All data is synthetic. Do not load real customer data, and do not send real data to an outside
  model.
