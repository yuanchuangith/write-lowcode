'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {primitiveParameterContract} = require('../mcp/gxp_editor/native_compiler/primitive_parameter_contract.cjs');
const {assertChangedEnums} = require('../mcp/gxp_editor/native_parameter_checks.cjs');

const Select = () => { throw new Error('Static contract extraction must not render'); };
const options = [{value: 'info', label: 'Info'}, {value: 'error', label: 'Error'}];
const parameter = {key: 'type', type: 'string', required: true,
  componentType: {type: Select, props: {options}}};
const native = {key: 'OpenMessageDialog', inputParams: [
  {key: 'message', type: 'string', componentType: {type: () => null, props: {}}},
  parameter, {key: 'duration', type: 'number'},
], outputParams: []};
const contract = primitiveParameterContract([native], Select);
const empty = {actionData: []};
function canvas(type = 'info') {
  return {actionData: [{key: 'main', actionType: 'js', data: [{key: 'message',
    elementKey: 'OpenMessageDialog', depth: [], paramsValue: {inputParams: {
      type, message: {paramTypes: 'custom', code: 'hello', value: 'hello'},
    }}}]}]};
}
function inputs(design) { return design.actionData[0].data[0].paramsValue.inputParams; }

test('static primitive Select values and audited complete keys are exported without rendering', () => {
  assert.deepEqual(contract.primitive_enums, [{element_key: 'OpenMessageDialog', section: 'inputParams',
    parameter_key: 'type', required: true, value_type: 'string', allowed_values: ['info', 'error']}]);
  assert.deepEqual(contract.strict_input_parameters, [{element_key: 'OpenMessageDialog',
    allowed_keys: ['message', 'type', 'duration']}]);
});

test('dynamic, ParamInput, multiple and accessor choices are not invented primitive contracts', () => {
  const dynamic = {...native, key: 'Dynamic', onParamsChange() { throw new Error('Do not call'); }};
  const unknownWidget = {...parameter, componentType: {type: () => null, props: {options}}};
  const multiple = {...parameter, componentType: {type: Select, props: {options, mode: 'multiple'}}};
  const valueObject = {...parameter, componentType: {type: Select, props: {options, labelInValue: true}}};
  const malicious = {key: 'Accessor', type: 'string', componentType: {type: Select, props: {options: [
    {get value() { throw new Error('Do not evaluate'); }},
  ]}}};
  const result = primitiveParameterContract([dynamic, {key: 'Other', inputParams: [unknownWidget, multiple, valueObject, malicious]}], Select);
  assert.deepEqual(result.primitive_enums, []);
  assert.deepEqual(result.strict_input_parameters, []);
});

test('new invalid or missing required choices fail; valid exact primitive choice passes unchanged', () => {
  const valid = canvas();
  const snapshot = JSON.stringify(valid);
  assertChangedEnums(empty, valid, contract);
  assert.equal(JSON.stringify(valid), snapshot);
  for (const type of ['notAType', {value: 'info'}, 1]) {
    assert.throws(() => assertChangedEnums(empty, canvas(type), contract), error =>
      error.details.reason_code === 'unsupported_native_choice' &&
      error.details.path === '/paramsValue/inputParams/type');
  }
  for (const value of [undefined, null]) {
    const missing = canvas(value);
    if (value === undefined) delete inputs(missing).type;
    assert.throws(() => assertChangedEnums(empty, missing, contract), error =>
      error.details.reason_code === 'native_choice_required');
  }
});

test('new misspelled OpenMessageDialog inputs fail without blanket dynamic-node rejection', () => {
  const typo = canvas();
  inputs(typo).duartion = 99;
  assert.throws(() => assertChangedEnums(empty, typo, contract), error =>
    error.details.reason_code === 'unknown_native_input_parameter' &&
    error.details.path === '/paramsValue/inputParams/duartion');
  typo.actionData[0].data[0].elementKey = 'DynamicUnknown';
  assertChangedEnums(empty, typo, contract);
});

test('unchanged historical invalid choices and keys do not widen unrelated edits', () => {
  const baseline = canvas('legacy');
  inputs(baseline).duartion = 99;
  const candidate = structuredClone(baseline);
  inputs(candidate).message = {paramTypes: 'custom', code: 'changed', value: 'changed'};
  assertChangedEnums(baseline, candidate, contract);
  inputs(candidate).type = 'anotherInvalid';
  assert.throws(() => assertChangedEnums(baseline, candidate, contract), /固定选项/);
  inputs(candidate).type = 'legacy';
  inputs(candidate).duartion = 50;
  assert.throws(() => assertChangedEnums(baseline, candidate, contract), /参数名称/);
});

test('changed execution scope and newly duplicated legacy nodes receive current checks', () => {
  const baseline = canvas('legacy');
  const moved = structuredClone(baseline);
  moved.actionData[0].data[0].depth = ['branch'];
  assert.throws(() => assertChangedEnums(baseline, moved, contract), /固定选项/);
  const duplicated = structuredClone(baseline);
  duplicated.actionData[0].data.push({...structuredClone(duplicated.actionData[0].data[0]), key: 'new'});
  assert.throws(() => assertChangedEnums(baseline, duplicated, contract), /固定选项/);
});

test('missing contract cannot certify changed candidates', () => {
  assertChangedEnums(canvas(), canvas(), undefined);
  assert.throws(() => assertChangedEnums(empty, canvas(), undefined), error =>
    error.details.reason_code === 'native_parameter_contract_unavailable');
});
