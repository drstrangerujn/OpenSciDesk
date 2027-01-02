-- openscidesk/store/schema.sql | schema 1 | SQLite >= 3.45 | times = epoch ms UTC | money = micro-USD
PRAGMA application_id = 0x4F534431;  -- 'OSD1'
PRAGMA user_version = 1;

CREATE TABLE setting (                 -- app, model, price, MCP and compute config; never secrets
  key TEXT PRIMARY KEY, value TEXT NOT NULL CHECK (json_valid(value)), updated_at INTEGER NOT NULL
) STRICT, WITHOUT ROWID;

CREATE TABLE project (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 200),
  root_path TEXT NOT NULL UNIQUE,
  data_class TEXT NOT NULL DEFAULT 'normal' CHECK (data_class IN ('normal','restricted')),
  created_at INTEGER NOT NULL, archived_at INTEGER
) STRICT;

CREATE TABLE blob (                    -- content store: code, env locks, outputs, artifact bytes
  sha256 TEXT PRIMARY KEY CHECK (length(sha256) = 64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
  size INTEGER NOT NULL CHECK (size >= 0),
  inline BLOB,                         -- set when size <= 16384, else the file blobs/ab/cd/<sha256>
  created_at INTEGER NOT NULL,
  CHECK (inline IS NULL OR length(inline) = size), CHECK (inline IS NOT NULL OR size > 16384)
) STRICT;

CREATE TABLE session (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
  parent_id TEXT REFERENCES session(id) ON DELETE SET NULL,
  fork_seq INTEGER,                    -- last copied seq when this chat is a fork
  kind TEXT NOT NULL DEFAULT 'chat' CHECK (kind IN ('chat','subagent')),
  origin TEXT NOT NULL DEFAULT 'v1' CHECK (origin IN ('v1','v063')),
  readonly INTEGER NOT NULL DEFAULT 0 CHECK (readonly IN (0,1)),
  title TEXT NOT NULL DEFAULT '',
  last_seq INTEGER NOT NULL DEFAULT 0 CHECK (last_seq >= 0),
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
  deleted_at INTEGER                   -- trash; purge is only possible after this is set
) STRICT;
CREATE INDEX session_list ON session(project_id, updated_at DESC) WHERE deleted_at IS NULL AND kind = 'chat';
CREATE INDEX session_parent ON session(parent_id) WHERE parent_id IS NOT NULL;

CREATE TABLE auto_run (                -- one bounded autonomous run; its steps are turn rows
  id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL REFERENCES session(id) ON DELETE CASCADE,
  goal TEXT NOT NULL CHECK (length(goal) BETWEEN 1 AND 8000),
  done_when TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'running' CHECK (state IN ('running','waiting','paused','done','cancelled')),
  reason TEXT,
  max_steps INTEGER NOT NULL CHECK (max_steps BETWEEN 1 AND 100),
  max_tokens INTEGER NOT NULL CHECK (max_tokens > 0),          -- uncached input + output
  max_active_ms INTEGER NOT NULL CHECK (max_active_ms > 0),
  max_spend_uusd INTEGER CHECK (max_spend_uusd > 0),           -- NULL only when the price is unknown
  max_same_error INTEGER NOT NULL DEFAULT 3 CHECK (max_same_error BETWEEN 2 AND 10),
  max_no_progress INTEGER NOT NULL DEFAULT 3 CHECK (max_no_progress BETWEEN 1 AND 10),
  max_unverified INTEGER NOT NULL DEFAULT 3 CHECK (max_unverified BETWEEN 0 AND 50),
  steps INTEGER NOT NULL DEFAULT 0, tokens INTEGER NOT NULL DEFAULT 0, active_ms INTEGER NOT NULL DEFAULT 0,
  spent_uusd INTEGER NOT NULL DEFAULT 0 CHECK (spent_uusd >= 0),
  reserved_uusd INTEGER NOT NULL DEFAULT 0 CHECK (reserved_uusd >= 0),
  same_error INTEGER NOT NULL DEFAULT 0, last_error_sig TEXT, no_progress INTEGER NOT NULL DEFAULT 0,
  unverified INTEGER NOT NULL DEFAULT 0, over_unverified INTEGER NOT NULL DEFAULT 0,
  heartbeat_at INTEGER NOT NULL, created_at INTEGER NOT NULL, ended_at INTEGER,
  CHECK ((state IN ('done','cancelled')) = (ended_at IS NOT NULL)),
  CHECK (state NOT IN ('waiting','paused') OR reason IS NOT NULL)
) STRICT;
CREATE UNIQUE INDEX auto_run_one_open ON auto_run(session_id) WHERE state IN ('running','waiting','paused');

CREATE TABLE turn (                    -- one request -> final answer
  id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL REFERENCES session(id) ON DELETE CASCADE,
  ordinal INTEGER NOT NULL CHECK (ordinal > 0),
  origin TEXT NOT NULL CHECK (origin IN ('user','auto','subagent','review_fix')),
  auto_run_id TEXT REFERENCES auto_run(id) ON DELETE CASCADE,
  step_no INTEGER,
  status TEXT NOT NULL DEFAULT 'running'
    CHECK (status IN ('running','waiting','done','failed','cancelled','interrupted')),
  stop_reason TEXT, model TEXT NOT NULL,
  client_key TEXT,                     -- Idempotency-Key header
  tokens_in INTEGER NOT NULL DEFAULT 0, tokens_out INTEGER NOT NULL DEFAULT 0, tokens_cache INTEGER NOT NULL DEFAULT 0,
  cost_uusd INTEGER NOT NULL DEFAULT 0 CHECK (cost_uusd >= 0),
  started_at INTEGER NOT NULL, ended_at INTEGER,
  UNIQUE (session_id, ordinal),
  CHECK ((origin = 'auto') = (auto_run_id IS NOT NULL AND step_no IS NOT NULL)),
  CHECK ((status IN ('running','waiting')) = (ended_at IS NULL))
) STRICT;
CREATE UNIQUE INDEX turn_one_active ON turn(session_id) WHERE status IN ('running','waiting');
CREATE UNIQUE INDEX turn_client_key ON turn(session_id, client_key) WHERE client_key IS NOT NULL;
CREATE UNIQUE INDEX turn_auto_step ON turn(auto_run_id, step_no) WHERE auto_run_id IS NOT NULL;

CREATE TABLE run (                     -- the code ledger; survives chat deletion (SET NULL)
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
  ledger_no INTEGER NOT NULL CHECK (ledger_no > 0),            -- execution order in the project
  session_id TEXT REFERENCES session(id) ON DELETE SET NULL,
  turn_id TEXT REFERENCES turn(id) ON DELETE SET NULL,
  title TEXT NOT NULL,
  lang TEXT NOT NULL CHECK (lang IN ('python','r','bash')),
  target TEXT NOT NULL DEFAULT 'local',                        -- or a compute host alias
  remote_ref TEXT,                                             -- cluster job id
  kernel_id TEXT, kernel_epoch INTEGER NOT NULL DEFAULT 0,     -- epoch +1 on every kernel restart
  code_sha256 TEXT NOT NULL REFERENCES blob(sha256),
  env_sha256 TEXT REFERENCES blob(sha256),                     -- canonical env lock JSON
  inputs TEXT NOT NULL DEFAULT '[]' CHECK (json_type(inputs) = 'array'),   -- [{path,sha256,size}]
  status TEXT NOT NULL CHECK (status IN ('queued','running','ok','error','interrupted','lost')),
  error_name TEXT, error_sig TEXT,
  output_sha256 TEXT REFERENCES blob(sha256),                  -- stdout, stderr, display text
  result_digest TEXT,                                          -- section 4.2
  cost_uusd INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL, ended_at INTEGER, redacted_at INTEGER,
  UNIQUE (project_id, ledger_no),
  CHECK (target = 'local' OR remote_ref IS NOT NULL OR status IN ('queued','error','lost')),
  CHECK ((status IN ('queued','running')) = (ended_at IS NULL)),
  CHECK (status <> 'ok' OR (env_sha256 IS NOT NULL AND result_digest IS NOT NULL))
) STRICT;
CREATE INDEX run_session ON run(session_id, ledger_no);
CREATE INDEX run_turn ON run(turn_id);
CREATE INDEX run_open ON run(target) WHERE status IN ('queued','running');
CREATE INDEX run_code ON run(code_sha256);
CREATE INDEX run_env ON run(env_sha256);
CREATE INDEX run_output ON run(output_sha256);

CREATE TABLE item (                    -- append-only transcript = durable WebSocket event log
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL REFERENCES session(id) ON DELETE CASCADE,
  seq INTEGER NOT NULL,                -- gapless per chat (trigger item_seq)
  turn_id TEXT REFERENCES turn(id) ON DELETE CASCADE,
  ts INTEGER NOT NULL,
  actor TEXT NOT NULL CHECK (actor IN ('user','assistant','system','reviewer')),
  kind TEXT NOT NULL CHECK (kind IN ('user_msg','assistant_msg','llm_call','tool_call','tool_result','code',
    'code_result','artifact','approval_ask','approval_answer','review','auto_state','compaction','turn_end','note')),
  text TEXT,                           -- human-visible text; the only indexed column
  data TEXT NOT NULL CHECK (json_extract(data,'$.kind') = kind),
  run_id TEXT REFERENCES run(id) ON DELETE SET NULL,
  blob_sha256 TEXT REFERENCES blob(sha256),                    -- large output or raw provider message
  redacted_at INTEGER,
  UNIQUE (session_id, seq)
) STRICT;
CREATE INDEX item_turn ON item(turn_id);
CREATE INDEX item_run ON item(run_id) WHERE run_id IS NOT NULL;
CREATE INDEX item_blob ON item(blob_sha256) WHERE blob_sha256 IS NOT NULL;

CREATE TABLE reported_value (          -- osd.report(); the newest row per (chat, name) wins
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL REFERENCES run(id) ON DELETE CASCADE,
  name TEXT NOT NULL CHECK (name GLOB '[a-z]*' AND name NOT GLOB '*[^a-z0-9_.]*' AND length(name) <= 80),
  raw TEXT NOT NULL,                   -- exact repr, also 'nan': SQLite turns a NaN into NULL
  value REAL,                          -- NULL when raw is not a finite number
  unit TEXT, n INTEGER CHECK (n >= 0), ci_low REAL, ci_high REAL,
  ci_level REAL CHECK (ci_level > 0 AND ci_level < 1), p REAL, method TEXT,
  UNIQUE (run_id, name)
) STRICT;
CREATE INDEX reported_value_name ON reported_value(name, id DESC);

CREATE TABLE artifact (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
  path TEXT NOT NULL CHECK (substr(path,1,1) <> '/' AND '/'||path||'/' NOT GLOB '*/../*'),
  kind TEXT NOT NULL CHECK (kind IN ('figure','table','document','code','data','other')),
  title TEXT NOT NULL DEFAULT '', pinned INTEGER NOT NULL DEFAULT 0 CHECK (pinned IN (0,1)),
  created_at INTEGER NOT NULL, deleted_at INTEGER,
  UNIQUE (project_id, path)
) STRICT;
CREATE INDEX artifact_project_live ON artifact(project_id) WHERE deleted_at IS NULL;

CREATE TABLE artifact_version (        -- immutable
  id TEXT PRIMARY KEY,
  artifact_id TEXT NOT NULL REFERENCES artifact(id) ON DELETE CASCADE,
  version_no INTEGER NOT NULL CHECK (version_no > 0),
  sha256 TEXT NOT NULL REFERENCES blob(sha256),
  mime TEXT NOT NULL,
  run_id TEXT REFERENCES run(id) ON DELETE SET NULL,
  meta TEXT NOT NULL DEFAULT '{}' CHECK (json_type(meta) = 'object'),      -- rows, cols, nulls, px, axis labels
  created_at INTEGER NOT NULL,
  UNIQUE (artifact_id, version_no)
) STRICT;
CREATE INDEX artifact_version_run ON artifact_version(run_id);
CREATE INDEX artifact_version_blob ON artifact_version(sha256);
CREATE INDEX artifact_version_blob_created ON artifact_version(sha256, created_at DESC);

CREATE TABLE approval (                -- pending questions and standing grants
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
  session_id TEXT REFERENCES session(id) ON DELETE CASCADE,
  turn_id TEXT REFERENCES turn(id) ON DELETE CASCADE,
  trigger TEXT NOT NULL CHECK (trigger IN ('file_delete','remote_job','network','upload','install',
    'outside_workspace','question','tool')),
  rule TEXT NOT NULL,                  -- canonical grant key, e.g. network:api.crossref.org
  summary TEXT NOT NULL,               -- exactly what the user saw
  action TEXT NOT NULL CHECK (json_valid(action)),
  action_sha256 TEXT NOT NULL,         -- the decision is valid for this action only
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','denied','expired')),
  scope TEXT NOT NULL DEFAULT 'once' CHECK (scope IN ('once','session','project')),
  answer TEXT, created_at INTEGER NOT NULL, decided_at INTEGER,
  CHECK ((status = 'pending') = (decided_at IS NULL)),
  CHECK ((scope = 'project') = (session_id IS NULL)),
  CHECK (scope = 'once' OR trigger IN ('network','install','tool'))        -- the rest is asked every time
) STRICT;
CREATE INDEX approval_pending ON approval(session_id) WHERE status = 'pending';
CREATE INDEX approval_turn ON approval(turn_id);
CREATE INDEX approval_session ON approval(session_id);
CREATE UNIQUE INDEX approval_grant ON approval(project_id, ifnull(session_id,''), rule)
  WHERE status = 'approved' AND scope <> 'once';

CREATE TABLE review (
  id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL REFERENCES session(id) ON DELETE CASCADE,
  turn_id TEXT REFERENCES turn(id) ON DELETE CASCADE,
  subject_sha256 TEXT NOT NULL,        -- text + cited runs + cited artifact versions
  cause TEXT NOT NULL CHECK (cause IN ('auto','click','export','auto_finish')),
  attempt INTEGER NOT NULL DEFAULT 0 CHECK (attempt BETWEEN 0 AND 2),
  gate_status TEXT NOT NULL CHECK (gate_status IN ('pass','fail')),
  gates TEXT NOT NULL CHECK (json_type(gates) = 'array'),
  llm_status TEXT NOT NULL CHECK (llm_status IN ('running','done','timeout','error','off')),
  model TEXT, latency_ms INTEGER, cost_uusd INTEGER NOT NULL DEFAULT 0,
  dropped TEXT NOT NULL DEFAULT '[]' CHECK (json_type(dropped) = 'array'), -- validator drop reasons
  created_at INTEGER NOT NULL
) STRICT;
CREATE INDEX review_subject ON review(session_id, subject_sha256);         -- the newest row counts
CREATE INDEX review_turn ON review(turn_id);
CREATE INDEX review_session_created ON review(session_id, created_at DESC);

CREATE TABLE finding (
  id TEXT PRIMARY KEY,
  review_id TEXT NOT NULL REFERENCES review(id) ON DELETE CASCADE,
  source TEXT NOT NULL CHECK (source IN ('gate','model')),
  rule TEXT NOT NULL,
  severity TEXT NOT NULL CHECK (severity IN ('blocker','major_methodological','advisory')),
  item_id INTEGER REFERENCES item(id) ON DELETE CASCADE,
  run_id TEXT REFERENCES run(id) ON DELETE CASCADE,
  artifact_version_id TEXT REFERENCES artifact_version(id) ON DELETE CASCADE,
  quote TEXT NOT NULL CHECK (length(quote) > 0),
  evidence TEXT NOT NULL CHECK (json_type(evidence) = 'array'),
  problem TEXT NOT NULL, fix TEXT NOT NULL DEFAULT '', fingerprint TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','fixed','dismissed')),
  UNIQUE (review_id, fingerprint),
  CHECK ((item_id IS NOT NULL) + (run_id IS NOT NULL) + (artifact_version_id IS NOT NULL) = 1)
) STRICT;
CREATE INDEX finding_item ON finding(item_id);
CREATE INDEX finding_run ON finding(run_id);
CREATE INDEX finding_version ON finding(artifact_version_id);

CREATE TABLE citation (                -- lookup cache; safe to empty
  key TEXT PRIMARY KEY CHECK (key = lower(key) AND (key GLOB 'doi:10.*' OR key GLOB 'pmid:[0-9]*')),
  lookup TEXT NOT NULL CHECK (lookup IN ('found','not_found','error')),
  notice TEXT NOT NULL DEFAULT 'unknown' CHECK (notice IN ('none','retracted','concern','corrected','unknown')),
  csl TEXT CHECK (csl IS NULL OR json_valid(csl)), source TEXT NOT NULL, checked_at INTEGER NOT NULL
) STRICT, WITHOUT ROWID;

CREATE TABLE memory (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
  text TEXT NOT NULL CHECK (length(text) BETWEEN 1 AND 4000),
  source TEXT NOT NULL CHECK (source IN ('user','assistant','v063')),
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, deleted_at INTEGER
) STRICT;
CREATE INDEX memory_project ON memory(project_id) WHERE deleted_at IS NULL;

CREATE TABLE share_export (            -- what left the machine; never the content itself
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
  session_id TEXT REFERENCES session(id) ON DELETE SET NULL,
  format TEXT NOT NULL CHECK (format IN ('html','zip','py','r','ipynb','qmd')),
  through_seq INTEGER,
  manifest TEXT NOT NULL CHECK (json_type(manifest) = 'array'),            -- [{path,sha256,size,ref}]
  redaction TEXT NOT NULL CHECK (json_type(redaction) = 'object'),         -- counts and decisions, no values
  file_sha256 TEXT NOT NULL, size INTEGER NOT NULL, app_version TEXT NOT NULL, created_at INTEGER NOT NULL
) STRICT;
CREATE INDEX share_export_session ON share_export(session_id);
CREATE INDEX share_export_project_created ON share_export(project_id, created_at DESC);

CREATE VIRTUAL TABLE search USING fts5(text, content='item', content_rowid='id',
  tokenize='trigram', detail=none, columnsize=0);

CREATE TRIGGER item_seq BEFORE INSERT ON item BEGIN
  SELECT RAISE(ABORT, 'read-only chat: fork it to continue')
   WHERE (SELECT readonly FROM session WHERE id = NEW.session_id) = 1;
  SELECT RAISE(ABORT, 'item.seq must be session.last_seq + 1')
   WHERE NEW.seq IS NOT (SELECT last_seq + 1 FROM session WHERE id = NEW.session_id);
END;
CREATE TRIGGER item_added AFTER INSERT ON item BEGIN
  UPDATE session SET last_seq = NEW.seq, updated_at = max(updated_at, NEW.ts) WHERE id = NEW.session_id;
  INSERT INTO search(rowid, text) SELECT NEW.id, NEW.text WHERE NEW.text IS NOT NULL;
END;
CREATE TRIGGER item_immutable BEFORE UPDATE OF id, session_id, seq, turn_id, ts, actor, kind, text, data,
  blob_sha256, redacted_at ON item
WHEN NOT (ifnull(NEW.redacted_at, 0) > ifnull(OLD.redacted_at, 0)          -- redaction is the only legal edit
  AND NEW.id = OLD.id AND NEW.session_id = OLD.session_id AND NEW.seq = OLD.seq AND NEW.turn_id IS OLD.turn_id
  AND NEW.ts = OLD.ts AND NEW.actor = OLD.actor AND NEW.kind = OLD.kind)
BEGIN SELECT RAISE(ABORT, 'item is append-only'); END;
CREATE TRIGGER item_text_changed AFTER UPDATE OF text ON item BEGIN
  INSERT INTO search(search, rowid, text) SELECT 'delete', OLD.id, OLD.text WHERE OLD.text IS NOT NULL;
  INSERT INTO search(rowid, text) SELECT NEW.id, NEW.text WHERE NEW.text IS NOT NULL;
END;
CREATE TRIGGER item_no_delete BEFORE DELETE ON item
WHEN EXISTS (SELECT 1 FROM session WHERE id = OLD.session_id AND deleted_at IS NULL)
BEGIN SELECT RAISE(ABORT, 'item is append-only'); END;
CREATE TRIGGER item_deleted AFTER DELETE ON item WHEN OLD.text IS NOT NULL BEGIN
  INSERT INTO search(search, rowid, text) VALUES ('delete', OLD.id, OLD.text);
END;
CREATE TRIGGER session_trash_first BEFORE DELETE ON session WHEN OLD.deleted_at IS NULL
BEGIN SELECT RAISE(ABORT, 'set deleted_at before purge'); END;
CREATE TRIGGER run_frozen BEFORE UPDATE OF id, project_id, ledger_no, lang, target, code_sha256, env_sha256, inputs,
  status, error_name, error_sig, output_sha256, result_digest, created_at, ended_at, redacted_at ON run
WHEN OLD.status NOT IN ('queued','running')
  AND NOT (ifnull(NEW.redacted_at, 0) > ifnull(OLD.redacted_at, 0)         -- redaction may swap code and output only
  AND NEW.id = OLD.id AND NEW.project_id = OLD.project_id AND NEW.ledger_no = OLD.ledger_no AND NEW.lang = OLD.lang
  AND NEW.target = OLD.target AND NEW.env_sha256 IS OLD.env_sha256 AND NEW.inputs = OLD.inputs AND NEW.status = OLD.status
  AND NEW.error_name IS OLD.error_name AND NEW.error_sig IS OLD.error_sig AND NEW.result_digest IS OLD.result_digest
  AND NEW.created_at = OLD.created_at AND NEW.ended_at IS OLD.ended_at)
BEGIN SELECT RAISE(ABORT, 'finished run is immutable'); END;
CREATE TRIGGER reported_value_insert BEFORE INSERT ON reported_value
WHEN (SELECT status FROM run WHERE id = NEW.run_id) NOT IN ('queued','running')
BEGIN SELECT RAISE(ABORT, 'run is finished'); END;
CREATE TRIGGER reported_value_update BEFORE UPDATE ON reported_value
WHEN (SELECT status FROM run WHERE id = OLD.run_id) NOT IN ('queued','running')
  AND NOT (
    (SELECT redacted_at FROM run WHERE id = OLD.run_id) IS NOT NULL
    AND NEW.id = OLD.id AND NEW.run_id = OLD.run_id AND NEW.name = OLD.name
    AND NEW.value IS NULL AND NEW.raw <> OLD.raw
  )
BEGIN SELECT RAISE(ABORT, 'run is finished'); END;
CREATE TRIGGER artifact_version_frozen BEFORE UPDATE OF id, artifact_id, version_no, sha256, mime, meta, created_at
  ON artifact_version
BEGIN SELECT RAISE(ABORT, 'artifact version is immutable'); END;
CREATE TRIGGER auto_run_transition BEFORE UPDATE OF state ON auto_run
WHEN NEW.state <> OLD.state AND NOT (
     (OLD.state = 'running' AND NEW.state IN ('waiting','paused','done','cancelled'))
  OR (OLD.state = 'waiting' AND NEW.state IN ('running','paused','cancelled'))
  OR (OLD.state = 'paused' AND NEW.state IN ('running','cancelled')))
BEGIN SELECT RAISE(ABORT, 'illegal auto_run transition'); END;
