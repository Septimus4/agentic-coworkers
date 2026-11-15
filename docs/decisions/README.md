# Decisions

One short record per decision that shaped the design: the context, what was chosen, what it
costs, and what would change in production. Add a record when a choice is made; do not rewrite
old ones, supersede them.

| # | Decision |
|---|---|
| [0001](0001-postgres-as-queue.md) | Postgres is the queue |
| [0002](0002-cedar-three-sets.md) | Cedar policies, three outcomes from two questions |
| [0003](0003-per-action-tokens.md) | One delegation token per action |
| [0004](0004-live-sources-no-index.md) | Query source systems directly, no search index |
| [0005](0005-openai-compatible-model-api.md) | OpenAI-compatible chat API behind our own interface |
| [0006](0006-credential-free-worker.md) | Workers hold no chat or source credentials |
| [0007](0007-own-agent-loop.md) | Our own agent loop instead of a framework |
| [0008](0008-console-roles-from-idp-groups.md) | Console roles come from IdP groups; console rules are plain code |
| [0009](0009-drafts-act-only-in-the-sandbox.md) | A draft agent can act, but only in the console sandbox |
| [0010](0010-strict-audience-rule.md) | A strict audience rule, with sharing left to the asker |
| [0011](0011-mesh-as-runs-for-the-same-person.md) | The mesh: a consulted agent is a run of its own, for the same person, read-only |
| [0012](0012-integration-api-as-the-person.md) | The integration API acts as a signed-in person and cannot approve |
| [0013](0013-documentation-site-served-with-the-console.md) | The documentation is a site built from `docs/`, served with the console |
| [0014](0014-team-choices-as-policies-under-platform-ceilings.md) | A team's choices for its agent are policies, under the platform's ceilings |
| [0015](0015-checks-on-the-record-as-a-publishing-gate.md) | An agent's checks assert on the record, change nothing, and gate publishing |
| [0016](0016-a-searched-directory-and-a-question-back.md) | The mesh at scale: the directory is searched, and a question back is an answer |
| [0017](0017-a-context-budget-kept-by-clearing.md) | A context budget per model call, kept by clearing old results |
| [0018](0018-agents-found-by-words-and-meaning.md) | Agents are found by words and by meaning, in the Postgres we already run |
| [0019](0019-queries-built-with-sqlalchemy-core.md) | Queries are built with SQLAlchemy Core; schema.sql still creates the tables |
| [0020](0020-per-agent-cap-only-while-others-wait.md) | The per-agent cap applies only while other agents have runs waiting |
