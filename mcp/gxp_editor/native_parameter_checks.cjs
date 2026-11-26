'use strict';

function canonical(value) {
  if (Array.isArray(value)) return '[' + value.map(canonical).join(',') + ']';
  if (value && typeof value === 'object') {
    const entries = Object.keys(value).sort().map(key => JSON.stringify(key) + ':' + canonical(value[key]));
    return '{' + entries.join(',') + '}';
  }
  return JSON.stringify(value);
}

function reject(group, node, path, reasonCode, message) {
  const error = new Error(message);
  error.details = {group_key: group.key, node_key: node.key, path, reason_code: reasonCode};
  throw error;
}

function enumContracts(source) {
  if (source?.schema_version !== 1 || !Array.isArray(source.primitive_enums) ||
      !Array.isArray(source.strict_input_parameters)) return null;
  const byElement = new Map();
  const strictInputs = new Map();
  const seen = new Set();
  for (const row of source.primitive_enums) {
    if (!row || typeof row.element_key !== 'string' || !row.element_key ||
        !['inputParams', 'outputParams'].includes(row.section) ||
        typeof row.parameter_key !== 'string' || !row.parameter_key ||
        typeof row.required !== 'boolean' || !['string', 'number'].includes(row.value_type) ||
        !Array.isArray(row.allowed_values) || !row.allowed_values.length) return null;
    const identity = JSON.stringify([row.element_key, row.section, row.parameter_key]);
    if (seen.has(identity)) return null;
    seen.add(identity);
    const values = new Set();
    for (const value of row.allowed_values) {
      if (typeof value !== row.value_type || row.value_type === 'number' && !Number.isFinite(value) ||
          values.has(value)) return null;
      values.add(value);
    }
    if (!byElement.has(row.element_key)) byElement.set(row.element_key, []);
    byElement.get(row.element_key).push({...row, values});
  }
  for (const row of source.strict_input_parameters) {
    if (!row || typeof row.element_key !== 'string' || !row.element_key ||
        strictInputs.has(row.element_key) || !Array.isArray(row.allowed_keys) || !row.allowed_keys.length ||
        row.allowed_keys.some(key => typeof key !== 'string' || !key) ||
        new Set(row.allowed_keys).size !== row.allowed_keys.length) return null;
    strictInputs.set(row.element_key, new Set(row.allowed_keys));
  }
  return {byElement, strictInputs};
}

function sameScope(group, node, oldGroup, old) {
  return old && old.elementKey === node.elementKey && group.actionType === oldGroup.actionType &&
    canonical(old.depth || []) === canonical(node.depth || []);
}

function pointerToken(value) {
  return value.replaceAll('~', '~0').replaceAll('/', '~1');
}

function assertChangedEnums(baseline, candidate, sourceContract) {
  const contracts = enumContracts(sourceContract);
  const oldGroups = new Map((baseline?.actionData || []).map(group => [group.key, group]));
  for (const group of candidate.actionData || []) {
    const oldGroup = oldGroups.get(group.key);
    const oldNodes = new Map((oldGroup?.data || []).map(node => [node.key, node]));
    for (const node of group.data || []) {
      const old = oldNodes.get(node.key);
      const previous = sameScope(group, node, oldGroup, old) ? old : null;
      if (!contracts) {
        if (previous && canonical(previous.paramsValue) === canonical(node.paramsValue)) continue;
        reject(group, node, '/paramsValue', 'native_parameter_contract_unavailable',
          '当前原生参数选项契约不可用；重新构建匹配的编辑编译器后再规划。');
      }
      const allowedKeys = contracts.strictInputs.get(node.elementKey);
      if (allowedKeys) {
        const inputs = node.paramsValue?.inputParams || {};
        const before = previous?.paramsValue?.inputParams || {};
        for (const key of Object.keys(inputs)) {
          if (allowedKeys.has(key)) continue;
          if (previous && Object.hasOwn(before, key) && canonical(before[key]) === canonical(inputs[key])) continue;
          reject(group, node, '/paramsValue/inputParams/' + pointerToken(key), 'unknown_native_input_parameter',
            '参数名称不在此元件已核对的完整原生输入契约中；请使用契约中的准确名称。');
        }
      }
      for (const contract of contracts.byElement.get(node.elementKey) || []) {
        const values = node.paramsValue?.[contract.section] || {};
        const before = previous?.paramsValue?.[contract.section] || {};
        const present = Object.hasOwn(values, contract.parameter_key);
        const oldPresent = previous && Object.hasOwn(before, contract.parameter_key);
        const value = values[contract.parameter_key];
        if (previous && present === Boolean(oldPresent) && canonical(value) === canonical(before[contract.parameter_key])) continue;
        const path = '/paramsValue/' + contract.section + '/' + pointerToken(contract.parameter_key);
        if (!present || value == null) {
          if (contract.required) reject(group, node, path, 'native_choice_required',
            '缺少原生必填的固定选项参数；请使用当前原生契约中的选项值。');
          continue;
        }
        if (typeof value !== contract.value_type || !contract.values.has(value)) {
          reject(group, node, path, 'unsupported_native_choice',
            '参数值不在当前原生固定选项中；请读取节点契约并使用其准确值。');
        }
      }
    }
  }
}

module.exports = {assertChangedEnums};
