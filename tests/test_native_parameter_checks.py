"""Only source-proven static primitive choices become native enum contracts."""
from dataclasses import replace
from pathlib import Path
import json
import os
import subprocess
import unittest

from tests.helpers import editor_config
from gxp_editor.compiler import CompilerBridge, CompilerError
from gxp_editor.edit_context import build_edit_context

ROOT = Path(__file__).resolve().parents[1]


class NativeParameterCheckTests(unittest.TestCase):
    def test_static_native_parameter_contract_guard(self):
        result = subprocess.run(['node', '--test', str(ROOT / 'tests/native_parameter_checks.test.cjs')],
            capture_output=True, encoding='utf-8', timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_native_parameter_options_participate_in_registry_binding(self):
        before = {'elements': [], 'rule_source_sha256': 'a' * 64,
                  'native_parameter_contract': {'primitive_enums': [{'allowed_values': ['info']}]}}
        after = {**before, 'native_parameter_contract': {'primitive_enums': [{'allowed_values': ['other']}]}}
        self.assertNotEqual(CompilerBridge._stable_registry_hash(before), CompilerBridge._stable_registry_hash(after))

    def test_context_exposes_source_native_choices_in_summary_and_focused_full(self):
        design = {'actionData': [{'key': 'main', 'actionType': 'js', 'data': [{
            'key': 'message', 'elementKey': 'OpenMessageDialog', 'depth': [],
            'paramsValue': {'inputParams': {'type': 'info'}, 'outputParams': {}},
        }]}], 'globalVariables': []}
        contract = {'schema_version': 1, 'primitive_enums': [{'element_key': 'OpenMessageDialog',
            'section': 'inputParams', 'parameter_key': 'type', 'required': True,
            'value_type': 'string', 'allowed_values': ['info', 'error']}], 'strict_input_parameters': []}
        registry = {'elements': [{'key': 'OpenMessageDialog', 'input_params': [], 'output_params': []}],
                    'native_parameter_contract': contract}
        for detail in ['summary', 'full']:
            context = build_edit_context(design, registry, [{'group_key': 'main', 'node_key': 'message'}],
                response_detail=detail, parameter_paths=['/inputParams/type'])
            self.assertEqual(context['nodes'][0]['native_parameter_contract'], contract)


@unittest.skipUnless(os.environ.get('GXP_TEST_COMPILER_BRIDGE'), 'Set GXP_TEST_COMPILER_BRIDGE for native integration')
class NativePrimitiveChoiceIntegrationTests(unittest.TestCase):
    def setUp(self):
        frontend = os.environ.get('GXP_TEST_FRONTEND_REPO', r'G:\hoyi\updateComponents\gxp2.components')
        self.bridge = CompilerBridge(replace(editor_config(), frontend_repo=frontend,
            compiler_bridge=os.environ['GXP_TEST_COMPILER_BRIDGE']))
        self.empty = {'code': 'NativeEnumFixture', 'globalVariables': [],
            'actionData': [{'key': 'main', 'title': 'Main', 'actionType': 'js', 'data': []}]}

    @staticmethod
    def operation(type='info'):
        return {'operation': 'append_node', 'action_group_key': 'main', 'element_key': 'OpenMessageDialog',
            'input_params': {'type': type, 'message': {'paramTypes': 'custom', 'code': 'hello', 'value': 'hello'}},
            'output_params': {}}

    def test_native_message_choice_is_source_exported_and_invalid_values_block(self):
        registry = self.bridge.describe_registry()
        choices = [row for row in registry['native_parameter_contract']['primitive_enums']
                   if row['element_key'] == 'OpenMessageDialog' and row['parameter_key'] == 'type']
        self.assertEqual(len(choices), 1)
        self.assertEqual(choices[0]['allowed_values'], ['info', 'success', 'error', 'warning'])
        for operation, reason in [(self.operation('notAType'), 'unsupported_native_choice'),
                                  (self.operation(), 'native_choice_required'),
                                  (self.operation(), 'unknown_native_input_parameter')]:
            if reason == 'native_choice_required':
                del operation['input_params']['type']
            if reason == 'unknown_native_input_parameter':
                operation['input_params']['duartion'] = 99
            with self.assertRaises(CompilerError) as caught:
                self.bridge.compile_patch(self.empty, [operation])
            self.assertEqual(caught.exception.details['reason_code'], reason)

    def test_native_info_compiles_and_independent_candidate_check_rejects_tampered_choice(self):
        compiled = self.bridge.compile_patch(self.empty, [self.operation()])
        self.assertIn('relatedAttributes.message.info', compiled['js_code'])
        self.assertTrue(self.bridge.verify_compiled_result(compiled)['code_generation_complete'])
        changed = json.loads(json.dumps(compiled))
        changed['design']['actionData'][0]['data'][0]['paramsValue']['inputParams']['type'] = 'notAType'
        with self.assertRaises(CompilerError) as caught:
            self.bridge.verify_compiled_result(changed, baseline_design=self.empty)
        self.assertEqual(caught.exception.details['reason_code'], 'unsupported_native_choice')
