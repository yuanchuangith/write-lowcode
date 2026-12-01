"""Project-scoped published writer lookup and bounded, read-only canvas access."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
import time
from contextlib import closing, nullcontext
from pathlib import Path

from .writer_evidence import extract_writer_evidence


SCHEMA_VERSION = 1
MAX_DESIGN_BYTES = 2 * 1024 * 1024
MAX_REFRESH_BYTES = 64 * 1024 * 1024
MAX_REFRESH_DESIGNS = 5000
MAX_INDEX_LOCATORS = 100_000
DIGEST = re.compile(r"[a-f0-9]{64}\Z")


class WriterDesignReader:
    """Read the current copy under the same ordering as the Look repository."""

    def __init__(self, repository):
        self.database = repository.database
        columns = repository._columns("cpm_bizflows_design")
        fields = {
            "design_id": ("id",), "ref_id": ("ref_id",), "is_publish": ("is_publish", "isPublish"),
            "is_deleted": ("isDeleted", "is_deleted"), "data": ("data",),
            "modified_time": ("lastModificationTime", "modified_time", "updateTime"),
            "created_time": ("creationTime", "createTime", "created_time"),
        }
        self.columns = {key: repository._pick(columns, *names, required=key not in {"modified_time", "created_time"})
                        for key, names in fields.items()}

    def read(self, ref_id, version, deadline, max_bytes=MAX_DESIGN_BYTES):
        timeout = int((deadline - time.monotonic()) * 1000)
        if timeout < 100:
            raise TimeoutError("writer_scan_deadline")
        cols = self.columns
        data = f"CONVERT(IFNULL(`{cols['data']}`, '') USING utf8mb4)"
        order = [f"`{cols[key]}` DESC" for key in ("modified_time", "created_time") if cols[key]]
        order.append(f"`{cols['design_id']}` ASC")
        sql = (f"SELECT `{cols['design_id']}` AS design_id, OCTET_LENGTH({data}) AS data_bytes, "
               f"IF(OCTET_LENGTH({data})<=%(max_bytes)s, {data}, NULL) AS data_json "
               f"FROM `cpm_bizflows_design` WHERE `{cols['ref_id']}`=%(ref_id)s "
               f"AND `{cols['is_deleted']}`=0 AND (COALESCE(`{cols['is_publish']}`,0) <> 0)=%(published)s "
               f"ORDER BY {', '.join(order)} LIMIT 1")
        with self.database.session(timeout_ms=min(timeout, 3000)) as session:
            rows, _ = session.query(sql, {"ref_id": ref_id, "published": int(version == "published"),
                                          "max_bytes": min(max_bytes, MAX_DESIGN_BYTES)}, max_rows=1)
        if not rows:
            return {"status": "no_current_design"}
        row = rows[0]
        body = row.get("data_json")
        if not isinstance(body, str):
            return {"status": "design_byte_budget"}
        encoded = body.encode("utf-8")
        if len(encoded) > max_bytes or len(encoded) > MAX_DESIGN_BYTES:
            return {"status": "design_byte_budget"}
        if not row.get("design_id"):
            return {"status": "design_identity_unavailable"}
        return {"status": "read", "design_id": str(row["design_id"]), "data_sha256": hashlib.sha256(encoded).hexdigest(),
                "data_bytes": len(encoded), "data_json": body}


_SCHEMA = """
CREATE TABLE header (value TEXT NOT NULL);
CREATE TABLE designs (
    ref_id TEXT PRIMARY KEY, design_id TEXT NOT NULL, data_sha256 TEXT NOT NULL, gaps TEXT NOT NULL, action TEXT NOT NULL
);
CREATE TABLE writers (
    table_key TEXT NOT NULL, field_key TEXT NOT NULL, ref_id TEXT NOT NULL, locator TEXT NOT NULL
);
CREATE INDEX writer_by_field ON writers (table_key, field_key, ref_id);
CREATE INDEX writer_by_design ON writers (ref_id);
CREATE TABLE uncertainty (table_key TEXT NOT NULL, reason TEXT NOT NULL, PRIMARY KEY (table_key, reason));
"""


def _path(ctx):
    return Path(ctx.persistent_root("actions")) / "published-writers.sqlite"


def _connect_read(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)


def _header(index):
    row = index.execute("SELECT value FROM header LIMIT 1").fetchone()
    value = json.loads(row[0]) if row else {}
    return value if isinstance(value, dict) and value.get("schema_version") == SCHEMA_VERSION else {}


def build_writer_index(ctx, catalog, reader, deadline, *, commit_guard=None):
    """Refresh metadata; unchanged designs reuse prior evidence at the same hash."""
    path = _path(ctx)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".writers-", suffix=".sqlite", dir=path.parent)
    os.close(descriptor)
    previous = None
    status = {"scanned_designs": 0, "reused_designs": 0, "skipped_designs": 0, "source_bytes": 0, "indexed_locations": 0}
    references = {str(action.get("ref_id") or ""): action for action in catalog["actions"]}
    targets = [design for design in catalog["designs"] if design.get("version") == "published"
               and str(design.get("ref_id") or "") in references]
    try:
        if path.is_file():
            try:
                previous = _connect_read(path)
                prior = _header(previous).get("binding", {})
                if (not isinstance(prior, dict) or prior.get("database_scope") != ctx.database_scope
                        or prior.get("profile_revision") != ctx.profile_revision):
                    previous.close()
                    previous = None
            except (sqlite3.Error, ValueError, OSError):
                if previous is not None:
                    previous.close()
                    previous = None
        with closing(sqlite3.connect(temporary)) as index:
            index.executescript(_SCHEMA)
            for position, target in enumerate(targets, 1):
                if (position > MAX_REFRESH_DESIGNS or time.monotonic() + 0.1 >= deadline
                        or status["indexed_locations"] >= MAX_INDEX_LOCATORS):
                    status["skipped_designs"] += len(targets) - position + 1
                    break
                ref_id = str(target.get("ref_id") or "")
                design_id = str(target.get("design_id") or "")
                digest = str(target.get("data_sha256") or "")
                if not ref_id or not design_id or not DIGEST.fullmatch(digest):
                    status["skipped_designs"] += 1
                    continue
                gaps = None
                locators = []
                if previous is not None:
                    prior = previous.execute("SELECT gaps FROM designs WHERE ref_id=? AND design_id=? AND data_sha256=?",
                                             (ref_id, design_id, digest)).fetchone()
                    if prior:
                        gaps = json.loads(prior[0])
                        locators = previous.execute("SELECT table_key, field_key, ref_id, locator FROM writers WHERE ref_id=?", (ref_id,)).fetchall()
                        status["reused_designs"] += 1
                if gaps is None:
                    available = MAX_REFRESH_BYTES - status["source_bytes"]
                    if not isinstance(target.get("data_length"), int) or not 0 < target["data_length"] <= min(available, MAX_DESIGN_BYTES):
                        status["skipped_designs"] += 1
                        continue
                    try:
                        result = reader.read(ref_id, "published", deadline, available)
                        status["source_bytes"] += result.get("data_bytes", 0)
                        if result["status"] != "read" or (result["design_id"], result["data_sha256"]) != (design_id, digest):
                            status["skipped_designs"] += 1
                            continue
                        writers, gaps = extract_writer_evidence(result["data_json"])
                    except (ValueError, TimeoutError, RuntimeError, RecursionError):
                        status["skipped_designs"] += 1
                        continue
                    locators = [
                        (row["table"], row["field"].casefold(), ref_id, json.dumps(row, ensure_ascii=False)) for row in writers
                    ]
                if status["indexed_locations"] + len(locators) > MAX_INDEX_LOCATORS:
                    status["skipped_designs"] += 1
                    continue
                index.executemany("INSERT INTO writers VALUES (?,?,?,?)", locators)
                status["indexed_locations"] += len(locators)
                index.executemany("INSERT OR IGNORE INTO uncertainty VALUES (?,?)", gaps)
                action = {key: str(references[ref_id][key])[:160] for key in ("ref_id", "action_code", "action_name", "action_type", "page_id")
                          if references[ref_id].get(key) is not None}
                index.execute("INSERT INTO designs VALUES (?,?,?,?,?)", (ref_id, design_id, digest,
                             json.dumps(gaps, ensure_ascii=False), json.dumps(action, ensure_ascii=False)))
                status["scanned_designs"] += 1
            status.update({"catalog_designs": len(targets), "scan_complete": status["skipped_designs"] == 0})
            index.execute("INSERT INTO header VALUES (?)", (json.dumps({
                "schema_version": SCHEMA_VERSION, "binding": ctx.binding(), "generation": ctx.refresh_generation,
                "completed_at": catalog["completed_at"], "coverage": status,
            }, ensure_ascii=False),))
            index.commit()
        if previous is not None:
            previous.close()
            previous = None
        with commit_guard if commit_guard is not None else nullcontext():
            os.replace(temporary, path)
        return {"status": "ready" if status["scan_complete"] else "partial", **status}
    finally:
        if previous is not None:
            previous.close()
        Path(temporary).unlink(missing_ok=True)


def lookup_writer_index(ctx, table, field, limit):
    """Read at most limit+1 matching actions from the active generation."""
    path = _path(ctx)
    if not path.is_file():
        return {"status": "index_unavailable"}
    try:
        with closing(_connect_read(path)) as index:
            deadline = time.monotonic() + 0.2
            index.set_progress_handler(lambda: time.monotonic() >= deadline, 2000)
            header = _header(index)
            if header.get("generation") != ctx.refresh_generation or header.get("binding") != ctx.binding():
                return {"status": "index_stale"}
            rows = index.execute("""SELECT d.design_id, d.data_sha256, d.action FROM (
                SELECT DISTINCT ref_id FROM writers WHERE table_key=? AND field_key=? ORDER BY ref_id LIMIT ?
            ) matched JOIN designs d ON d.ref_id=matched.ref_id ORDER BY d.ref_id""",
                                 (table, field.casefold(), limit + 1)).fetchall()
            unresolved = index.execute("SELECT DISTINCT reason FROM uncertainty WHERE table_key IN ('', ?) ORDER BY reason LIMIT 50",
                                       (table,)).fetchall()
            candidates = [(json.loads(action), design_id, digest) for design_id, digest, action in rows[:limit]]
            coverage, completed_at = header["coverage"], header["completed_at"]
    except (OSError, sqlite3.Error, ValueError, KeyError):
        return {"status": "index_unavailable"}
    return {"status": "read", "candidates": candidates, "has_more": len(rows) > limit,
            "coverage": coverage, "completed_at": completed_at, "unresolved": [reason for reason, in unresolved]}
