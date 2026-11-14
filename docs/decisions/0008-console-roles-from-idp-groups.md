# 0008 — Console roles come from IdP groups; console rules are plain code

**Context.** People need different rights in the console: change an agent, approve a version,
grant access to a source, read the audit log. Two questions: where roles live, and what
evaluates them. Agent actions are already decided by Cedar.

**Decision.** The platform stores no roles. A person's teams, and whether they are an auditor
or a platform admin, are the IdP groups in the ID token read at sign-in and kept in a
server-side session for at most 8 hours. The rules themselves are about a dozen pure functions
in `console/access.py`, each tested, checked when a page is rendered and again by the handler
that makes the change. Two of them are also database constraints: nobody approves their own
agent version or their own access request.

**Alternatives.** (1) A roles table in the platform: a second directory to keep in step with
HR, and the usual source of stale access. (2) The same Cedar engine for people: one policy
store for everything, at the cost of modelling people, teams and records as Cedar entities for
rules that today fit on one page.

**Consequences.** Joiners, movers and leavers are handled by the IdP alone. A change of group
takes effect at the next sign-in, 8 hours later at worst; there is no back-channel logout yet.
Console rules cannot be changed without a deploy.

**In production.** Add back-channel logout or shorter sessions for sensitive roles, real audit
and admin groups (two team groups stand in for auditors here), and move the console rules into
the policy store once source owners need to tailor them.
