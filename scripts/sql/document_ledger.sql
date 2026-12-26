-- Fresh dedicated database only. No migration or bootstrap of existing users.
CREATE TABLE doc_tenants (
    tenant text PRIMARY KEY CHECK (tenant <> '' AND tenant = btrim(tenant)),
    generation uuid NOT NULL DEFAULT gen_random_uuid()
);
CREATE TABLE doc_members (
    tenant text NOT NULL REFERENCES doc_tenants,
    subject text NOT NULL CHECK (subject ~ '^[0-9a-f]{64}$'),
    active boolean NOT NULL DEFAULT true,
    delegated boolean NOT NULL DEFAULT false,
    PRIMARY KEY (tenant, subject)
);
CREATE TABLE doc_registry (
    tenant text NOT NULL REFERENCES doc_tenants,
    uid uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
    collection text NOT NULL CHECK (collection = btrim(collection)),
    origin text NOT NULL CHECK (origin IN ('internal', 'external', 'unknown')),
    visibility text NOT NULL DEFAULT 'unclassified'
        CHECK (visibility IN ('unclassified', 'public', 'restricted', 'private', 'deleted')),
    index_generation uuid,
    PRIMARY KEY (tenant, uid),
    CHECK (origin = 'internal' OR (visibility = 'unclassified' AND index_generation IS NULL))
);
CREATE TABLE doc_readers (
    tenant text NOT NULL,
    uid uuid NOT NULL,
    subject text NOT NULL,
    PRIMARY KEY (tenant, uid, subject),
    FOREIGN KEY (tenant, uid) REFERENCES doc_registry,
    FOREIGN KEY (tenant, subject) REFERENCES doc_members
);
CREATE TABLE doc_changes (
    tenant text NOT NULL,
    generation uuid PRIMARY KEY,
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    action text NOT NULL CHECK (action IN (
        'register', 'public', 'restricted', 'private', 'delete', 'grant', 'revoke', 'suspend', 'reindex'
    )),
    actor text NOT NULL,
    uid uuid,
    subject text,
    FOREIGN KEY (tenant, actor) REFERENCES doc_members (tenant, subject),
    FOREIGN KEY (tenant, uid) REFERENCES doc_registry,
    FOREIGN KEY (tenant, subject) REFERENCES doc_members
);

-- One in-flight frame per stream. No lease expiry and no reattachment by a new owner.
CREATE TABLE doc_sends (
    reservation uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    stream uuid NOT NULL UNIQUE,
    tenant text NOT NULL,
    subject text NOT NULL,
    generation uuid NOT NULL,
    -- Exact snapshot, including readable documents not cited in the answer.
    documents uuid[] NOT NULL,
    byte_count bigint NOT NULL CHECK (byte_count BETWEEN 1 AND 4096),
    owner_pid integer NOT NULL,
    owner uuid NOT NULL,
    confirmed boolean NOT NULL DEFAULT false,
    FOREIGN KEY (tenant, subject) REFERENCES doc_members
);
CREATE INDEX doc_sends_scope ON doc_sends (tenant, subject);

-- A single outstanding policy mutation holds the optimistic tenant revision.
-- Reads and sends remain open outside the targeted member/document intersection.
CREATE TABLE doc_pending (
    tenant text PRIMARY KEY REFERENCES doc_tenants,
    expected uuid NOT NULL,
    actor text NOT NULL,
    action text NOT NULL CHECK (action IN ('restricted','private','delete','revoke','suspend','reindex')),
    uid uuid,
    subject text,
    FOREIGN KEY (tenant, actor) REFERENCES doc_members (tenant, subject),
    FOREIGN KEY (tenant, uid) REFERENCES doc_registry,
    FOREIGN KEY (tenant, subject) REFERENCES doc_members,
    CHECK (uid IS NOT NULL OR subject IS NOT NULL)
);
CREATE TABLE doc_receipts (
    tenant text NOT NULL REFERENCES doc_tenants,
    expected uuid NOT NULL,
    generation uuid NOT NULL REFERENCES doc_changes,
    PRIMARY KEY (tenant, expected)
);
