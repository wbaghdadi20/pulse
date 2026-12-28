# 71. Some addresses are refused whatever an allow list names

- Status: accepted, built 2026-12-26
- Builds on: [ADR 0015](0015-ssrf-guard.md) (the guard; its allow lists), [ADR 0046](0046-destinations.md)
  (destinations' own list)

## Context

An operator can let checks and alerts reach a private host by naming it in `PULSE_ALLOWED_PRIVATE_HOSTS` or
`PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS`. Until now a named host was called whatever it resolved to: this machine, a
cloud's metadata service, Pulse's own Postgres. So whoever controls that name's DNS decided what Pulse calls, and a
mistake in the list opened more than one service. The lists are meant for services on a private network, and nothing
else needs them.

## What a list can open

| Option | Gives | Costs |
| --- | --- | --- |
| Everything but a list of refused addresses | the widest use | an address missing from that list is open |
| **Only the private ranges, less the clouds' own services in them** (chosen) | an address nobody thought of stays refused | an internal service on another special range cannot be checked |

- **A list opens** `10.0.0.0/8`, `172.16.0.0/12` and `192.168.0.0/16`
  ([RFC 1918](https://www.rfc-editor.org/rfc/rfc1918)), `100.64.0.0/10`
  ([RFC 6598](https://www.rfc-editor.org/rfc/rfc6598)) and `fc00::/7`
  ([RFC 4193](https://www.rfc-editor.org/rfc/rfc4193)): `GRANTABLE` in `core/ssrf.py`.
- **Except, in those ranges,** the addresses clouds document as their own (`PLATFORM`):

  | Refused | Because the cloud documents |
  | --- | --- |
  | `100.100.100.200`; `100.100.2.136` and `100.100.2.138` | Alibaba Cloud's [metadata](https://www.alibabacloud.com/help/en/ecs/user-guide/view-instance-metadata); its [DNS](https://www.alibabacloud.com/help/en/ecs/how-do-i-customize-the-dns-settings-of-a-linux-instance) |
  | `fd00:ec2::/64` | AWS's [metadata](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/configuring-instance-metadata-service.html) (`::254`), [DNS](https://docs.aws.amazon.com/vpc/latest/userguide/AmazonDNS-concepts.html) (`::253`) and [time](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/configure-ec2-ntp.html) (`::123`) |
  | `fd20:ce::/64` | Google Cloud's [metadata](https://docs.cloud.google.com/compute/docs/metadata/querying-metadata) and [DNS](https://docs.cloud.google.com/compute/docs/internal-dns) (`::254`) |
  | `fd00:c1::/64` | Oracle Cloud's [metadata](https://docs.oracle.com/en-us/iaas/Content/Compute/Tasks/gettingmetadata.htm) and [DNS](https://docs.oracle.com/en-us/iaas/Content/Network/Concepts/dns.htm) (`::a9fe:a9fe`) |
  | `fd00:42::/64` | Scaleway's [metadata](https://docs.cloud-init.io/en/latest/reference/datasources/scaleway.html) (`::42`) |

  The clouds document single addresses; refusing the whole `/64` is an assumption, made because AWS has put three
  services in one. RFC 4193 has networks pick their prefix at random, so a customer's own is not expected there. To
  check: a customer whose private service is refused in one of them.
- **Nothing opens** any other address the guard refuses: loopback, link-local, multicast, reserved, the clouds'
  services on public addresses (ADR 0015), and every form that carries an IPv4 address through a translator (NAT64,
  6to4). An IPv4-mapped address (`::ffff:10.0.0.5`) is the IPv4 one, so it is judged as that.
- Every address of the name is judged: one that nothing opens refuses the host, whatever the others are.

Public targets are judged as before, but for one: a host Pulse itself is configured to reach its Postgres or Redis by
(below).

## Pulse's own Postgres and Redis

They are on a private network, so the ranges alone would let a list open them.

- **By name**: the hosts of `POSTGRES_HOST`, `PULSE_REDIS_URL` and `CELERY_BROKER_URL` are refused before any lookup
  (`core/own_services.py`), on a public address too and with both lists empty. A public site served under the very name
  of Pulse's database can no longer be checked: it needs another name.
- **By address**: a listed name that resolves to one of their addresses is refused, on any port. Theirs are looked up by
  the names exactly as configured: a final dot decides whether a resolver tries its search domains. Another service on the
  same machine can no longer be checked: it needs an address of its own.

| When their addresses are looked up | Gives | Costs |
| --- | --- | --- |
| When a process starts | no lookup per check | a database that moves is open until every process restarts |
| Every few minutes | few lookups | open for that long after a move; a timer, and a number to defend |
| **When a list is about to open an address** (chosen) | never out of date | two lookups for each check of a listed private host |

If one of them does not resolve at that moment, nothing is sent, since the address might be theirs: the check fails
with `dns`, and an alert is tried again. A monitor being saved is kept, as one whose own host does not resolve is, and
each check judges it; a destination is refused, as one whose own host does not resolve is. During a request, the lookups
of one host share the 2 seconds, the half second without a place and the time ADR 0015 (amended 2026-12-26) gives one.

## What it costs

| Check of | Adds | 100 monitors checked every minute |
| --- | --- | --- |
| A public target | no lookup; 9 µs (16.7 µs instead of 7.6 µs to judge a host, Python 3.14) | 4.3 million checks a month: 39 s of CPU; 8 minutes a year |
| A listed private host | two lookups, one for each distinct host. Docker's resolver: median 0.28 ms, 95% within 0.35 ms (300 tries) | 8.6 million lookups a month, 105 million a year, answered on the machine |

Nothing is stored, cached or timed.

## Known limits

- A cloud's service with no fixed address in its documentation is not recognised: AWS's
  [DNS server](https://docs.aws.amazon.com/vpc/latest/userguide/subnet-sizing.html) also answers at each network's first
  address plus two, and Alibaba Cloud names its time servers without their addresses.
- Postgres or Redis on a public address is refused by name only: another name for that address is a public target like
  any other. Its firewall and password guard it.
- Postgres or Redis reached at another of its addresses (a port published on the host, a name whose answers rotate) is
  not recognised.
- A network that translates IPv4 under an IPv6 prefix of its own cannot be recognised.
- For all of these but the public address, the second layer is a rule on the network Pulse runs in (ADR 0015, _Options
  for our own targets_, 3).
- The two lists are still shared by every organization, and nothing tells the operator beforehand that a listed name
  is on an address no list opens: its checks are `blocked`.

## When to revisit

- A cloud documents an address of its own inside the private ranges: add it to `PLATFORM`.
- An organization has a service on a range no list opens, or in one of the `/64`s.
- Pulse uses a hosted database on a public address.
- Private hosts are allowed for each organization instead of for all: the same addresses stay refused.
