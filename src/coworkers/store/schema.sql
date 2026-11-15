-- Coworkers platform schema. Idempotent: safe to apply on every start.

CREATE TABLE IF NOT EXISTS agents (
    id           text PRIMARY KEY,                -- also the bot username, e.g. "eng-oncall"
    home_channel text NOT NULL,                   -- the owning team's channel
    sponsor      text NOT NULL,                   -- a named person; agents are never ownerless
    status       text NOT NULL DEFAULT 'draft'
                 CHECK (status IN ('draft', 'published', 'suspended', 'retired')),
    bot_user_id  text UNIQUE,
    published_version int,
    created_at   timestamptz NOT NULL DEFAULT now(),
    last_used_at timestamptz
);

CREATE TABLE IF NOT EXISTS agent_versions (
    agent_id   text NOT NULL REFERENCES agents(id),
    version    int  NOT NULL,
    manifest   jsonb NOT NULL,                    -- immutable once written
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (agent_id, version)
);

CREATE TABLE IF NOT EXISTS bot_credentials (
    agent_id   text PRIMARY KEY REFERENCES agents(id),
    token_enc  bytea NOT NULL,                    -- encrypted; never leaves the surface process
    rotated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS sources (
    id        text PRIMARY KEY,                   -- "wiki", "tickets", "code"
    owner     text NOT NULL,                      -- team that approves access
    manifest  jsonb NOT NULL,
    healthy   boolean,
    checked_at timestamptz
);

CREATE TABLE IF NOT EXISTS grants (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    agent_id    text NOT NULL REFERENCES agents(id),
    source_id   text NOT NULL REFERENCES sources(id),
    action      text,                             -- NULL: access to the source; set: standing approval
    scope       jsonb NOT NULL DEFAULT '{}',
    requested_by text NOT NULL,
    approved_by text,
    expires_at  timestamptz,
    revoked_at  timestamptz,
    created_at  timestamptz NOT NULL DEFAULT now(),
    CHECK (approved_by IS NULL OR approved_by <> requested_by)   -- separation of duties
);
CREATE INDEX IF NOT EXISTS grants_lookup ON grants (agent_id, source_id);

-- A run is both the unit of work and the queue entry: enqueueing is one INSERT in the
-- same transaction as the event that caused it, so no outbox is needed.
CREATE TABLE IF NOT EXISTS runs (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    agent_id      text NOT NULL REFERENCES agents(id),
    agent_version int  NOT NULL,
    event_key     text NOT NULL UNIQUE,           -- surface event id: at-least-once in, exactly-once run
    principal     text NOT NULL,                  -- who asked (IdP subject)
    actor_chain   text[] NOT NULL DEFAULT '{}',   -- agents that delegated to this run
    venue         jsonb NOT NULL,                 -- surface, channel, thread
    input         jsonb NOT NULL,                 -- text | skill + params | event
    state         text NOT NULL DEFAULT 'queued'
                  CHECK (state IN ('queued', 'running', 'waiting_approval', 'waiting_agent',
                                   'done', 'failed')),
    attempts      int  NOT NULL DEFAULT 0,
    locked_by     text,
    locked_until  timestamptz,
    trace_context jsonb NOT NULL DEFAULT '{}',
    usage         jsonb NOT NULL DEFAULT '{}',
    error         text,
    created_at    timestamptz NOT NULL DEFAULT now(),
    finished_at   timestamptz
);
CREATE INDEX IF NOT EXISTS runs_claimable ON runs (created_at) WHERE state IN ('queued', 'running');

CREATE TABLE IF NOT EXISTS run_steps (
    run_id     uuid NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    seq        int  NOT NULL,
    message    jsonb NOT NULL,                    -- conversation state; lets a run resume anywhere
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, seq)
);

CREATE TABLE IF NOT EXISTS approvals (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id      uuid NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    call_id     text NOT NULL,
    action      text NOT NULL,
    arguments   jsonb NOT NULL,                   -- the exact payload shown to the approver
    args_sha256 text NOT NULL,
    approver    text NOT NULL,                    -- who may decide: a user or a role
    decided_by  text,
    decision    text CHECK (decision IN ('approved', 'denied')),
    decided_at  timestamptz,
    created_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (run_id, call_id)
);

-- Action ledger: makes tool execution idempotent across retries of a run.
CREATE TABLE IF NOT EXISTS actions (
    run_id      uuid NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    call_id     text NOT NULL,
    action      text NOT NULL,
    decision_id uuid NOT NULL,
    result      jsonb,
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, call_id)
);

-- Append-only and hash-chained: each row commits to the one before it.
CREATE TABLE IF NOT EXISTS audit_events (
    seq        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at         timestamptz NOT NULL DEFAULT now(),
    kind       text NOT NULL,                     -- decision, token.issued, action.executed, ...
    principal  text,
    agent_id   text,
    run_id     uuid,
    detail     jsonb NOT NULL,                    -- references and hashes, not content
    prev_hash  text NOT NULL,
    hash       text NOT NULL
);

-- Messages for a surface to deliver. Workers write here and hold no chat credentials.
CREATE TABLE IF NOT EXISTS outbox (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id       uuid NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    kind         text NOT NULL CHECK (kind IN ('reply', 'approval', 'refusal')),
    payload      jsonb NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    delivered_at timestamptz
);
CREATE INDEX IF NOT EXISTS outbox_pending ON outbox (id) WHERE delivered_at IS NULL;
-- Set when a delivery failed: try again after this time.
ALTER TABLE outbox ADD COLUMN IF NOT EXISTS retry_at timestamptz;

-- Set when the approval card has been posted, so a resumed run does not post it twice.
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS posted_at timestamptz;

-- Console sessions live on the server; the cookie holds only a random id (stored hashed).
-- Roles are the IdP groups read at sign-in, so the session lifetime bounds how stale they get.
CREATE TABLE IF NOT EXISTS console_sessions (
    id_hash    text PRIMARY KEY,
    username   text NOT NULL,
    name       text NOT NULL,
    groups     jsonb NOT NULL,
    id_token   text NOT NULL,                     -- only to sign out at the IdP
    csrf       text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL
);

-- An agent version is published only after a second team member approves it.
ALTER TABLE agent_versions ADD COLUMN IF NOT EXISTS approved_by text
    CHECK (approved_by IS NULL OR approved_by <> created_by);
ALTER TABLE agent_versions ADD COLUMN IF NOT EXISTS approved_at timestamptz;

-- Why access was asked for, shown to the source owner who decides.
ALTER TABLE grants ADD COLUMN IF NOT EXISTS note text;
ALTER TABLE grants ADD COLUMN IF NOT EXISTS decided_at timestamptz;

-- Which version's chat identity and channels are in place, and why not if they are not.
ALTER TABLE agents ADD COLUMN IF NOT EXISTS provisioned_version int;
ALTER TABLE agents ADD COLUMN IF NOT EXISTS provision_error text;

-- When a worker first took the run: queue wait is started_at - created_at.
ALTER TABLE runs ADD COLUMN IF NOT EXISTS started_at timestamptz;

-- A run that consulted another agent waits for it in 'waiting_agent', holding no worker.
DO $$ BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint WHERE conname = 'runs_state_check'
      AND pg_get_constraintdef(oid) LIKE '%waiting_agent%'
  ) THEN
    ALTER TABLE runs DROP CONSTRAINT IF EXISTS runs_state_check;
    ALTER TABLE runs ADD CONSTRAINT runs_state_check CHECK (state IN
      ('queued', 'running', 'waiting_approval', 'waiting_agent', 'done', 'failed'));
  END IF;
END $$;
-- The runs of one request, across agents.
CREATE INDEX IF NOT EXISTS runs_parent ON runs ((venue->>'parent_run'));

-- For the queries that run on every claim, every console page and every intake.
CREATE INDEX IF NOT EXISTS runs_running ON runs (agent_id) WHERE state = 'running';
CREATE INDEX IF NOT EXISTS runs_by_person ON runs (principal, created_at DESC);
CREATE INDEX IF NOT EXISTS runs_by_agent ON runs (agent_id, created_at DESC);
CREATE INDEX IF NOT EXISTS audit_by_run ON audit_events (run_id);
CREATE INDEX IF NOT EXISTS outbox_by_run ON outbox (run_id);
CREATE INDEX IF NOT EXISTS approvals_waiting ON approvals (approver) WHERE decision IS NULL;

-- Found missing with a year of history (15 million runs, docs/BENCHMARK.md): without them
-- each of these queries reads the whole table. Consultations in one request, counted on every
-- agents.ask; the check runs of a version, on every agent page; the newest runs, for the
-- console's run list.
CREATE INDEX IF NOT EXISTS runs_root ON runs ((venue->>'root_run'));
CREATE INDEX IF NOT EXISTS runs_checks ON runs (agent_id, agent_version) WHERE venue ? 'check';
CREATE INDEX IF NOT EXISTS runs_recent ON runs (created_at DESC);

-- The directory's search index: one vector per live agent, so that agents can be found by
-- meaning. Derived from the published version by whichever worker searches first, and safe
-- to empty: it is rebuilt on the next search. Plain arrays and an exact comparison: at
-- hundreds of agents that takes milliseconds. Beyond tens of thousands, pgvector.
CREATE TABLE IF NOT EXISTS agent_index (
    agent_id  text PRIMARY KEY REFERENCES agents(id),
    version   int  NOT NULL,                      -- the published version it was made from
    model     text NOT NULL,                      -- the embedding model: vectors of another are not compared
    embedding real[] NOT NULL
);

CREATE OR REPLACE FUNCTION cosine(a real[], b real[]) RETURNS float8
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT sum(x * y) / NULLIF(sqrt(sum(x * x)) * sqrt(sum(y * y)), 0)
    FROM unnest(a, b) AS t(x, y)
$$;
