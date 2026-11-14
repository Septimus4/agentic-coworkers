# 0005 — OpenAI-compatible chat API behind our own interface

**Context.** The platform must not depend on one model provider.

**Decision.** The loop imports one interface, `Model.turn(messages, tools)`. The first adapter
speaks the OpenAI chat completions format, which OpenAI, Anthropic's compatibility endpoint,
Mistral, vLLM and Ollama all accept, so a provider is a base URL, a key and a model name. A
scripted adapter drives tests and benchmarks with no network.

**Consequences.** Switching provider is configuration. Cost: provider-native features (prompt
caching controls, reasoning settings) are out of reach through this format.

**Found during the spike.** OpenAI's `gpt-6*` models refuse function tools on chat completions
and require the Responses API; `gpt-5.5` works. A Responses adapter fits behind the same
interface and is not built.

**In production.** A model gateway in front (keys, budgets, fallback), and native adapters where
cost or quality need them.
