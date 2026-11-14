# 0016 — The mesh at scale: the directory is searched, and a question back is an answer

**Context.** [Decision 0011](0011-mesh-as-runs-for-the-same-person.md) left two gaps that
matter with hundreds of teams. The directory was a list of the first 25 agents in a tool's
description: beyond that an agent could not be reached, and every model call of every run
carried the whole list. And a consulted agent could not ask for a fact it lacked, so it either
guessed or sent the person away.

**Decision.**

- *The directory is retrieved, not listed.* An agent is shown the eight live agents that fit
  the question best (Postgres full-text search over name, description, channel and skills, any
  word matching). When there are more, it also gets `agents.find(query)`, an action like any
  other: policy decides it, the audit log records it, the token service answers it from the
  registry. The directory holds nothing that the console does not show every employee.
- *A question back is an answer of another kind.* A consulted agent that lacks one fact only
  the asker has replies `QUESTION: …`. That ends its run. The asking agent gets the question
  where it would have got the answer, with the same audience mark, and either answers it by
  consulting again (a new consultation, under the same cap of four per request) or puts it to
  the person, whose reply in the thread starts a new run that sees the thread.

**Alternatives.** (1) Embeddings for the directory: finds synonyms, and needs an embedding
model, an index and a way to keep both current; words are enough for names and one-line
descriptions, and the model chooses the words when it searches. (2) Only the search tool, no
list: one more model call for every question the front door handles. (3) Keep the consulted
run parked while it waits for the answer to its question, then resume it: it would not read
its sources twice, but a parked run needs a way to end when nobody answers, a new state and a
new cap. (4) Let the consulted agent ask the person directly: two agents talking to one
person in one thread, and a consulted agent posting to chat, which it never does.

**Consequences.** The cost of the directory in each model call is fixed (eight lines) however
many agents exist. Matching by words misses synonyms ("remote access" does not find "VPN"
unless the description says so); the search tool lets the model try other words, and a good
one-line description becomes part of running an agent. After a question back, the consulted
agent starts again and reads its sources a second time: more tokens, no state. A question
that reaches the person costs them one reply.

**Later.** [Decision 0018](0018-agents-found-by-words-and-meaning.md) adds search by
meaning, reversing alternative (1): words alone missed too much.

**In production.** A stored search column with an index once there are thousands of agents;
embeddings if word search proves too literal; per-team opt-out of being consulted.
