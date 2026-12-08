'use strict';
// Extend only the recognized compiler dispatch in memory. The frontend bundle stays unchanged.
const fs = require('node:fs');
const path = require('node:path');
const Module = require('node:module');
const extensionPath = path.join(__dirname, 'canvas_operations.cjs');
const checksPath = path.join(__dirname, 'event_binding_checks.cjs');
const interfaceMetadata = require('./interface_metadata.cjs');
const incremental = require('./incremental_codegen.cjs');
const generationModes = require('./generation_modes.cjs');
const executionCoverage = require('./execution_coverage.cjs');
const queryFilterChecks = require('./query_filter_checks.cjs');
const nativeParameterChecks = require('./native_parameter_checks.cjs');
const submitHook = require('./submit_hook_contract.cjs');
const crypto = require('node:crypto');
let compilationSeed = null;
let compilationCounter = 0;
function canonical(value) {
  if (Array.isArray(value)) return '[' + value.map(canonical).join(',') + ']';
  if (value && typeof value === 'object') return '{' + Object.keys(value).sort().map(key=>JSON.stringify(key) + ':' + canonical(value[key])).join(',') + '}';
  return JSON.stringify(value);
}
function reproducibleCompile(design, compile) {
  const previousSeed = compilationSeed, previousCounter = compilationCounter;
  compilationSeed = crypto.createHash('sha256').update(canonical(design)).digest();
  compilationCounter = 0;
  try { return interfaceMetadata.withSnapshot(design, () => executionCoverage.capture(design, compile)); }
  finally { compilationSeed = previousSeed; compilationCounter = previousCounter; }
}
function uuidBytes(size, fallback) {
  if (!compilationSeed) return fallback();
  const parts = [];
  for (let remaining=size; remaining>0; remaining-=32) {
    parts.push(crypto.createHash('sha256').update(compilationSeed).update(':' + compilationCounter++).digest());
  }
  return Buffer.concat(parts).subarray(0, size);
}
function referenceBaseline(payload, compile) {
  const design = payload.baseline || (payload.command === 'compile_patch' ? payload.design : null);
  if (!design) return undefined;
  return {design, js_code:typeof payload.baseline_artifacts?.js_code === 'string'
    ? payload.baseline_artifacts.js_code : compile(design).js_code};
}
function assertChangedContracts(baseline, candidate, registry, submitHookContract) {
  queryFilterChecks.assertChangedFilters(baseline, candidate, registry.query_filter_contract);
  nativeParameterChecks.assertChangedEnums(baseline, candidate, registry.native_parameter_contract);
  require(extensionPath).assertChangedCallBindings(baseline, candidate);
  require(extensionPath).assertChangedSubmitHooks(baseline, candidate, submitHookContract);
}
function adapt(source) {
  const replaceOnce = (needle, replacement) => {
    if (source.split(needle).length !== 2) throw new Error('Unsupported compiler bundle shape: ' + needle);
    source = source.replace(needle, () => replacement);
  };
  // Make only compile-time UUIDs reproducible. Canvas node keys keep native random UUIDs.
  // No generated source or business expression is rewritten.
  replaceOnce('const bytes = crypto.randomBytes(size);',
    'const bytes = require(' + JSON.stringify(__filename) + ').uuidBytes(size, () => crypto.randomBytes(size));');
  replaceOnce('function compileCode(design) {',
    'function compileCode(design) { const runner = require(' + JSON.stringify(__filename) + '); return Object.assign(runner.reproducibleCompile(design, () => nativeCompileCode(clone(design))), {interface_metadata: runner.interfaceMetadata.describe(design)}); }\nfunction nativeCompileCode(design, selectedKeys) {');
  replaceOnce('var jsCode = element.generateJsCode(item.paramsValue.inputParams, item.paramsValue.outputParams, item, actionDesignData);',
    'var jsCode = require(' + JSON.stringify(__filename) + ').executionCoverage.markNodeCode(element.generateJsCode(item.paramsValue.inputParams, item.paramsValue.outputParams, item, actionDesignData), item);');
  // Keep the complete design as generator context; restrict only the native
  // per-group loops. Removing other groups from the context breaks CallAction.
  for (const language of ['js', 'csharp']) replaceOnce("return item.actionType === '" + language + "';",
    "return item.actionType === '" + language + "' && (!selectedKeys || selectedKeys.includes(item.key));");
  // Locate webpack's actual exported component catalog, independent of its numeric module ID.
  const catalogExport = /([A-Za-z_$][\w$]*):\s*\(\) => \(\/\* binding \*\/ extractComponentsInfo\)/g;
  const matches = [...source.matchAll(catalogExport)];
  if (matches.length !== 1) throw new Error('Compiler component catalog export is missing or ambiguous');
  const headers = [...source.slice(0, matches[0].index).matchAll(/\/\*\*\*\/ (\d+):/g)];
  if (!headers.length) throw new Error('Compiler component catalog module was not found');
  const catalog = '__webpack_require__(' + headers.at(-1)[1] + ')[' + JSON.stringify(matches[0][1]) + ']';
  const api = '{actionByKey, nodeIndex, generateNodes, elementFor, blockRange, frontendRoot: ' + JSON.stringify(process.cwd()) + ', catalog: () => ' + catalog + ', submitHookContract}';
  const checks = 'require(' + JSON.stringify(checksPath) + ')';
  const ext = 'require(' + JSON.stringify(extensionPath) + ')';
  const runner = 'require(' + JSON.stringify(__filename) + ')';
  const componentEvents = "if (payload && payload.command === 'describe_component_events') { const matches = " + catalog + ".filter(item => item.type === payload.component_type); if (matches.length !== 1) fail('Unknown or ambiguous component type: ' + payload.component_type); return {command:payload.command, events:(matches[0].event || []).map(event => ({type:event.type, eventType:event.eventType || null, params:(event.params || []).map(param => ({name:param.name, type:param.type, dataType:param.dataType}))}))}; }\n";
  const generate = runner + '.generationModes.compile(payload.baseline || payload.design, design, payload.baseline_artifacts, payload.generation_mode, {fullCompile:compileCode, incrementalCompile:(before,after,baseline)=>' + runner + '.incremental.generate(before, after, baseline, nativeCompileCode, {frontendRoot:' + JSON.stringify(process.cwd()) + ', reproducibleCompile:' + runner + '.reproducibleCompile, interfaceMetadata:' + runner + '.interfaceMetadata})})';
  replaceOnce('function applyOperations(design, operations) {',
    'function applyOperations(design, operations) { return ' + ext + '.applyOperations(design, operations, nativeApplyOperations, ' + api + '); }\nfunction nativeApplyOperations(design, operations) {');
  replaceOnce('error: error instanceof Error ? error.message : String(error),',
    'error: error instanceof Error ? error.message : String(error), details: error && error.details,');
  replaceOnce('function executeCompilerCommand(payload) {',
    'function executeCompilerCommand(payload) {\n' +
    "if (payload && payload.command === 'describe_component_contract') return {command: payload.command, component: " + ext + '.componentContract(' + catalog + ', payload.component_type, ' + api + ')};\n' +
    "if (payload && payload.command === 'compile_design') { const validation = validateDesign(payload.design).validation; return Object.assign({command: payload.command, validation}, compileCode(payload.design)); }\n" +
    "if (payload && payload.command === 'compile_patch') { if (!Array.isArray(payload.operations) || !payload.operations.length) fail('At least one canvas operation is required'); validateDesign(payload.design); const design = clone(payload.design); const diff = applyOperations(design, payload.operations); recomputeDepths(design); " + runner + ".assertChangedContracts(payload.baseline || payload.design, design, describeRegistry()); const validation = validateDesign(design).validation; const result = Object.assign({command:payload.command, design, diff, validation}, " + generate + "); result.no_change = result.diff.length > 0 && result.diff.every(item => item.no_change === true); " +
    checks + '.assertJavascriptSyntax(result.js_code); result.event_binding_validation = ' + checks + '.validateBindings(result.design, ' + checks + '.collectScope(payload.baseline || payload.design, result.design), ' + api + ', ' + ext + '.eventContract, result.js_code, result.generation, ' + runner + '.referenceBaseline(payload, compileCode)); result.event_binding_validation.generation_selection = result.generation_selection; if (result.execution_coverage) result.event_binding_validation.execution_coverage = result.execution_coverage; return result; }\n' +
    "if (payload && payload.command === 'validate_event_bindings') { " + checks + '.assertJavascriptSyntax(payload.js_code); return {command: payload.command, event_binding_validation: ' + checks + '.validateBindings(payload.design, payload.baseline ? ' + checks + '.collectScope(payload.baseline, payload.design) : payload.binding_node_keys, ' + api + ', ' + ext + '.eventContract, payload.js_code, undefined, ' + runner + '.referenceBaseline(payload, compileCode))}; }\n' +
    "if (payload && payload.command === 'verify_candidate') { const design = payload.design; " + runner + ".assertChangedContracts(payload.baseline, design, describeRegistry()); const validation = validateDesign(design).validation; const compiled = " + generate + "; " + checks + '.assertJavascriptSyntax(payload.js_code); const event_binding_validation = ' + checks + '.validateBindings(design, payload.baseline ? ' + checks + '.collectScope(payload.baseline, design) : payload.binding_node_keys, ' + api + ', ' + ext + '.eventContract, payload.js_code, compiled.generation, ' + runner + '.referenceBaseline(payload, compileCode)); event_binding_validation.generation_selection = compiled.generation_selection; if (compiled.execution_coverage) event_binding_validation.execution_coverage = compiled.execution_coverage; return Object.assign({command:payload.command, validation, event_binding_validation}, compiled); }\n');
  replaceOnce('function executeCompilerCommand(payload) {',
    'let submitHookEvidence;\nfunction submitHookContract() { return submitHookEvidence ??= ' + runner + '.submitHook.describeSubmitHook(elementFor, process.cwd()); }\n' +
    "function executeCompilerCommand(payload) {\n" + componentEvents +
    "if (payload && payload.command === 'describe_registry') return Object.assign(describeRegistry(), {save_hook_contract: submitHookContract()});");
  for (const baseline of ['payload.baseline || payload.design', 'payload.baseline']) {
    const check = '.assertChangedContracts(' + baseline + ', design, describeRegistry()';
    replaceOnce(check + ')', check + ', submitHookContract)');
  }
  return source;
}
function main() {
  const bridge = path.resolve(process.argv[2]);
  const compiler = new Module(bridge, module);
  compiler.filename = bridge;
  compiler.paths = Module._nodeModulePaths(path.dirname(bridge));
  compiler._compile(adapt(fs.readFileSync(bridge, 'utf8')), bridge);
}
module.exports = {adapt, reproducibleCompile, uuidBytes, referenceBaseline, assertChangedContracts,
  interfaceMetadata, incremental, generationModes, executionCoverage, queryFilterChecks, submitHook};
if (require.main === module) {
  try { main(); } catch (error) {
    process.stdout.write(JSON.stringify({ok:false, error:error.message, details:error.details}), () => process.exit(1));
  }
}
