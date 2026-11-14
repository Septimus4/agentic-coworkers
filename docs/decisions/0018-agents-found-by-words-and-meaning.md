# 0018 — Agents are found by words and by meaning, in the Postgres we already run

**Context.** [Decision 0016](0016-a-searched-directory-and-a-question-back.md) made the
directory searchable by words. People do not ask in the words a team used to describe its
agent: "I cannot reach internal sites remotely" shares no word with "VPN access, laptops and
accounts", and the right agent was not found.

**Decision.** The directory is ranked two ways and the rankings are merged.

- *By words*: Postgres full-text search, as before. Exact names and ids must keep working
  ("billing", "eng-oncall"), and this needs no model.
- *By meaning*: each live agent has one vector, made from its name, its one-line purpose,
  its skills and the questions its team tests it with. The question is embedded and compared
  by cosine.
- *Merged by reciprocal rank*: each ranking gives an agent `1 / (60 + position)`, added up.
  An agent found both ways comes first. No scores to calibrate against each other.
- *In the platform database*: a table of `real[]` and an SQL function. Exact comparison of
  every live agent takes 16 ms for 334 agents of 256 dimensions on a laptop.
- *The index keeps itself*: the first search after an agent is published or changed embeds
  it, in the same provider call as the question. No publish hook, no extra process, and the
  model key stays in the worker. The table can be emptied at any time.
- *Never required*: with the stand-in model, with no embedding model set, or when the
  provider does not answer, the directory is ranked by words alone. With eight agents or
  fewer the whole directory is shown and nothing is embedded.

**Alternatives.** (1) OpenSearch: built for this, and a new service of a gigabyte to run,
secure and keep in step, for a few hundred one-line descriptions. (2) pgvector: the same
design with an index for approximate search. It needs another database image, and on a
volume created by the Alpine image a rebuild of the text indexes; at this size exact search
is as fast and exact. The move is one column type and one operator. (3) Meaning only: loses
exact matches on names, and finds nothing when the provider is down. (4) Let a model pick
from the whole list: the list in every call is what 0016 removed. (5) A search index over
the sources themselves (wiki, tickets, code): the platform would hold a copy of content and
would have to mirror each system's permissions, which is the opposite of acting as the asker
in the system that owns the data. Sources keep their own search.

**Consequences.** A question's text goes to the provider's embedding endpoint when the
directory has more than eight agents: one call of about 0.2 s per model run, the same
provider that then receives the question as chat. Search by meaning always returns the
closest eight, relevant or not; the model reads their descriptions and may say none fits.
Quality now depends on a second model, and the vectors of one model are never compared with
those of another: changing `EMBEDDING_MODEL` re-embeds on the next search.

**In production.** pgvector with an index if the directory passes tens of thousands of
entries; the same search behind the console's directory page; measuring search quality with
a set of real questions per agent, which the checks already provide the start of.
