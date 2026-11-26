'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {assertChangedFilters} = require('../mcp/gxp_editor/query_filter_checks.cjs');

const contract = {
  schema_version: 1,
  operator_groups: [
    {type: 'text', operators: ['Equal', 'Any', 'NotAny', 'Contains'].map(value => ({value, label: value}))},
    {type: 'number', operators: ['Equal', 'GreaterThan'].map(value => ({value, label: value}))},
  ],
  field_type_map: {VARCHAR: 'text', INT: 'number'},
  sort_directions: ['asc', 'desc'],
};
const empty = {actionData: []};
function canvas(tree, options = {}) {
  const input = {modelName: {modelName: 'Fixture'}, selectDataConfig: {whereConditions: tree, sort: []}};
  const node = {key: 'query', elementKey: 'SelectData', depth: [],
    paramsValue: {inputParams: input, outputParams: {}}};
  Object.assign(node, options.node);
  return {actionData: [{key: 'main', actionType: 'csharp', data: [node]}]};
}
function leaf(operator = 'Any', type = 'VARCHAR') {
  return {Field: 'Id', Operator: operator, type,
    ParamInput: {paramTypes: 'custom', code: 'ids', value: 'ids'}};
}
function check(before, after, metadata = contract) {
  assertChangedFilters(before, after, metadata);
}

test('new In and unknown operators fail with exact path; native Any is retained', () => {
  for (const operator of ['In', 'NotIn', 'invented']) {
    const candidate = canvas({Logic: 'And', Filters: [{Logic: 'Or', Filters: [leaf(operator)]}]});
    assert.throws(() => check(empty, candidate), error => {
      assert.equal(error.details.reason_code, 'unsupported_query_operator');
      assert.equal(error.details.path, '/inputParams/selectDataConfig/whereConditions/Filters/0/Filters/0/Operator');
      assert.equal(error.details.node_key, 'query');
      return true;
    });
  }
  const candidate = canvas(leaf());
  const snapshot = JSON.stringify(candidate);
  check(empty, candidate);
  assert.equal(JSON.stringify(candidate), snapshot);
});

test('new and changed leaves require nonblank fields while untouched siblings remain', () => {
  for (const field of ['', '  ', null, undefined]) {
    const condition = {...leaf('Equal'), Field: field};
    assert.throws(() => check(empty, canvas(condition)), error =>
      error.details.reason_code === 'invalid_query_field' && error.details.path.endsWith('/Field'));
  }
  const baseline = canvas({Logic: 'And', Filters: [{...leaf('Equal'), Field: ''}, leaf('Equal')]});
  const candidate = structuredClone(baseline);
  candidate.actionData[0].data[0].paramsValue.inputParams.selectDataConfig.whereConditions.Filters[1].ParamInput.code = 'newIds';
  check(baseline, candidate);
  candidate.actionData[0].data[0].paramsValue.inputParams.selectDataConfig.whereConditions.Filters[0].ParamInput.code = 'newIds';
  assert.throws(() => check(baseline, candidate), /非空原生字段/);
});

test('changed native sorting validates row shape, directions and duplicate fields', () => {
  const candidate = canvas(leaf('Equal'));
  const sort = rows => {
    candidate.actionData[0].data[0].paramsValue.inputParams.selectDataConfig.sort = rows;
    return () => check(empty, candidate);
  };
  sort([{field: 'Id', sort: 'asc'}, {field: 'Title', sort: 'desc'}])();
  for (const field of ['', ' ', null]) {
    assert.throws(sort([{field, sort: 'asc'}]), error => error.details.reason_code === 'invalid_query_sort');
  }
  for (const direction of ['ascending', 'ASC', '', undefined]) {
    assert.throws(sort([{field: 'Id', sort: direction}]), error =>
      error.details.reason_code === 'unsupported_query_sort' && error.details.path.endsWith('/0/sort'));
  }
  assert.throws(sort([{field: 'Id', sort: 'asc'}, {field: 'Id', sort: 'desc'}]), error =>
    error.details.reason_code === 'duplicate_query_sort_field' && error.details.path.endsWith('/1/field'));
  assert.throws(sort({field: 'Id', sort: 'asc'}), /排序行数组/);
});

test('untouched legacy sorting is retained but source or sorting changes revalidate', () => {
  const baseline = canvas(leaf('Equal'));
  baseline.actionData[0].data[0].paramsValue.inputParams.selectDataConfig.sort = [{field: 'Id', sort: 'ascending'}];
  const candidate = structuredClone(baseline);
  candidate.actionData[0].data[0].paramsValue.inputParams.selectDataConfig.whereConditions.ParamInput.code = 'newIds';
  check(baseline, candidate);
  const moved = structuredClone(candidate);
  moved.actionData[0].data[0].depth = ['new-branch'];
  assert.throws(() => check(baseline, moved), /排序方向/);
  candidate.actionData[0].data[0].paramsValue.inputParams.modelName = {modelName: 'Other'};
  assert.throws(() => check(baseline, candidate), /排序方向/);
});

test('valid sort sibling edits preserve untouched historical bad rows with one-use matching', () => {
  const baseline = canvas(leaf('Equal'));
  baseline.actionData[0].data[0].paramsValue.inputParams.selectDataConfig.sort = [
    {id: 'old', field: 'Legacy', sort: 'ascending'}, {id: 'valid', field: 'Title', sort: 'asc'},
  ];
  const candidate = structuredClone(baseline);
  const rows = candidate.actionData[0].data[0].paramsValue.inputParams.selectDataConfig.sort;
  rows[1].sort = 'desc';
  rows.push({id: 'new', field: 'Other', sort: 'asc'});
  check(baseline, candidate);
  rows.push({...rows[0]});
  assert.throws(() => check(baseline, candidate), /排序方向|不能重复/);
});

test('unchanged duplicate sort fields remain baseline-only, new duplicates and scope moves fail', () => {
  const baseline = canvas(leaf('Equal'));
  baseline.actionData[0].data[0].paramsValue.inputParams.selectDataConfig.sort = [
    {id: 'first', field: 'Id', sort: 'asc'}, {id: 'second', field: 'Id', sort: 'desc'},
  ];
  const candidate = structuredClone(baseline);
  const rows = candidate.actionData[0].data[0].paramsValue.inputParams.selectDataConfig.sort;
  rows.push({id: 'valid', field: 'Title', sort: 'asc'});
  check(baseline, candidate);
  const moved = structuredClone(candidate);
  moved.actionData[0].data[0].depth = ['new-branch'];
  assert.throws(() => check(baseline, moved), /不能重复/);
  rows[2].field = 'Id';
  assert.throws(() => check(baseline, candidate), /不能重复/);
});

test('dataset sorting is checked even when its filter tree is absent', () => {
  const candidate = canvas(null);
  candidate.actionData[0].data[0].paramsValue.inputParams = {
    dataType: 'dataSet', dataSetName: {value: 'dataset'},
    whereConditions: {sort: [{field: 'Id', sort: 'ascending'}]},
  };
  assert.throws(() => check(empty, candidate), error =>
    error.details.path === '/inputParams/whereConditions/sort/0/sort');
  const missingContract = {...contract};
  delete missingContract.sort_directions;
  candidate.actionData[0].data[0].paramsValue.inputParams.whereConditions.sort[0].sort = 'asc';
  assert.throws(() => check(empty, candidate, missingContract), error =>
    error.details.reason_code === 'query_sort_contract_unavailable');
});

test('known field types restrict operators; unknown types use the verified union', () => {
  assert.throws(() => check(empty, canvas(leaf('Any', 'INT'))), /原生选项/);
  check(empty, canvas(leaf('GreaterThan', 'INT')));
  check(empty, canvas(leaf('Any', 'unknown')));
  assert.throws(() => check(empty, canvas(leaf('In', 'unknown'))), /原生选项/);
});

test('untouched legacy query is not widened, including unrelated output changes', () => {
  const baseline = canvas(leaf('In'));
  const candidate = structuredClone(baseline);
  candidate.actionData[0].data[0].paramsValue.outputParams.rows = {code: 'newRows'};
  check(baseline, candidate);
  candidate.actionData[0].data[0].paramsValue.inputParams.selectDataConfig.whereConditions.ParamInput.code = 'newIds';
  assert.throws(() => check(baseline, candidate), /原生选项/);
});

test('changed valid sibling preserves historical In with stable identities or exact equality', () => {
  for (const identities of [false, true]) {
    const legacy = {...leaf('In'), ...(identities ? {Id: 'legacy'} : {})};
    const valid = {...leaf('Equal'), Field: 'Status', ...(identities ? {id: 'valid'} : {})};
    const baseline = canvas({Logic: 'And', Filters: [legacy, valid]});
    const candidate = structuredClone(baseline);
    const tree = candidate.actionData[0].data[0].paramsValue.inputParams.selectDataConfig.whereConditions;
    tree.Filters[1].ParamInput.code = 'newValue';
    check(baseline, candidate);
    tree.Filters.push({...leaf('Any'), Field: 'Owner'});
    check(baseline, candidate);
    tree.Filters.push(structuredClone(legacy));
    assert.throws(() => check(baseline, candidate), /原生选项/);
  }
});

test('legacy operator is rechecked when its field, value or ancestor logic changes', () => {
  const baseline = canvas({Logic: 'And', Filters: [{...leaf('In'), Id: 'legacy'}, leaf('Equal')]});
  for (const change of [
    tree => {tree.Logic = 'Or';},
    tree => {tree.Filters[0].Field = 'Owner';},
    tree => {tree.Filters[0].ParamInput.code = 'otherIds';},
    tree => {tree.Filters[0].Operator = 'NotIn';},
  ]) {
    const candidate = structuredClone(baseline);
    change(candidate.actionData[0].data[0].paramsValue.inputParams.selectDataConfig.whereConditions);
    assert.throws(() => check(baseline, candidate), /原生选项/);
  }
});

test('invented query group logic is rejected', () => {
  assert.throws(() => check(empty, canvas({Logic: 'invented', Filters: []})), error =>
    error.details.reason_code === 'invalid_query_filter');
});

test('changing query model or moving query to another depth requires validation', () => {
  const baseline = canvas(leaf('In'));
  const candidate = structuredClone(baseline);
  candidate.actionData[0].data[0].paramsValue.inputParams.modelName = {modelName: 'Other'};
  assert.throws(() => check(baseline, candidate), /原生选项/);
  const moved = structuredClone(baseline);
  moved.actionData[0].data[0].depth = ['branch'];
  assert.throws(() => check(baseline, moved), /原生选项/);
});

test('missing native contract blocks changed queries but keeps untouched legacy readable', () => {
  const baseline = canvas(leaf('In'));
  check(baseline, baseline, undefined);
  assert.throws(() => assertChangedFilters(empty, canvas(leaf()), undefined), error =>
    error.details.reason_code === 'query_operator_contract_unavailable');
});

test('non-model SQL strings, ParamInput code and IF condition dialects are excluded', () => {
  const sql = canvas(null);
  sql.actionData[0].data[0].paramsValue.inputParams = {dataType: 'sql', sql: 'select * from table where Id in (1,2)'};
  check(empty, sql, undefined);
  const other = canvas({Operator: 'In'}, {node: {elementKey: 'IfCondition'}});
  check(empty, other, undefined);
  const text = canvas(leaf('Equal'));
  text.actionData[0].data[0].paramsValue.inputParams.selectDataConfig.whereConditions.ParamInput.code = '"In"';
  check(empty, text);
});

test('dataset wrapper and direct model mutation filters share native semantics', () => {
  const dataset = canvas(null);
  dataset.actionData[0].data[0].paramsValue.inputParams = {
    dataType: 'dataSet', dataSetName: {value: 'dataset'}, whereConditions: {whereConditions: leaf('In'), sort: []},
  };
  assert.throws(() => check(empty, dataset), error =>
    error.details.path === '/inputParams/whereConditions/whereConditions/Operator');
  for (const elementKey of ['SelectModelData', 'UpdateData', 'UpdateDataByDict', 'DeleteData']) {
    const direct = canvas(null, {node: {elementKey}});
    direct.actionData[0].data[0].paramsValue.inputParams.whereConditions = leaf('In');
    assert.throws(() => check(empty, direct), /原生选项/);
    direct.actionData[0].data[0].paramsValue.inputParams.whereConditions = leaf();
    check(empty, direct);
  }
});
