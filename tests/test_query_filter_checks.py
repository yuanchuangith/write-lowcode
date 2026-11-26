"""Model-filter protocol validation is separate from compiled string syntax."""
from pathlib import Path
import subprocess
import unittest

from tests import helpers
from gxp_editor.compiler import CompilerBridge
from gxp_editor.edit_context import build_edit_context


ROOT = Path(__file__).resolve().parents[1]


class QueryFilterChecksTests(unittest.TestCase):
    def test_native_operator_guard(self):
        process = subprocess.run(['node', '--test', str(ROOT / 'tests/query_filter_checks.test.cjs')],
            capture_output=True, encoding='utf-8', timeout=15)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)

    def test_native_operator_contract_changes_registry_fingerprint(self):
        before = {'elements': [], 'rule_source_sha256': 'a' * 64,
                  'query_filter_contract': {'operator_groups': [{'operators': [{'value': 'Any'}]}]}}
        after = {**before, 'query_filter_contract': {'operator_groups': [{'operators': [{'value': 'In'}]}]}}
        self.assertNotEqual(CompilerBridge._stable_registry_hash(before), CompilerBridge._stable_registry_hash(after))

    def test_focused_and_summary_context_include_source_derived_operator_choices(self):
        tree = {'Logic': 'And', 'Filters': [{'Field': 'Id', 'Operator': 'Any'}]}
        design = {'globalVariables': [], 'actionData': [{'key': 'main', 'actionType': 'csharp', 'data': [{
            'key': 'query', 'elementKey': 'SelectData', 'depth': [], 'paramsValue': {
                'inputParams': {'selectDataConfig': {'whereConditions': tree}}, 'outputParams': {}},
        }]}]}
        contract = {'schema_version': 1, 'operator_groups': [
            {'type': 'text', 'operators': [{'value': 'Any', 'label': '范围内'}]}],
            'field_type_map': {'VARCHAR': 'text'},
            'condition_paths': {'SelectData': ['/inputParams/selectDataConfig/whereConditions']}}
        registry = {'elements': [{'key': 'SelectData', 'input_params': [], 'output_params': []}],
                    'query_filter_contract': contract}
        target = [{'group_key': 'main', 'node_key': 'query'}]
        for detail in ['summary', 'full']:
            result = build_edit_context(design, registry, target, response_detail=detail,
                parameter_paths=['/inputParams/selectDataConfig/whereConditions'])
            observed = result['nodes'][0]['query_filter_contract']
            self.assertEqual(observed['operator_groups'], contract['operator_groups'])
            self.assertEqual(observed['condition_paths'], contract['condition_paths']['SelectData'])
