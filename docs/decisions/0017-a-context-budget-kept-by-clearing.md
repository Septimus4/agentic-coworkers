# 0017 — A context budget per model call, kept by clearing old results

**Context.** A run's conversation grows with every result it reads, and every model call
sends all of it again. A model's answers get less precise as the conversation grows, well
before its window is full: on a window of a million tokens the useful part is closer to half,
and for a question in chat it is far smaller. Cost and latency grow with it too. Runs here
are short (a median of 2,300 input tokens over the whole run in the recorded runs, 13,600 at
most), but that was a habit of the seeded agents, not a rule.

**Decision.** Every model call has a budget, `RUN_CONTEXT_TOKENS` (16,000 by default), far
below any window on purpose. Before each call the loop makes the conversation fit:

- Older results are cleared, oldest first. A cleared result loses its long text and keeps
  every field of 160 characters or less: ids, titles, links, dates, the audience mark. The
  agent can still cite it and can read it again.
- Clearing is a pure function of the conversation. No model is asked for a summary.
- It happens in batches (down to three quarters of the budget), so the start of the
  conversation stays the same for several calls and a provider's prompt cache keeps working.
- Sizes are estimated from characters and corrected by the token count the provider reported
  for the previous call.

The rest is kept small where it enters: connectors return excerpts and capped pages, a thread
gives its last 12 messages of at most 1,000 characters each, the directory is eight lines
([decision 0016](0016-a-searched-directory-and-a-question-back.md)), a consulted agent's
reading stays in its own run, and nothing is carried from one run to the next.

**Alternatives.** (1) Ask the model to summarise the conversation when it is long: keeps more
meaning, costs a call, and puts text derived from source systems into the conversation in the
model's own voice, which is how untrusted data becomes instructions; it also loses the links
and dates an answer must cite. (2) Drop the oldest messages: breaks the pairing of calls and
results, and the agent forgets what it already read and reads it again blindly. (3) Rely on
the window: works until one agent has a wide grant and a curious question. (4) A vector store
per run: a new service for conversations of a dozen steps.

**Consequences.** A model call has a known upper size: the budget plus at most one result
(and the answers of consulted agents, which are short and never cleared). A
run that reads a lot loses the text of what it read first and may read it again, which costs
steps (the step limit bounds that). The record is not affected: results are kept in full in
the action ledger, and who may hear an answer is decided from the ledger, never from the
conversation. The estimate is rough; the budget is a target that is corrected each call, not
a hard limit in tokens.

**In production.** A budget a team can lower for its agent; a token budget per run and per
team (this limits one call, not the sum); a tokenizer per provider instead of an estimate;
excerpts chosen by the connector for the question, not the start of the page.
