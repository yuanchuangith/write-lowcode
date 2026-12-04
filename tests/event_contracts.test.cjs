'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {test} = require('node:test');
const {project, fingerprint, verifyEvidence} = require('../mcp/gxp_editor/event_contract_evidence.cjs');
const manifest = require('../mcp/gxp_editor/event_contracts.json');
const frontendRoot = process.env.GXP_FRONTEND_ROOT || 'G:/hoyi/updateComponents/gxp2.components';
const audited = manifest.contracts.find(item => item.component_type === 'FormTables');
const eventName = 'onChildrenCustomBeforeClick';
const event = {type:eventName, eventType:'configEvent', params:[{name:'returnValue', type:'output', dataType:'boolean'}]};
const catalog = `const componentEvents = {FormTables:[{type:'${eventName}', title:'label', eventType:'configEvent',
  params:[{name:'returnValue', type:'output', dataType:'boolean', title:'return'}]}]};`;
const forwarded = `import {OperationButtonClick} from 'runtime';
import {useEvents} from 'events';
function View() {const [configEvents] = useEvents(props);
  refresh();
  OperationButtonClick(a,b,c,d,e,f,g,h,i,configEvents.current?.${eventName});}`;
const runtime = `async function OperationButtonClick(a,b,c,d,e,f,g,h,i,${eventName}) {
  const id = e.id; const action = e.action; const name = e.name; let pageInbiz = makeInbiz();
  if (${eventName}) {
    const response = await ${eventName}({id:id, action:action, name:name, innerInbiz:pageInbiz});
    if (!response) { cleanup(); return; }
  }
  finish();
}`;
const selectors = [
  {kind:'component_event', component_type:'FormTables', event_name:eventName},
  {kind:'forwarded_event', function_name:'OperationButtonClick', event_name:eventName, argument_index:9, import_source:'runtime'},
  {kind:'callback_runtime', function_name:'OperationButtonClick', event_name:eventName, argument_index:9},
];
const originals = [catalog, forwarded, runtime];
function fixture(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'event-contract-'));
  fs.writeFileSync(path.join(root, 'package.json'), '{}');
  fs.symlinkSync(path.join(frontendRoot, 'node_modules'), path.join(root, 'node_modules'), process.platform === 'win32' ? 'junction' : 'dir');
  t.after(() => fs.rmSync(root, {recursive:true, force:true}));
  return root;
}
function write(root, name, source) {const file=path.join(root,name);fs.mkdirSync(path.dirname(file),{recursive:true});fs.writeFileSync(file,source);}
function fixtureEvidence(root) {
  return originals.map((source,index) => {
    const file = `source${index}.ts`;
    write(root,file,source);
    return {path:file, selector:selectors[index], structural_sha256:fingerprint(project(source,selectors[index],frontendRoot))};
  });
}
test('manifest remains anchored to the audited frontend event and runtime sources', () => {
  assert.equal(manifest.version, 2);
  assert.equal(audited.evidence_mode, 'structural_ast_v1');
  const result = verifyEvidence(frontendRoot, audited.evidence, event);
  assert.equal(result.length, 3);
  assert.ok(result.every(item => /^[a-f0-9]{64}$/.test(item.sha256)));
});
test('unrelated real catalog components, UI refresh, comments and formatting preserve audited evidence', t => {
  const root=fixture(t);
  for (const item of audited.evidence) {
    let source=fs.readFileSync(path.join(frontendRoot,item.path),'utf8');
    if (item.selector.kind === 'component_event') {
      source=source.replace(/(export const componentEvents[^=]*=\s*{)/, "$1\nnewcomponent: [{type:'newEvent', eventType:'event', params:[]}],");
      assert.match(source,/newcomponent:/);
    } else if (item.selector.kind === 'forwarded_event') {
      assert.ok(source.includes('setDetailRefreshSignal(prev => ({ token: prev.token + 1, relationId }))'));
      source=source.replace('setDetailRefreshSignal(prev => ({ token: prev.token + 1, relationId }))', 'setDetailRefreshSignal(prev => ({ token: prev.token + 2, relationId }))');
    }
    write(root,item.path,'// unrelated edit\n'+source.replace(/\r\n/g,'\n'));
  }
  assert.equal(verifyEvidence(root,audited.evidence,event).length,3);
});
test('synthetic independent fixtures accept unrelated edits and reject semantic drift', t => {
  const root=fixture(t), evidence=fixtureEvidence(root);
  assert.equal(verifyEvidence(root,evidence,event).length,3);
  const unrelated=[
    catalog.replace('FormTables:', "newcomponent:[{type:'newEvent',params:[]}], FormTables:").replace("title:'label'", "title:'another label'"),
    forwarded.replace('refresh();','refreshDifferentUI();'),
    runtime.replace('finish();','refreshUI();'),
  ];
  unrelated.forEach((source,index)=>write(root,evidence[index].path,source));
  assert.equal(verifyEvidence(root,evidence,event).length,3);
  const mutations=[
    [0,'catalog input',catalog.replace("params:[", "params:[{name:'payload',type:'input',dataType:'object'},")],
    [0,'catalog output type',catalog.replace("dataType:'boolean'", "dataType:'string'")],
    [0,'catalog output name',catalog.replace("name:'returnValue'", "name:'changed'")],
    [0,'catalog eventType',catalog.replace("eventType:'configEvent'", "eventType:'event'")],
    [1,'forwarded slot',forwarded.replace(`i,configEvents.current?.${eventName}`,`configEvents.current?.${eventName},i`)],
    [1,'forwarded import source',forwarded.replace("from 'runtime'", "from 'different-runtime'")],
    [1,'forwarded event name',forwarded.replace(`current?.${eventName}`,'current?.otherEvent')],
    [1,'forwarded binding',forwarded.replace('const [configEvents] = useEvents(props);', 'const [configEvents] = useEvents(props); function invoke(OperationButtonClick) { OperationButtonClick(a,b,c,d,e,f,g,h,i,configEvents.current?.onChildrenCustomBeforeClick); }')],
    [2,'payload key',runtime.replace('id:id','changed:id')],
    [2,'payload source',runtime.replace('const id = e.id','const id = e.changed')],
    [2,'payload binding',runtime.replace('innerInbiz:pageInbiz','innerInbiz:name')],
    [2,'await removal',runtime.replace(`await ${eventName}`,eventName)],
    [2,'false-result guard',runtime.replace('if (!response)','if (response)')],
    [2,'early return',runtime.replace('cleanup(); return;','cleanup(); return true;')],
    [2,'callback arity',runtime.replace('innerInbiz:pageInbiz});','innerInbiz:pageInbiz}, id);')],
    [2,'callback availability',runtime.replace(`if (${eventName})`,`if (true)`)],
    [2,'ambiguous callback',runtime.replace('finish();',`await ${eventName}({id:id}); finish();`)],
  ];
  for (const [index,label,source] of mutations) {
    originals.forEach((original,i)=>write(root,evidence[i].path,original));
    assert.notEqual(source,originals[index],label+' must alter the fixture');
    write(root,evidence[index].path,source);
    assert.throws(()=>verifyEvidence(root,evidence,event),/Runtime event contract structure changed/,label);
  }
  originals.forEach((original,i)=>write(root,evidence[i].path,original));
  assert.throws(()=>verifyEvidence(root,evidence,{...event,params:[]}),/compiled catalog differs/);
});
test('FormTables onData records the array consumer without inventing SDK unwrapping evidence', () => {
  const contract = manifest.contracts.find(item => item.component_type === 'FormTables' && item.event_name === 'onData');
  const onData = {type:'onData', eventType:'configEvent', params:[
    {name:'data',type:'input',dataType:'array'}, {name:'returnValue',type:'output',dataType:'array'},
  ]};
  assert.equal(verifyEvidence(frontendRoot, contract.evidence, onData).length, 2);
  assert.equal(contract.return_verification, 'sdk_wrapper_unverified');
  assert.equal(contract.return_contract.verified, false);
  assert.equal(contract.return_contract.consumer_result_type, 'array');
  assert.ok(contract.return_contract.sources.some(item => item.role === 'declaration_only_no_return_forwarding_implementation'));
});
test('array-consumer evidence rejects changed consumption and permits unrelated code', t => {
  const root=fixture(t);
  const selector={kind:'event_array_consumer',event_name:'onData',setter_name:'setDataSource'};
  const source=`function query() {
    Promise.resolve().then(() => configEvents.current.onData(result?.rows ?? [])).then(rows => {
      if (queryId !== currentId) return;
      if (Array.isArray(rows)) { setDataSource({Rows:rows, Total:total}); }
    });
    refresh();
  }`;
  const item={path:'consumer.ts',selector,structural_sha256:fingerprint(project(source,selector,frontendRoot))};
  write(root,item.path,source.replace('refresh();','refreshOtherUI();'));
  assert.equal(verifyEvidence(root,[item],null).length,1);
  for (const altered of [
    source.replace('Array.isArray(rows)','rows != null'),
    source.replace('Rows:rows','Rows:rows.returnValue'),
    source.replace('result?.rows ?? []','result'),
    source.replace('Promise.resolve()','otherSource()'),
    source.replace('setDataSource','setOtherDataSource'),
  ]) {
    write(root,item.path,altered);
    assert.throws(()=>verifyEvidence(root,[item],null),/Runtime event contract structure changed/);
  }
});
