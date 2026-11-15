# 0019 — Queries are built with SQLAlchemy Core; schema.sql still creates the tables

**Context.** Every module wrote its own SQL as strings: about 130 statements in 19 modules, and
as many again in tests and scripts. Parts of a query were shared by pasting text into
f-strings: the audience rule (`RESTRICTED_RUN`) appeared in five queries, and ruff's
`S608` had to be silenced at each place. A typo in a column name surfaced only when that
query ran, and nothing said which tables and columns the code expected.

**Decision.** Every query is built with SQLAlchemy Core from table descriptions in
`store/tables.py`. Rows still come back as plain dicts (`fetch_one`, `fetch_all` in
`store/db.py`), so code that reads them did not change.

- *Core, not the ORM.* Transactions stay visible: `async with pool.begin()` is where a state
  change and its audit event commit together. The ORM's unit of work decides for itself when
  writes happen, and an identity map adds nothing to a service that reads, decides and
  writes in one short transaction.
- *What the platform depends on is still expressible.* The claim keeps `FOR UPDATE SKIP
  LOCKED` (decision 0001), the outbox `FOR UPDATE OF … SKIP LOCKED`, the checks report
  `DISTINCT ON`, approvals `ON CONFLICT … DO UPDATE`, and advisory locks are calls to
  `func.pg_advisory_xact_lock`. The audience rule is one function, `audience.restricted(r)`,
  used by every query that decides who may see an answer.
- *Same driver.* psycopg 3 underneath (`postgresql+psycopg`). The engine's pool replaces
  `psycopg_pool`; the surface's bot locks keep one connection of their own, outside it.
- *schema.sql stays the source of the schema.* It holds what a table description cannot:
  idempotent `ALTER … IF NOT EXISTS` migrations, a `DO` block, partial and expression
  indexes, and the `cosine` function. `tests/test_tables.py` compares `tables.py` with the
  live database, so the two cannot drift apart unnoticed.

SQL text remains in three places only: `schema.sql`; bootstrap's writes to BookStack's own
database, which is Foo's and not described here; and two DDL statements in the test fixture
(`CREATE DATABASE`, `TRUNCATE`), which have no query-builder form.

**Alternatives.** (1) Keep SQL text and move every query into per-table functions under
`store/`: no new dependency, but shared pieces of a query would still be pasted strings.
(2) The full ORM, or SQLModel on top of it: see above. (3) A lighter ORM: Peewee has no
async support; Tortoise and Piccolo replace the driver and cannot express `DISTINCT ON` or
`SKIP LOCKED … OF` as directly.

**Consequences.** One large dependency (SQLAlchemy 2.1, with greenlet for its async layer).
Queries are longer to read than the SQL they replaced, and the SQL that reaches Postgres is
generated: to see it, compile the statement (`str(stmt.compile(dialect=postgresql.dialect()))`).
Building statements costs about 6 ms of worker CPU per run, measured against the image before
the change ([BENCHMARK.md](../BENCHMARK.md)): 4 to 12% of throughput with no model time,
nothing measurable with one.

**In production.** Alembic migrations generated against `tables.py`, replacing the
idempotent `ALTER`s in `schema.sql`; then the table descriptions become the source of the
schema and the drift test is no longer needed.
