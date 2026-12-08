'use strict';

const fs = require('node:fs');
const path = require('node:path');
const {spawnSync} = require('node:child_process');
const {createRequire} = require('node:module');

const frontend = path.resolve(process.argv[2] || '');
const packageRoot = path.resolve(process.argv[3] || '');
const bridge = path.resolve(process.argv[4] || '');
if (!frontend || !packageRoot || !bridge) {
  throw new Error('Usage: node scripts/build_portable_contracts.cjs <frontend_repo> <package_root> <bridge_path>');
}

const repo = path.resolve(__dirname, '..');
const eventEvidence = require(path.join(repo, 'mcp/gxp_editor/event_contract_evidence.cjs'));
const eventManifest = JSON.parse(fs.readFileSync(path.join(repo, 'mcp/gxp_editor/event_contracts.json'), 'utf8'));
const readability = spawnSync(process.execPath,
  [path.join(repo, 'mcp/gxp_editor/readability_parameters.cjs'), '--audit', frontend],
  {cwd: packageRoot, encoding: 'utf8', timeout: 15000, windowsHide: true});
if (readability.error || readability.status !== 0) {
  throw readability.error || new Error(readability.stderr || 'Native readability contract audit failed');
}
const readabilityContracts = JSON.parse(readability.stdout);

const registryResponse = spawnSync(process.execPath,
  [path.join(repo, 'mcp/gxp_editor/compiler_runner.cjs'), bridge],
  {cwd: frontend, encoding: 'utf8', input: JSON.stringify({command: 'describe_registry'}),
    timeout: 30000, windowsHide: true, env: {...process.env, NODE_NO_WARNINGS: '1'}});
if (registryResponse.error || registryResponse.status !== 0) {
  throw registryResponse.error || new Error(registryResponse.stderr || registryResponse.stdout || 'Compiler registry probe failed');
}
const registry = JSON.parse(registryResponse.stdout);
if (registry.ok !== true || registry.command !== 'describe_registry' || !registry.save_hook_contract) {
  throw new Error('Compiler registry did not return its source-verified save hook contract');
}

const componentTypes = [...new Set(eventManifest.contracts.map(item => item.component_type))];
const rawEvents = new Map();
for (const componentType of componentTypes) {
  const payload = JSON.stringify({command: 'describe_component_events', component_type: componentType});
  const response = spawnSync(process.execPath,
    [path.join(repo, 'mcp/gxp_editor/compiler_runner.cjs'), bridge],
    {cwd: frontend, encoding: 'utf8', input: payload, timeout: 15000, windowsHide: true,
      env: {...process.env, NODE_NO_WARNINGS: '1'}});
  if (response.error || response.status !== 0) {
    throw response.error || new Error(response.stderr || response.stdout || `Cannot read ${componentType} event catalog`);
  }
  const result = JSON.parse(response.stdout);
  if (result.ok !== true || result.command !== 'describe_component_events' || !Array.isArray(result.events)) {
    throw new Error(`The compiler returned an invalid ${componentType} event catalog`);
  }
  for (const event of result.events) rawEvents.set(`${componentType}\0${event.type}`, event);
}

const contracts = eventManifest.contracts.map(item => {
  const signature = rawEvents.get(`${item.component_type}\0${item.event_name}`);
  if (!signature) throw new Error(`The compiler catalog is missing ${item.component_type}.${item.event_name}`);
  const evidence = eventEvidence.verifyEvidence(frontend, item.evidence, signature);
  return {...item, source_verified: true, event_signature: eventEvidence.eventSignature(signature), evidence};
});

process.stdout.write(JSON.stringify({readability_parameters: readabilityContracts, event_contracts: contracts,
  submit_hook: registry.save_hook_contract}) + '\n');
