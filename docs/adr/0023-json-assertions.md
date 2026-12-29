# 23. A deep health check is judged by the keys asked for, not by its status code

- Status: accepted; amended 2026-12-14 (a body over 1 MiB fails, ADR 0010) and 2026-12-26 (2,048 bytes in all)
- Date: 2026-11-09 (D5), recorded 2026-11-15

## Context

`shop` has two health endpoints. `/health` only proves the process answers.
`/ht/` (django-health-check) tests every dependency it knows of, here the
database, the cache and Redis, and answers 500 as soon as one of them fails.

Neither status code is the answer an operator wants. `/health` stays 200 while
`shop-redis` is stopped. `/ht/` goes 500 for any component, including ones
whose failure is not an outage for the people using the service, and the list
grows whenever the service's team adds a check. Whether a service is "down" is
a decision about which dependencies matter, and that decision belongs to the
monitor's owner, not to the status code.

## Options

1. **Trust the status code** (`expected_status: 200` on `/ht/`). Nothing to
   build. One unimportant component marks the whole service down, and the check
   cannot say which one failed.
2. **Match the body against a regular expression.** Works on any format. Easy to
   write one that matches too much, and matching user-supplied patterns against
   a body the target controls is a way to make a worker spin.
3. **A query language over the JSON** (JSONPath, JMESPath). Handles nested
   bodies and comparisons. A dependency and a language to validate, for bodies
   that are flat here.
4. **Named keys with the value each must have** (chosen).
5. **Ask the service for a narrower endpoint.** The cleanest result, and not
   available: the point of `shop` is a service someone else operates.

## Decision

A monitor has an optional `assertions` object, `{"<key>": "<expected value>"}`.
When it is set, `checks.probe` sends `Accept: application/json`, ignores the
status code, and the check passes only if the body is a JSON object in which
every listed key has exactly its expected value. Anything else, including a
body that is not JSON, is `assertion_failed`. Keys that are not listed are not
looked at. Without `assertions` a check is judged by `expected_status` as
before.

The serializer accepts a non-empty flat object of at most 20 string values.

## Consequences

- Stopping `shop-redis` fails the deep monitor while the shallow one stays
  green: the Checkpoint 1 demo. A component nobody listed can fail without
  opening an incident.
- The owner chooses what "down" means, per monitor, and can change it with a
  `PATCH`.
- The monitor is tied to the target's key names. django-health-check builds
  them from its configuration (`Redis(db=0, host='shop-redis', port=6379)`), so
  renaming a host there fails the monitor. It fails closed: a missing key is a
  failed check, never a silent pass.
- A check says that an assertion failed, not which one. The body is not stored.
- Flat keys and string equality only. A nested body or "at least 2 replicas"
  cannot be expressed; option 3 is the next step if a target needs it.
- A 500 with the asserted keys at `OK` is a passing check. That is the intent,
  and it is also how an outage the assertions did not anticipate goes unnoticed:
  a component that turns out to matter has to be added to the list by hand.

## Amended 2026-12-14: a body over 1 MiB fails ([ADR 0010](0010-check-deadline.md))

A check reads at most 1 MiB of a body, decompressed. A body longer than that fails
its assertions, `assertion_failed`, whatever its first MiB holds: it fails closed,
as a missing key does. ADR 0010's amendment of the same day has the options. JSON
nested deeper than Python's parser can follow (about 10,000 levels) fails the same
way: before, `json.loads` raised `RecursionError`, the check raised, and no check
was recorded.

When to revisit: as ADR 0010's amendment says.

## Amended 2026-12-26: 2,048 bytes in all

20 keys were the only limit: a key or a value could be as long as the request, 2.5 MB. A monitor's assertions are
written in every answer that shows it, and before and after in the audit entry of each change, so one member could make
a list no client reads in time, or fill the audit log with entries of megabytes.

**`assertions` take at most 2,048 bytes**, all keys and values together, counted as the API answers them: compact JSON in
UTF-8, where a quote takes 2 bytes, and a control character or U+2028 takes 6. A NUL character or half of a surrogate
pair, which Postgres cannot store, is a 400 too: it was a 500.

2,048 is what 20 real ones need, with some room. The longest key found is 41 characters
(`Redis(db=0, host='shop-redis', port=6379)`, this ADR's own), the longest value 36, an id in the example of the
[health check draft](https://datatracker.ietf.org/doc/html/draft-inadarei-api-health-check-06#section-5); the top-level
strings, all an assertion can compare, in the examples of
[django-health-check](https://codingjoe.dev/django-health-check/usage/) and
[Spring Boot](https://docs.spring.io/spring-boot/api/rest/actuator/health.html) are shorter. 20 of both take 1,661 bytes.

| Option | Gives | Costs |
| --- | --- | --- |
| **One limit on the whole, in bytes** (chosen) | the size of an answer and of an audit entry follows from it; one long value stays possible | a client counts bytes, not characters |
| A limit on each key and each value | easy to say in the schema | 20 times the limit, times 4 or 6 bytes a character: to bound the whole as well, each would be too short for real keys |
| Both | | two rules to explain, and the second adds nothing |
| A `CHECK` constraint as well | holds for every writer | each claim of a stored monitor that is longer would fail, and it would stop being checked; the serializer is the only writer |

What it bounds: a page of 100 monitors is 1.67 MB at worst (each URL is 2,048 characters, which an answer can write in 6
bytes each), which the shipped proxy is sized to take whole ([ADR 0053](0053-deployment-artefact.md), "Slow clients").
Every other text of a request that Pulse stores already had a limit.

> Since 2026-12-28 no proxy is shipped ([ADR 0053](0053-deployment-artefact.md), D6 as amended): whatever
> stands in front of Pulse must take an answer of that size whole.

**Monitors stored with more** keep them: they are read and checked as before, and any other field can be changed. Only a
`PATCH` that sends `assertions` again must fit. This narrows the public API, as ADR 0041 allows before 1.0 with a
marked commit and an upgrade note.

When to revisit: someone needs a value longer than this to tell that a service is healthy, or option 3's nested bodies.
