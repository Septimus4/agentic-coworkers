# 0006 — Workers hold no chat or source credentials

**Context.** The worker is the process that reads untrusted text (chat, tickets, wiki pages) and
runs a model on it. It is the most likely place for something to go wrong.

**Decision.** The worker holds only the model key and a service secret for the API. It does not
post to chat: it writes replies to an `outbox` table and the surface, which holds the bot
tokens, delivers them. It does not reach source systems except with a per-action token
([0003](0003-per-action-tokens.md)).

**Consequences.** A compromised or confused worker can write text to an outbox and ask for
tokens that policy will refuse. Cost: replies take one more hop (a database poll, well under a
second).

**In production.** The service secret becomes IdP client credentials or workload identity; the
outbox poll becomes `LISTEN/NOTIFY`.
