'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {applyOperations, assertChangedCallBindings} = require('../mcp/gxp_editor/canvas_operations.cjs');

function value(code, paramName) {
  return {paramTypes: 'custom', value: code, code, label: code, ...(paramName ? {paramName} : {})};
}
function fixture(language = 'js') {
  return {globalVariables: [], actionData: [
    {key: 'main', title: 'Main', actionType: language, data: []},
    {key: 'child', title: 'Child', actionType: language, data: [],
      inputParams: [{key: 'pfirst', title: 'first', type: 'string', required: true},
        {key: 'psecond', title: 'second', type: 'string', required: true}],
      outputParams: [{key: 'panswer', title: 'answer', type: 'string'}]},
  ]};
}
function inputs(language = 'js') {
  return {actionName: {value: 'child', label: 'Child', actionType: language},
    psecond: value('"B"', 'second'), pfirst: value('"A"', 'first')};
}
function api(design) {
  return {
    actionByKey(canvas, key) {return canvas.actionData.find(group => group.key === key);},
    nodeIndex(group, key) {
      const index = group.data.findIndex(node => node.key === key);
      assert.ok(index >= 0); return index;
    },
    generateNodes(group, element, input, output) {
      return [{key: 'call', title: 'Call', elementKey: element, depth: [],
        paramsValue: {inputParams: input, outputParams: output || {}}}];
    },
  };
}
function native(canvas, operations) {
  return operations.map(op => {
    const group = canvas.actionData.find(item => item.key === op.action_group_key);
    assert.equal(op.operation, 'replace_params');
    const node = group.data.find(item => item.key === op.target_node_key);
    node.paramsValue = {inputParams: op.input_params, outputParams: op.output_params || {}};
    return {operation: op.operation, target_node_key: node.key, affected_node_keys: [node.key], generated_nodes: []};
  });
}
function append(design, input = inputs(), output = {}) {
  applyOperations(design, [{operation: 'append_node', action_group_key: 'main',
    element_key: 'CallAction', input_params: input, output_params: output}], native, api(design));
  return design.actionData[0].data[0];
}

for (const language of ['js', 'csharp']) {
  test('real-key ' + language + ' calls bind by declaration rather than dictionary order', () => {
    const design = fixture(language), before = structuredClone(design);
    const expressions = inputs(language);
    const node = append(design, expressions, {result: value('result', 'answer')});
    assert.deepEqual(Object.keys(node.paramsValue.inputParams), ['actionName', 'pfirst', 'psecond']);
    assert.equal(node.paramsValue.inputParams.pfirst.code, '"A"');
    assert.equal(node.paramsValue.inputParams.psecond.code, '"B"');
    assert.deepEqual(Object.keys(node.paramsValue.outputParams), ['panswer']);
    assertChangedCallBindings(before, design);
  });
}

test('exact declaration keys can supply missing paramName and preserve expressions', () => {
  const design = fixture();
  const supplied = inputs(); delete supplied.pfirst.paramName;
  const node = append(design, supplied);
  assert.equal(node.paramsValue.inputParams.pfirst.paramName, 'first');
  assert.equal(node.paramsValue.inputParams.pfirst.code, supplied.pfirst.code);
});

test('unknown, conflicting and duplicate input or output bindings are rejected', () => {
  for (const mutate of [
    input => {input.unknown = value('"C"', 'unknown');},
    input => {input.pfirst.paramName = 'second';},
    input => {input.extra = value('"C"', 'first');},
  ]) {
    const supplied = inputs(); mutate(supplied);
    assert.throws(() => append(fixture(), supplied), /CallAction/);
  }
  assert.throws(() => append(fixture(), inputs(), {panswer: value('result', 'different')}), /CallAction/);
});

test('required inputs and sparse positional omissions fail; trailing native defaults remain available', () => {
  const missing = inputs(); delete missing.pfirst;
  assert.throws(() => append(fixture(), missing), error => error.reason_code === 'missing_call_parameter');
  const design = fixture(); design.actionData[1].inputParams[1].required = false;
  const trailing = inputs(); delete trailing.psecond;
  append(design, trailing);
  const gap = fixture(); gap.actionData[1].inputParams[0].required = false;
  assert.throws(() => append(gap, missing), /earlier positional/);
});

test('isAsync is retained as a switch and is never treated as a child argument', () => {
  const design = fixture();
  const node = append(design, {...inputs(), isAsync: true});
  assert.equal(node.paramsValue.inputParams.isAsync, true);
  assert.deepEqual(Object.keys(node.paramsValue.inputParams), ['actionName', 'isAsync', 'pfirst', 'psecond']);
});

test('integer-like native keys cannot silently reorder positional arguments', () => {
  const design = fixture();
  design.actionData[1].inputParams[0].key = '20';
  design.actionData[1].inputParams[1].key = '10';
  assert.throws(() => append(design), error => error.reason_code === 'noncanonical_call_binding');
});

test('same-batch aliases keep native declaration keys and ordered arguments', () => {
  const design = fixture(); design.actionData.pop();
  const supplied = inputs(); supplied.actionName.value = '@newChild'; supplied.isAsync = true;
  applyOperations(design, [
    {operation: 'create_action_group', group_alias: 'newChild', group_title: 'New child', action_type: 'js',
      input_params: [{title: 'first', type: 'string'}, {title: 'second', type: 'string'}]},
    {operation: 'append_node', action_group_key: 'main', element_key: 'CallAction', input_params: supplied},
  ], native, api(design));
  const call = design.actionData[0].data[0].paramsValue.inputParams;
  assert.equal(call.actionName.value, design.actionData[1].key);
  assert.deepEqual(Object.keys(call).slice(2), design.actionData[1].inputParams.map(item => item.key));
  assert.equal(call.isAsync, true);
});

test('independent verification rejects a reorder-only mutation and new missing bindings', () => {
  const baseline = fixture(); append(baseline);
  const candidate = structuredClone(baseline);
  candidate.actionData[0].data[0].paramsValue.inputParams = inputs();
  assert.throws(() => assertChangedCallBindings(baseline, candidate), error =>
    error.details.reason_code === 'noncanonical_call_binding');
  const missing = structuredClone(baseline);
  delete missing.actionData[0].data[0].paramsValue.inputParams.psecond;
  assert.throws(() => assertChangedCallBindings(baseline, missing), /missing a declared/);
});

test('untouched historical calls survive unrelated changes but new required declarations are checked', () => {
  const baseline = fixture();
  baseline.actionData[0].data.push({key: 'legacy', elementKey: 'CallAction', depth: [],
    paramsValue: {inputParams: inputs(), outputParams: {}}});
  const candidate = structuredClone(baseline); candidate.actionData[0].title = 'Renamed main';
  assertChangedCallBindings(baseline, candidate);
  candidate.actionData[1].inputParams.push({key: 'extra', title: 'extra', type: 'string', required: true});
  assert.throws(() => assertChangedCallBindings(baseline, candidate), /missing a declared/);
});

test('output-only or switch-only edits preserve legacy input order and logic', () => {
  for (const switchOnly of [false, true]) {
    const baseline = fixture();
    baseline.actionData[0].data.push({key: 'legacy', title: 'Call', elementKey: 'CallAction', depth: [],
      paramsValue: {inputParams: inputs(), outputParams: {panswer: value('oldResult', 'answer')}}});
    const candidate = structuredClone(baseline), current = candidate.actionData[0].data[0];
    const nextInput = structuredClone(current.paramsValue.inputParams);
    const nextOutput = structuredClone(current.paramsValue.outputParams);
    if (switchOnly) nextInput.isAsync = true;
    else nextOutput.panswer = value('newResult', 'answer');
    applyOperations(candidate, [{operation: 'replace_params', action_group_key: 'main', target_node_key: 'legacy',
      input_params: nextInput, output_params: nextOutput}], native, api(candidate));
    const after = candidate.actionData[0].data[0].paramsValue;
    assert.deepEqual(ordered(after.inputParams), ordered(baseline.actionData[0].data[0].paramsValue.inputParams));
    assertChangedCallBindings(baseline, candidate);
  }
});
function ordered(input) {
  return Object.entries(input).filter(([key]) => !['actionName', 'isAsync'].includes(key));
}
