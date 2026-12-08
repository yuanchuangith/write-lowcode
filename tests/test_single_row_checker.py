from __future__ import annotations

import copy
import unittest
from unittest.mock import Mock

from tests.helpers import baseline, relation, transaction
from gxp_editor.repository import EditorRepository, RepositoryError
from gxp_editor.single_row_checker import SingleRowCheckError, check_single_row_statement, check_statement_list
from gxp_editor.transaction import INSERT_LANGUAGE_SQL


def statement(sql, params):
    return {"sql": sql, "params": params, "design_id": "design-1", "expected_rows": 1}


class SingleRowCheckerTests(unittest.TestCase):
    def test_only_the_exact_single_locale_language_insert_is_allowed(self):
        language = {
            "sql": INSERT_LANGUAGE_SQL,
            "params": ["a" * 32, "i18n-a1b2c3d4", "zh-cn", "保存", "app-1", 1, 0, 1, 0, 0],
            "design_id": "design-1", "expected_rows": 1,
        }
        self.assertEqual(check_single_row_statement(language)["table"], "inbiz_language")
        for sql, params in (
            ("UPDATE inbiz_language SET LangText=%s WHERE Id=%s", ["x", "a" * 32]),
            ("DELETE FROM inbiz_language WHERE Id=%s", ["a" * 32]),
            ("INSERT INTO inbiz_language (`Key`,LangText) VALUES (%s,%s)", ["i18n-a1b2c3d4", "x"]),
        ):
            with self.subTest(sql=sql), self.assertRaises(SingleRowCheckError):
                check_single_row_statement({**language, "sql": sql, "params": params})

    def test_duplicate_locale_for_same_language_key_is_blocked(self):
        statements = [
            {"sql": INSERT_LANGUAGE_SQL,
             "params": ["a" * 32, "i18n-a1b2c3d4", "zh-cn", "保存", "app-1", 1, 0, 1, 0, 0],
             "design_id": "design-1", "expected_rows": 1},
            {"sql": INSERT_LANGUAGE_SQL,
             "params": ["b" * 32, "i18n-a1b2c3d4", "zh-cn", "存储", "app-1", 1, 0, 1, 0, 0],
             "design_id": "design-1", "expected_rows": 1},
        ]
        with self.assertRaisesRegex(SingleRowCheckError, "重复新增相同语言代码"):
            check_statement_list(statements)

    def test_generated_multiple_changes_are_separate_single_row_statements(self):
        artifact = transaction(current_relations=[relation()], desired_relations={"new-node": "{}"})
        checks = check_statement_list(artifact["statements"])
        self.assertEqual(len(checks), 3)
        self.assertEqual([c["operation"] for c in checks], ["update", "delete", "insert"])
        self.assertTrue(all(c["expected_rows"] == 1 and c["safe"] for c in checks))

    def test_unsafe_shapes_are_blocked_before_execution(self):
        cases = [
            ("DELETE FROM cpm_bizflows_design_relation_data", [], "缺少 WHERE"),
            ("DELETE FROM cpm_bizflows_design_relation_data WHERE design_Id=%s", ["design-1"], "唯一 ID"),
            ("DELETE FROM cpm_bizflows_design_relation_data WHERE id IN (%s,%s) AND design_Id=%s", ["r1", "r2", "design-1"], "批量修改"),
            ("DELETE FROM cpm_bizflows_design_relation_data WHERE id=%s OR design_Id=%s", ["r1", "design-1"], "批量修改"),
            ("DELETE FROM cpm_bizflows_design_relation_data WHERE id>%s AND design_Id=%s", ["r1", "design-1"], "等值限制"),
            ("DELETE FROM cpm_bizflows_design_relation_data WHERE id=%s AND design_Id=%s; DELETE FROM cpm_bizflows_design_relation_data WHERE id=%s AND design_Id=%s", ["r1", "design-1", "r2", "design-1"], "多条 SQL"),
            ("INSERT INTO cpm_bizflows_design_relation_data (id,design_Id) VALUES (%s,%s),(%s,%s)", ["r1", "design-1", "r2", "design-1"], "批量插入"),
            ("INSERT INTO cpm_bizflows_design_relation_data (id,design_Id) SELECT id,design_Id FROM cpm_bizflows_design_relation_data", [], "子查询"),
            ("UPDATE cpm_bizflows_design_relation_data SET id=%s WHERE id=%s AND design_Id=%s", ["r2", "r1", "design-1"], "不允许修改记录唯一 ID"),
        ]
        for sql, params, reason in cases:
            with self.subTest(sql=sql), self.assertRaisesRegex(SingleRowCheckError, reason):
                check_single_row_statement(statement(sql, params))

    def test_empty_list_and_null_ids_and_non_integer_row_limits_are_blocked(self):
        sql = "DELETE FROM cpm_bizflows_design_relation_data WHERE id=%s AND design_Id=%s"
        for row_id in ("", " ", None, ["r1", "r2"], {"id": "r1"}):
            with self.subTest(row_id=row_id), self.assertRaises(SingleRowCheckError):
                check_single_row_statement(statement(sql, [row_id, "design-1"]))
        for rows in (2, 0, True, 1.0, "1"):
            unsafe = statement(sql, ["r1", "design-1"])
            unsafe["expected_rows"] = rows
            with self.subTest(rows=rows), self.assertRaises(SingleRowCheckError):
                check_single_row_statement(unsafe)

    def test_sql_in_bound_code_is_data_and_is_not_treated_as_multiple_statements(self):
        item = transaction()["statements"][0]
        item["params"][0] = "a; UPDATE dangerous SET value=1; WHERE id IN (1,2)"
        check_single_row_statement(item)

    def test_duplicate_target_is_blocked_even_with_case_difference(self):
        item = transaction()["statements"][0]
        duplicate = copy.deepcopy(item)
        duplicate["params"][4] = duplicate["design_id"] = "DESIGN-1"
        with self.assertRaisesRegex(SingleRowCheckError, "同一数据行"):
            check_statement_list([item, duplicate])


class SingleRowDatabaseChecks(unittest.TestCase):
    def repository_and_session(self, *, indexes=None, matches=None, owned=None):
        repository = EditorRepository(Mock())
        session = Mock()
        def query(sql, params=None, *, max_rows):
            if sql.startswith("SHOW INDEX"):
                return indexes if indexes is not None else [{"Key_name": "PRIMARY", "Column_name": "id", "Non_unique": 0, "Sub_part": None}]
            if "AND design_Id" in sql:
                return owned if owned is not None else [{"id": "relation-1"}]
            return matches if matches is not None else [{"id": "design-1"}]
        session.query.side_effect = query
        return repository, session

    def test_unique_index_and_exact_one_match_pass(self):
        repository, session = self.repository_and_session()
        repository.check_statement_targets(transaction()["statements"], session)
        session.execute.assert_not_called()

    def test_non_unique_composite_or_prefix_index_is_blocked(self):
        cases = [[], [{"Key_name": "idx", "Column_name": "id", "Non_unique": 1}],
                 [{"Key_name": "PRIMARY", "Column_name": "id", "Non_unique": 0}, {"Key_name": "PRIMARY", "Column_name": "tenant", "Non_unique": 0}],
                 [{"Key_name": "idx", "Column_name": "id", "Non_unique": 0, "Sub_part": 5}]]
        for rows in cases:
            repository, session = self.repository_and_session(indexes=rows)
            with self.subTest(rows=rows), self.assertRaisesRegex(RepositoryError, "单列唯一索引"):
                repository.check_statement_targets(transaction()["statements"], session)
            session.execute.assert_not_called()

    def test_zero_or_multiple_real_matches_are_blocked(self):
        for rows in ([], [{"id": "design-1"}, {"id": "design-1"}]):
            repository, session = self.repository_and_session(matches=rows)
            with self.subTest(rows=rows), self.assertRaisesRegex(RepositoryError, "实际匹配"):
                repository.check_statement_targets(transaction()["statements"], session)
            session.execute.assert_not_called()

    def test_relation_owner_and_existing_insert_id_are_blocked(self):
        repository, session = self.repository_and_session(owned=[])
        deletion = transaction(current_relations=[relation()])["statements"][1]
        with self.assertRaisesRegex(RepositoryError, "不属于"):
            repository.check_statement_targets([deletion], session)
        insertion = transaction(desired_relations={"new": "{}"})["statements"][1]
        with self.assertRaisesRegex(RepositoryError, "已存在"):
            repository.check_statement_targets([insertion], session)

    def test_multilingual_key_range_is_locked_before_row_targets(self):
        artifact = transaction(draft=baseline(cpm_app_id="app-1"), multilingual_entries=[{
            "key": "i18n-a1b2c3d4", "site_type": 1,
            "kind_items": [
                {"kind_code": "zh-cn", "kind_name": "简体中文", "lang_text": "保存"},
                {"kind_code": "en", "kind_name": "English", "lang_text": "Save"},
            ],
        }])
        repository = EditorRepository(Mock())
        calls = []
        indexes = [
            {"Key_name": "PRIMARY", "Column_name": "Id", "Non_unique": 0, "Sub_part": None, "Seq_in_index": 1},
            {"Key_name": "idx_key", "Column_name": "Key", "Non_unique": 1, "Sub_part": None, "Seq_in_index": 1},
        ]
        session = Mock()

        def query(sql, params=None, *, max_rows):
            calls.append((sql, params))
            if sql.startswith("SHOW INDEX"):
                return indexes
            if "WHERE `Key`=%s" in sql:
                return []
            if "FROM inbiz_languagekind" in sql:
                return [{"code": params[1], "name": "简体中文" if params[1] == "zh-cn" else "English"}]
            if sql.startswith("SELECT id FROM `cpm_bizflows_design`"):
                return [{"id": "design-1"}]
            if sql.startswith("SELECT id FROM `inbiz_language`"):
                return []
            return []

        session.query.side_effect = query
        session.one.return_value = {"engine": "InnoDB"}
        repository.check_statement_targets(artifact["statements"], session)
        key_lock_index = next(i for i, (sql, _) in enumerate(calls) if "WHERE `Key`=%s" in sql)
        first_id_check = next(i for i, (sql, _) in enumerate(calls) if sql.startswith("SELECT id FROM `cpm_bizflows_design`"))
        self.assertTrue(calls[key_lock_index][0].rstrip().endswith("FOR UPDATE"))
        self.assertLess(key_lock_index, first_id_check)

    def test_multilingual_check_requires_key_index_unique_id_and_innodb(self):
        repository = EditorRepository(Mock())
        entries = [{"key": "i18n-a1b2c3d4", "site_type": 1, "kind_items": [
            {"kind_code": "zh-cn", "kind_name": "简体中文", "lang_text": "保存"},
            {"kind_code": "en", "kind_name": "English", "lang_text": "Save"},
        ]}]
        for indexes, engine, message in (
            ([{"Key_name": "idx_key", "Column_name": "Key", "Non_unique": 1, "Sub_part": None}], "InnoDB", "Id"),
            ([{"Key_name": "PRIMARY", "Column_name": "Id", "Non_unique": 0, "Sub_part": None}], "InnoDB", "Key"),
            ([{"Key_name": "PRIMARY", "Column_name": "Id", "Non_unique": 0, "Sub_part": None},
              {"Key_name": "idx_key", "Column_name": "Key", "Non_unique": 1, "Sub_part": None}], "MyISAM", "InnoDB"),
        ):
            session = Mock()
            session.query.return_value = indexes
            session.one.return_value = {"engine": engine}
            with self.subTest(message=message), self.assertRaisesRegex(RepositoryError, message):
                repository.check_multilingual_entries(entries, application_id="app-1", session=session)

    def test_multilingual_prepare_check_rejects_any_existing_key(self):
        repository = EditorRepository(Mock())
        entries = [{"key": "i18n-a1b2c3d4", "site_type": 1, "kind_items": [
            {"kind_code": "zh-cn", "kind_name": "简体中文", "lang_text": "保存"},
            {"kind_code": "en", "kind_name": "English", "lang_text": "Save"},
        ]}]
        session = Mock()
        def query(sql, params=None, *, max_rows):
            if sql.startswith("SHOW INDEX"):
                return [{"Key_name": "PRIMARY", "Column_name": "Id", "Non_unique": 0, "Sub_part": None},
                        {"Key_name": "idx_key", "Column_name": "Key", "Non_unique": 1, "Sub_part": None}]
            if "FROM inbiz_languagekind" in sql:
                return [{"code": params[1], "name": "简体中文" if params[1] == "zh-cn" else "English"}]
            if "WHERE `Key`=%s" in sql:
                return [{"id": "existing"}]
            return []

        session.query.side_effect = query
        session.one.return_value = {"engine": "InnoDB"}
        with self.assertRaisesRegex(RepositoryError, "不能覆盖或复用"):
            repository.check_multilingual_entries(entries, application_id="app-1", session=session)
        lookup = session.query.call_args_list[-1].args[0]
        self.assertNotIn("AppId", lookup)

    def test_multilingual_locale_must_match_exactly_one_application_kind_name(self):
        repository = EditorRepository(Mock())
        entries = [{"key": "i18n-a1b2c3d4", "site_type": 1, "kind_items": [
            {"kind_code": "zh-cn", "kind_name": "中文", "lang_text": "保存"},
            {"kind_code": "en", "kind_name": "English", "lang_text": "Save"},
        ]}]
        indexes = [
            {"Key_name": "PRIMARY", "Column_name": "Id", "Non_unique": 0, "Sub_part": None},
            {"Key_name": "idx_key", "Column_name": "Key", "Non_unique": 1, "Sub_part": None},
        ]
        for configured, expected_message in (([], "not configured"),
                                               ([{"code": "zh-cn", "name": "中文"},
                                                {"code": "zh-cn", "name": "中文"}], "not configured"),
                                               ([{"code": "zh-cn", "name": "简体中文"}], "not configured")):
            session = Mock()

            def query(sql, params=None, *, max_rows):
                if sql.startswith("SHOW INDEX"):
                    return indexes
                if "FROM inbiz_languagekind" in sql:
                    return configured
                return []

            session.query.side_effect = query
            session.one.return_value = {"engine": "InnoDB"}
            with self.subTest(configured=configured), self.assertRaisesRegex(RepositoryError, expected_message):
                repository.check_multilingual_entries(entries, application_id="app-1", session=session)

    def test_multilingual_preparation_rechecks_key_and_ids_without_locking_reads(self):
        artifact = transaction(draft=baseline(cpm_app_id="app-1"), multilingual_entries=[{
            "key": "i18n-a1b2c3d4", "site_type": 1,
            "kind_items": [
                {"kind_code": "zh-cn", "kind_name": "简体中文", "lang_text": "保存"},
                {"kind_code": "en", "kind_name": "English", "lang_text": "Save"},
            ],
        }])
        repository = EditorRepository(Mock())
        session = Mock()
        queries = []

        def query(sql, params=None, *, max_rows):
            queries.append(sql)
            if sql.startswith("SHOW INDEX"):
                return [
                    {"Key_name": "PRIMARY", "Column_name": "Id", "Non_unique": 0, "Sub_part": None},
                    {"Key_name": "idx_key", "Column_name": "Key", "Non_unique": 1, "Sub_part": None},
                ]
            if "FROM inbiz_languagekind" in sql:
                return [{"code": params[1], "name": "简体中文" if params[1] == "zh-cn" else "English"}]
            return []

        session.query.side_effect = query
        session.one.return_value = {"engine": "InnoDB"}
        repository.check_multilingual_targets(artifact["statements"], session)
        self.assertTrue(any("WHERE `Key`=%s" in sql for sql in queries))
        self.assertTrue(any("WHERE Id=%s" in sql for sql in queries))
        self.assertTrue(all("FOR UPDATE" not in sql for sql in queries))


if __name__ == "__main__":
    unittest.main()
