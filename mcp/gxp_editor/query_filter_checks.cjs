'use strict';

// These nodes use the native DbModelWhere protocol. Other condition dialects
// and SQL text must never be interpreted as model-filter records.
const queryElements = new Set([
  'SelectData', 'SelectModelData', 'UpdateData', 'UpdateDataByDict', 'DeleteData',
]);

function canonical(value) {
  if (Array.isArray(value)) return '[' + value.map(canonical).join(',') + ']';
  if (value && typeof value === 'object') {
    return '{' + Object.keys(value).sort().map(key => JSON.stringify(key) + ':' + canonical(value[key])).join(',') + '}';
  }
  return JSON.stringify(value);
}

function activeFilter(node) {
  const input = node.paramsValue?.inputParams || {};
  if (node.elementKey === 'SelectData') {
    const dataType = input.dataType || 'model';
    if (dataType === 'model') {
      if (input.selectDataConfig?.whereConditions) {
        return {tree: input.selectDataConfig.whereConditions,
          path: '/inputParams/selectDataConfig/whereConditions', source: {dataType, model: input.modelName}};
      }
      return {tree: input.whereConditions, path: '/inputParams/whereConditions',
        source: {dataType, model: input.modelName}};
    }
    if (dataType === 'dataSet') {
      const wrapped = input.whereConditions?.whereConditions;
      return {tree: wrapped || input.whereConditions,
        path: wrapped ? '/inputParams/whereConditions/whereConditions' : '/inputParams/whereConditions',
        source: {dataType, dataset: input.dataSetName}};
    }
    return null;
  }
  return {tree: input.whereConditions, path: '/inputParams/whereConditions',
    source: {model: input.modelName}};
}

function reject(group, node, path, reasonCode, message) {
  const error = new Error(message);
  error.details = {group_key: group.key, node_key: node.key,
    element_key: node.elementKey, path, reason_code: reasonCode};
  throw error;
}

function operatorContract(contract) {
  if (contract?.schema_version !== 1 || !Array.isArray(contract.operator_groups) ||
      !contract.field_type_map || typeof contract.field_type_map !== 'object') return null;
  const groups = new Map();
  const all = new Set();
  for (const group of contract.operator_groups) {
    if (!group || typeof group.type !== 'string' || groups.has(group.type) ||
        !Array.isArray(group.operators) || !group.operators.length) return null;
    const operators = new Set();
    for (const operator of group.operators) {
      if (!operator || typeof operator.value !== 'string' || !operator.value || operators.has(operator.value)) return null;
      operators.add(operator.value);
      all.add(operator.value);
    }
    groups.set(group.type, operators);
  }
  if (!all.size) return null;
  for (const [fieldType, group] of Object.entries(contract.field_type_map)) {
    if (!fieldType || typeof group !== 'string' || !groups.has(group)) return null;
  }
  return {groups, all, fieldTypes: contract.field_type_map};
}

function stableIdentity(tree) {
  if (!tree || typeof tree !== 'object') return null;
  for (const field of ['Id', 'id']) {
    if (typeof tree[field] === 'string' && tree[field]) return field + ':' + tree[field];
  }
  return null;
}

function matchChildren(before, children) {
  const oldCounts = new Map();
  const newCounts = new Map();
  for (const child of before) {
    const identity = stableIdentity(child);
    if (identity) oldCounts.set(identity, (oldCounts.get(identity) || 0) + 1);
  }
  for (const child of children) {
    const identity = stableIdentity(child);
    if (identity) newCounts.set(identity, (newCounts.get(identity) || 0) + 1);
  }
  const consumed = new Set();
  return children.map((child, index) => {
    const identity = stableIdentity(child);
    let match = -1;
    if (identity && oldCounts.get(identity) === 1 && newCounts.get(identity) === 1) {
      match = before.findIndex(old => stableIdentity(old) === identity);
    }
    if (match < 0 || consumed.has(match)) {
      const exact = old => canonical(old) === canonical(child);
      match = !consumed.has(index) && index < before.length && exact(before[index]) ? index :
        before.findIndex((old, oldIndex) => !consumed.has(oldIndex) && exact(old));
    }
    if (match < 0 || consumed.has(match)) return null;
    consumed.add(match);
    return before[match];
  });
}

function checkTree(tree, path, location, contract, before = null) {
  if (before && canonical(before) === canonical(tree)) return;
  if (tree == null) return;
  if (typeof tree !== 'object' || Array.isArray(tree)) {
    reject(location.group, location.node, path, 'invalid_query_filter', '模型查询筛选条件必须是原生条件树。');
  }
  if (tree.Logic !== undefined || tree.Filters !== undefined) {
    if (!['And', 'Or'].includes(tree.Logic) || !Array.isArray(tree.Filters)) {
      reject(location.group, location.node, path, 'invalid_query_filter', '模型查询条件组须使用原生 And/Or 和 Filters 数组。');
    }
    const oldChildren = before?.Logic === tree.Logic && Array.isArray(before.Filters) ? before.Filters : [];
    const previous = matchChildren(oldChildren, tree.Filters);
    tree.Filters.forEach((child, index) => checkTree(child, path + '/Filters/' + index,
      location, contract, previous[index]));
    return;
  }
  const fieldType = typeof tree.type === 'string' ? tree.type.toUpperCase() : '';
  const group = contract.fieldTypes[fieldType];
  // Imported historical filters can omit field type. The source-derived union
  // still rejects invented operators; only a known type narrows the options.
  const allowed = group ? contract.groups.get(group) : contract.all;
  if (typeof tree.Operator !== 'string' || !allowed.has(tree.Operator)) {
    reject(location.group, location.node, path + '/Operator', 'unsupported_query_operator',
      '模型查询运算符不在当前前端原生选项中；范围内使用 Any、范围外使用 NotAny，并核对字段类型。');
  }
}

function assertChangedFilters(baseline, candidate, sourceContract) {
  const oldGroups = new Map((baseline?.actionData || []).map(group => [group.key, group]));
  let contract;
  for (const group of candidate.actionData || []) {
    const oldGroup = oldGroups.get(group.key);
    const oldNodes = new Map((oldGroup?.data || []).map(node => [node.key, node]));
    for (const node of group.data || []) {
      if (!queryElements.has(node.elementKey)) continue;
      const filter = activeFilter(node);
      if (!filter || filter.tree == null) continue;
      const old = oldNodes.get(node.key);
      const samePlace = old && old.elementKey === node.elementKey && group.actionType === oldGroup.actionType &&
        canonical(old.depth || []) === canonical(node.depth || []);
      const before = samePlace ? activeFilter(old) : null;
      if (before && canonical(before.tree) === canonical(filter.tree) &&
          canonical(before.source) === canonical(filter.source)) continue;

      if (contract === undefined) contract = operatorContract(sourceContract);
      if (!contract) {
        reject(group, node, filter.path, 'query_operator_contract_unavailable',
          '当前原生模型查询运算符契约不可用；重新构建匹配的编辑编译器后再规划。');
      }
      const sameSource = before && canonical(before.source) === canonical(filter.source);
      checkTree(filter.tree, filter.path, {group, node}, contract, sameSource ? before.tree : null);
    }
  }
}

module.exports = {assertChangedFilters};
