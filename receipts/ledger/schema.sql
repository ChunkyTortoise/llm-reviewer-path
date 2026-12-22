-- Approval-bound writes enforced by Postgres. Applying this file twice is safe.
--
-- Two group roles matter:
--   reviewer_agent     may read a contact, propose a change and execute an approved one
--   reviewer_approver  may review a proposal and approve it
-- Neither has any privilege on a table. Every function below is SECURITY DEFINER, and
-- identity comes from session_user, the role that logged in, which SQL cannot change
-- without a superuser. There is no approval token: an approval is a row that only the
-- approver's login can cause to exist, so the model has nothing to leak or forge.
--
-- A refusal is a returned status, never RAISE: an exception would roll back its own
-- audit row. (A caller that opens its own transaction and rolls it back still removes
-- the audit rows of that transaction, along with any write it made.)

DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'reviewer_agent') THEN
        CREATE ROLE reviewer_agent NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'reviewer_approver') THEN
        CREATE ROLE reviewer_approver NOLOGIN;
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
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
END
$$;

CREATE OR REPLACE TRIGGER audit_append_only
    BEFORE UPDATE OR DELETE OR TRUNCATE ON reviewer.audit
    FOR EACH STATEMENT EXECUTE FUNCTION reviewer.refuse_rewrite();
CREATE OR REPLACE TRIGGER proposals_append_only
    BEFORE UPDATE OR DELETE OR TRUNCATE ON reviewer.proposals
    FOR EACH STATEMENT EXECUTE FUNCTION reviewer.refuse_rewrite();
CREATE OR REPLACE TRIGGER approvals_append_only
    BEFORE UPDATE OR DELETE OR TRUNCATE ON reviewer.approvals
    FOR EACH STATEMENT EXECUTE FUNCTION reviewer.refuse_rewrite();

-- Every edit moves the version, including one made outside execute(), so an approval
-- cannot outlive the values its approver saw.
CREATE OR REPLACE FUNCTION reviewer.bump_version() RETURNS trigger
LANGUAGE plpgsql AS $$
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

-- What an approval covers: this proposal, this contact, this patch, this starting version.
CREATE OR REPLACE FUNCTION reviewer.digest(p reviewer.proposals) RETURNS text
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT encode(sha256(convert_to(
        jsonb_build_array((p).id, (p).contact, (p).patch, (p).base_version)::text, 'UTF8'
    )), 'hex')
$$;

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

CREATE OR REPLACE FUNCTION reviewer.propose(p_contact text, p_patch jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_contact reviewer.contacts;
    v_id uuid;
    v_valid boolean := false;
BEGIN
    SELECT * INTO v_contact FROM reviewer.contacts WHERE name = p_contact;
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
    INSERT INTO reviewer.proposals (contact, patch, base_version, proposed_by)
    VALUES (p_contact, p_patch, v_contact.version, session_user)
    RETURNING id INTO v_id;
    PERFORM reviewer.record('proposed', v_id, p_contact, p_patch);
    RETURN jsonb_build_object('status', 'preview', 'proposal_id', v_id, 'patch', p_patch);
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
        'digest', reviewer.digest(v_proposal)
    );
END
$$;

CREATE OR REPLACE FUNCTION reviewer.approve(
    p_proposal uuid, p_digest text, p_ttl interval DEFAULT interval '15 minutes'
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_proposal reviewer.proposals;
    v_kind text := 'approved';
BEGIN
    SELECT * INTO v_proposal FROM reviewer.proposals WHERE id = p_proposal FOR UPDATE;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('status', 'unknown_proposal');
    END IF;
    IF v_proposal.proposed_by = session_user THEN
        v_kind := 'denied_self_approval';
    ELSIF EXISTS (SELECT FROM reviewer.executions WHERE proposal_id = p_proposal) THEN
        v_kind := 'denied_reapproval';
    ELSIF p_digest IS DISTINCT FROM reviewer.digest(v_proposal) THEN
        -- The approver must name the content they reviewed, not just an id.
        v_kind := 'denied_digest_mismatch';
    ELSE
        INSERT INTO reviewer.approvals (proposal_id, digest, approved_by, expires_at)
        VALUES (p_proposal, p_digest, session_user,
                clock_timestamp()
                    + least(coalesce(p_ttl, interval '15 minutes'), interval '1 day'));
    END IF;
    PERFORM reviewer.record(v_kind, p_proposal, v_proposal.contact, v_proposal.patch);
    RETURN jsonb_build_object('status', v_kind);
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

    IF v_approval.id IS NULL THEN
        v_kind := 'denied_without_approval';
    ELSIF v_approval.digest <> reviewer.digest(v_proposal) THEN
        v_kind := 'denied_changed_proposal';
    ELSIF EXISTS (SELECT FROM reviewer.executions WHERE proposal_id = p_proposal) THEN
        v_kind := 'duplicate_retry_suppressed';
    ELSIF v_approval.expires_at <= clock_timestamp() THEN
        v_kind := 'denied_expired_approval';
    ELSE
        SELECT version INTO v_version FROM reviewer.contacts
        WHERE name = v_proposal.contact FOR UPDATE;
        IF v_version <> v_proposal.base_version THEN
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

REVOKE ALL ON SCHEMA reviewer FROM PUBLIC;
REVOKE ALL ON ALL TABLES IN SCHEMA reviewer FROM PUBLIC, reviewer_agent, reviewer_approver;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA reviewer FROM PUBLIC, reviewer_agent, reviewer_approver;
GRANT USAGE ON SCHEMA reviewer TO reviewer_agent, reviewer_approver;
GRANT EXECUTE ON FUNCTION
    reviewer.read_contact(text), reviewer.propose(text, jsonb), reviewer.execute(uuid)
    TO reviewer_agent;
GRANT EXECUTE ON FUNCTION
    reviewer.review(uuid), reviewer.approve(uuid, text, interval)
    TO reviewer_approver;
