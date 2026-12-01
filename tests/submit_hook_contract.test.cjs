'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {applyOperations, assertChangedSubmitHooks} = require('../mcp/gxp_editor/canvas_operations.cjs');
const {describeSubmitHook, REQUEST} = require('../mcp/gxp_editor/submit_hook_contract.cjs');

const verified = () => ({status: 'supported'});
const unavailable = () => ({status: 'unavailable'});
const base = () => ({globalVariables: [], actionData: [{key: 'main', title: 'Main', actionType: 'js', data: []}]});
const addChild = {operation: 'create_action_group', group_alias: 'save', group_title: 'Save', action_type: 'csharp'};
const addHook = {operation: 'append_node', action_group_key: 'main', element_key: 'AfterSubmit',
  input_params: {actionName: {value: '@save'}}, output_params: {}};
const api = proof => ({submitHookContract: proof, actionByKey: (design, key) => design.actionData.find(group => group.key === key),
  generateNodes(_group, element, inputParams, outputParams) {
    return [{key: 'hook', title: 'Hook', elementKey: element, depth: [], paramsValue: {inputParams, outputParams}}];
  }});

test('source-proven native save hook resolves the same-batch child to its persistent key', () => {
  const before = base(), after = base();
  applyOperations(after, [addChild, addHook], null, api(verified));
  const child = after.actionData[1];
  const selector = after.actionData[0].data[0].paramsValue.inputParams.actionName;
  assert.equal(child.actionType, 'csharp');
  assert.deepEqual(selector, {value: child.key, label: 'Save', actionType: 'csharp', isActionSelect: true,
    action: 'openAction', payload: {id: child.key}});
  assertChangedSubmitHooks(before, after, verified);
  selector.payload.id = 'foreign';
  assert.throws(() => assertChangedSubmitHooks(before, after, verified), error =>
    error.details.reason_code === 'noncanonical_submit_hook_binding');
});

test('unverified native hook and forward, wrong language or positional targets are rejected', () => {
  assert.throws(() => applyOperations(base(), [addChild, addHook], null, api(unavailable)), /not verified/);
  assert.throws(() => applyOperations(base(), [addHook, addChild], null, api(verified)), /Unknown action group alias/);
  assert.throws(() => applyOperations(base(), [{...addChild, action_type: 'js'}, addHook], null, api(verified)), /C# child/);
  assert.throws(() => applyOperations(base(), [{...addChild, input_params: [{title: 'unexpected', type: 'string'}]},
    addHook], null, api(verified)), /no positional inputs/);
  assert.throws(() => applyOperations(base(), [addChild, {...addHook, output_params: {result: {code: 'x'}}}],
    null, api(verified)), /no output bindings/);
});

test('untouched historical save hook need not be re-audited for an unrelated edit', () => {
  const before = base();
  before.actionData[0].data.push({key: 'hook', elementKey: 'AfterSubmit', paramsValue: {inputParams: {}}});
  const after = structuredClone(before);
  after.globalVariables.push({name: 'newVar'});
  assert.doesNotThrow(() => assertChangedSubmitHooks(before, after, unavailable));
});

test('only active registration and submit request code establish the native save-hook contract', t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'gxp-submit-hook-test-'));
  t.after(() => fs.rmSync(root, {recursive: true, force: true}));
  const write = (relative, text) => {
    const target = path.join(root, relative);
    fs.mkdirSync(path.dirname(target), {recursive: true});
    fs.writeFileSync(target, text);
  };
  write('src/core/common/ActionDesign/Element/Page/BeforeSubmitBackend.tsx',
    "setPageGlobalVariable(inbiz, 'BeforeSubmitBackend', {actionId: refId, methodName, globalVariables});");
  const request = "const beforeSubmit = getPageGlobalVariable(inbiz, 'BeforeSubmitBackend');\n" +
    'const data = {\n beforeSubmit: beforeSubmit,\n};\n' +
    'request.post(gxpUrl + `/api/bizflows_design/submit_form`, {data});';
  const element = () => ({key: 'AfterSubmit', inputParams: [{key: 'actionName'}], outputParams: [],
    generateJsCode: () => "relatedAttributes.AfterSubmit(inbiz,'fixtureRef','fixtureMethod',self.globalVariables);"});
  write(REQUEST, request);
  assert.equal(describeSubmitHook(element, root).status, 'supported');
  write(REQUEST, '/*\n' + request + '\n*/');
  assert.equal(describeSubmitHook(element, root).status, 'unavailable');
  write(REQUEST, 'const narrative = `\n' + request.replaceAll('`', '\\`') + '\n`;');
  assert.equal(describeSubmitHook(element, root).status, 'unavailable');
});
