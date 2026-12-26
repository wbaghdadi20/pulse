# 15. Checks resolve the host themselves and connect only to an address they judged

- Status: accepted, amended 2026-12-14, 2026-12-25 and 2026-12-26 (below)
- Date: 2026-11-12 (D8)

## Context

Pulse requests URLs that users give it, from inside its own network. Before D8 a
monitor for `http://postgres:5432/` was accepted, and "check now" told the user
whether the port was open (SECURITY.md, attack 3). On a cloud server the same
trick reaches the metadata address that hands out the server's credentials.

## Options for the rule

1. **Look at the URL text** (reject "localhost", "127.", "10."). `127.1`,
   `0x7f.0.0.1`, `2130706433`, `[::1]` and any public name with an A record of
   `127.0.0.1` all pass.
2. **Resolve the host and test the address** with `is_private`, `is_loopback`,
   `is_link_local`, `is_reserved`, `is_multicast`. Misses `100.64.0.0/10`, where
   `100.100.100.200` is one cloud's metadata service: none of the five is set.
3. **The five, or not `is_global`** (chosen). `is_global` alone would let through
   multicast and the NAT64 form of `127.0.0.1`, which count as global.

## Options for when

1. **When the monitor is created.** DNS can point elsewhere a minute later.
2. **Also before every check.** Still two lookups per check: the one that is
   judged, and the one httpx does to connect. An attacker's DNS server can answer
   them differently (DNS rebinding).
3. **Also connect to the judged address** (chosen): one lookup, and the connection
   goes to its answer.

## Options for redirects

1. **Follow them, judging every hop.** httpx's own `follow_redirects` cannot be
   used, since it resolves and connects by itself. `probe` would need its own
   loop: judge, request, read `Location` (relative, missing, another scheme),
   repeat up to a limit, all under the one `timeout_s` deadline, with a new
   `too_many_redirects` result and a per-monitor switch so a 301 can still be what
   someone monitors. About fifty lines, each of them security-relevant.
2. **Do not follow** (chosen). A 3xx is the check's result.

## Options for our own targets

`flaky` and `shop` are on private addresses, so the rule blocks them.

1. **Allow address ranges** (`172.16.0.0/12`). Also allows `postgres` and `redis`.
2. **Allow hostnames from configuration** (chosen): `PULSE_ALLOWED_PRIVATE_HOSTS`.
3. **Send checks through an egress proxy or a network policy** that only permits
   chosen destinations. The right second layer in production. Not built.

## Decision

- `monitors/ssrf.py`: `safe_address(url)` parses the URL with httpx (the parser
  that will send the request), resolves the host with `socket.getaddrinfo`, and
  raises `BlockedAddress` if any of its addresses is forbidden and the host is not
  allow-listed. It returns the first address.
- `MonitorSerializer.validate_url` calls it on create and edit: 400. A host that
  does not resolve is accepted, as before.
- `checks.probe` calls it on every check. Blocked is a result, `blocked`, recorded
  like any failure; nothing is sent.
- `probe` requests the returned address, with the original name in the `Host`
  header and in the `sni_hostname` extension, so virtual hosts and certificate
  verification behave as if the name had been used.
- The probe client is built with `follow_redirects=False` and `trust_env=False`:
  a proxy variable in the environment would otherwise decide where it connects.
- The allow-list matches whole hostnames, case-insensitively, and is read from the
  environment only.
- `PULSE_WEBHOOK_URL` is not guarded. It is private too, but it comes from
  configuration, not from a user.

## Consequences

- **Redirects:** a monitor of a URL that redirects records the 3xx and is "down"
  unless `expected_status` says otherwise. The owner points it at the final URL.
  Option 1 above is what adding them would take; `safe_address` would be reused
  unchanged, once per hop.
- An allow-listed name is trusted whatever it resolves to. Whoever controls DNS
  for `flaky` inside the network controls where those checks go.
- Since D9 `api`, Pulse itself, is on the list, so that a monitor can watch
  `http://api:8000/ready` (ADR 0018). The list is by host, not by path: any user
  can point a monitor at any path of Pulse's API from inside the network. Such a
  check carries no token, so it gets what an anonymous caller gets from outside,
  and its owner sees a status code, a latency and whether their JSON assertions
  held, never the body itself. Each one costs Pulse a request to itself, bounded
  by the smallest `interval_s`, 10 s.
- `api` also has to be in `DJANGO_ALLOWED_HOSTS`: the check keeps the name in the
  `Host` header, and Django answers 400 to a host it was not told to serve.
- Creating a monitor answers 400 for an internal name and 201 for an unknown one.
  That difference tells a user which internal names exist. Accepted: the
  alternative is to refuse every name that does not resolve yet.
- Only the first address is used. A host with one dead and one live address fails
  where a client that tried both would succeed.
- `getaddrinfo` has no timeout. A slow resolver holds an API worker for as long as
  the system resolver waits; the rate limit bounds how often.
- Scanning *public* addresses through Pulse is still possible. That is what an
  uptime monitor does.
- A monitor that starts resolving to an internal address fails its checks with
  `blocked`, opens an incident and alerts its owner like any outage.
- `tests/conftest.py` replaces the resolver for every test, so the suite gives the
  same answers in Docker, where `postgres` resolves, and outside it.

## Amended 2026-12-14: the guard and the transport live in `core`

Destinations (ADR 0046) send to URLs a customer gives, as checks do, and must not
import `monitors`. The guard moved to `core/ssrf.py` unchanged, except that
`safe_address(url, *, allowed_private_hosts)` takes its allow list from the
caller: checks pass `PULSE_ALLOWED_PRIVATE_HOSTS`, and destinations will pass their
own list, so naming a monitor target never lets an alert go there. Resolving,
judging and connecting are one function, `core.outbound.judged_request`: it
requests the judged address with the name in `Host` and SNI, through
`core.outbound.client()` (ADR 0001). `checks.probe` and the monitor serializer use
them; nothing a check or a validation answers changed. `tests/core/test_outbound.py`
holds the transport's rules, `tests/core/test_imports.py` that both modules import
no Pulse app.

Options: (a) `core/ssrf.py` and `core/outbound.py` (chosen): the address rule,
which a serializer uses without connecting, stays apart from the transport, and
`core` imports no app; (b) one `core/outbound.py`: one file, but it mixes the two;
(c) leave both in `monitors` and let destinations import them: breaks the rule that
`notifications` imports nothing from `monitors`.

When to revisit: as for this ADR, and when a third kind of outbound request needs
something `judged_request` does not give (redirects, for one). The body size cap
is `read_within`'s (ADR 0010, amended 2026-12-14).

## Amended 2026-12-25: internal addresses Python counts as public

The rule let through addresses that are in none of the five properties and for which `is_global` is true:

- `fec0::/10`, IPv6's old site-local range, which a network may still use inside;
- `168.63.129.16`, the address through which Azure's platform answers every virtual machine
  ([Microsoft](https://learn.microsoft.com/en-us/azure/virtual-network/what-is-ip-address-168-63-129-16));
- `161.26.0.0/16` and `166.8.0.0/14`, IBM Cloud's infrastructure services (DNS, time, package mirrors) and service
  endpoints. IBM says they look public and that their traffic "doesn't leave IBM Cloud"
  ([IBM](https://cloud.ibm.com/docs/vpc?topic=vpc-service-endpoints-for-vpc)); the address registries list both under
  its network;
- since 2026-12-26, `199.36.153.4/30`, `199.36.153.8/30`, `2600:2d00:2:1000::/56` and `2600:2d00:2:2000::/56`, the
  addresses of `restricted.googleapis.com` and `private.googleapis.com`. Google says they are "only routable from
  within Google Cloud"
  ([Google](https://docs.cloud.google.com/vpc/docs/configure-private-google-access-hybrid)).

| Option | Gives | Costs |
| --- | --- | --- |
| Leave them to the host's firewall | no code | the guard would depend on a rule nobody has written (_Options for our own targets_, 3) |
| Refuse a cloud's addresses only where Pulse runs on that cloud | a narrower rule | a setting to forget; no customer's site is on them |
| **Refuse them everywhere** (chosen) | nothing to configure | each range named in the code (`PROVIDER_SERVICES`) |

An IPv4-mapped address (`::ffff:168.63.129.16`) is now judged as its IPv4 address, so a rule for one covers both.

Still allowed, because nothing internal answers there: `192.88.99.0/24` (the retired 6to4 relays) and `2001:20::/28`
(ORCHIDv2 identifiers, not routed). Also `34.126.0.0/18` and `2001:4860:8040::/42`, by which Google Cloud's machines
reach some Google APIs directly: Google does not say that they are closed to the internet, as it does of the four
above, and its APIs normally ask for credentials, which Pulse does not send
([Google](https://docs.cloud.google.com/vpc-service-controls/docs/set-up-private-connectivity)). When to revisit:
Google documents those two as internal; another cloud documents a platform address outside the private
ranges; or the egress proxy of option 3 is built, whose own rules then carry the list.

## Amended 2026-12-25: an international name has one spelling

_Decision_ says the lookup and certificate verification behave as if the name had been used. For some names they did
not. httpx encodes a host by IDNA 2008 and gives it back decoded; Python's lookup and TLS then encoded it again by
IDNA 2003, which writes `ß` as `ss`, a final `ς` as `σ`, and drops joiners. A check of `straße.example`, or an alert
to it, went to `strasse.example`, whose certificate was accepted.

The guard now takes the host as httpx sends it (`ssrf.host_of`, from `raw_host`) for the lookup, the allow list and
TLS; the `Host` header already was that. It is ASCII, which Python's codec leaves as it is. Names in the two allow
lists are encoded the same way, so either spelling works in the environment.

| Option | Gives | Costs |
| --- | --- | --- |
| Refuse names the two rules write differently | no change in what is sent | real domains cannot be monitored |
| **Use the encoded name everywhere** (chosen) | the domain the customer named | a monitor of such a name can change its result at the upgrade |

A name that does not decode is still refused as an unreadable URL, though nothing needs it decoded any more. That
includes emoji domains, which IDNA 2008 does not allow. When to revisit: a customer asks to monitor one.
