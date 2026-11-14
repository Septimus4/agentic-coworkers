# 0002 — Cedar policies, three outcomes from two questions

**Context.** Every action must be allowed, need a human, or be forbidden. The platform sets
limits no team can lift; teams choose within them. Foo's draft AI policy asks for exactly this
("an owner and an approval path").

**Decision.** Policies are written in Cedar and evaluated in-process (`cedarpy`) behind an
interface shaped like the OpenID AuthZEN Authorization API. Cedar's `forbid` overrides `permit`,
so platform `forbid` rules are ceilings and team `permit` rules are choices. "Needs a human" is
a condition on `context.approved`. The engine evaluates twice (without and with approval) and
maps the pair to allow, ask or deny. Missing context defaults to the denying value.

**Consequences.** Ceilings hold by construction and are checked by property-based tests.
Decisions name the policies that determined them, which is what the audit log stores. Cost: a
second evaluation per non-allowed action (microseconds), and Cedar reports policies by position,
so the engine maps positions back to `@id` annotations.

**Rejected.** A hand-written rules table (no standard, no tooling). OPA (more widely deployed,
but a sidecar and Rego, and no built-in forbid-overrides).

**In production.** The same policies behind a remote decision service; policy changes through
review with schema validation in CI.
