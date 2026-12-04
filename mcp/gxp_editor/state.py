from __future__ import annotations

import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from .action_context import canonical_action_code
from .config import load_config, runtime_root
from .hashing import sha256_json


class StateError(RuntimeError):
    pass


def assert_session_database_scope(session: dict[str, Any], database_config=None) -> None:
    """Keep an existing editing flow on the database where it was opened."""
    from .handoff_store import environment_scope

    scope = session.get("database_scope") or ""
    if not scope:
        from .connection_settings import active_settings
        if active_settings() is not None:
            raise StateError(
                "This legacy edit session has no database binding. Return to its original "
                "connection settings to handle it, or release its local occupancy and start a new session."
            )
        return
    current = database_config if database_config is not None else load_config().database
    if scope != environment_scope(current):
        raise StateError(
            "The database connection changed after this edit session was opened. "
            "Restore the original connection to continue this session, or start a new session."
        )


ACTIVE_STATES = (
    "locked",
    "planned",
    "awaiting_approval",
    "saved",
    "saved_state_pending",
    "verified",
    "restore_pending",
)

_UNSET_PLAN = object()


def saved_verification(session: dict[str, Any], transaction: dict[str, Any]) -> dict[str, Any] | None:
    """Return historical save evidence only for this finished transaction."""
    if (session["state"] != "finished" or transaction["state"] != "saved"
            or session.get("transaction_id") != transaction["id"]
            or transaction["session_id"] != session["id"]):
        return None
    try:
        message = json.loads(transaction.get("message") or "{}")
    except (TypeError, ValueError):
        return None
    receipt = message.get("saved_verification") if isinstance(message, dict) else None
    if (not isinstance(receipt, dict) or receipt.get("scope") not in {"committed_draft_snapshot", "current_draft_snapshot"}
            or receipt.get("design_id") != session["design_id"]
            or not all(receipt.get(key) for key in ("content_hash", "relation_hash", "verified_at"))):
        return None
    return receipt


class StateStore:
    def __init__(self, path: Path | None = None):
        override = os.environ.get("GXP_LOWCODE_EDITOR_STATE")
        self.path = path or (Path(override).expanduser().resolve() if override
                             else runtime_root() / "state" / "editor.sqlite3")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
            connection.commit()
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connection() as db:
            db.executescript(
                """
CREATE TABLE IF NOT EXISTS sessions (
  id TEXT PRIMARY KEY,
  ref_id TEXT NOT NULL,
  design_id TEXT NOT NULL,
  action_code TEXT NOT NULL,
  action_name TEXT NOT NULL,
  state TEXT NOT NULL,
  baseline_json TEXT NOT NULL,
  backup_id TEXT NOT NULL,
  compiler_hash TEXT NOT NULL,
  plan_id TEXT,
  transaction_id TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS plans (
  id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  status TEXT NOT NULL,
  artifact_path TEXT NOT NULL,
  base_hash TEXT NOT NULL,
  new_hash TEXT NOT NULL,
  compiler_hash TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS transactions (
  id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  plan_id TEXT,
  kind TEXT NOT NULL,
  state TEXT NOT NULL,
  artifact_path TEXT NOT NULL,
  message TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
"""
            )
            db.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(sessions)")}
            if "session_mode" not in columns:
                db.execute("ALTER TABLE sessions ADD COLUMN session_mode TEXT NOT NULL DEFAULT 'edit'")
            if "conversation_id" not in columns:
                db.execute("ALTER TABLE sessions ADD COLUMN conversation_id TEXT NOT NULL DEFAULT ''")
            if "owner_revision" not in columns:
                db.execute("ALTER TABLE sessions ADD COLUMN owner_revision INTEGER NOT NULL DEFAULT 0")
            if "queue_id" not in columns:
                db.execute("ALTER TABLE sessions ADD COLUMN queue_id TEXT NOT NULL DEFAULT ''")
            if "database_scope" not in columns:
                db.execute("ALTER TABLE sessions ADD COLUMN database_scope TEXT NOT NULL DEFAULT ''")
            db.execute("CREATE TABLE IF NOT EXISTS conversations (id TEXT PRIMARY KEY, label TEXT NOT NULL, created_at TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS session_closures (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, snapshot_json TEXT NOT NULL, created_at TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS edit_queues (id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, created_at TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS edit_queue_items (queue_id TEXT NOT NULL, session_id TEXT PRIMARY KEY, owner_revision INTEGER NOT NULL, position INTEGER NOT NULL, context_json TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS review_spec_checkpoints (session_id TEXT PRIMARY KEY, payload_json TEXT NOT NULL, sha256 TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS graph_reviews (transaction_id TEXT PRIMARY KEY, outcome TEXT NOT NULL, revision INTEGER NOT NULL, proposal_sha256 TEXT NOT NULL, graph_revision INTEGER, updated_at TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS graph_review_declines (transaction_id TEXT NOT NULL, proposal_sha256 TEXT NOT NULL, PRIMARY KEY(transaction_id, proposal_sha256))")
            db.execute("CREATE TABLE IF NOT EXISTS transaction_evidence (transaction_id TEXT PRIMARY KEY, payload_json TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS queue_runtime (queue_id TEXT PRIMARY KEY, revision INTEGER NOT NULL DEFAULT 0, generation INTEGER NOT NULL DEFAULT 0, launch_token TEXT NOT NULL DEFAULT '', launch_state TEXT NOT NULL DEFAULT 'idle')")
            if "reserved_revision" not in {row["name"] for row in db.execute("PRAGMA table_info(queue_runtime)")}:
                db.execute("ALTER TABLE queue_runtime ADD COLUMN reserved_revision INTEGER NOT NULL DEFAULT -1")
            db.execute("INSERT OR IGNORE INTO queue_runtime(queue_id) SELECT id FROM edit_queues")
            for operation in ("INSERT", "UPDATE", "DELETE"):
                reference = "OLD" if operation == "DELETE" else "NEW"
                db.execute(f"CREATE TRIGGER IF NOT EXISTS queue_items_{operation.lower()} AFTER {operation} ON edit_queue_items BEGIN UPDATE queue_runtime SET revision=revision+1 WHERE queue_id={reference}.queue_id; END")
            db.execute("CREATE TRIGGER IF NOT EXISTS queue_item_old_membership AFTER UPDATE OF queue_id ON edit_queue_items WHEN OLD.queue_id<>NEW.queue_id BEGIN UPDATE queue_runtime SET revision=revision+1 WHERE queue_id=OLD.queue_id; END")
            db.execute("CREATE TRIGGER IF NOT EXISTS queue_session_revision AFTER UPDATE OF state,plan_id,transaction_id,owner_revision,conversation_id,queue_id ON sessions BEGIN UPDATE queue_runtime SET revision=revision+1 WHERE queue_id=OLD.queue_id OR queue_id=NEW.queue_id; END")
            db.execute("CREATE TRIGGER IF NOT EXISTS queue_transaction_revision AFTER UPDATE OF state ON transactions BEGIN UPDATE queue_runtime SET revision=revision+1 WHERE queue_id IN (SELECT queue_id FROM sessions WHERE id=NEW.session_id); END")

    @staticmethod
    def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return dict(row) if row is not None else None

    def create_conversation(self, label: str = "") -> dict[str, str]:
        if not isinstance(label, str) or len(label) > 120:
            raise StateError("对话名称须为不超过 120 个字符的文本。")
        conversation_id = uuid.uuid4().hex
        with self._connection() as db:
            db.execute("INSERT INTO conversations VALUES (?,?,?)", (conversation_id, label.strip(), datetime.now().isoformat(timespec="seconds")))
        return {"conversation_id": conversation_id, "label": label.strip()}

    def _conversation_exists(self, db, conversation_id: str) -> None:
        if not isinstance(conversation_id, str) or len(conversation_id) > 128:
            raise StateError("对话标记无效。")
        if conversation_id and not db.execute("SELECT 1 FROM conversations WHERE id=?", (conversation_id,)).fetchone():
            raise StateError("对话标记不存在，请先调用 create_conversation。")

    def create_edit_queue(self, conversation_id: str) -> str:
        if not conversation_id:
            raise StateError("连续审批需要已注册的 conversation_id。")
        queue_id = uuid.uuid4().hex
        with self._connection() as db:
            self._conversation_exists(db, conversation_id)
            db.execute("INSERT INTO edit_queues VALUES (?,?,?)", (queue_id, conversation_id, datetime.now().isoformat(timespec="seconds")))
            db.execute("INSERT INTO queue_runtime(queue_id) VALUES (?)", (queue_id,))
        return queue_id

    @staticmethod
    def _assert_queue_owner(db, queue_id: str, conversation_id: str) -> None:
        queue = db.execute("SELECT conversation_id FROM edit_queues WHERE id=?", (queue_id,)).fetchone()
        if not queue or queue["conversation_id"] != conversation_id:
            raise StateError("审批队列不存在或属于其他对话。")

    def edit_queue(self, queue_id: str, conversation_id: str) -> list[dict[str, Any]]:
        with self._connection() as db:
            self._assert_queue_owner(db, queue_id, conversation_id)
            rows = db.execute("""
SELECT s.id,s.ref_id,s.design_id,s.action_code,s.action_name,s.state,s.plan_id,s.transaction_id,
       s.conversation_id,s.owner_revision,s.queue_id,s.database_scope,i.owner_revision AS queued_owner_revision,i.position,i.context_json,
       t.state AS transaction_state, t.artifact_path, p.status AS plan_status
FROM edit_queue_items i JOIN sessions s ON s.id=i.session_id
LEFT JOIN transactions t ON t.id=s.transaction_id
LEFT JOIN plans p ON p.id=s.plan_id
WHERE i.queue_id=? ORDER BY i.position
""", (queue_id,)).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["action_context"] = json.loads(item.pop("context_json"))
            result.append(item)
        return result

    @staticmethod
    def _assert_owner(session, conversation_id: str | None, owner_revision: int | None = None) -> None:
        if session is None:
            raise StateError("会话不存在。")
        if conversation_id is not None and session["conversation_id"] != conversation_id:
            raise StateError("此流程属于其他对话，当前对话不能操作；请用会话标记显式接手。")
        if owner_revision is not None and session["owner_revision"] != owner_revision:
            raise StateError("会话归属已经变更，请重新读取会话。")

    def graph_review(self, transaction_id: str) -> dict[str, Any]:
        with self._connection() as db:
            row = db.execute("SELECT * FROM graph_reviews WHERE transaction_id=?", (transaction_id,)).fetchone()
        return dict(row) if row else {"transaction_id": transaction_id, "outcome": "unreviewed",
                                     "revision": 0, "proposal_sha256": "", "graph_revision": None}

    def record_graph_review(self, transaction_id: str, outcome: str, *, conversation_id: str,
                            expected_revision: int, proposal_sha256: str = "",
                            graph_revision: int | None = None, reconsider_declined: bool = False) -> dict[str, Any]:
        """Record metadata about an observed review; never records consent or writes Look."""
        if outcome not in {"no_difference", "proposed", "declined", "pending_publication", "recorded"}:
            raise StateError("Unsupported graph review outcome")
        if type(expected_revision) is not int or expected_revision < 0:
            raise StateError("Graph review expected_revision must be a nonnegative integer")
        if not isinstance(proposal_sha256, str) or (proposal_sha256 and
                (len(proposal_sha256) != 64 or any(c not in "0123456789abcdef" for c in proposal_sha256))):
            raise StateError("Graph proposal must use a SHA-256 fingerprint, never a proposal body")
        if graph_revision is not None and (type(graph_revision) is not int or graph_revision < 0):
            raise StateError("graph_revision must be a nonnegative integer")
        if type(reconsider_declined) is not bool or reconsider_declined and outcome != "proposed":
            raise StateError("Only an explicit user request may reopen a declined proposal as proposed")
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            transaction = db.execute("SELECT * FROM transactions WHERE id=?", (transaction_id,)).fetchone()
            session = db.execute("SELECT * FROM sessions WHERE id=?", (transaction["session_id"],)).fetchone() if transaction else None
            self._assert_owner(session, conversation_id)
            if (session["state"] != "finished" or transaction["state"] != "saved"
                    or session["transaction_id"] != transaction_id):
                raise StateError("Graph review requires this session's current verified, released save")
            row = db.execute("SELECT * FROM graph_reviews WHERE transaction_id=?", (transaction_id,)).fetchone()
            previous = dict(row) if row else {"revision": 0, "proposal_sha256": "", "outcome": "unreviewed"}
            if previous["revision"] != expected_revision:
                raise StateError("Graph review changed; read its current revision before updating")
            proposal = proposal_sha256 or (previous["proposal_sha256"] if outcome != "no_difference" else "")
            if outcome in {"proposed", "declined", "recorded"} and not proposal:
                raise StateError("This outcome requires the concrete proposal's SHA-256 fingerprint")
            if outcome == "declined" and (previous["outcome"] not in {"proposed", "declined", "pending_publication"}
                                         or proposal != previous["proposal_sha256"]):
                raise StateError("Only the previously presented proposal can be marked declined")
            if outcome in {"proposed", "recorded"} and db.execute(
                    "SELECT 1 FROM graph_review_declines WHERE transaction_id=? AND proposal_sha256=?",
                    (transaction_id, proposal)).fetchone():
                if not reconsider_declined:
                    raise StateError("The user declined this unchanged proposal; do not ask again or record it as written")
                db.execute("DELETE FROM graph_review_declines WHERE transaction_id=? AND proposal_sha256=?", (transaction_id, proposal))
            if outcome == "recorded" and graph_revision is None:
                raise StateError("A recorded result requires the graph revision returned by Look")
            if row and (row["outcome"], row["proposal_sha256"], row["graph_revision"]) == (outcome, proposal, graph_revision):
                return dict(row)
            now = datetime.now().isoformat(timespec="seconds")
            result = {"transaction_id": transaction_id, "outcome": outcome,
                      "revision": expected_revision + 1, "proposal_sha256": proposal,
                      "graph_revision": graph_revision, "updated_at": now}
            db.execute("INSERT INTO graph_reviews VALUES (?,?,?,?,?,?) ON CONFLICT(transaction_id) DO UPDATE SET outcome=excluded.outcome, revision=excluded.revision, proposal_sha256=excluded.proposal_sha256, graph_revision=excluded.graph_revision, updated_at=excluded.updated_at",
                       (transaction_id, outcome, result["revision"], proposal, graph_revision, now))
            if outcome == "declined":
                db.execute("INSERT OR IGNORE INTO graph_review_declines VALUES (?,?)", (transaction_id, proposal))
            return result

    def active_session(self, conversation_id: str | None = None) -> dict[str, Any] | None:
        placeholders = ",".join("?" for _ in ACTIVE_STATES)
        with self._connection() as db:
            owner_filter = " AND conversation_id=?" if conversation_id is not None else ""
            values = (*ACTIVE_STATES, conversation_id) if conversation_id is not None else ACTIVE_STATES
            return self._row(db.execute(f"SELECT * FROM sessions WHERE state IN ({placeholders}){owner_filter} ORDER BY created_at LIMIT 1", values).fetchone())

    def target_session(self, design_id: str, ref_id: str) -> dict[str, Any] | None:
        placeholders = ",".join("?" for _ in ACTIVE_STATES)
        with self._connection() as db:
            return self._row(db.execute(f"""SELECT s.id,s.conversation_id,s.state,s.created_at,s.database_scope,
                c.label AS owner_label FROM sessions s LEFT JOIN conversations c ON c.id=s.conversation_id
                WHERE s.state IN ({placeholders}) AND (s.design_id=? OR s.ref_id=?) LIMIT 1""",
                (*ACTIVE_STATES, design_id, ref_id)).fetchone())

    def latest_write_for_target(self, design_id: str, ref_id: str, database_scope: str,
                                transaction_id: str | None = None) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """Find the newest saved write without silently skipping an already restored save."""
        sql = """SELECT s.*, t.id AS tx_id, t.session_id AS tx_session_id, t.plan_id AS tx_plan_id,
                        t.kind AS tx_kind, t.state AS tx_state, t.artifact_path AS tx_artifact_path,
                        t.message AS tx_message, t.created_at AS tx_created_at, t.updated_at AS tx_updated_at
                 FROM sessions s JOIN transactions t ON t.session_id=s.id
                 WHERE s.design_id=? AND s.ref_id=? AND s.database_scope=? AND t.kind='write'
                   AND t.state IN ('saved','saved_state_pending','executing','failed','closed_unverified')"""
        parameters: list[Any] = [design_id, ref_id, database_scope]
        if transaction_id is not None:
            sql += " AND t.id=?"
            parameters.append(transaction_id)
        sql += " ORDER BY t.rowid DESC LIMIT 1"
        with self._connection() as db:
            row = db.execute(sql, parameters).fetchone()
        if not row:
            return None
        values = dict(row)
        session = {key: value for key, value in values.items() if not key.startswith("tx_")}
        session["baseline"] = json.loads(session.pop("baseline_json"))
        transaction = {
            "id": values["tx_id"], "session_id": values["tx_session_id"],
            "plan_id": values["tx_plan_id"], "kind": values["tx_kind"], "state": values["tx_state"],
            "artifact_path": values["tx_artifact_path"], "message": values["tx_message"],
            "created_at": values["tx_created_at"], "updated_at": values["tx_updated_at"],
        }
        return session, transaction

    def create_session(self, draft: dict[str, Any], backup_id: str, compiler_hash: str, *, session_mode: str = "edit", conversation_id: str = "", queue_id: str = "", database_scope: str = "") -> dict[str, Any]:
        if session_mode not in {"edit", "reference_repair"}:
            raise StateError("Unsupported session mode")
        if database_scope and (not isinstance(database_scope, str) or len(database_scope) != 64
                               or any(character not in "0123456789abcdef" for character in database_scope)):
            raise StateError("Database scope must be a SHA-256 fingerprint")
        now = datetime.now().isoformat(timespec="seconds")
        session_id = uuid.uuid4().hex
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._conversation_exists(db, conversation_id)
            if queue_id:
                self._assert_queue_owner(db, queue_id, conversation_id)
            placeholders = ",".join("?" for _ in ACTIVE_STATES)
            active = db.execute(f"SELECT id, ref_id FROM sessions WHERE state IN ({placeholders}) AND ((conversation_id=? AND (?='' OR queue_id!=?)) OR design_id=? OR ref_id=?) LIMIT 1", (*ACTIVE_STATES, conversation_id, queue_id, queue_id, str(draft["id"]), str(draft["ref_id"]))).fetchone()
            if active:
                raise StateError(f"Another edit session is active: {active['id']} ref_Id={active['ref_id']}")
            metadata = draft.get("metadata") or {}
            db.execute(
                """
INSERT INTO sessions
(id,ref_id,design_id,action_code,action_name,state,baseline_json,backup_id,
 compiler_hash,plan_id,transaction_id,created_at,updated_at,session_mode,conversation_id,queue_id,database_scope)
VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
""",
                (
                    session_id,
                    str(draft["ref_id"]),
                    str(draft["id"]),
                    canonical_action_code(draft),
                    str(metadata.get("action_name") or draft.get("name") or ""),
                    "locked",
                    json.dumps(draft, ensure_ascii=False),
                    backup_id,
                    compiler_hash,
                    None,
                    None,
                    now,
                    now,
                    session_mode,
                    conversation_id,
                    queue_id,
                    database_scope,
                ),
            )
            if queue_id:
                from .action_context import action_context
                position = db.execute("SELECT COALESCE(MAX(position),0)+1 FROM edit_queue_items WHERE queue_id=?", (queue_id,)).fetchone()[0]
                db.execute("INSERT INTO edit_queue_items VALUES (?,?,?,?,?)", (queue_id, session_id, 0, position, json.dumps(action_context(draft), ensure_ascii=False)))
        return self.get_session(session_id)

    def get_session(self, session_id: str, *, include_baseline: bool = True) -> dict[str, Any]:
        with self._connection() as db:
            row = self._row(db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone())
        if not row:
            raise StateError(f"Session {session_id!r} was not found")
        baseline_json = row.pop("baseline_json")
        if include_baseline:
            row["baseline"] = json.loads(baseline_json)
        return row

    def finish_no_changes(self, session_id: str, *, conversation_id: str,
                          owner_revision: int, require_no_checkpoint: bool = False) -> bool:
        """Release a fresh no-op only; never discard a concurrent or older plan."""
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            session = db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
            self._assert_owner(session, conversation_id, owner_revision)
            allowed_states = {"locked", "finished"} if require_no_checkpoint else {"locked"}
            if (session["state"] not in allowed_states or session["plan_id"] or session["transaction_id"]
                    or db.execute("SELECT 1 FROM plans WHERE session_id=?", (session_id,)).fetchone()
                    or db.execute("SELECT 1 FROM transactions WHERE session_id=?", (session_id,)).fetchone()
                    or require_no_checkpoint and db.execute("SELECT 1 FROM review_spec_checkpoints WHERE session_id=?", (session_id,)).fetchone()):
                return False
            if session["state"] == "finished":
                return True
            db.execute("UPDATE sessions SET state='finished',updated_at=? WHERE id=?",
                       (datetime.now().isoformat(timespec="seconds"), session_id))
        return True

    @staticmethod
    def _review_spec_payload(session, spec):
        baseline = json.loads(session["baseline_json"])
        return {"schema_version": 1, "session_id": session["id"],
                "baseline_content_hash": baseline["content_hash"], "compiler_hash": session["compiler_hash"],
                "spec": spec}

    def review_spec_checkpoint(self, session_id: str, *, conversation_id: str = "", owner_revision: int | None = None):
        """Requirements survive disposable candidate files; this is not approval."""
        with self._connection() as db:
            session = db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
            self._assert_owner(session, conversation_id, owner_revision)
            row = db.execute("SELECT payload_json,sha256 FROM review_spec_checkpoints WHERE session_id=?", (session_id,)).fetchone()
            if row is None:
                return None
            try:
                payload = json.loads(row["payload_json"])
                if (not isinstance(payload, dict) or not isinstance(payload.get("spec"), dict)
                        or sha256_json(payload) != row["sha256"]
                        or payload != self._review_spec_payload(session, payload["spec"])):
                    raise ValueError("checkpoint mismatch")
            except (ValueError, TypeError, KeyError) as exc:
                raise StateError("已确认要求的独立记录损坏或基线不匹配；请重新确认完整修改范围，不可清空旧要求重试。") from exc
        return {"spec": payload["spec"], "sha256": row["sha256"]}

    def save_review_spec_checkpoint(self, session_id: str, spec: dict[str, Any], *, expected_sha256: str | None,
                                    conversation_id: str = "", owner_revision: int | None = None):
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            session = db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
            self._assert_owner(session, conversation_id, owner_revision)
            if session["state"] not in {"locked", "planned"}:
                raise StateError("当前会话不能变更已确认要求。")
            current = db.execute("SELECT sha256 FROM review_spec_checkpoints WHERE session_id=?", (session_id,)).fetchone()
            if (current["sha256"] if current else None) != expected_sha256:
                raise StateError("已确认要求被另一请求更新，请重新读取后规划。")
            payload = self._review_spec_payload(session, spec)
            encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False)
            if len(encoded.encode("utf-8")) > 2 * 1024 * 1024:
                raise StateError("已确认要求记录超过 2 MiB。")
            fingerprint = sha256_json(payload)
            db.execute("INSERT OR REPLACE INTO review_spec_checkpoints VALUES (?,?,?)", (session_id, encoded, fingerprint))
        return fingerprint

    def update_session(self, session_id: str, state: str, *, conversation_id: str | None = "", owner_revision: int | None = None, expected_states: tuple[str, ...] | None = None, expected_transaction_id: str | None = None, **fields: Any) -> None:
        allowed = {"plan_id", "transaction_id"}
        assignments = ["state=?", "updated_at=?"]
        values: list[Any] = [state, datetime.now().isoformat(timespec="seconds")]
        for key, value in fields.items():
            if key not in allowed:
                raise StateError(f"Unsupported session field: {key}")
            assignments.append(f"{key}=?")
            values.append(value)
        values.append(session_id)
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            session = db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
            self._assert_owner(session, conversation_id, owner_revision)
            if expected_states is not None and session["state"] not in expected_states:
                raise StateError("会话状态已变化，请重新核对后操作。")
            if expected_transaction_id is not None and session["transaction_id"] != expected_transaction_id:
                raise StateError("当前审批流程已变化，请重新核对后操作。")
            db.execute(f"UPDATE sessions SET {', '.join(assignments)} WHERE id=?", values)

    def _assert_review_checkpoint(self, db, session, expected_sha256):
        if expected_sha256 is _UNSET_PLAN:
            return
        row = db.execute("SELECT payload_json,sha256 FROM review_spec_checkpoints WHERE session_id=?", (session["id"],)).fetchone()
        if expected_sha256 is None and row is None:
            return
        try:
            payload = json.loads(row["payload_json"]) if row else None
            if (not row or row["sha256"] != expected_sha256 or sha256_json(payload) != expected_sha256
                    or payload != self._review_spec_payload(session, payload["spec"])):
                raise ValueError("checkpoint changed")
        except (ValueError, KeyError, TypeError) as exc:
            raise StateError("已确认要求已变化或损坏，请按当前要求重新生成计划。") from exc

    def create_plan(self, session_id: str, artifact_path: str, base_hash: str, new_hash: str, compiler_hash: str, *, conversation_id: str | None = "", owner_revision: int | None = None, initial_status: str = "ready", expected_plan_id: Any = _UNSET_PLAN, expected_review_checkpoint: Any = _UNSET_PLAN) -> str:
        if initial_status not in {"ready", "blocked"}:
            raise StateError("A new plan must be ready or blocked")
        plan_id = uuid.uuid4().hex
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            session = db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
            self._assert_owner(session, conversation_id, owner_revision)
            if not session or session["state"] not in {"locked", "planned"}:
                raise StateError("Session can no longer be planned")
            if expected_plan_id is not _UNSET_PLAN and session["plan_id"] != expected_plan_id:
                raise StateError("Current plan changed while this candidate was being generated; retry from the current plan")
            self._assert_review_checkpoint(db, session, expected_review_checkpoint)
            db.execute("UPDATE plans SET status='superseded' WHERE session_id=? AND status IN ('ready','blocked')", (session_id,))
            db.execute(
                "INSERT INTO plans VALUES (?,?,?,?,?,?,?,?)",
                (plan_id, session_id, initial_status, artifact_path, base_hash, new_hash, compiler_hash, datetime.now().isoformat(timespec="seconds")),
            )
            db.execute("UPDATE sessions SET state='planned', plan_id=?, updated_at=? WHERE id=?",
                       (plan_id, datetime.now().isoformat(timespec="seconds"), session_id))
        return plan_id

    def get_plan(self, plan_id: str) -> dict[str, Any]:
        with self._connection() as db:
            row = self._row(db.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone())
        if not row:
            raise StateError(f"Plan {plan_id!r} was not found")
        return row

    def update_plan_status(self, plan_id: str, status: str) -> None:
        with self._connection() as db:
            affected = db.execute("UPDATE plans SET status=? WHERE id=?", (status, plan_id)).rowcount
        if affected != 1:
            raise StateError(f"Plan {plan_id!r} was not found")

    def create_transaction(
        self,
        session_id: str,
        plan_id: str | None,
        kind: str,
        artifact_path: str,
        *,
        transaction_id: str | None = None,
        conversation_id: str | None = "",
        owner_revision: int | None = None,
        expected_review_checkpoint: Any = _UNSET_PLAN,
        expected_finished_save: dict[str, Any] | None = None,
    ) -> str:
        transaction_id = transaction_id or uuid.uuid4().hex
        now = datetime.now().isoformat(timespec="seconds")
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            active = db.execute(
                "SELECT id FROM transactions WHERE session_id=? AND state IN ('awaiting_approval','executing') LIMIT 1",
                (session_id,),
            ).fetchone()
            if active:
                raise StateError(f"Session already has an active approval transaction: {active['id']}")
            session = db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
            self._assert_owner(session, conversation_id, owner_revision)
            if expected_finished_save is not None and session["state"] != "finished":
                raise StateError("Completed save changed while preparing restoration; inspect the current session")
            allowed = {"planned"} if kind == "write" else {"saved", "saved_state_pending", "verified"}
            if kind == "restore" and session["state"] == "finished":
                previous = db.execute("SELECT * FROM transactions WHERE id=?", (session["transaction_id"],)).fetchone()
                receipt = saved_verification(dict(session), dict(previous)) if previous else None
                if not receipt or receipt != expected_finished_save:
                    raise StateError("Finished restore requires the unchanged verified save receipt")
                placeholders = ",".join("?" for _ in ACTIVE_STATES)
                conflict = db.execute(
                    f"SELECT id FROM sessions WHERE id!=? AND state IN ({placeholders}) "
                    "AND (conversation_id=? OR design_id=? OR ref_id=?) LIMIT 1",
                    (session_id, *ACTIVE_STATES, session["conversation_id"], session["design_id"], session["ref_id"]),
                ).fetchone()
                if conflict:
                    raise StateError(f"Another edit session is active: {conflict['id']}; finish it before restoring")
                later_save = db.execute(
                    "SELECT s.id FROM sessions s JOIN transactions t ON t.session_id=s.id "
                    "WHERE s.rowid>(SELECT rowid FROM sessions WHERE id=?) "
                    "AND s.database_scope=? AND (s.design_id=? OR s.ref_id=?) "
                    "AND t.state IN ('saved','saved_state_pending') LIMIT 1",
                    (session_id, session["database_scope"], session["design_id"], session["ref_id"]),
                ).fetchone()
                if later_save:
                    raise StateError("The draft has a later saved editing session; review its current backup before restoring")
                allowed.add("finished")
            if not session or session["state"] not in allowed or (kind == "write" and session["plan_id"] != plan_id):
                raise StateError("Session can no longer enter approval")
            self._assert_review_checkpoint(db, session, expected_review_checkpoint)
            db.execute(
                "INSERT INTO transactions VALUES (?,?,?,?,?,?,?,?,?)",
                (transaction_id, session_id, plan_id, kind, "awaiting_approval", artifact_path, "", now, now),
            )
            db.execute("UPDATE sessions SET state=?, transaction_id=?, updated_at=? WHERE id=?",
                       ("awaiting_approval" if kind == "write" else "restore_pending", transaction_id, now, session_id))
            if kind == "write":
                affected = db.execute("UPDATE plans SET status='frozen' WHERE id=? AND session_id=? AND status='ready'", (plan_id, session_id)).rowcount
                if affected != 1:
                    raise StateError("Plan is no longer ready for approval")
        return transaction_id

    def claim_transaction(self, transaction_id: str) -> None:
        """Serialize execution against manual cancellation across processes."""
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            session = db.execute("SELECT s.queue_id FROM sessions s JOIN transactions t ON t.session_id=s.id WHERE t.id=?", (transaction_id,)).fetchone()
            if session and session["queue_id"]:
                from .queue_protocol import validate_in
                validate_in(db, session["queue_id"])
                member = db.execute("SELECT s.owner_revision,s.conversation_id,q.conversation_id AS queue_owner,i.owner_revision AS queued_revision "
                    "FROM sessions s JOIN transactions t ON t.session_id=s.id JOIN edit_queue_items i ON i.session_id=s.id "
                    "JOIN edit_queues q ON q.id=i.queue_id WHERE t.id=? AND i.queue_id=s.queue_id", (transaction_id,)).fetchone()
                if not member or member["owner_revision"] != member["queued_revision"] or member["conversation_id"] != member["queue_owner"]:
                    raise StateError("Queue membership or ownership changed; execution was blocked")
            affected = db.execute(
                "UPDATE transactions SET state='executing', updated_at=? WHERE id=? AND state='awaiting_approval' "
                "AND session_id IN (SELECT id FROM sessions WHERE state IN ('awaiting_approval','restore_pending') AND transaction_id=?)",
                (datetime.now().isoformat(timespec="seconds"), transaction_id, transaction_id),
            ).rowcount
            if affected != 1:
                raise StateError("Transaction is no longer awaiting approval; execution was blocked")

    def finish_verified_save(self, transaction_id: str, *, content_hash: str, relation_hash: str,
                             conversation_id: str, owner_revision: int, commit_confirmed: bool = False) -> dict[str, Any]:
        """Atomically retain post-commit verification evidence and release its session."""
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            transaction = db.execute("SELECT * FROM transactions WHERE id=?", (transaction_id,)).fetchone()
            if not transaction or transaction["state"] != "saved":
                raise StateError("Only a committed save can finish verification")
            session = db.execute("SELECT * FROM sessions WHERE id=?", (transaction["session_id"],)).fetchone()
            self._assert_owner(session, conversation_id, owner_revision)
            if session["transaction_id"] != transaction_id or session["state"] not in {"saved", "verified"}:
                raise StateError("Session changed before save verification could finish")
            receipt = {"design_id": session["design_id"],
                       "content_hash": content_hash, "relation_hash": relation_hash,
                       "verified_at": datetime.now().isoformat(timespec="milliseconds")}
            evidence_row = db.execute("SELECT payload_json FROM transaction_evidence WHERE transaction_id=?", (transaction_id,)).fetchone()
            from .execution_evidence import execution_evidence
            try:
                observation = json.loads(evidence_row[0]) if evidence_row else None
            except (TypeError, ValueError):
                observation = None
            evidence = execution_evidence(dict(transaction), observation=observation)
            if commit_confirmed:
                evidence.update({"schema_version": 1, "execution_outcome": "confirmed", "executed": True,
                                 "commit_evidence": "executor_commit_acknowledged"})
            evidence.update({"verification_scope": "committed_draft_snapshot" if evidence["executed"] else "current_draft_snapshot",
                             "current_matches_candidate": True})
            receipt = {**evidence, **receipt,
                       "scope": "committed_draft_snapshot" if evidence["executed"] else "current_draft_snapshot"}
            db.execute("INSERT INTO transaction_evidence VALUES (?,?) ON CONFLICT(transaction_id) DO UPDATE SET payload_json=excluded.payload_json",
                       (transaction_id, json.dumps(receipt, ensure_ascii=False)))
            message = {"saved_verification": receipt}
            if transaction["message"]:
                message["previous_message"] = transaction["message"]
            db.execute("UPDATE transactions SET message=?,updated_at=? WHERE id=?",
                       (json.dumps(message, ensure_ascii=False), receipt["verified_at"], transaction_id))
            db.execute("UPDATE sessions SET state='finished',updated_at=? WHERE id=?",
                       (receipt["verified_at"], session["id"]))
        return receipt

    @staticmethod
    def _cancellation_snapshot(db, session) -> dict[str, Any]:
        snapshot = {"session": {key: session[key] for key in (
            "id", "action_code", "action_name", "state", "conversation_id", "owner_revision",
            "plan_id", "transaction_id", "backup_id", "updated_at")},
            "plans": [dict(row) for row in db.execute(
                "SELECT * FROM plans WHERE session_id=? ORDER BY id", (session["id"],))],
            "transactions": [dict(row) for row in db.execute(
                "SELECT * FROM transactions WHERE session_id=? ORDER BY id", (session["id"],))]}
        return {**snapshot, "fingerprint": sha256_json(snapshot)}

    def cancellation_snapshot(self, session_id: str, *, conversation_id: str = "") -> dict[str, Any]:
        with self._connection() as db:
            db.execute("BEGIN")
            session = db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
            self._assert_owner(session, conversation_id, None)
            return self._cancellation_snapshot(db, session)

    @staticmethod
    def _require_chat_cancellable(snapshot: dict[str, Any]) -> None:
        from .approval import load_artifact
        session, transactions = snapshot["session"], snapshot["transactions"]
        if session["state"] not in {"locked", "planned", "awaiting_approval"}:
            raise StateError("聊天取消仅适用于未执行的编辑计划和审批；保存、恢复或结果不明的流程需核验处理。")
        if session["transaction_id"] and not any(row["id"] == session["transaction_id"] for row in transactions):
            raise StateError("当前审批记录缺失，请使用会话处理窗口核对。")
        for transaction in transactions:
            if transaction["kind"] != "write" or transaction["state"] not in {
                "awaiting_approval", "cancelled", "failed_no_write", "rolled_back", "not_applied",
            }:
                raise StateError("执行已经开始或结果尚未确认，不能通过聊天取消。")
            if transaction["state"] == "awaiting_approval":
                try:
                    artifact = load_artifact(transaction["artifact_path"])
                except (OSError, ValueError):
                    continue
                if isinstance(artifact, dict) and (artifact.get("execution_started") or artifact.get("executed")):
                    raise StateError("Execution has already started; the session cannot be aborted")

    def abort_session(self, session_id: str, *, conversation_id: str | None = "", owner_revision: int | None = None,
                      expected_fingerprint: str | None = None, user_confirmation: str = "") -> None:
        """Cancel from the human UI or a snapshot-bound explicit chat confirmation."""
        from .approval import load_artifact

        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            session = db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
            self._assert_owner(session, conversation_id, owner_revision)
            if expected_fingerprint is not None:
                if not isinstance(user_confirmation, str) or not user_confirmation.strip() or len(user_confirmation) > 2000:
                    raise StateError("需要用户对本次具体取消操作的明确确认原文。")
                snapshot = self._cancellation_snapshot(db, session)
                if snapshot["fingerprint"] != expected_fingerprint:
                    raise StateError("会话、计划或审批已变化，请重新展示取消范围并取得用户确认。")
                self._require_chat_cancellable(snapshot)
            if not session or session["state"] not in {"locked", "planned", "awaiting_approval", "restore_pending"}:
                raise StateError("Only an unexecuted edit session can be aborted")
            transactions = db.execute("SELECT * FROM transactions WHERE session_id=?", (session_id,)).fetchall()
            for transaction in transactions:
                # A completed save predating an unexecuted restore is history,
                # not a running transaction. Keep it and restore its pointer below.
                if session["state"] == "restore_pending" and transaction["id"] != session["transaction_id"]:
                    if transaction["state"] in {"saved", "saved_state_pending"}:
                        continue
                if transaction["state"] in {"cancelled", "failed_no_write", "rolled_back", "not_applied"}:
                    continue
                # Older writers classified this pre-write concurrency rejection as
                # generic failed. This exact branch runs before any business SQL.
                if transaction["state"] == "failed" and transaction["message"] in {
                    "The draft content changed after planning; transaction was not executed",
                    "The draft modification timestamp changed after planning",
                    "Database account mode or grants changed after approval planning",
                }:
                    artifact = load_artifact(transaction["artifact_path"])
                    if not artifact.get("executed"):
                        db.execute("UPDATE transactions SET state='failed_no_write' WHERE id=?", (transaction["id"],))
                        continue
                if transaction["state"] != "awaiting_approval":
                    raise StateError("Execution has been attempted or its result is uncertain; verify before releasing the session")
                try:
                    artifact = load_artifact(transaction["artifact_path"])
                except (OSError, ValueError):
                    # Pending execution must read a valid artifact before it can
                    # claim the transaction; SQLite serializes cancellation/claim.
                    continue
                if not isinstance(artifact, dict):
                    continue
                if artifact.get("execution_started") or artifact.get("executed"):
                    raise StateError("Execution has already started; the session cannot be aborted")
            now = datetime.now().isoformat(timespec="seconds")
            if expected_fingerprint is not None:
                audit = {"event": "user_authorized_cancellation", "confirmation_channel": "chat",
                         "user_confirmation": user_confirmation, "snapshot": snapshot,
                         "verified": False, "business_data_written": False}
                db.execute("INSERT INTO session_closures VALUES (?,?,?,?)",
                           (uuid.uuid4().hex, session_id, json.dumps(audit, ensure_ascii=False), now))
            db.execute("UPDATE transactions SET state='cancelled', message=?, updated_at=? WHERE session_id=? AND state='awaiting_approval'",
                       ("User authorized cancellation in chat" if expected_fingerprint is not None else "User manually aborted the edit session", now, session_id))
            db.execute("UPDATE plans SET status='cancelled' WHERE session_id=? AND status IN ('ready','blocked','frozen')", (session_id,))
            if session["state"] == "restore_pending":
                previous = db.execute("SELECT id,state FROM transactions WHERE session_id=? AND state IN ('saved','saved_state_pending') ORDER BY created_at DESC, rowid DESC LIMIT 1", (session_id,)).fetchone()
                if not previous:
                    raise StateError("恢复审批缺少原保存记录，请先核对会话结果。")
                db.execute("UPDATE sessions SET state=?, transaction_id=?, updated_at=? WHERE id=?",
                           (previous["state"], previous["id"], now, session_id))
            else:
                db.execute("UPDATE sessions SET state='aborted', updated_at=? WHERE id=?", (now, session_id))

    def release_failed_transaction(self, transaction_id: str, outcome: str, message: str) -> None:
        """Release only failures proven not written or rolled back; retain the audit."""
        if outcome not in {"failed_no_write", "rolled_back"}:
            raise StateError("A confirmed no-write or rollback outcome is required")
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            transaction = db.execute("SELECT * FROM transactions WHERE id=?", (transaction_id,)).fetchone()
            if not transaction or transaction["state"] != "executing":
                raise StateError("Only the executing transaction can record its confirmed failure")
            now = datetime.now().isoformat(timespec="seconds")
            db.execute("UPDATE transactions SET state=?, message=?, updated_at=? WHERE id=?",
                       (outcome, message, now, transaction_id))
            db.execute("UPDATE plans SET status='cancelled' WHERE session_id=? AND status IN ('ready','blocked','frozen')",
                       (transaction["session_id"],))
            db.execute("UPDATE sessions SET state=?, updated_at=? WHERE id=? AND transaction_id=?",
                       (outcome, now, transaction["session_id"], transaction_id))
            if transaction["kind"] == "restore":
                previous = db.execute("SELECT id,state FROM transactions WHERE session_id=? AND state IN ('saved','saved_state_pending') ORDER BY created_at DESC,rowid DESC LIMIT 1", (transaction["session_id"],)).fetchone()
                if previous:
                    db.execute("UPDATE sessions SET state=?,transaction_id=?,updated_at=? WHERE id=?",
                               (previous["state"], previous["id"], now, transaction["session_id"]))

    def archive_session(self, session_id: str, *, conversation_id: str, owner_revision: int,
                        expected_session_state: str, expected_transaction_id: str | None,
                        expected_transaction_state: str | None, expected_fingerprint: str | None = None,
                        user_confirmation: str = "") -> None:
        """Local closure only; caller holds window/executor locks and checks processes."""
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            session = db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
            self._assert_owner(session, conversation_id, owner_revision)
            confirmed_snapshot = None
            if expected_fingerprint is not None:
                if not isinstance(user_confirmation, str) or not user_confirmation.strip() or len(user_confirmation) > 2000:
                    raise StateError("需要用户对本次保留数据并释放本地流程的明确确认原文。")
                confirmed_snapshot = self._cancellation_snapshot(db, session)
                if confirmed_snapshot["fingerprint"] != expected_fingerprint:
                    raise StateError("会话、计划或审批已变化，请重新展示本地释放范围并取得用户确认。")
            if session["state"] not in ACTIVE_STATES or session["state"] != expected_session_state or session["transaction_id"] != expected_transaction_id:
                raise StateError("会话状态或审批流程已变化，请重新打开处理窗口。")
            transaction = db.execute("SELECT * FROM transactions WHERE id=?", (expected_transaction_id,)).fetchone()
            if (transaction["state"] if transaction else None) != expected_transaction_state:
                raise StateError("事务状态已变化，请重新打开处理窗口。")
            transactions = [dict(row) for row in db.execute("SELECT * FROM transactions WHERE session_id=?", (session_id,))]
            now = datetime.now().isoformat(timespec="seconds")
            snapshot = {"session_state": session["state"], "transaction_id": session["transaction_id"],
                        "conversation_id": conversation_id, "owner_revision": owner_revision, "transactions": transactions,
                        "verified": False, "business_data_written": False,
                        "reason": "User chose to retain current database data and release local occupancy without asserting execution success"}
            if confirmed_snapshot is not None:
                snapshot.update({"event": "user_authorized_local_release", "confirmation_channel": "chat",
                                 "user_confirmation": user_confirmation, "confirmation_snapshot": confirmed_snapshot})
            db.execute("INSERT INTO session_closures VALUES (?,?,?,?)", (uuid.uuid4().hex, session_id, json.dumps(snapshot, ensure_ascii=False), now))
            db.execute("UPDATE transactions SET state='closed_unverified',updated_at=? WHERE session_id=? AND state IN ('awaiting_approval','executing','failed','saved_state_pending')", (now, session_id))
            db.execute("UPDATE plans SET status='cancelled' WHERE session_id=? AND status IN ('ready','blocked','frozen')", (session_id,))
            db.execute("UPDATE sessions SET state='closed_unverified',updated_at=? WHERE id=?", (now, session_id))

    def reconcile_transaction(self, transaction_id: str, expected_state: str, outcome: str, message: str, *, conversation_id: str | None = "", owner_revision: int | None = None) -> None:
        """Record a database snapshot result while recovery holds the executor lock."""
        if outcome not in {"saved", "not_applied", "closed_changed"}:
            raise StateError("Unsupported recovery outcome")
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            transaction = db.execute("SELECT * FROM transactions WHERE id=?", (transaction_id,)).fetchone()
            if not transaction or transaction["state"] != expected_state:
                raise StateError("事务状态已改变，请重新核对。")
            session = db.execute("SELECT * FROM sessions WHERE id=?", (transaction["session_id"],)).fetchone()
            self._assert_owner(session, conversation_id, owner_revision)
            if not session or session["transaction_id"] != transaction_id or session["state"] not in ACTIVE_STATES:
                raise StateError("会话已结束或当前事务已改变。")
            now = datetime.now().isoformat(timespec="seconds")
            db.execute("UPDATE transactions SET state=?,message=?,updated_at=? WHERE id=?", (outcome, message, now, transaction_id))
            try:
                evidence = json.loads(message)
            except (TypeError, ValueError):
                evidence = None
            if isinstance(evidence, dict) and evidence.get("schema_version") == 1:
                self._record_execution_observation(db, dict(transaction), evidence)
            db.execute("UPDATE plans SET status='cancelled' WHERE session_id=? AND status IN ('ready','blocked','frozen')", (transaction["session_id"],))
            db.execute("UPDATE sessions SET state=?,updated_at=? WHERE id=?", ("verified" if outcome == "saved" else outcome, now, transaction["session_id"]))

    def transfer_session(self, session_id: str, conversation_id: str, *, expected_owner: str, expected_revision: int, expected_transaction_id: str | None = None, executor_idle: bool = False, queue_id: str = "") -> dict[str, Any]:
        """Caller holds the window and executor locks before changing ownership."""
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._conversation_exists(db, conversation_id)
            if queue_id:
                self._assert_queue_owner(db, queue_id, conversation_id)
            session = db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
            self._assert_owner(session, expected_owner, expected_revision)
            if session["transaction_id"] != expected_transaction_id:
                raise StateError("审批流程已变化，请重新接手。")
            finished_save = False
            if session["state"] == "finished" and not session["queue_id"] and session["transaction_id"]:
                transaction = db.execute("SELECT * FROM transactions WHERE id=?", (session["transaction_id"],)).fetchone()
                finished_save = bool(transaction and transaction["kind"] in {"write", "restore"}
                                     and saved_verification(dict(session), dict(transaction)))
            if session["state"] not in ACTIVE_STATES and not finished_save:
                raise StateError("已结束的会话无需接手，请新建编辑会话。")
            if finished_save and queue_id:
                raise StateError("已完成保存的回滚来源不能加入新的审批队列。")
            active = db.execute("""SELECT s.id FROM sessions s
                LEFT JOIN edit_queue_items i ON i.session_id=s.id
                WHERE s.conversation_id=? AND s.id!=?
                AND s.state IN ('locked','planned','awaiting_approval','saved','saved_state_pending','verified','restore_pending')
                AND (?='' OR s.queue_id!=? OR i.queue_id IS NULL OR i.queue_id!=? OR i.owner_revision!=s.owner_revision)""",
                (conversation_id, session_id, queue_id, queue_id, queue_id)).fetchone()
            if active:
                raise StateError("当前对话已有其他编辑会话，请先结束它。")
            if session["transaction_id"]:
                transaction = db.execute("SELECT state FROM transactions WHERE id=?", (session["transaction_id"],)).fetchone()
                if transaction and transaction["state"] == "executing" and not executor_idle:
                    raise StateError("审批流程正在执行，不能转交。")
            if (session["conversation_id"] != conversation_id
                    or queue_id and session["queue_id"] != queue_id):
                db.execute("UPDATE sessions SET conversation_id=?,queue_id=?,owner_revision=owner_revision+1,updated_at=? WHERE id=?",
                    (conversation_id, queue_id or session["queue_id"], datetime.now().isoformat(timespec="seconds"), session_id))
            if queue_id:
                from .action_context import action_context
                revision = db.execute("SELECT owner_revision FROM sessions WHERE id=?", (session_id,)).fetchone()[0]
                member = db.execute("SELECT * FROM edit_queue_items WHERE session_id=?", (session_id,)).fetchone()
                if not member or member["queue_id"] != queue_id or member["owner_revision"] != revision:
                    position = db.execute("SELECT COALESCE(MAX(position),0)+1 FROM edit_queue_items WHERE queue_id=?", (queue_id,)).fetchone()[0]
                    context = member["context_json"] if member else json.dumps(action_context(json.loads(session["baseline_json"])), ensure_ascii=False)
                    if member:
                        db.execute("UPDATE edit_queue_items SET queue_id=?,owner_revision=?,position=?,context_json=? WHERE session_id=?",
                            (queue_id, revision, position, context, session_id))
                    else:
                        db.execute("INSERT INTO edit_queue_items VALUES (?,?,?,?,?)",
                            (queue_id, session_id, revision, position, context))
        return self.get_session(session_id, include_baseline=False)

    def get_transaction(self, transaction_id: str) -> dict[str, Any]:
        with self._connection() as db:
            row = self._row(db.execute("SELECT * FROM transactions WHERE id=?", (transaction_id,)).fetchone())
        if not row:
            raise StateError(f"Transaction {transaction_id!r} was not found")
        return row

    def execution_observation(self, transaction_id: str) -> dict[str, Any] | None:
        with self._connection() as db:
            row = db.execute("SELECT payload_json FROM transaction_evidence WHERE transaction_id=?", (transaction_id,)).fetchone()
        try:
            value = json.loads(row[0]) if row else None
        except (TypeError, ValueError):
            return None
        from .execution_evidence import _observation
        return _observation(value)

    @staticmethod
    def _record_execution_observation(db, transaction, evidence):
        """Retain attribution independently of mutable status/message fields."""
        from .execution_evidence import execution_evidence
        row = db.execute("SELECT payload_json FROM transaction_evidence WHERE transaction_id=?", (transaction["id"],)).fetchone()
        try:
            previous = json.loads(row[0]) if row else None
        except (TypeError, ValueError):
            previous = None
        old = execution_evidence(transaction, observation=previous)
        fresh = execution_evidence(transaction, observation=evidence)
        # Snapshot observations can update the current match flags but cannot
        # invent a commit or erase a previously confirmed executor receipt.
        if previous is not None or old["executed"]:
            for key in ("execution_outcome", "executed", "commit_evidence"):
                fresh[key] = old[key]
        db.execute("INSERT INTO transaction_evidence VALUES (?,?) ON CONFLICT(transaction_id) DO UPDATE SET payload_json=excluded.payload_json",
                   (transaction["id"], json.dumps(fresh, ensure_ascii=False)))
        return fresh

    def record_execution_observation(self, transaction_id: str, evidence: dict[str, Any]) -> dict[str, Any]:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            transaction = db.execute("SELECT * FROM transactions WHERE id=?", (transaction_id,)).fetchone()
            if not transaction:
                raise StateError("Transaction was not found")
            return self._record_execution_observation(db, dict(transaction), evidence)

    def session_transactions(self, session_id: str) -> list[dict[str, Any]]:
        with self._connection() as db:
            return [dict(row) for row in db.execute("SELECT * FROM transactions WHERE session_id=? ORDER BY id", (session_id,))]

    def update_transaction(self, transaction_id: str, state: str, message: str = "") -> None:
        with self._connection() as db:
            db.execute(
                "UPDATE transactions SET state=?, message=?, updated_at=? WHERE id=?",
                (state, message, datetime.now().isoformat(timespec="seconds"), transaction_id),
            )
