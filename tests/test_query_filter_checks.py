"""Model-filter protocol validation is separate from compiled string syntax."""
from pathlib import Path
import copy
import os
import subprocess
import unittest

from tests import helpers
from gxp_editor.compiler import CompilerBridge
from gxp_editor.compiler import CompilerError
from gxp_editor.config import CompilerSource, DEFAULT_FRONTEND_REPO
from gxp_editor.edit_context import build_edit_context


ROOT = Path(__file__).resolve().parents[1]


class QueryFilterChecksTests(unittest.TestCase):
    def test_native_sort_contract_extraction(self):
        process = subprocess.run(['node', '--test', str(ROOT / 'tests/query_sort_contract.test.cjs')],
            capture_output=True, encoding='utf-8', timeout=15)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)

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


@unittest.skipUnless(os.environ.get('GXP_TEST_COMPILER_BRIDGE'), 'Set GXP_TEST_COMPILER_BRIDGE for native integration')
class NativeQueryShapeTests(unittest.TestCase):
    def setUp(self):
        self.bridge = CompilerBridge(CompilerSource(
            frontend_repo=os.environ.get('GXP_TEST_FRONTEND_REPO', DEFAULT_FRONTEND_REPO),
            compiler_bridge=os.environ['GXP_TEST_COMPILER_BRIDGE']))
        self.empty = {'code': 'QueryShapeFixture', 'globalVariables': [], 'actionData': [
            {'key': 'main', 'title': 'Query', 'actionType': 'csharp', 'data': []}]}

    @staticmethod
    def operation():
        return {'operation': 'append_node', 'action_group_key': 'main', 'element_key': 'SelectData',
            'input_params': {'dataType': 'model', 'modelName': {'modelName': 'Document', 'value': 'Document'},
                'selectDataConfig': {'sort': [], 'whereConditions': {'Logic': 'And', 'Filters': [
                    {'Field': 'Id', 'type': 'VARCHAR', 'Operator': 'Equal',
                     'ParamInput': {'paramTypes': 'custom', 'code': '"value"', 'value': '"value"'}}]}}},
            'output_params': {'rows': {'paramTypes': 'custom', 'code': 'rows', 'value': 'rows'}}}

    def test_invalid_field_and_sorting_fail_before_generation(self):
        for bad_sort, reason in [([{'field': 'Id', 'sort': 'ascending'}], 'unsupported_query_sort'),
                                  ([{'field': 'Id', 'sort': 'asc'}, {'field': 'Id', 'sort': 'desc'}],
                                   'duplicate_query_sort_field')]:
            operation = self.operation()
            operation['input_params']['selectDataConfig']['sort'] = bad_sort
            with self.assertRaises(CompilerError) as caught:
                self.bridge.compile_patch(self.empty, [operation])
            self.assertEqual(caught.exception.details['reason_code'], reason)
        operation = self.operation()
        operation['input_params']['selectDataConfig']['whereConditions']['Filters'][0]['Field'] = ''
        with self.assertRaises(CompilerError) as caught:
            self.bridge.compile_patch(self.empty, [operation])
        self.assertEqual(caught.exception.details['reason_code'], 'invalid_query_field')

    def test_valid_sorting_and_independent_verification_use_native_contract(self):
        operation = self.operation()
        operation['input_params']['selectDataConfig']['sort'] = [{'field': 'Id', 'sort': 'asc'}]
        good = self.bridge.compile_patch(self.empty, [operation])
        self.assertTrue(self.bridge.verify_compiled_result(good)['code_generation_complete'])
        self.assertEqual(self.bridge.describe_registry()['query_filter_contract']['sort_directions'], ['asc', 'desc'])
        tampered = copy.deepcopy(good)
        config = tampered['design']['actionData'][0]['data'][0]['paramsValue']['inputParams']['selectDataConfig']
        config['sort'][0]['sort'] = 'ascending'
        with self.assertRaises(CompilerError) as caught:
            self.bridge.verify_compiled_result(tampered, baseline_design=self.empty)
        self.assertEqual(caught.exception.details['reason_code'], 'unsupported_query_sort')
