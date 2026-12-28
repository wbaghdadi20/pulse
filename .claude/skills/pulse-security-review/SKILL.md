---
name: pulse-security-review
description: Independent security review of a Pulse change at one exact commit, separate from code review - every threat area of SECURITY.md checked or marked not applicable, the attacker's paths (anonymous, another organization's member, a member in no team, a worker message), what each answer reveals and the order of errors, with the tests that hold each property. Use when a diff touches tenancy, roles or object access, authentication or sessions, outbound requests, secrets, Redis or Celery, migrations, dependencies, compose, CI or backups, or when review-delta says DELTA+SECURITY ("security review", "can another organization see this", "does this leak"). Not for design, style or ordinary bugs (pulse-review).
metadata:
  sources: [SECURITY.md, docs/adr/0015-ssrf-guard.md, docs/adr/0026-schema-per-tenant.md, docs/adr/0030-sessions.md, docs/adr/0036-visibility-inside-an-organization.md, docs/adr/0040-invites-without-email.md, orgs/policy.py, orgs/middleware.py, orgs/worker.py, accounts/tokens.py, core/ssrf.py, core/outbound.py, monitors/clients.py, core/exception_handler.py, core/logs.py, core/mail.py, tests/orgs/test_every_route.py, tests/orgs/test_response_contract.py, apikeys/authentication.py, orgs/throttling.py, .gitleaks.toml]
  verified-at: f5cd26535af94633da1f29b2d7b8abb033a26f76
---

# Pulse security review

A security review of one change at one commit, kept apart from the code review. You never change the code you
review. `pulse-review` holds what both share: its rules (read the code yourself, one commit, never commit or post),
the finding classes and evidence (`../pulse-review/references/classification.md`) and the review file
(`../pulse-review/references/review-format.md`).

## Rules

1. **Every area gets a line.** For each area of `references/threat-map.md`, write "checked", with what you read and
   tried, or "not applicable", with why. An area skipped silently is an area nobody reviewed.
2. **Follow the attacker's path**, not the diff's order, as four callers: anonymous; a member of another organization
   (globex against acme); the weakest role that reaches the code (a member in no team); an API key (another organization's, and a team or `member` key of this
   one). Then the worker reading a message from Redis.
3. **Check what each answer reveals**, as well as what it allows: statuses, bodies, headers, timing, order
   (`references/disclosure-order.md`).
4. **A vulnerability needs a concrete path**: who, from where, what they gain. Anything weaker is a plausible but
   unverified risk, with the test that would settle it.
5. **Never print or copy a secret.** The file, the line and the key name only; the same for tokens, env values and
   dumps.
6. **The sensitive paths are one list**, `../pulse-review/scripts/sensitive-paths.txt`. A new file that belongs on it
   is a finding (an architectural concern).

## Writing it

`<skills>/pulse-review/scripts/new-review --task <task> --kind security --sha <sha> --base <base> --pr "#N (topic)" \
--verdict "<approve|changes needed|should not proceed|blocked>" --body - <<'EOF'`, the body with its "Threat areas" section, then `EOF`. A delta: `--kind security-delta
--supersedes <earlier file>`.

## Verdict

As in `pulse-review`, plus **blocked** when a vulnerability exposes live data, or when the fix needs a product
decision: what a role may see, or what a 403 may confirm.

## References

| File | Read when |
|---|---|
| `references/threat-map.md` | Reviewing: which areas the diff touches, and for each the property, its tests and what to look for |
| `references/disclosure-order.md` | Any change to an answer under `/t/<slug>/`, an error or its order, or a lookup by email or slug |
