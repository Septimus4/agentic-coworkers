# 0012 — The integration API acts as a signed-in person and cannot approve

**Context.** Other programs (scripts, CLIs, IDE assistants) should be able to ask Foo's agents.
An API is a second way in, next to chat, and must not become a way around the three rules.

**Decision.** A small versioned API (`/api/v1`: list agents, ask one, read the run) that
accepts only an access token from the IdP issued for this API (`aud`), through a public client
with PKCE or the device flow. The run it starts is an ordinary run with the token's person as
principal and `venue.surface = "api"`: same queue, policy, tokens and audit. The answer is
returned to that person only, so the audience rule has nothing to decide. The API has no
operation that decides an approval; a waiting run says where the person decides.

**Alternatives.** (1) API keys per program: simple for callers, but a key is not a person, so
the agent would read with a service's access, and rule 1 would be lost. (2) Let the API
approve with the person's token: one call less for automation, and exactly the automation of
consent that approvals exist to prevent. (3) An MCP server with IdP sign-in instead of REST:
better for IDE assistants, more to build; it can sit on the same three operations later.

**Consequences.** A program can do through the API what its user could do by asking in a
direct message, and nothing else. Automation that needs a change still needs a person once
per change, or once per 30 days for that person, agent and action. Tokens last five minutes
and there is no refresh handling in the example script.

**In production.** Rate limits per person and per client, a registered client per integrating
tool instead of one shared public client, token exchange so a service can call for a person it
has already signed in, and an MCP surface over the same operations.
