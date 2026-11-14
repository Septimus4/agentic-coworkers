# 0003 — One delegation token per action

**Context.** An agent acts for a person on systems that hold other people's data. If the worker
held a credential for those systems, policy would be a promise the worker makes, and a bug or
injected text could break it.

**Decision.** The worker holds nothing. For each action it asks the token service, which decides
by policy and then issues a JWT (ES256, 120 s) shaped after RFC 8693: `sub` the person, `act`
the agent (nested for delegation), `aud` one connector, `scope` one action, `args_sha256` the
exact arguments. Connectors verify all of it, as OAuth resource servers in the sense of the MCP
authorization spec.

**Consequences.** Enforcement is cryptographic. A token cannot be replayed on another connector,
action or payload; an approved payload cannot be swapped. Suspending an agent or revoking a
grant takes effect at the next action. Cost: one extra call per action and a signing key to
protect.

**Limits, stated.** The last hop still uses an admin credential with `Sudo` / `Switch-User`,
held by the connector. We run our own token service because in chat there is no user token to
exchange, only Mattermost's word for who posted.

**In production.** Chat behind the corporate IdP, then IdP-issued delegation (token exchange
with `act`, or the MCP enterprise-managed authorization extension); per-user tokens accepted by
the systems themselves; key rotation; workload identity between services.
