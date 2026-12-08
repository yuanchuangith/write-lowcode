from __future__ import annotations

import json
import hmac
import re
from typing import Any

from .db import DatabaseSession, EditorDatabase
from .hashing import design_content_hash, json_default, sha256_text
from .single_row_checker import check_statement_list


class RepositoryError(RuntimeError):
    pass


def _clean(row: dict[str, Any]) -> dict[str, Any]:
    return {key: json.loads(json.dumps(value, default=json_default)) for key, value in row.items()}


def _flag(value: Any) -> bool:
    if isinstance(value, bytes):
        return bool(int.from_bytes(value, "big"))
    return bool(value)


class EditorRepository:
    REQUIRED_INDEXES = {
        "cpm_bizflows_design": ["ref_Id", "is_publish", "isDeleted", "version"],
        "cpm_bizflows_design_relation_data": ["design_Id", "action_data_Id"],
    }

    def __init__(self, database: EditorDatabase):
        self.database = database

    def resolve_action(self, identifier: str, session: DatabaseSession, *, application_id: str = "") -> dict[str, Any]:
        identifier = (identifier or "").strip()
        if not identifier or len(identifier) > 128:
            raise ValueError("identifier must be 1-128 characters")
        rows: list[dict[str, Any]] = []
        sources = (
            (
                "public",
                "cpm_public_flows",
                "name",
                "NULL",
            ),
            (
                "form",
                "cpm_bizflows",
                "`describe`",
                "page_id",
            ),
        )
        for action_type, table, name_column, page_column in sources:
            app_filter = ""
            app_params = ()
            if action_type == "form" and application_id:
                app_filter = (
                    " AND EXISTS (SELECT 1 FROM inbiz_page page WHERE page.IsDeleted=0 AND page.AppId=%s"
                    " AND (page.Id=flow.page_id OR page.OutId=flow.page_id OR page.Route=flow.page_id))"
                )
                app_params = (application_id,)
            for column in ("id", "code"):
                sql = (
                    f"SELECT %s AS action_type, id AS ref_id, code AS action_code, "
                    f"{name_column} AS action_name, {page_column} AS page_id "
                    f"FROM `{table}` AS flow WHERE isDeleted=0 AND `{column}`=%s{app_filter} LIMIT 2"
                )
                rows.extend(session.query(sql, (action_type, identifier, *app_params), max_rows=2))
        unique = {(str(row["action_type"]), str(row["ref_id"])): row for row in rows}
        rows = list(unique.values())
        if not rows:
            raise RepositoryError(f"Action {identifier!r} was not found")
        if len(rows) != 1:
            raise RepositoryError(f"Action identifier {identifier!r} is ambiguous")
        metadata = _clean(rows[0])
        if metadata.get("action_type") == "form":
            metadata.update(self._page_context(str(metadata.get("page_id") or ""), session,
                                               **({"application_id": application_id} if application_id else {})))
        return metadata

    @staticmethod
    def _page_context(page_identifier: str, session: DatabaseSession, *, application_id: str = "") -> dict[str, Any]:
        if not page_identifier:
            return {"page_resolution": "missing"}
        # Catalog identity is exact (ID/OutId/Route), never a fuzzy name match.
        # Resolve translations in a subquery so duplicate language rows cannot
        # make one page appear to be multiple different pages.
        sql = """
SELECT page.Id AS page_record_id, page.OutId AS page_out_id, page.Route AS page_route, page.AppId AS application_id,
       page.SiteOutId AS site_out_id, page.ParentId AS parent_id, page.IsGroup AS is_group,
       page.Name AS raw_name,
       COALESCE(NULLIF((
           SELECT language.LangText FROM inbiz_language language
           WHERE language.`Key` = CASE
               WHEN page.Name LIKE %(multilingual_name_pattern)s
               THEN SUBSTRING_INDEX(page.Name,'global.',-1) ELSE page.Name END
             AND language.KindCode='zh-cn' AND language.InUse=1
             AND (language.AppId=page.AppId OR language.AppId IS NULL OR language.AppId='')
           ORDER BY CASE WHEN language.AppId=page.AppId THEN 0 ELSE 1 END LIMIT 1
       ), ''), page.Name) AS form_name
FROM inbiz_page page
"""
        params = {"page_id": page_identifier, "multilingual_name_pattern": "{multilingual}global.%"}
        identity_scope = "WHERE page.IsDeleted=0\n"
        if application_id:
            identity_scope += "AND page.AppId=%(application_id)s\n"
            params["application_id"] = application_id
        try:
            rows = session.query(
                sql + identity_scope + "AND (page.Id=%(page_id)s OR page.OutId=%(page_id)s) LIMIT 2",
                params, max_rows=2,
            )
            route_match = not rows
            if route_match:
                rows = session.query(
                    sql + identity_scope + "AND page.Route=%(page_id)s LIMIT 3",
                    params, max_rows=3,
                )
        except Exception:
            # A missing catalog read grant must not turn a name guess into fact.
            # Keep this optional display lookup independent of draft edit rights.
            return {"page_resolution": "unavailable"}
        if not rows:
            return {"page_resolution": "missing"}
        if len(rows) == 1:
            page = _clean(rows[0])
        elif route_match and len(rows) == 2:
            groups = [row for row in rows if type(row.get("is_group")) is int and row["is_group"] == 1]
            pages = [row for row in rows if type(row.get("is_group")) is int and row["is_group"] == 0]
            if len(groups) != 1 or len(pages) != 1:
                return {"page_resolution": "ambiguous"}
            group, page = groups[0], pages[0]
            same_owner = (
                bool(group.get("application_id"))
                and group.get("application_id") == page.get("application_id")
                and bool(group.get("site_out_id"))
                and group.get("site_out_id") == page.get("site_out_id")
            )
            exact_route = group.get("page_route") == page_identifier and page.get("page_route") == page_identifier
            parent_matches = bool(group.get("page_out_id")) and page.get("parent_id") == group.get("page_out_id")
            if not (same_owner and exact_route and parent_matches):
                return {"page_resolution": "ambiguous"}
            page = _clean(page)
        else:
            return {"page_resolution": "ambiguous"}
        if str(page.get("form_name") or "").startswith("{multilingual}"):
            page["form_name"] = ""
        return {**page, "page_resolution": "resolved" if page.get("form_name") else "unknown"}

    def current_published_fingerprint(self, ref_id: str) -> dict[str, str] | None:
        with self.database.read_session() as session:
            rows = session.query(
                """SELECT id AS design_id, SHA2(CONVERT(IFNULL(data,'') USING utf8mb4),256) AS data_sha256,
       SHA2(CONVERT(IFNULL(csharp_code,'') USING utf8mb4),256) AS csharp_sha256
FROM cpm_bizflows_design
WHERE ref_Id=%s AND isDeleted=0 AND COALESCE(is_publish,0)<>0
ORDER BY lastModificationTime DESC, creationTime DESC, id ASC LIMIT 1""",
                (ref_id,), max_rows=1,
            )
        return _clean(rows[0]) if rows else None

    def _draft_select(self) -> str:
        return """
SELECT id, ref_Id AS ref_id, code, name, `describe`, data, js_code, csharp_code,
       version, is_publish, isDeleted, creatorId, lastModifierId, department,
       creationTime, lastModificationTime AS last_modification_time, cpm_app_id
FROM cpm_bizflows_design
"""

    def load_draft_by_identifier(self, identifier: str, *, application_id: str = "") -> dict[str, Any]:
        with self.database.read_session() as session:
            metadata = self.resolve_action(identifier, session, **({"application_id": application_id} if application_id else {}))
            rows = session.query(
                self._draft_select()
                + " WHERE ref_Id=%(ref_id)s AND is_publish=0 AND isDeleted=0"
                + " ORDER BY version DESC, lastModificationTime DESC LIMIT 2",
                {"ref_id": metadata["ref_id"]},
                max_rows=2,
            )
            if len(rows) != 1:
                raise RepositoryError(
                    f"Expected exactly one active draft for ref_Id={metadata['ref_id']}; found {len(rows)}"
                )
            draft = _clean(rows[0])
            relations = self._relations(str(draft["id"]), session)
        if _flag(draft.get("is_publish")) or _flag(draft.get("isDeleted")):
            raise RepositoryError("Resolved design is not an active unpublished draft")
        try:
            draft["data_json"] = json.loads(str(draft.get("data") or "{}"))
        except json.JSONDecodeError as exc:
            raise RepositoryError(f"Draft data JSON is invalid: {exc}") from exc
        draft["metadata"] = metadata
        draft["content_hash"] = design_content_hash(draft)
        draft["relations"] = relations
        return draft

    def load_draft_by_id(self, design_id: str, *, for_update: bool = False, session: DatabaseSession | None = None) -> dict[str, Any]:
        suffix = " FOR UPDATE" if for_update else ""
        sql = self._draft_select() + " WHERE id=%(design_id)s" + suffix

        def load(active: DatabaseSession) -> dict[str, Any]:
            row = active.one(sql, {"design_id": design_id})
            if not row:
                raise RepositoryError(f"Draft design {design_id!r} was not found")
            draft = _clean(row)
            draft["content_hash"] = design_content_hash(draft)
            return draft

        if session is not None:
            return load(session)
        with self.database.read_session() as active:
            return load(active)

    def load_relations(self, design_id: str) -> list[dict[str, Any]]:
        with self.database.read_session() as session:
            return self._relations(design_id, session)

    def _relations(
        self, design_id: str, session: DatabaseSession, *, for_update: bool = False,
    ) -> list[dict[str, Any]]:
        rows = session.query(
            """
SELECT id, isDeleted, creatorId, creationTime, department, lastModifierId,
       lastModificationTime, org_id, org_name,
       action_data_Id AS action_data_id, design_Id AS design_id, data
FROM cpm_bizflows_design_relation_data
WHERE design_Id=%(design_id)s
ORDER BY action_data_Id, id
LIMIT 1001
""" + (" FOR UPDATE" if for_update else ""),
            {"design_id": design_id},
            max_rows=1000,
        )
        return [_clean(row) for row in rows]

    def _require_language_storage(self, session: DatabaseSession) -> None:
        indexes = session.query("SHOW INDEX FROM `inbiz_language`", max_rows=500)
        if not self._unique_id_indexes(indexes):
            raise RepositoryError("已阻止新增：inbiz_language.Id 未确认有单列唯一索引。")
        key_indexes: dict[str, list[dict[str, Any]]] = {}
        for row in indexes:
            key_indexes.setdefault(str(row.get("Key_name") or ""), []).append(row)
        if not any(
                str(ordered[0].get("Column_name") or "").lower() == "key" and ordered[0].get("Sub_part") is None
                for ordered in (sorted(parts, key=lambda row: int(row.get("Seq_in_index") or 0))
                                for parts in key_indexes.values()) if ordered):
            raise RepositoryError("已阻止新增：inbiz_language.Key 缺少可用于并发范围锁的索引。")
        engine = session.one(
            "SELECT ENGINE AS engine FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s",
            ("inbiz_language",),
        )
        if not engine or str(engine.get("engine") or "").casefold() != "innodb":
            raise RepositoryError("已阻止新增：inbiz_language 必须使用 InnoDB 才能安全锁定缺失 Key。")

    def check_multilingual_entries(
        self, entries: list[dict[str, Any]], *, application_id: str, session: DatabaseSession,
    ) -> None:
        """Validate new key rows and reject keys already used by any application."""
        if not isinstance(application_id, str) or not application_id.strip() or not isinstance(entries, list) or not entries:
            raise RepositoryError("Multilingual entries require an application and at least one key")
        self._require_language_storage(session)
        if len(application_id) > 50:
            raise RepositoryError("Multilingual application id exceeds the platform column limit")
        seen_keys: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) != {"key", "site_type", "kind_items"}:
                raise RepositoryError("Multilingual entry fields are invalid")
            key = entry["key"]
            if not isinstance(key, str) or not re.fullmatch(r"i18n-[a-z0-9]{8}", key) or key in seen_keys:
                raise RepositoryError("Multilingual key is invalid or duplicated")
            seen_keys.add(key)
            if type(entry["site_type"]) is not int or entry["site_type"] != 1:
                raise RepositoryError("Multilingual site type is invalid")
            items = entry["kind_items"]
            if not isinstance(items, list) or len(items) < 2:
                raise RepositoryError("Multilingual entries require at least two locales")
            codes: set[str] = set()
            for item in items:
                if (not isinstance(item, dict) or set(item) != {"kind_code", "kind_name", "lang_text"}
                        or not isinstance(item.get("kind_code"), str)
                        or not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", item["kind_code"])
                        or item["kind_code"] in codes
                        or not isinstance(item.get("kind_name"), str) or not item["kind_name"].strip()
                        or len(item["kind_name"]) > 100
                        or not isinstance(item.get("lang_text"), str) or not item["lang_text"].strip()
                        or len(item["lang_text"]) > 500):
                    raise RepositoryError("Multilingual locale fields are invalid")
                codes.add(item["kind_code"])
                self._require_language_kind(application_id, item["kind_code"], item["kind_name"], session)
            if "zh-cn" not in codes:
                raise RepositoryError("Multilingual entries require zh-cn")
            found = session.query(
                "SELECT Id AS id FROM inbiz_language WHERE `Key`=%s LIMIT 2",
                (key,), max_rows=2,
            )
            if found:
                raise RepositoryError("已阻止新增：该多语言 Key 已存在记录，不能覆盖或复用。")

    @staticmethod
    def _require_language_kind(application_id: str, code: str, name: str | None, session: DatabaseSession) -> None:
        kinds = session.query(
            "SELECT Code AS code, Name AS name FROM inbiz_languagekind "
            "WHERE AppId=%s AND Code=%s LIMIT 2",
            (application_id, code), max_rows=2,
        )
        if len(kinds) != 1 or (name is not None and kinds[0].get("name") != name):
            raise RepositoryError("Multilingual locale code or name is not configured for the selected application")

    def language_rows(self, expected_rows: list[dict[str, Any]], session: DatabaseSession) -> list[dict[str, Any]]:
        """Read every row for each approved Key, including rows owned by other apps."""
        keys = sorted({str(row["key"]) for row in expected_rows})
        actual = []
        for key in keys:
            rows = session.query(
                """SELECT Id AS id, `Key` AS language_key, KindCode AS kind_code, LangText AS lang_text,
       AppId AS app_id, SiteType AS site_type, Type AS language_type, InUse AS in_use,
       CreateOriginType AS create_origin_type, IsCustomized AS is_customized
FROM inbiz_language WHERE `Key`=%s ORDER BY KindCode, Id""",
                (key,), max_rows=1000,
            )
            for row in rows:
                actual.append({
                    "id": row.get("id"), "key": row.get("language_key"), "kind_code": row.get("kind_code"),
                    "lang_text": row.get("lang_text"), "app_id": row.get("app_id"),
                    "site_type": row.get("site_type"), "type": row.get("language_type"),
                    "in_use": row.get("in_use"), "create_origin_type": row.get("create_origin_type"),
                    "is_customized": row.get("is_customized"),
                })
        return sorted(actual, key=lambda row: (str(row["key"]), str(row["kind_code"])))

    def check_multilingual_targets(
        self, statements: list[dict[str, Any]], session: DatabaseSession, *, for_update: bool = False,
    ) -> None:
        """Check approved language INSERT targets; lock missing keys only in a write transaction."""
        checks = [check for check in check_statement_list(statements) if check["table"] == "inbiz_language"]
        if not checks:
            return
        self._require_language_storage(session)
        suffix = " FOR UPDATE" if for_update else ""
        for key in sorted({check["key"] for check in checks}):
            existing = session.query(
                "SELECT Id AS id FROM inbiz_language WHERE `Key`=%s LIMIT 2" + suffix,
                (key,), max_rows=2,
            )
            if existing:
                raise RepositoryError("已阻止新增：该多语言 Key 已存在记录，不能覆盖或复用。")
        for app_id, code in sorted({(check["application_id"], check["kind_code"]) for check in checks}):
            self._require_language_kind(app_id, code, None, session)
        for check in checks:
            existing = session.query(
                "SELECT Id AS id FROM inbiz_language WHERE Id=%s LIMIT 2" + suffix,
                (check["row_id"],), max_rows=2,
            )
            if existing:
                raise RepositoryError("已阻止修改：待新增的唯一 ID 已存在。")

    def index_status(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        with self.database.read_session() as session:
            for table, required in self.REQUIRED_INDEXES.items():
                rows = session.query(f"SHOW INDEX FROM `{table}`", max_rows=500)
                grouped: dict[str, list[tuple[int, str]]] = {}
                for row in rows:
                    grouped.setdefault(str(row.get("Key_name")), []).append(
                        (int(row.get("Seq_in_index") or 0), str(row.get("Column_name") or ""))
                    )
                indexes = {
                    name: [column for _, column in sorted(columns)]
                    for name, columns in grouped.items()
                }
                matching = [name for name, columns in indexes.items() if columns[: len(required)] == required]
                unique_id = self._unique_id_indexes(rows)
                result[table] = {
                    "required_columns": required,
                    "matching_indexes": matching,
                    "ready": bool(matching) and bool(unique_id),
                    "unique_id_indexes": unique_id,
                    "indexes": indexes,
                }
        return result

    @staticmethod
    def _unique_id_indexes(rows: list[dict[str, Any]]) -> list[str]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            grouped.setdefault(str(row.get("Key_name") or ""), []).append(row)
        return [name for name, entries in grouped.items()
                if len(entries) == 1 and str(entries[0].get("Column_name") or "").lower() == "id"
                and entries[0].get("Non_unique") in (0, "0") and entries[0].get("Sub_part") is None]

    def check_statement_targets(self, statements: list[dict[str, Any]], session: DatabaseSession) -> None:
        """Check and lock every target before the first DML in the transaction."""
        checks = check_statement_list(statements)
        language_checks = [check for check in checks if check["table"] == "inbiz_language"]
        if language_checks:
            self.check_multilingual_targets(statements, session, for_update=True)
        regular_checks = [check for check in checks if check["table"] != "inbiz_language"]
        for table in sorted({check["table"] for check in regular_checks}):
            indexes = session.query(f"SHOW INDEX FROM `{table}`", max_rows=500)
            if not self._unique_id_indexes(indexes):
                raise RepositoryError(f"已阻止修改：{table}.id 未确认有单列唯一索引，不能保证只修改一条数据。")
        for check in regular_checks:
            table = check["table"]
            rows = session.query(f"SELECT id FROM `{table}` WHERE id=%s LIMIT 2 FOR UPDATE", [check["row_id"]], max_rows=2)
            if check["operation"] == "insert":
                if rows:
                    raise RepositoryError("已阻止修改：待新增的唯一 ID 已存在。")
            elif len(rows) != 1:
                raise RepositoryError(f"已阻止修改：唯一 ID 实际匹配 {len(rows)} 条数据，必须恰好匹配 1 条。")
            if table == "cpm_bizflows_design_relation_data" and check["operation"] != "insert":
                owned = session.query(f"SELECT id FROM `{table}` WHERE id=%s AND design_Id=%s LIMIT 2 FOR UPDATE",
                                      [check["row_id"], check["design_id"]], max_rows=2)
                if len(owned) != 1:
                    raise RepositoryError("已阻止修改：关联记录不属于本次审批的草稿。")

    @staticmethod
    def authenticated_principal(session: DatabaseSession) -> str:
        """Read the effective authenticated actor from this actual connection."""
        rows = session.query("SELECT CURRENT_USER() AS authenticated_principal", max_rows=1)
        principal = rows[0].get("authenticated_principal") if len(rows) == 1 else None
        if (not isinstance(principal, str) or not principal or len(principal) > 512
                or any(ord(character) < 32 or ord(character) == 127 for character in principal)):
            raise RepositoryError("The database authenticated principal could not be verified")
        return principal

    def grant_status(
        self,
        *,
        account_mode: str = "dedicated",
        expected_grants_sha256: str = "",
        require_language_insert: bool = False,
    ) -> dict[str, Any]:
        if account_mode not in {"dedicated", "shared_restricted", "shared_unrestricted"}:
            raise RepositoryError(f"Unsupported database account mode: {account_mode}")
        with self.database.read_session() as session:
            try:
                principal = self.authenticated_principal(session)
            except Exception:
                # A new prepare must require this evidence. Historic signed
                # artifacts without an actor still use their original grants
                # contract, so an additive observation cannot silently change
                # that contract. SHOW GRANTS failures continue to propagate.
                principal = None
            rows = session.query("SHOW GRANTS", max_rows=50)
        grants = [str(next(iter(row.values()))) for row in rows if row]
        canonical_grants = sorted(
            re.sub(r"\s+", " ", grant.strip().rstrip(";")) for grant in grants
        )
        grants_sha256 = sha256_text("\n".join(canonical_grants))
        expected_fingerprint = expected_grants_sha256.strip().lower()
        fingerprint_configured = bool(re.fullmatch(r"[0-9a-f]{64}", expected_fingerprint))
        fingerprint_matches = fingerprint_configured and hmac.compare_digest(
            grants_sha256,
            expected_fingerprint,
        )
        upper = "\n".join(grants).upper().replace("`", "")
        forbidden_tokens = (
            "ALL PRIVILEGES",
            " SUPER",
            " ALTER",
            " DROP",
            " CREATE",
            " GRANT OPTION",
            " FILE",
            " PROCESS",
            " RELOAD",
            " SHUTDOWN",
            " EXECUTE",
            " TRIGGER",
            " EVENT",
            " LOCK TABLES",
            " REFERENCES",
            " REPLICATION",
            " SYSTEM_USER",
            " SET_USER_ID",
        )
        forbidden = [token.strip() for token in forbidden_tokens if token in upper]
        broad_write = False
        write_targets: list[str] = []
        unsafe_write_targets: list[str] = []
        design_update_columns: list[str] = []
        relation_write_verbs: set[str] = set()
        language_write_verbs: set[str] = set()
        language_insert_table_wide = False
        global_non_usage_grants = 0
        for grant in grants:
            normalized = grant.replace("`", "")
            match = re.search(r"GRANT\s+(.+?)\s+ON\s+([^\s]+)\s+TO\s+", normalized, re.I)
            if not match:
                continue
            privileges, target = match.group(1), match.group(2).lower()
            normalized_privileges = re.sub(r"\s+", " ", privileges.strip()).upper()
            if target == "*.*" and normalized_privileges != "USAGE":
                global_non_usage_grants += 1
            if not re.search(r"\b(UPDATE|INSERT|DELETE)\b", privileges, re.I):
                continue
            table = target.split(".")[-1]
            if target == "*.*":
                target_scope = "global"
            elif table == "*":
                target_scope = "database_all_tables"
            elif table == "cpm_bizflows_design":
                target_scope = "design_table"
            elif table == "cpm_bizflows_design_relation_data":
                target_scope = "relation_table"
            elif table == "inbiz_language":
                target_scope = "language_table"
            else:
                target_scope = "other_table"
            write_targets.append(target_scope)
            if target_scope in {"global", "database_all_tables"}:
                broad_write = True
            if table not in {"cpm_bizflows_design", "cpm_bizflows_design_relation_data", "inbiz_language"}:
                unsafe_write_targets.append(target_scope)
            if table == "cpm_bizflows_design":
                if re.search(r"\b(INSERT|DELETE)\b", privileges, re.I):
                    unsafe_write_targets.append("design_table:forbidden-write-verb")
                column_match = re.search(r"UPDATE\s*\(([^)]+)\)", privileges, re.I)
                if not column_match:
                    unsafe_write_targets.append("design_table:table-wide-update")
                else:
                    design_update_columns.extend(
                        column.strip().strip("`").lower() for column in column_match.group(1).split(",")
                    )
            if table == "cpm_bizflows_design_relation_data":
                relation_write_verbs.update(
                    verb for verb in ("INSERT", "UPDATE", "DELETE") if re.search(rf"\b{verb}\b", privileges, re.I)
                )
            if table == "inbiz_language":
                language_write_verbs.update(
                    verb for verb in ("INSERT", "UPDATE", "DELETE") if re.search(rf"\b{verb}\b", privileges, re.I)
                )
                if re.search(r"\bINSERT\b", privileges, re.I) and not re.search(r"\bINSERT\s*\(", privileges, re.I):
                    language_insert_table_wide = True
        allowed_design_columns = {"data", "js_code", "csharp_code", "lastmodificationtime"}
        extra_design_columns = sorted(set(design_update_columns) - allowed_design_columns)
        missing_design_columns = sorted(allowed_design_columns - set(design_update_columns))
        missing_relation_verbs = sorted({"INSERT", "UPDATE", "DELETE"} - relation_write_verbs)
        missing_language_insert = "INSERT" not in language_write_verbs or not language_insert_table_wide
        unsafe_language_write_verbs = sorted(language_write_verbs - {"INSERT"})
        dedicated_safe = (
            not forbidden
            and not broad_write
            and not unsafe_write_targets
            and not extra_design_columns
            and not missing_design_columns
            and not missing_relation_verbs
            and not unsafe_language_write_verbs
            and (not require_language_insert or not missing_language_insert)
        )
        shared_forbidden_tokens = (
            " SUPER",
            " GRANT OPTION",
            " FILE",
            " PROCESS",
            " RELOAD",
            " SHUTDOWN",
            " EXECUTE",
            " REPLICATION",
            " SYSTEM_USER",
            " SET_USER_ID",
        )
        shared_forbidden = [
            token.strip() for token in shared_forbidden_tokens if token in upper
        ]
        shared_policy_eligible = not shared_forbidden and global_non_usage_grants == 0
        shared_restricted_safe = (
            shared_policy_eligible and fingerprint_matches
        )
        shared_unrestricted_safe = fingerprint_matches
        if account_mode == "dedicated":
            safe = dedicated_safe
        elif account_mode == "shared_restricted":
            safe = shared_restricted_safe
        else:
            safe = shared_unrestricted_safe
        if unsafe_language_write_verbs or (require_language_insert and (
                missing_language_insert or unsafe_write_targets or broad_write or forbidden)):
            safe = False
        return {
            "safe": safe,
            "authenticated_principal": principal,
            "principal_verified": principal is not None,
            "account_mode": account_mode,
            "dedicated_safe": dedicated_safe,
            "shared_policy_eligible": shared_policy_eligible,
            "shared_restricted_safe": shared_restricted_safe,
            "shared_unrestricted_safe": shared_unrestricted_safe,
            "privileged_shared_override": account_mode == "shared_unrestricted",
            "grants_sha256": grants_sha256,
            "fingerprint_configured": fingerprint_configured,
            "fingerprint_matches": fingerprint_matches,
            "shared_forbidden_matches": shared_forbidden,
            "global_non_usage_grant_count": global_non_usage_grants,
            "shared_account_warning": account_mode != "dedicated",
            "forbidden_matches": forbidden,
            "broad_write": broad_write,
            "write_targets": sorted(set(write_targets)),
            "unsafe_write_targets": sorted(set(unsafe_write_targets)),
            "design_update_columns": sorted(set(design_update_columns)),
            "extra_design_update_columns": extra_design_columns,
            "missing_design_update_columns": missing_design_columns,
            "relation_write_verbs": sorted(relation_write_verbs),
            "missing_relation_write_verbs": missing_relation_verbs,
            "language_write_verbs": sorted(language_write_verbs),
            "missing_language_insert": missing_language_insert,
            "language_insert_required": require_language_insert,
            "unsafe_language_write_verbs": unsafe_language_write_verbs,
            "language_insert_table_wide": language_insert_table_wide,
            "grant_statement_count": len(grants),
        }
