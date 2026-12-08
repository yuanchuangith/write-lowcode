'use strict';

const fs = require('node:fs');
const path = require('node:path');
const {createRequire} = require('node:module');
const root = process.argv[2];
const load = root ? createRequire(path.join(path.resolve(root), 'package.json')) : require;
const parser = load('@babel/parser');
const traverse = load('@babel/traverse').default;
const comparators = new Set(['===', '!==', '==', '!=', '>', '>=', '<', '<=']);
const members = new Set(['MemberExpression', 'OptionalMemberExpression']);
const calls = new Set(['CallExpression', 'OptionalCallExpression']);
const componentMethods = new Set(['setValueToID', 'setValue', 'setValues']);
const shapeKeys = new Set(['start', 'end', 'loc', 'extra', 'leadingComments', 'trailingComments', 'innerComments']);
const collectionNames = new Set(['filter','map','flatMap','reduce','reduceRight','sort','some','every','find','findIndex',
  'Where','Select','SelectMany','OrderBy','OrderByDescending','ThenBy','ThenByDescending','GroupBy','Join','GroupJoin',
  'Distinct','Union','Intersect','Except','Skip','Take','Cast','OfType','Any','All','Count','Sum','Min','Max','Average','Aggregate',
  'First','FirstOrDefault','Single','SingleOrDefault','Last','LastOrDefault']);

function expression(code) {
  return parser.parseExpression(code, {allowAwaitOutsideFunction: true});
}
function parse(code) {
  const node = expression(code);
  return {node, ast: {type:'File', program: {type:'Program', sourceType:'script',
    interpreter:null, directives:[], body: [{type:'ExpressionStatement', expression:node}]}}};
}
function canonical(n) {
  return JSON.stringify(n, (key, value) => shapeKeys.has(key) ? undefined : value);
}
function property(node) {
  if (!node || !members.has(node.type)) return '';
  if (!node.computed && node.property.type === 'Identifier') return node.property.name;
  return node.property.type === 'StringLiteral' ? node.property.value : '';
}
function isInbiz(node, scope) {
  return node?.type === 'Identifier' && node.name === 'inbiz' && !scope.getBinding('inbiz');
}
function component(node, scope) {
  return calls.has(node?.type) && isInbiz(node.callee, scope);
}
function hiddenWrite(ast) {
  let hidden = false;
  const detect = (p) => {
    const m = p.node.callee;
    const name = property(m);
    if ((name === 'setValues' && isInbiz(m.object, p.scope)) ||
        (componentMethods.has(name) && component(m.object, p.scope))) hidden = true;
  };
  const assignment = (p) => {
    const m = p.node.left || p.node.argument;
    if (property(m) === 'value' && component(m.object, p.scope)) hidden = true;
  };
  traverse(ast, {Function(p) {
    // A stored callback is not a write during value calculation. An invoked
    // IIFE is, and must not be used to hide platform calls.
    if (!calls.has(p.parent.type) || p.parent.callee !== p.node) p.skip();
  }, CallExpression: detect, OptionalCallExpression: detect,
    AssignmentExpression: assignment, UpdateExpression: assignment});
  return hidden;
}
function alwaysBoolean(n) {
  if (n.type === 'ConditionalExpression') return alwaysBoolean(n.consequent) && alwaysBoolean(n.alternate);
  if (n.type === 'CallExpression' && property(n.callee) === 'includes' && n.callee.object.type === 'ArrayExpression') return true;
  return n.type === 'BooleanLiteral' || (n.type === 'BinaryExpression' && comparators.has(n.operator)) ||
    (n.type === 'UnaryExpression' && n.operator === '!');
}
function nativeReady(n) {
  if (n.type === 'LogicalExpression' && ['&&','||'].includes(n.operator)) {
    const left = nativeReady(n.left), right = nativeReady(n.right);
    return left && right ? left + right : 0;
  }
  // A boolean leaf can be one parenthesized native target. The generator joins
  // child filters with &&/||, preserving guarded evaluation.
  return alwaysBoolean(n) ? 1 : 0;
}
function branchCount(n) {
  if (n.type === 'LogicalExpression') return branchCount(n.left) + branchCount(n.right);
  if (n.type === 'ConditionalExpression') return branchCount(n.consequent) + branchCount(n.alternate);
  return 1;
}
function children(node) {
  return Object.entries(node).filter(([key]) => !shapeKeys.has(key)).flatMap(([, value]) =>
    Array.isArray(value) ? value.filter(n => n && typeof n.type === 'string') :
      value && typeof value.type === 'string' ? [value] : []);
}
function isCollection(n) { return calls.has(n?.type) && collectionNames.has(property(n.callee)); }
function functionNode(n) {
  return ['ArrowFunctionExpression','FunctionExpression','FunctionDeclaration','ObjectMethod','ClassMethod'].includes(n?.type);
}
function immediatelyInvoked(n, parent) { return calls.has(parent?.type) && parent.callee === n; }
function executedCollectionCallback(n, parent) {
  return functionNode(n) && calls.has(parent?.type) && isCollection(parent) && parent.arguments.includes(n);
}
function containsCollection(n, parent = null) {
  if (functionNode(n) && !immediatelyInvoked(n, parent) && !executedCollectionCallback(n, parent)) return false;
  return isCollection(n) || children(n).some(child => containsCollection(child, n));
}
function chainCount(n) {
  if (!calls.has(n?.type)) return 0;
  const receiver = members.has(n.callee?.type) ? n.callee.object : null;
  return (isCollection(n) ? 1 : 0) + (receiver ? chainCount(receiver) : 0);
}
function businessStatements(n) {
  const own = /Statement$/.test(n.type) && !['BlockStatement','EmptyStatement'].includes(n.type) ? 1 : 0;
  if (functionNode(n)) return own;
  return own + children(n).reduce((count, child) => count + businessStatements(child), 0);
}
function structure(n, conditionalDepth = 0) {
  const depth = conditionalDepth + (n.type === 'ConditionalExpression' ? 1 : 0);
  if (depth >= 2) return ['nested_conditional', '多层三元表达式隐藏业务分支；在原位置使用可见条件。'];
  if (n.type === 'LogicalExpression' && branchCount(n) >= 4)
    return ['complex_expression', '单个表达式混合多个判断；使用原生条件保留短路和求值顺序。'];
  if (chainCount(n) >= 3) return ['long_collection_chain', '集合运算链含至少三个步骤；按职责拆成局部计算。'];
  if (isCollection(n) && n.arguments.some(a => containsCollection(a, n)))
    return ['nested_collection_operation', '集合计算内部再次筛选或聚合；拆出清楚的原生步骤。'];
  if (n.type === 'ConditionalExpression' && containsCollection(n))
    return ['branch_collection_expression', '业务分支和集合计算混在同一表达式；先展示原生分支。'];
  if (['ArrowFunctionExpression','FunctionExpression'].includes(n.type) && n.body?.type === 'BlockStatement' &&
      (n.body.body.filter(s => s.type !== 'EmptyStatement').length > 1 || businessStatements(n.body) > 1))
    return ['business_block_expression', '表达式包含多语句业务函数；使用原生条件、调用和赋值步骤。'];
  for (const child of children(n)) {
    // A nested callback is a separate evaluation scope. Its own branch depth
    // remains checked, but a surrounding conditional cannot make it nested.
    const callback = functionNode(child);
    const executed = immediatelyInvoked(child, n) || executedCollectionCallback(child, n);
    const finding = structure(child, callback && !executed ? 0 : depth);
    if (finding) return finding;
  }
  return null;
}
function inspect(job) {
  const row = (rule, status, reason) => ({rule, status, reason, group_key:job.group_key,
    node_key:job.node_key, field_path:job.field_path});
  try {
    if (job.inspection === 'throw') {
      let ast;
      try { ast = parse(job.code).ast; }
      catch { ast = parser.parse(job.code, {allowAwaitOutsideFunction: true, allowReturnOutsideFunction: true}); }
      let found = false;
      traverse(ast, {ThrowStatement() { found = true; }});
      return found ? row('throw_expression', 'failed', '自定义执行代码包含抛错出口。') : null;
    }
    const {node, ast} = parse(job.code);
    if (job.value_expression && hiddenWrite(ast)) return row('hidden_platform_write', 'failed',
      '变量值里包含平台写入。改用等价的原生赋值或调用元件，保留原分支和执行顺序。');
    const count = branchCount(node);
    if (job.wrapper && count >= 3) {
      let moved = false;
      if (job.previous_predicate) {
        try { moved = canonical(node) === canonical(expression(job.previous_predicate)); } catch {}
      }
      if (moved || nativeReady(node) >= 3) return row('wrapped_single_use_predicate', 'failed',
        '相邻 IF 只读取这个变量，复合判断仍藏在初值。把可等价的条件放回画布，保留短路顺序。');
    }
    const structural = structure(node);
    if (structural) return row(structural[0], 'failed', structural[1]);
    if (count >= 4) return row('complex_expression', 'failed',
      '单个表达式混合多个判断；使用原生条件保留短路和求值顺序。');
  } catch {
    return row('expression_unverified', 'failed', '表达式无法静态分析；修复分析器或表达式后重新规划。');
  }
  return null;
}

const jobs = JSON.parse(fs.readFileSync(0, 'utf8'));
process.stdout.write(JSON.stringify(jobs.map(inspect).filter(Boolean)));
