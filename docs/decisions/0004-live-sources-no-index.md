# 0004 — Query source systems directly, no search index

**Context.** Agents answer from the wiki, tickets and code. The usual design copies everything
into a vector index. Foo's retention policy has an open question on tools that copy chat or
company data, permissions differ per person, and much of the content is stale.

**Decision.** No index. Connectors query each system's API at question time, as the asker where
the system allows it. Results carry their URL and last-updated date.

**Consequences.** Permissions are the source system's own, checked at the moment of the
question. Nothing is copied, so there is nothing to retain, re-sync or leak. Freshness is exact.
Cost: recall is limited to each system's search, and latency is a few API calls.

**In production.** Add an index only for sources too slow or too weak at search, with
permission filtering at query time and the source's retention applied to the copy.
