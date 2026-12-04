'use strict';
// Static, source-bound evidence for audited event payloads. Never executes source.
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const {createRequire} = require('node:module');

const omitted = new Set(['start', 'end', 'loc', 'extra', 'leadingComments', 'trailingComments', 'innerComments']);
const hash = value => crypto.createHash('sha256').update(value).digest('hex');
function normalized(value) {
  if (Array.isArray(value)) return value.map(normalized);
  if (!value || typeof value !== 'object') return value;
  return Object.fromEntries(Object.keys(value).filter(key => !omitted.has(key)).sort()
    .map(key => [key, normalized(value[key])]));
}
const fingerprint = value => hash(JSON.stringify(normalized(value)));
const fail = message => {throw new Error('Runtime event contract structure changed; reverify ' + message);};
function one(items, label) {if (items.length !== 1) fail(label + ' is missing or ambiguous'); return items[0];}
function propertyName(node) {
  if (node?.type === 'Identifier') return node.name;
  if (node?.type === 'StringLiteral') return node.value;
  return null;
}
function properties(node, label) {
  if (node?.type !== 'ObjectExpression') fail(label + ' must be a static object');
  const result = {};
  for (const item of node.properties) {
    const name = !item.computed && item.type === 'ObjectProperty' ? propertyName(item.key) : null;
    if (!name || Object.hasOwn(result, name)) fail(label + ' contains dynamic or duplicate fields');
    result[name] = item.value;
  }
  return result;
}
function literal(node, label) {
  if (!node || !['StringLiteral', 'BooleanLiteral', 'NumericLiteral'].includes(node.type)) fail(label + ' is not static');
  return node.value;
}
function eventSignature(event) {
  if (!event || !Array.isArray(event.params)) fail('catalog event parameters');
  return {type: event.type, eventType: event.eventType || null,
    params: event.params.map(param => ({name: param.name, type: param.type, dataType: param.dataType}))};
}
function catalogProjection(ast, traverse, selector) {
  const declarations = [];
  traverse(ast, {VariableDeclarator(p) {
    if (p.node.id.type === 'Identifier' && p.node.id.name === 'componentEvents') declarations.push(p.node.init);
  }});
  const groups = properties(one(declarations, 'componentEvents declaration'), 'componentEvents');
  const component = groups[selector.component_type];
  if (component?.type !== 'ArrayExpression') fail('component event array');
  const events = component.elements.map(item => properties(item, 'component event'));
  const event = one(events.filter(item => literal(item.type, 'event type') === selector.event_name), 'component event');
  if (event.params?.type !== 'ArrayExpression') fail('event params array');
  return {type: literal(event.type, 'event type'), eventType: event.eventType ? literal(event.eventType, 'eventType') : null,
    params: event.params.elements.map(item => {
      const fields = properties(item, 'event parameter');
      return {name: literal(fields.name, 'parameter name'), type: literal(fields.type, 'parameter direction'),
        dataType: literal(fields.dataType, 'parameter data type')};
    })};
}
function branchTests(p, stop) {
  const result = [];
  for (let at = p.parentPath; at && at !== stop; at = at.parentPath) {
    if (at.isIfStatement()) result.push({kind: 'if', test: at.node.test,
      arm: p.findParent(candidate => candidate.parentPath === at)?.key || ''});
    if (at.isConditionalExpression()) result.push({kind: 'conditional', test: at.node.test});
  }
  return result;
}
function forwardingProjection(ast, traverse, selector) {
  const imports = [], references = [];
  traverse(ast, {ImportDeclaration(p) {
    if (p.node.source.value === selector.import_source) imports.push(p);
  }, CallExpression(p) {
    if (p.node.callee.type === 'Identifier' && p.node.callee.name === selector.function_name) references.push(p);
  }});
  const imported = one(imports, 'runtime handler import');
  const specifier = one(imported.node.specifiers.filter(item => item.type === 'ImportSpecifier' &&
    propertyName(item.imported) === selector.function_name && item.local.name === selector.function_name), 'handler import binding');
  const call = one(references, 'event forwarding call');
  const binding = call.scope.getBinding(selector.function_name);
  if (!binding || binding.path.node !== specifier || binding.constantViolations.length) fail('handler import resolution');
  const argument = call.node.arguments[selector.argument_index];
  if (!argument || call.node.arguments.some(item => item.type === 'SpreadElement')) fail('forwarded event argument');
  const expected = argument.type === 'OptionalMemberExpression' && !argument.computed &&
    propertyName(argument.property) === selector.event_name && argument.object.type === 'MemberExpression' &&
    !argument.object.computed && propertyName(argument.object.property) === 'current' &&
    argument.object.object.type === 'Identifier' && argument.object.object.name === 'configEvents';
  if (!expected) fail('event forwarding expression');
  const source = call.scope.getBinding('configEvents');
  if (!source || !source.path.isVariableDeclarator() || source.constantViolations.length) fail('configEvents binding');
  const declaration = source.path.node;
  if (declaration.id.type !== 'ArrayPattern' || declaration.id.elements[0]?.name !== 'configEvents' ||
      declaration.init?.type !== 'CallExpression' || declaration.init.callee.name !== 'useEvents') fail('event source');
  const sourceImport = source.path.scope.getBinding('useEvents');
  if (!sourceImport?.path.isImportSpecifier() || sourceImport.constantViolations.length) fail('event source import');
  return {function_name: selector.function_name, argument_index: selector.argument_index,
    argument_count: call.node.arguments.length, import_source: imported.node.source.value,
    event_source_import: {imported: propertyName(sourceImport.path.node.imported), source: sourceImport.path.parent.source.value},
    event_source: declaration.init, argument, branch_tests: branchTests(call, null)};
}
function runtimeProjection(ast, traverse, selector) {
  const functions = [];
  traverse(ast, {FunctionDeclaration(p) {if (p.node.id?.name === selector.function_name) functions.push(p);}});
  const owner = one(functions, 'runtime handler function');
  const parameter = owner.node.params[selector.argument_index];
  if (parameter?.type !== 'Identifier' || parameter.name !== selector.event_name) fail('runtime callback parameter');
  const binding = owner.scope.getBinding(selector.event_name);
  if (!binding || binding.constantViolations.length) fail('runtime callback binding');
  const references = binding.referencePaths;
  const calls = references.filter(p => p.parentPath.isCallExpression() && p.key === 'callee').map(p => p.parentPath);
  const call = one(calls, 'runtime callback invocation');
  const guards = references.filter(p => p.parentPath.isIfStatement() && p.key === 'test');
  if (references.length !== 2 || guards.length !== 1 || !call.findParent(p => p === guards[0].parentPath)) fail('runtime callback availability guard');
  if (call.node.arguments.length !== 1) fail('runtime callback arity');
  const payload = properties(call.node.arguments[0], 'runtime callback payload');
  const sources = {};
  for (const [name, value] of Object.entries(payload)) {
    if (value.type !== 'Identifier') fail('runtime payload field ' + name);
    const source = call.scope.getBinding(value.name);
    if (!source || !source.path.isVariableDeclarator() || source.constantViolations.length && name !== 'innerInbiz') fail('runtime payload source ' + name);
    sources[name] = {declaration: source.path.node, writes: source.constantViolations.map(p => p.node)};
  }
  const awaited = call.parentPath;
  const result = awaited.parentPath;
  if (!awaited.isAwaitExpression() || !result.isVariableDeclarator() || result.node.id.type !== 'Identifier') fail('awaited callback result');
  const resultBinding = result.scope.getBinding(result.node.id.name);
  if (!resultBinding || resultBinding.constantViolations.length || resultBinding.referencePaths.length !== 1) fail('callback result binding');
  const reference = resultBinding.referencePaths[0];
  const negation = reference.parentPath, cancellation = negation.parentPath;
  if (!negation.isUnaryExpression({operator: '!'}) || !cancellation.isIfStatement() || negation.key !== 'test' || cancellation.node.alternate) fail('false-result guard');
  const body = cancellation.node.consequent;
  if (body.type !== 'BlockStatement' || body.body.at(-1)?.type !== 'ReturnStatement' || body.body.at(-1).argument) fail('false-result early return');
  if (result.parentPath.parentPath !== cancellation.parentPath) fail('callback result guard scope');
  return {function_name: selector.function_name, function_async: owner.node.async, parameter, payload: call.node.arguments[0],
    payload_sources: sources, awaited: true, guard_test: cancellation.node.test, cancellation: 'return_void',
    branch_tests: branchTests(call, owner)};
}
function arrayConsumerProjection(ast, traverse, selector) {
  const calls = [];
  traverse(ast, {CallExpression(p) {
    const callee = p.node.callee;
    if (callee.type === 'MemberExpression' && !callee.computed && propertyName(callee.property) === selector.event_name
        && callee.object.type === 'MemberExpression' && !callee.object.computed
        && propertyName(callee.object.property) === 'current' && callee.object.object.name === 'configEvents') calls.push(p);
  }});
  const call = one(calls, 'array event invocation');
  const callback = call.parentPath;
  const firstThen = callback.parentPath, nextMember = firstThen.parentPath, nextThen = nextMember.parentPath;
  if (!callback.isArrowFunctionExpression() || callback.node.body !== call.node || !firstThen.isCallExpression()
      || firstThen.node.callee.type !== 'MemberExpression' || propertyName(firstThen.node.callee.property) !== 'then'
      || nextMember.node.type !== 'MemberExpression' || propertyName(nextMember.node.property) !== 'then'
      || !nextThen.isCallExpression()) fail('array event promise consumption');
  const consumer = nextThen.get('arguments.0');
  if (!consumer?.isArrowFunctionExpression() || consumer.node.params.length !== 1
      || consumer.node.params[0].type !== 'Identifier') fail('array event result parameter');
  const resultName = consumer.node.params[0].name, guards = [], updates = [];
  consumer.traverse({CallExpression(p) {
    const callee = p.node.callee;
    if (callee.type === 'MemberExpression' && !callee.computed && callee.object.name === 'Array'
        && propertyName(callee.property) === 'isArray' && p.node.arguments[0]?.name === resultName) guards.push(p);
    if (callee.type === 'Identifier' && callee.name === selector.setter_name) updates.push(p);
  }});
  const guard = one(guards, 'array result guard'), update = one(updates, 'array result update');
  if (!guard.parentPath.isIfStatement() || guard.key !== 'test'
      || !update.findParent(p => p === guard.parentPath)) fail('array result update guard');
  const output = properties(update.node.arguments[0], 'array result update');
  if (output.Rows?.type !== 'Identifier' || output.Rows.name !== resultName) fail('array result forwarding');
  return {event_name: selector.event_name, promise_source:firstThen.node.callee, arguments:call.node.arguments, result_type:'array',
    consumer:consumer.node, sdk_wrapper_verified:false};
}
function project(source, selector, frontendRoot) {
  const load = createRequire(path.join(frontendRoot, 'package.json'));
  const parser = load('@babel/parser'), traverse = load('@babel/traverse').default;
  const ast = parser.parse(source, {sourceType: 'module', plugins: ['typescript', 'jsx']});
  const extractors = {component_event: catalogProjection, forwarded_event: forwardingProjection,
    callback_runtime: runtimeProjection, event_array_consumer: arrayConsumerProjection};
  if (!Object.hasOwn(extractors, selector.kind)) fail('unknown evidence selector');
  return extractors[selector.kind](ast, traverse, selector);
}
function verifyEvidence(root, items, event) {
  const boundary = fs.realpathSync(root), evidence = [];
  for (const item of items) {
    const file = fs.realpathSync(path.resolve(boundary, item.path));
    if (!file.startsWith(boundary + path.sep)) fail('evidence path escapes frontend repository');
    const source = fs.readFileSync(file);
    if (source.length > 3 * 1024 * 1024) fail('source evidence exceeds analysis budget');
    if (!item.selector) {
      if (hash(source) !== item.sha256) fail(item.path);
      evidence.push({...item}); continue;
    }
    const projection = project(source.toString('utf8'), item.selector, boundary);
    const observed = fingerprint(projection);
    if (observed !== item.structural_sha256) fail(item.path + ' (' + item.selector.kind + ')');
    if (item.selector.kind === 'component_event' && fingerprint(eventSignature(event)) !== observed)
      fail('compiled catalog differs from current event declaration');
    evidence.push({...item, sha256: hash(source)});
  }
  return evidence;
}
module.exports = {verifyEvidence, project, fingerprint, eventSignature};
