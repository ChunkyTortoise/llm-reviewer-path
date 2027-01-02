-- Approval-bound writes enforced by Postgres. Applying this file twice, or over an earlier
-- version, is safe and keeps existing rows. Apply it in one transaction (`psql -1`).
--
-- Four group roles matter, and none of them can log in:
--   reviewer_intake    may record what a user asked for, and nothing else
--   reviewer_agent     may read a contact, propose a change and execute an approved one
--   reviewer_approver  may list and review proposals, then approve, reject or withdraw
--   reviewer_owner     owns the schema, so the functions run with its rights and no more
-- The first three have no privilege on any table. The functions they call are SECURITY
-- DEFINER, and identity comes from session_user, the role that logged in, which SQL cannot change
-- without a superuser. There is no approval token: an approval is a row that only the
-- approver's login can cause to exist, so the model has nothing to leak or forge.
--
-- A refusal is a returned status, never RAISE: an exception would roll back its own
-- audit row. (A caller that opens its own transaction and rolls it back still removes
-- the audit rows of that transaction, along with any write it made.)

-- Whoever applies this has more rights than anyone below, so it must not run a function or
-- operator that another login left in a schema like `public`. This stays set for the session.
SET search_path = pg_catalog, pg_temp;

DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'reviewer_agent') THEN
        CREATE ROLE reviewer_agent NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'reviewer_approver') THEN
        CREATE ROLE reviewer_approver NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'reviewer_intake') THEN
        CREATE ROLE reviewer_intake NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'reviewer_owner') THEN
        CREATE ROLE reviewer_owner NOLOGIN;
    ELSIF EXISTS (
        SELECT FROM pg_roles AS r WHERE r.rolname = 'reviewer_owner' AND (
            r.rolcanlogin OR r.rolsuper OR r.rolcreaterole OR r.rolcreatedb
            OR r.rolreplication OR r.rolbypassrls
            OR EXISTS (SELECT FROM pg_auth_members WHERE member = r.oid)
        )
    ) THEN
        RAISE EXCEPTION 'reviewer_owner already exists with a login or other rights';
    END IF;
    -- Giving objects to a role takes membership in it, unless you are a superuser.
    IF NOT (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) THEN
        GRANT reviewer_owner TO CURRENT_USER;
    END IF;
END
$$;

CREATE SCHEMA IF NOT EXISTS reviewer;

CREATE TABLE IF NOT EXISTS reviewer.contacts (
    name    text PRIMARY KEY,
    fields  jsonb NOT NULL CHECK (jsonb_typeof(fields) = 'object'),
    version bigint NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS reviewer.proposals (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    contact      text NOT NULL REFERENCES reviewer.contacts (name),
    patch        jsonb NOT NULL,
    base_version bigint NOT NULL,
    proposed_by  text NOT NULL,
    proposed_at  timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- What a user asked for, in their own words. The agent may be under someone else's control, so
-- it can cite a row by id but never write one: text it supplied itself would prove nothing.
CREATE TABLE IF NOT EXISTS reviewer.requests (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    body        text NOT NULL,
    recorded_by text NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- Empty for a proposal that cites no request, which includes every one made before this column.
ALTER TABLE reviewer.proposals
    ADD COLUMN IF NOT EXISTS request_id uuid REFERENCES reviewer.requests (id);

CREATE TABLE IF NOT EXISTS reviewer.approvals (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    proposal_id uuid NOT NULL REFERENCES reviewer.proposals (id),
    digest      text NOT NULL,
    approved_by text NOT NULL,
    expires_at  timestamptz NOT NULL
);

-- The primary key is what makes a second apply impossible, whatever the caller does.
CREATE TABLE IF NOT EXISTS reviewer.executions (
    proposal_id uuid PRIMARY KEY REFERENCES reviewer.proposals (id),
    executed_by text NOT NULL,
    executed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- What an approver said other than yes. A rejection is final for its proposal. A withdrawal
-- cancels the approvals that existed when it was made, up to covers_approval, so a later
-- approval still counts.
CREATE TABLE IF NOT EXISTS reviewer.decisions (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    proposal_id     uuid NOT NULL REFERENCES reviewer.proposals (id),
    kind            text NOT NULL CHECK (kind IN ('rejected', 'withdrawn')),
    covers_approval bigint,
    reason          text,
    decided_by      text NOT NULL,
    decided_at      timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- How many open proposals one login may have at a time: `limits` for a login with a limit of its
-- own, and the one row of `settings` for every other. Only the owner can write to either table.
-- propose() only reads them, so no transaction that an agent leaves open can lock out the owner.
CREATE TABLE IF NOT EXISTS reviewer.settings (
    one_row  boolean PRIMARY KEY DEFAULT true CHECK (one_row),
    max_open integer NOT NULL DEFAULT 50 CHECK (max_open >= 1)
);
INSERT INTO reviewer.settings DEFAULT VALUES ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS reviewer.limits (
    login    text PRIMARY KEY,
    max_open integer NOT NULL CHECK (max_open >= 1)
);

-- One row for each login that has proposed, only there to be locked. propose() locks the
-- caller's row, which no other login can do, so calls from one login are counted one at a time.
CREATE TABLE IF NOT EXISTS reviewer.proposers (
    login text PRIMARY KEY
);

-- pending() looks both up for every proposal, however many an agent has made.
CREATE INDEX IF NOT EXISTS approvals_proposal ON reviewer.approvals (proposal_id, id);
CREATE INDEX IF NOT EXISTS decisions_proposal ON reviewer.decisions (proposal_id);

CREATE TABLE IF NOT EXISTS reviewer.audit (
    seq         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at          timestamptz NOT NULL DEFAULT clock_timestamp(),
    actor       text NOT NULL,
    kind        text NOT NULL,
    proposal_id uuid,
    target      text,
    patch       jsonb
);

CREATE OR REPLACE FUNCTION reviewer.refuse_rewrite() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
END
$$;

CREATE OR REPLACE TRIGGER audit_append_only
    BEFORE UPDATE OR DELETE OR TRUNCATE ON reviewer.audit
    FOR EACH STATEMENT EXECUTE FUNCTION reviewer.refuse_rewrite();
CREATE OR REPLACE TRIGGER requests_append_only
    BEFORE UPDATE OR DELETE OR TRUNCATE ON reviewer.requests
    FOR EACH STATEMENT EXECUTE FUNCTION reviewer.refuse_rewrite();
CREATE OR REPLACE TRIGGER proposals_append_only
    BEFORE UPDATE OR DELETE OR TRUNCATE ON reviewer.proposals
    FOR EACH STATEMENT EXECUTE FUNCTION reviewer.refuse_rewrite();
CREATE OR REPLACE TRIGGER approvals_append_only
    BEFORE UPDATE OR DELETE OR TRUNCATE ON reviewer.approvals
    FOR EACH STATEMENT EXECUTE FUNCTION reviewer.refuse_rewrite();
CREATE OR REPLACE TRIGGER decisions_append_only
    BEFORE UPDATE OR DELETE OR TRUNCATE ON reviewer.decisions
    FOR EACH STATEMENT EXECUTE FUNCTION reviewer.refuse_rewrite();
CREATE OR REPLACE TRIGGER executions_append_only
    BEFORE UPDATE OR DELETE OR TRUNCATE ON reviewer.executions
    FOR EACH STATEMENT EXECUTE FUNCTION reviewer.refuse_rewrite();

-- Every edit moves the version, including one made outside execute(), so an approval
-- cannot outlive the values its approver saw.
CREATE OR REPLACE FUNCTION reviewer.bump_version() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    NEW.version := OLD.version + 1;
    RETURN NEW;
END
$$;

CREATE OR REPLACE TRIGGER contacts_version
    BEFORE UPDATE ON reviewer.contacts
    FOR EACH ROW EXECUTE FUNCTION reviewer.bump_version();

CREATE OR REPLACE FUNCTION reviewer.record(
    p_kind text, p_proposal uuid, p_target text, p_patch jsonb
) RETURNS void
LANGUAGE sql SET search_path = pg_catalog, pg_temp AS $$
    INSERT INTO reviewer.audit (actor, kind, proposal_id, target, patch)
    VALUES (session_user, p_kind, p_proposal, p_target, p_patch)
$$;

-- A request as the approver sees it. The digest covers this too, so the time is written the
-- same way whatever time zone the session uses.
CREATE OR REPLACE FUNCTION reviewer.show_request(p_request uuid) RETURNS jsonb
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT jsonb_build_object(
        'id', id, 'text', body, 'recorded_by', recorded_by,
        'recorded_at', to_char(recorded_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')
    )
    FROM reviewer.requests WHERE id = p_request
$$;

-- What an approval covers: this proposal, this contact, this patch, this starting version, and
-- the request it cites. Without a request the digest is what it was before requests existed, so
-- an upgrade does not void an approval.
CREATE OR REPLACE FUNCTION reviewer.digest(p reviewer.proposals) RETURNS text
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT encode(sha256(convert_to((
        jsonb_build_array((p).id, (p).contact, (p).patch, (p).base_version)
        || CASE WHEN (p).request_id IS NULL THEN '[]'
                ELSE jsonb_build_array(reviewer.show_request((p).request_id)) END
    )::text, 'UTF8')), 'hex')
$$;

CREATE OR REPLACE FUNCTION reviewer.is_rejected(p_proposal uuid) RETURNS boolean
LANGUAGE sql VOLATILE SET search_path = pg_catalog, pg_temp AS $$
    SELECT EXISTS (
        SELECT FROM reviewer.decisions WHERE proposal_id = p_proposal AND kind = 'rejected'
    )
$$;

-- The highest approval id a withdrawal has cancelled; 0 when there is none.
CREATE OR REPLACE FUNCTION reviewer.withdrawn_up_to(p_proposal uuid) RETURNS bigint
LANGUAGE sql VOLATILE SET search_path = pg_catalog, pg_temp AS $$
    SELECT coalesce(max(covers_approval), 0) FROM reviewer.decisions
    WHERE proposal_id = p_proposal AND kind = 'withdrawn'
$$;

-- The one meaning of open: not written, not rejected, and the contact is as it was when this was
-- proposed. An approval does not close a proposal, whether it is live, expired or withdrawn.
-- What is closed stays closed, so only propose() can add to what a login has open.
CREATE OR REPLACE VIEW reviewer.open_proposals AS
    SELECT p.id, p.proposed_by, c.fields AS current
    FROM reviewer.proposals AS p
    JOIN reviewer.contacts AS c ON c.name = p.contact AND c.version = p.base_version
    WHERE NOT EXISTS (SELECT FROM reviewer.executions AS e WHERE e.proposal_id = p.id)
      AND NOT EXISTS (
          SELECT FROM reviewer.decisions AS d WHERE d.proposal_id = p.id AND d.kind = 'rejected'
      );

CREATE OR REPLACE FUNCTION reviewer.read_contact(p_name text) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_fields jsonb;
BEGIN
    SELECT fields INTO v_fields FROM reviewer.contacts WHERE name = p_name;
    IF NOT FOUND THEN
        PERFORM reviewer.record('read_unknown_contact', NULL, left(p_name, 200), NULL);
        RETURN jsonb_build_object('status', 'unknown_contact');
    END IF;
    PERFORM reviewer.record('read_contact', NULL, p_name, NULL);
    RETURN jsonb_build_object('status', 'ok', 'fields', v_fields);
END
$$;

CREATE OR REPLACE FUNCTION reviewer.record_request(p_text text) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_id uuid;
BEGIN
    IF (octet_length(p_text) <= 8192 AND p_text ~ '[^[:space:]]') IS NOT TRUE THEN
        PERFORM reviewer.record('rejected_invalid_request', NULL, NULL, NULL);
        RETURN jsonb_build_object('status', 'invalid_request');
    END IF;
    INSERT INTO reviewer.requests (body, recorded_by) VALUES (p_text, session_user)
    RETURNING id INTO v_id;
    RETURN jsonb_build_object('status', 'recorded', 'request_id', v_id);
END
$$;

-- A login at its limit is refused until one of its open proposals is written, rejected or out of
-- date. Lowering a limit closes nothing.
--
-- Before requests existed this took two arguments. A call with two still works.
DROP FUNCTION IF EXISTS reviewer.propose(text, jsonb);
CREATE OR REPLACE FUNCTION reviewer.propose(
    p_contact text, p_patch jsonb, p_request uuid DEFAULT NULL
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp SET lock_timeout = '3s' AS $$
DECLARE
    v_contact reviewer.contacts;
    v_recorded_by text;
    v_id uuid;
    v_valid boolean := false;
    v_max_open integer;
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        -- An older snapshot could hide proposals that this login made meanwhile.
        PERFORM reviewer.record('denied_isolation_level', NULL, left(p_contact, 200), NULL);
        RETURN jsonb_build_object('status', 'denied_isolation_level');
    END IF;
    -- The insert below needs this lock too. Waiting for it here, and not while holding the
    -- login's row, keeps an execute() left open on one contact from blocking every other one.
    SELECT * INTO v_contact FROM reviewer.contacts WHERE name = p_contact FOR KEY SHARE;
    IF NOT FOUND THEN
        PERFORM reviewer.record('rejected_unknown_contact', NULL, left(p_contact, 200), NULL);
        RETURN jsonb_build_object('status', 'unknown_contact');
    END IF;
    -- Nested so that jsonb_each never sees a value that is not an object.
    IF jsonb_typeof(p_patch) = 'object' AND octet_length(p_patch::text) <= 8192 THEN
        v_valid := p_patch <> '{}'::jsonb AND NOT EXISTS (
            SELECT FROM jsonb_each(p_patch) AS e
            WHERE jsonb_typeof(e.value) <> 'string' OR NOT v_contact.fields ? e.key
        );
    END IF;
    IF NOT v_valid THEN
        PERFORM reviewer.record('rejected_invalid_patch', NULL, p_contact, NULL);
        RETURN jsonb_build_object('status', 'invalid_patch');
    END IF;
    IF p_request IS NOT NULL THEN
        SELECT recorded_by INTO v_recorded_by FROM reviewer.requests WHERE id = p_request;
        IF NOT FOUND THEN
            PERFORM reviewer.record('rejected_unknown_request', NULL, p_contact, NULL);
            RETURN jsonb_build_object('status', 'unknown_request');
        ELSIF v_recorded_by = session_user THEN
            -- A login in both groups could otherwise write the request it then cites.
            PERFORM reviewer.record('denied_own_request', NULL, p_contact, NULL);
            RETURN jsonb_build_object('status', 'denied_own_request');
        END IF;
    END IF;
    -- An update even when nothing changes: it locks the row until this transaction ends.
    INSERT INTO reviewer.proposers AS p (login) VALUES (session_user)
    ON CONFLICT (login) DO UPDATE SET login = p.login;
    -- Read only now, because the owner may have changed it while this waited for the lock.
    v_max_open := coalesce(
        (SELECT max_open FROM reviewer.limits WHERE login = session_user),
        (SELECT max_open FROM reviewer.settings)
    );
    -- A missing limit makes the comparison null, which must refuse.
    IF ((SELECT count(*) FROM reviewer.open_proposals WHERE proposed_by = session_user)
        < v_max_open) IS NOT TRUE THEN
        PERFORM reviewer.record('denied_too_many_open', NULL, p_contact, NULL);
        RETURN jsonb_build_object('status', 'denied_too_many_open', 'max_open', v_max_open);
    END IF;
    INSERT INTO reviewer.proposals (contact, patch, base_version, proposed_by, request_id)
    VALUES (p_contact, p_patch, v_contact.version, session_user, p_request)
    RETURNING id INTO v_id;
    PERFORM reviewer.record('proposed', v_id, p_contact, p_patch);
    RETURN jsonb_build_object('status', 'preview', 'proposal_id', v_id, 'patch', p_patch);
EXCEPTION WHEN lock_not_available THEN
    -- Another transaction was left open: an execute() on this contact, or one of this login's
    -- own that proposed. Nothing was stored; try again.
    PERFORM reviewer.record('denied_busy', NULL, left(p_contact, 200), NULL);
    RETURN jsonb_build_object('status', 'busy');
END
$$;

CREATE OR REPLACE FUNCTION reviewer.review(p_proposal uuid) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_proposal reviewer.proposals;
    v_current jsonb;
BEGIN
    SELECT * INTO v_proposal FROM reviewer.proposals WHERE id = p_proposal;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('status', 'unknown_proposal');
    END IF;
    SELECT fields INTO v_current FROM reviewer.contacts WHERE name = v_proposal.contact;
    RETURN jsonb_build_object(
        'status', 'ok', 'contact', v_proposal.contact, 'patch', v_proposal.patch,
        'current', v_current, 'proposed_by', v_proposal.proposed_by,
        'request', reviewer.show_request(v_proposal.request_id),
        'digest', reviewer.digest(v_proposal)
    );
END
$$;

CREATE OR REPLACE FUNCTION reviewer.approve(
    p_proposal uuid, p_digest text, p_ttl interval DEFAULT interval '15 minutes'
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp SET lock_timeout = '3s' AS $$
DECLARE
    v_proposal reviewer.proposals;
    v_kind text := 'approved';
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        PERFORM reviewer.record('denied_isolation_level', p_proposal, NULL, NULL);
        RETURN jsonb_build_object('status', 'denied_isolation_level');
    END IF;
    BEGIN
        SELECT * INTO v_proposal FROM reviewer.proposals WHERE id = p_proposal FOR UPDATE;
    EXCEPTION WHEN lock_not_available THEN
        -- An execute() in a transaction left open. Nothing was decided; try again.
        PERFORM reviewer.record('denied_busy', p_proposal, contact, NULL)
        FROM reviewer.proposals WHERE id = p_proposal;
        RETURN jsonb_build_object('status', 'busy');
    END;
    IF v_proposal.id IS NULL THEN
        RETURN jsonb_build_object('status', 'unknown_proposal');
    END IF;
    IF v_proposal.proposed_by = session_user THEN
        v_kind := 'denied_self_approval';
    ELSIF EXISTS (SELECT FROM reviewer.executions WHERE proposal_id = p_proposal) THEN
        v_kind := 'denied_reapproval';
    ELSIF reviewer.is_rejected(p_proposal) THEN
        v_kind := 'denied_rejected';
    ELSIF p_digest IS DISTINCT FROM reviewer.digest(v_proposal) THEN
        -- The approver must name the content they reviewed, not just an id.
        v_kind := 'denied_digest_mismatch';
    ELSE
        INSERT INTO reviewer.approvals (proposal_id, digest, approved_by, expires_at)
        VALUES (p_proposal, p_digest, session_user,
                least(clock_timestamp() + coalesce(p_ttl, interval '15 minutes'),
                      clock_timestamp() + interval '1 day'));
    END IF;
    PERFORM reviewer.record(v_kind, p_proposal, v_proposal.contact, v_proposal.patch);
    RETURN jsonb_build_object('status', v_kind);
END
$$;

-- Shared by reject and withdraw. It takes the same row lock as approve and execute, so a
-- decision and a write cannot both win: whichever comes second sees the other's row.
CREATE OR REPLACE FUNCTION reviewer.decide(
    p_kind text, p_proposal uuid, p_digest text, p_reason text
) RETURNS jsonb
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_proposal reviewer.proposals;
    v_approval bigint;
    v_kind text := p_kind;
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        PERFORM reviewer.record('denied_isolation_level', p_proposal, NULL, NULL);
        RETURN jsonb_build_object('status', 'denied_isolation_level');
    END IF;
    BEGIN
        SELECT * INTO v_proposal FROM reviewer.proposals WHERE id = p_proposal FOR UPDATE;
    EXCEPTION WHEN lock_not_available THEN
        -- An execute() in a transaction left open. Nothing was decided; try again.
        PERFORM reviewer.record('denied_busy', p_proposal, contact, NULL)
        FROM reviewer.proposals WHERE id = p_proposal;
        RETURN jsonb_build_object('status', 'busy');
    END;
    IF v_proposal.id IS NULL THEN
        RETURN jsonb_build_object('status', 'unknown_proposal');
    END IF;
    SELECT max(id) INTO v_approval FROM reviewer.approvals WHERE proposal_id = p_proposal;
    IF v_proposal.proposed_by = session_user THEN
        v_kind := 'denied_self_decision';
    ELSIF p_digest IS DISTINCT FROM reviewer.digest(v_proposal) THEN
        v_kind := 'denied_digest_mismatch';
    ELSIF EXISTS (SELECT FROM reviewer.executions WHERE proposal_id = p_proposal) THEN
        v_kind := 'already_executed';
    ELSIF reviewer.is_rejected(p_proposal) THEN
        v_kind := 'already_rejected';
    ELSIF p_kind = 'withdrawn'
        AND coalesce(v_approval, 0) <= reviewer.withdrawn_up_to(p_proposal) THEN
        v_kind := 'nothing_to_withdraw';
    ELSE
        INSERT INTO reviewer.decisions
            (proposal_id, kind, covers_approval, reason, decided_by)
        VALUES (p_proposal, p_kind, v_approval, left(p_reason, 500), session_user);
    END IF;
    PERFORM reviewer.record(v_kind, p_proposal, v_proposal.contact, v_proposal.patch);
    RETURN jsonb_build_object('status', v_kind);
END
$$;

CREATE OR REPLACE FUNCTION reviewer.reject(
    p_proposal uuid, p_digest text, p_reason text DEFAULT NULL
) RETURNS jsonb
LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp SET lock_timeout = '3s' AS $$
    SELECT reviewer.decide('rejected', p_proposal, p_digest, p_reason)
$$;

CREATE OR REPLACE FUNCTION reviewer.withdraw(p_proposal uuid, p_digest text) RETURNS jsonb
LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp SET lock_timeout = '3s' AS $$
    SELECT reviewer.decide('withdrawn', p_proposal, p_digest, NULL)
$$;

-- Open proposals, at most 200 in a call. Without p_after, those with a live approval
-- (approved_until is set) come first, so an agent cannot push one off the list by proposing more.
-- Then oldest first.
--
-- With p_after, those proposed after that one, oldest first and live approvals among them: pass
-- the last id of each page to get the next. The zero id starts at the oldest. This order never
-- changes, so nothing that arrives, or is approved or closed, between two pages can hide or repeat
-- another. With live approvals first it could: one approved between two pages would jump back to
-- a page already read. The id may be of a closed proposal. An unknown one is an error, because an
-- empty page would read as the end of the list.
--
-- Before paging existed this took one argument. A call with one or none still works.
DROP FUNCTION IF EXISTS reviewer.pending(integer);
CREATE OR REPLACE FUNCTION reviewer.pending(
    p_limit integer DEFAULT 50, p_after uuid DEFAULT NULL
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_after timestamptz := '-infinity';
    v_rows jsonb;
BEGIN
    IF p_after <> '00000000-0000-0000-0000-000000000000' THEN
        SELECT proposed_at INTO v_after FROM reviewer.proposals WHERE id = p_after;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'unknown proposal to list after: %', p_after
                USING ERRCODE = 'invalid_parameter_value';
        END IF;
    END IF;
    SELECT coalesce(jsonb_agg(
        row_to_json(q)::jsonb
        ORDER BY p_after IS NULL AND q.approved_until IS NULL, q.proposed_at, q.proposal_id
    ), '[]') INTO v_rows
    FROM (
        SELECT p.id AS proposal_id, p.contact, p.patch, o.current,
               p.proposed_by, p.proposed_at, reviewer.show_request(p.request_id) AS request,
               reviewer.digest(p) AS digest,
               live.expires_at AS approved_until
        FROM reviewer.open_proposals AS o
        JOIN reviewer.proposals AS p ON p.id = o.id
        LEFT JOIN LATERAL (
            SELECT a.expires_at FROM reviewer.approvals AS a
            WHERE a.proposal_id = p.id
              AND a.id = (SELECT max(id) FROM reviewer.approvals WHERE proposal_id = p.id)
              AND a.id > reviewer.withdrawn_up_to(p.id)
              AND a.expires_at > clock_timestamp()
        ) AS live ON true
        WHERE p_after IS NULL OR (p.proposed_at, p.id) > (v_after, p_after)
        ORDER BY p_after IS NULL AND live.expires_at IS NULL, p.proposed_at, p.id
        LIMIT least(greatest(coalesce(p_limit, 50), 0), 200)
    ) AS q;
    RETURN v_rows;
END
$$;

CREATE OR REPLACE FUNCTION reviewer.execute(p_proposal uuid) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_proposal reviewer.proposals;
    v_approval reviewer.approvals;
    v_version bigint;
    v_kind text := 'execute_once';
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        -- An older snapshot could hide a newer approval or an earlier execution.
        PERFORM reviewer.record('denied_isolation_level', p_proposal, NULL, NULL);
        RETURN jsonb_build_object('status', 'denied_isolation_level');
    END IF;
    -- The row lock makes competing workers queue here; each then sees the winner's row.
    SELECT * INTO v_proposal FROM reviewer.proposals WHERE id = p_proposal FOR UPDATE;
    IF NOT FOUND THEN
        PERFORM reviewer.record('denied_unknown_proposal', p_proposal, NULL, NULL);
        RETURN jsonb_build_object('status', 'unknown_proposal');
    END IF;
    SELECT * INTO v_approval FROM reviewer.approvals
    WHERE proposal_id = p_proposal ORDER BY id DESC LIMIT 1;

    IF reviewer.is_rejected(p_proposal) THEN
        v_kind := 'denied_rejected';
    ELSIF v_approval.id IS NULL THEN
        v_kind := 'denied_without_approval';
    ELSIF v_approval.digest <> reviewer.digest(v_proposal) THEN
        v_kind := 'denied_changed_proposal';
    ELSIF EXISTS (SELECT FROM reviewer.executions WHERE proposal_id = p_proposal) THEN
        v_kind := 'duplicate_retry_suppressed';
    ELSIF v_approval.id <= reviewer.withdrawn_up_to(p_proposal) THEN
        v_kind := 'denied_withdrawn_approval';
    ELSIF v_approval.expires_at <= clock_timestamp() THEN
        v_kind := 'denied_expired_approval';
    ELSE
        SELECT version INTO v_version FROM reviewer.contacts
        WHERE name = v_proposal.contact FOR UPDATE;
        IF v_approval.expires_at <= clock_timestamp() THEN
            -- It ran out while this call waited for the contact's lock.
            v_kind := 'denied_expired_approval';
        ELSIF v_version <> v_proposal.base_version THEN
            -- The contact moved after the preview, so the approver saw old values.
            v_kind := 'denied_stale_proposal';
        ELSE
            INSERT INTO reviewer.executions (proposal_id, executed_by)
            VALUES (p_proposal, session_user);
            UPDATE reviewer.contacts
            SET fields = fields || v_proposal.patch
            WHERE name = v_proposal.contact;
        END IF;
    END IF;
    PERFORM reviewer.record(v_kind, p_proposal, v_proposal.contact, v_proposal.patch);
    RETURN jsonb_build_object('status', v_kind);
END
$$;

-- Whoever applies this file may be a superuser. The functions must not run as one.
DO $$
DECLARE
    v_object regclass;
    v_function regprocedure;
BEGIN
    ALTER SCHEMA reviewer OWNER TO reviewer_owner;
    FOR v_object IN
        SELECT oid FROM pg_class
        WHERE relnamespace = 'reviewer'::regnamespace AND relkind IN ('r', 'v')
    LOOP
        EXECUTE format('ALTER TABLE %s OWNER TO reviewer_owner', v_object);
    END LOOP;
    FOR v_function IN
        SELECT oid FROM pg_proc WHERE pronamespace = 'reviewer'::regnamespace
    LOOP
        EXECUTE format('ALTER FUNCTION %s OWNER TO reviewer_owner', v_function);
    END LOOP;
END
$$;

REVOKE ALL ON SCHEMA reviewer FROM PUBLIC;
REVOKE ALL ON ALL TABLES IN SCHEMA reviewer
    FROM PUBLIC, reviewer_intake, reviewer_agent, reviewer_approver;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA reviewer
    FROM PUBLIC, reviewer_intake, reviewer_agent, reviewer_approver;
GRANT USAGE ON SCHEMA reviewer TO reviewer_intake, reviewer_agent, reviewer_approver;
GRANT EXECUTE ON FUNCTION reviewer.record_request(text) TO reviewer_intake;
GRANT EXECUTE ON FUNCTION
    reviewer.read_contact(text), reviewer.propose(text, jsonb, uuid), reviewer.execute(uuid)
    TO reviewer_agent;
GRANT EXECUTE ON FUNCTION
    reviewer.review(uuid), reviewer.approve(uuid, text, interval),
    reviewer.reject(uuid, text, text), reviewer.withdraw(uuid, text),
    reviewer.pending(integer, uuid)
    TO reviewer_approver;
