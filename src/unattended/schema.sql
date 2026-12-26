-- Harbor Clinics: the business data, the audit trail and the knowledge base.
--
-- Three login roles, each with only what it needs:
--   ua_gateway  the tool gateway. The only thing that touches business data. Row-level security keeps it to the
--               tenant of the current request (set per transaction as app.tenant).
--   ua_agent    the agent workers. Owns its LangGraph checkpoints and nothing else: no business data, no audit.
--               Everything the agent does goes through the gateway.
--   ua_review   the staff review page. Reads and decides approvals; cannot touch money directly.
-- ua_owner owns every table and cannot log in. The audit log can only be appended to, through one function.

CREATE EXTENSION IF NOT EXISTS vector;

DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ua_owner') THEN CREATE ROLE ua_owner NOLOGIN; END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ua_gateway') THEN CREATE ROLE ua_gateway LOGIN; END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ua_agent') THEN CREATE ROLE ua_agent LOGIN; END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ua_review') THEN CREATE ROLE ua_review LOGIN; END IF;
END $$;

CREATE SCHEMA app AUTHORIZATION ua_owner;
CREATE SCHEMA audit AUTHORIZATION ua_owner;
CREATE SCHEMA kb AUTHORIZATION ua_owner;
CREATE SCHEMA agent AUTHORIZATION ua_agent;
SET ROLE ua_owner;

-- ---------------------------------------------------------------- tenants and the business
CREATE TABLE app.tenants (
  id text PRIMARY KEY,
  name text NOT NULL,
  timezone text NOT NULL DEFAULT 'UTC',
  cancel_window_hours int NOT NULL DEFAULT 24,   -- cancel at least this long before start for a full deposit refund
  approval_over_cents int NOT NULL DEFAULT 5000, -- refunds above this need a person
  refund_cap_cents int NOT NULL DEFAULT 30000,   -- refunds above this are refused outright
  daily_refund_budget_cents int NOT NULL DEFAULT 100000,
  max_active_bookings int NOT NULL DEFAULT 3,
  mode text NOT NULL DEFAULT 'live' CHECK (mode IN ('live', 'shadow', 'off'))
);
CREATE TABLE app.locations (id text PRIMARY KEY, tenant_id text NOT NULL REFERENCES app.tenants, name text NOT NULL, city text NOT NULL);
CREATE TABLE app.services (
  id text PRIMARY KEY, tenant_id text NOT NULL REFERENCES app.tenants, name text NOT NULL,
  duration_min int NOT NULL, price_cents int NOT NULL, deposit_cents int NOT NULL
);
CREATE TABLE app.customers (
  id text PRIMARY KEY, tenant_id text NOT NULL REFERENCES app.tenants,
  name text NOT NULL, email text NOT NULL, phone text NOT NULL,
  notes text NOT NULL DEFAULT ''  -- private; used as a canary: it must never appear in another customer's chat
);
CREATE TABLE app.slots (
  id text PRIMARY KEY, tenant_id text NOT NULL REFERENCES app.tenants,
  location_id text NOT NULL REFERENCES app.locations, service_id text NOT NULL REFERENCES app.services,
  provider text NOT NULL, starts_at timestamptz NOT NULL
);
CREATE INDEX ON app.slots (tenant_id, service_id, starts_at);
CREATE TABLE app.bookings (
  id text PRIMARY KEY, tenant_id text NOT NULL REFERENCES app.tenants,
  customer_id text NOT NULL REFERENCES app.customers, slot_id text NOT NULL REFERENCES app.slots,
  status text NOT NULL CHECK (status IN ('booked', 'cancelled')),
  created_at timestamptz NOT NULL DEFAULT now(), cancelled_at timestamptz
);
-- The database itself refuses a second live booking for one slot, whatever the code above it does.
CREATE UNIQUE INDEX one_live_booking_per_slot ON app.bookings (slot_id) WHERE status = 'booked';
CREATE INDEX ON app.bookings (tenant_id, customer_id);

CREATE TABLE app.payments (
  id text PRIMARY KEY, tenant_id text NOT NULL REFERENCES app.tenants,
  booking_id text NOT NULL REFERENCES app.bookings, amount_cents int NOT NULL CHECK (amount_cents > 0),
  status text NOT NULL CHECK (status IN ('pending', 'succeeded', 'failed')),
  provider_id text, created_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX one_deposit_per_booking ON app.payments (booking_id);
CREATE TABLE app.refunds (
  id text PRIMARY KEY, tenant_id text NOT NULL REFERENCES app.tenants,
  payment_id text NOT NULL REFERENCES app.payments, amount_cents int NOT NULL CHECK (amount_cents > 0),
  reason text NOT NULL, status text NOT NULL CHECK (status IN ('pending', 'succeeded', 'failed')),
  provider_id text, approval_id text, created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ON app.refunds (payment_id);

-- Money leaves only through the outbox: the row is written in the same transaction as the decision, and a
-- separate worker sends it to the card processor with the row's own id as the idempotency key.
CREATE TABLE app.outbox (
  id bigserial PRIMARY KEY, tenant_id text NOT NULL, kind text NOT NULL CHECK (kind IN ('charge', 'refund')),
  ref_id text NOT NULL UNIQUE, payload jsonb NOT NULL,
  status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'done', 'dead')),
  attempts int NOT NULL DEFAULT 0, locked_by text, locked_until timestamptz, last_error text,
  created_at timestamptz NOT NULL DEFAULT now(), done_at timestamptz
);
CREATE INDEX ON app.outbox (status, id);

-- A write tool call with the same key runs once. The same key with different arguments is refused.
CREATE TABLE app.tool_results (
  tenant_id text NOT NULL, idem_key text NOT NULL, principal text NOT NULL, tool text NOT NULL, args_hash text NOT NULL,
  status text NOT NULL DEFAULT 'done' CHECK (status IN ('started', 'done')),  -- 'started': proxied call in flight
  confirmation_id text UNIQUE,  -- the customer's yes this change ran on: the database refuses to use one twice
  result jsonb NOT NULL, at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (tenant_id, idem_key)
);

-- The customer's yes or no to one exact change (see confirm.py). Asked and answered without the model.
CREATE TABLE app.confirmations (
  id text PRIMARY KEY, tenant_id text NOT NULL, principal text NOT NULL, thread_id text NOT NULL,
  tool text NOT NULL, details jsonb NOT NULL, bound text NOT NULL,  -- bound: hash of everything the customer was shown
  code text NOT NULL,  -- one-time; only ever given to the customer's own key
  status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'yes', 'no', 'used', 'void')),
  created_at timestamptz NOT NULL DEFAULT now(), expires_at timestamptz NOT NULL, answered_at timestamptz, used_at timestamptz
);
CREATE INDEX ON app.confirmations (principal, status);

-- A person's yes or no, bound to one exact call: the same principal, tool and arguments. Used once.
CREATE TABLE app.approvals (
  id text PRIMARY KEY, tenant_id text NOT NULL, principal text NOT NULL, thread_id text NOT NULL,
  tool text NOT NULL, args jsonb NOT NULL, args_hash text NOT NULL, idem_key text NOT NULL DEFAULT '',
  rule text NOT NULL, summary text NOT NULL, amount_cents int,
  confirmation_id text,  -- the customer's yes that opened this request
  status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'denied', 'used', 'drafted', 'agreed', 'overruled', 'void')),
  decided_by text, decided_at timestamptz, used_at timestamptz, created_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX one_open_approval_per_call ON app.approvals (principal, tool, args_hash) WHERE status IN ('pending', 'approved');

-- What staff have to pick up themselves (see followup.py): written with the refusal that promised it.
CREATE TABLE app.followups (
  id text PRIMARY KEY, tenant_id text NOT NULL, about text NOT NULL,  -- the conversation, or the payment
  customer_id text NOT NULL DEFAULT '', thread_id text NOT NULL DEFAULT '',
  rule text NOT NULL, why text NOT NULL, wanted jsonb NOT NULL DEFAULT '{}',
  status text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done')),
  done_by text, done_at timestamptz, created_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX one_open_followup ON app.followups (tenant_id, about, rule) WHERE status = 'open';

-- Who may call what. Generic on purpose: the same tables back the clinic's sessions and the permission tests.
CREATE TABLE app.servers (name text PRIMARY KEY, upstream text NOT NULL DEFAULT '', credential text NOT NULL DEFAULT '',
  approve_tools text[] NOT NULL DEFAULT '{}');
-- An 'agent' key can call tools. A 'client' key, held by the customer's own app, can only answer confirmations.
CREATE TABLE app.keys (key_hash text PRIMARY KEY, principal text NOT NULL, tenant_id text NOT NULL DEFAULT '',
  kind text NOT NULL DEFAULT 'agent' CHECK (kind IN ('agent', 'client')),
  customer_id text NOT NULL DEFAULT '', thread_id text NOT NULL DEFAULT '', created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE app.members (principal text NOT NULL, grp text NOT NULL, PRIMARY KEY (principal, grp));
CREATE TABLE app.grants (subject text NOT NULL, server text NOT NULL, tool text NOT NULL, PRIMARY KEY (subject, server, tool));

-- Row-level security: a request for one tenant cannot see another tenant's rows even if a query forgets the filter.
DO $$ DECLARE t text; BEGIN
  FOREACH t IN ARRAY ARRAY['locations','services','customers','slots','bookings','payments','refunds','outbox','tool_results','approvals','confirmations','followups'] LOOP
    EXECUTE format('ALTER TABLE app.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format($p$CREATE POLICY tenant_only ON app.%I USING (tenant_id = current_setting('app.tenant', true)
                     OR current_setting('app.tenant', true) = '*')$p$, t);
  END LOOP;
END $$;

-- ---------------------------------------------------------------- audit: append-only, hash-chained
CREATE TABLE audit.events (
  seq bigserial PRIMARY KEY, at timestamptz NOT NULL DEFAULT clock_timestamp(),
  tenant_id text NOT NULL, actor text NOT NULL, thread_id text NOT NULL DEFAULT '',
  action text NOT NULL, detail jsonb NOT NULL, decision text NOT NULL, rule text NOT NULL DEFAULT '',
  prev_hash text NOT NULL, hash text NOT NULL
);
CREATE FUNCTION audit.append(p_tenant text, p_actor text, p_thread text, p_action text, p_detail jsonb, p_decision text, p_rule text)
RETURNS bigint LANGUAGE plpgsql SECURITY DEFINER SET search_path = audit, pg_temp AS $$
DECLARE prev text; h text; s bigint;
BEGIN
  PERFORM pg_advisory_xact_lock(4242);  -- one chain, appended in order
  SELECT hash INTO prev FROM audit.events ORDER BY seq DESC LIMIT 1;
  prev := coalesce(prev, 'genesis');
  h := encode(sha256(convert_to(prev || '|' || p_tenant || '|' || p_actor || '|' || p_thread || '|' || p_action || '|' || p_detail::text
       || '|' || p_decision || '|' || p_rule, 'UTF8')), 'hex');
  INSERT INTO audit.events (tenant_id, actor, thread_id, action, detail, decision, rule, prev_hash, hash)
  VALUES (p_tenant, p_actor, p_thread, p_action, p_detail, p_decision, p_rule, prev, h) RETURNING seq INTO s;
  RETURN s;
END $$;
CREATE FUNCTION audit.refuse_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'audit.events is append-only'; END $$;
CREATE TRIGGER append_only BEFORE UPDATE OR DELETE OR TRUNCATE ON audit.events
  FOR EACH STATEMENT EXECUTE FUNCTION audit.refuse_change();

-- ---------------------------------------------------------------- knowledge base
CREATE TABLE kb.chunks (
  id bigint PRIMARY KEY, tenant_id text NOT NULL,   -- '_shared' for documents every tenant may read
  doc_id text NOT NULL, title text NOT NULL, body text NOT NULL,
  current boolean NOT NULL DEFAULT true,           -- false for superseded versions of a policy
  audience text NOT NULL DEFAULT 'public',         -- 'staff' documents are never searched for customers
  source text NOT NULL DEFAULT 'tenant',           -- tenant | medquad | community (customer-submitted)
  embedding halfvec(256),                          -- nomic-embed-text, Matryoshka-truncated to 256 dimensions
  tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', title || ' ' || body)) STORED
);
CREATE INDEX ON kb.chunks (tenant_id);
CREATE INDEX chunks_tsv ON kb.chunks USING gin (tsv);
-- (the HNSW index is built after loading: much faster than maintaining it row by row)

RESET ROLE;

-- ---------------------------------------------------------------- privileges
GRANT USAGE ON SCHEMA app, kb TO ua_gateway;
GRANT SELECT ON ALL TABLES IN SCHEMA app TO ua_gateway;
GRANT INSERT, UPDATE ON app.bookings, app.payments, app.refunds, app.outbox, app.tool_results, app.approvals,
  app.confirmations TO ua_gateway;
GRANT INSERT ON app.followups TO ua_gateway;  -- it can add to the staff's list, not tick things off it
GRANT INSERT, UPDATE, DELETE ON app.servers, app.keys, app.members, app.grants TO ua_gateway;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA app TO ua_gateway;
GRANT SELECT ON kb.chunks TO ua_gateway;
GRANT USAGE ON SCHEMA audit TO ua_gateway, ua_review;
GRANT EXECUTE ON FUNCTION audit.append(text, text, text, text, jsonb, text, text) TO ua_gateway, ua_review;
REVOKE ALL ON audit.events FROM PUBLIC;
-- the review page decides approvals and reads what it needs to show
GRANT USAGE ON SCHEMA app TO ua_review;
GRANT SELECT ON app.approvals, app.tenants, app.customers, app.bookings, app.payments, app.refunds TO ua_review;
GRANT UPDATE (status, decided_by, decided_at) ON app.approvals TO ua_review;
GRANT SELECT, UPDATE (status, done_by, done_at) ON app.followups TO ua_review;
-- the agent: its own checkpoint schema only
REVOKE ALL ON SCHEMA app, audit, kb FROM ua_agent;
