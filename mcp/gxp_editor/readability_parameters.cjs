'use strict';

// Audited mapping from native ParamInput slots to emitted literal syntax. Source
// checkouts are parsed; portable packages carry their build-time source evidence.
const fs = require('node:fs');
const path = require('node:path');
const {createRequire} = require('node:module');
const manifest = require('./readability_parameters.json');
const omitted = new Set([
  'start', 'end', 'loc', 'extra', 'leadingComments', 'trailingComments', 'innerComments',
]);

function canonical(value) {
  return JSON.stringify(value, (key, child) => omitted.has(key) ? undefined : child);
}

function sha(value) {
  return require('node:crypto').createHash('sha256').update(canonical(value)).digest('hex');
}

function fail() {
  const error = new Error('Native parameter contract changed');
  error.code = 'CONTRACT_DRIFT';
  throw error;
}

function portableContracts(root) {
  if (!root) return null;
  const file = path.join(path.resolve(root), 'compiler-package.json');
  if (!fs.existsSync(file)) return null;
  const packaged = JSON.parse(fs.readFileSync(file, 'utf8'));
  const contracts = packaged.contracts?.readability_parameters;
  if (contracts?.version !== manifest.version || !Array.isArray(contracts.utilities) ||
      !Array.isArray(contracts.contracts) ||
      contracts.utilities.some(entry => typeof entry?.function !== 'string' || !/^[a-f0-9]{64}$/.test(entry.sha256)) ||
      contracts.contracts.some(entry => !Array.isArray(entry?.parameter_path) || !/^[a-f0-9]{64}$/.test(entry.sha256))) fail();
  return contracts;
}

function propertyKey(node) {
  if (node?.type === 'Identifier') return node.name;
  if (node?.type === 'StringLiteral') return node.value;
  return '';
}
function callable(node) {
  return node?.type === 'FunctionExpression' || node?.type === 'ArrowFunctionExpression'
    ? node : null;
}

function parseFile(root, relative) {
  const base = fs.realpathSync(root);
  const file = fs.realpathSync(path.resolve(base, relative));
  if (!file.startsWith(base + path.sep)) fail();
  const source = fs.readFileSync(file, 'utf8');
  if (Buffer.byteLength(source, 'utf8') > 4 * 1024 * 1024) fail();
  const load = createRequire(path.join(base, 'package.json'));
  const ast = load('@babel/parser').parse(source, {
    sourceType: 'module',
    plugins: ['typescript', 'jsx'],
  });
  return {ast, traverse: load('@babel/traverse').default};
}

function findUtility(root, entry) {
  const {ast, traverse} = parseFile(root, entry.path);
  const found = [];
  traverse(ast, {
    FunctionDeclaration(p) {
      if (p.node.id?.name === entry.function) found.push(p.node);
    },
    VariableDeclarator(p) {
      if (p.node.id?.name === entry.function && callable(p.node.init)) {
        found.push(p.node.init);
      }
    },
  });
  if (found.length !== 1) fail();
  return sha(found[0]);
}

function findGenerator(root, entry) {
  const {ast, traverse} = parseFile(root, entry.path);
  const matches = [];
  traverse(ast, {
    VariableDeclarator(p) {
      if (p.node.init?.type !== 'ObjectExpression') return;

      const keys = p.node.init.properties.filter(item => propertyKey(item.key) === 'key');
      if (keys.length !== 1 || keys[0].value?.value !== entry.element_key) return;

      const methods = p.node.init.properties.filter(item => propertyKey(item.key) === entry.method);
      for (const method of methods) {
        if (callable(method.value) || method.method) matches.push(method.value || method);
      }
    },
  });
  if (matches.length !== 1) fail();
  return sha(matches[0]);
}

function matches(pattern, actual) {
  return Array.isArray(actual) && pattern.length === actual.length &&
    pattern.every((part, index) => part === '*' || String(part) === String(actual[index]));
}
function projectLiteral(mode, record) {
  const code = typeof record.code === 'string' ? record.code : '';
  switch (mode) {
    case 'get_param_string': {
      const trimmed = code.trim();
      const start = trimmed.startsWith('"') ? '' : '"';
      const end = trimmed.endsWith('"') ? '' : '"';
      return start + trimmed + end;
    }
    case 'quoted_single':
      return "'" + code + "'";
    case 'quoted_double':
      return '"' + code + '"';
    case 'record_value_single': {
      const value = typeof record.value === 'string' ? record.value : '';
      return "'" + value + "'";
    }
    case 'exit_js_value': {
      if (!Number.isNaN(Number(code))) return code;
      const lowered = code.toLowerCase().trim();
      if (lowered === 'true' || lowered === 'false') return lowered;
      return "'" + code + "'";
    }
    default:
      fail();
  }
}

function verifyContracts(root, relevant, contracts, portable) {
  const utilities = new Map();
  const needsStringHelper = relevant.some(contract => contract.mode === 'get_param_string');
  const requiredUtilities = needsStringHelper ? contracts.utilities : [];
  if (portable) return new Map(requiredUtilities.map(entry => [entry.function, entry.sha256]));

  for (const entry of requiredUtilities) {
    const observed = findUtility(root, entry);
    if (!entry.sha256 || observed !== entry.sha256) fail();
    utilities.set(entry.function, observed);
  }

  for (const entry of relevant) {
    const observed = findGenerator(root, entry);
    if (!entry.sha256 || observed !== entry.sha256) fail();
  }
  return utilities;
}

function classify(request) {
  const records = Array.isArray(request.records) ? request.records : [];
  const candidates = [];
  const errors = [];
  let packaged;
  try {
    packaged = portableContracts(request.frontend_root);
  } catch (error) {
    const code = error?.code === 'CONTRACT_DRIFT' ? 'CONTRACT_DRIFT' : 'SOURCE_ANALYSIS_FAILED';
    return {classified: [], errors: records.filter(row => row.record?.paramTypes === 'custom').map(row => ({id: row.id, code}))};
  }
  const contracts = packaged || manifest;

  for (const row of records) {
    if (row.record?.paramTypes !== 'custom') continue;

    const matchesForRow = contracts.contracts.filter(entry =>
      entry.element_key === row.element_key &&
      entry.language === row.language &&
      entry.section === row.section &&
      matches(entry.parameter_path, row.parameter_path));

    if (matchesForRow.length > 1) {
      errors.push({id: row.id, code: 'CONTRACT_AMBIGUOUS'});
    } else if (matchesForRow.length === 1) {
      candidates.push({...row, contract: matchesForRow[0]});
    }
  }

  if (!candidates.length) return {classified: [], errors};

  let root;
  let utilities = new Map();
  try {
    if (!request.frontend_root) throw new Error('Configured frontend source is required');
    root = fs.realpathSync(request.frontend_root);
    const uniqueContracts = new Map();
    for (const row of candidates) {
      const key = row.contract.element_key + ':' + row.contract.method;
      uniqueContracts.set(key, row.contract);
    }
    utilities = verifyContracts(root, [...uniqueContracts.values()], contracts, Boolean(packaged));
  } catch (error) {
    const code = error?.code === 'CONTRACT_DRIFT' ? 'CONTRACT_DRIFT' : 'SOURCE_ANALYSIS_FAILED';
    const failures = candidates.map(row => ({id: row.id, code}));
    return {classified: [], errors: [...errors, ...failures]};
  }

  const classified = [];
  for (const row of candidates) {
    try {
      if (row.contract.mode === 'get_param_string' && !utilities.has('getParamInputStringCode')) fail();
      classified.push({id: row.id, code: projectLiteral(row.contract.mode, row.record)});
    } catch (error) {
      const code = error?.code === 'CONTRACT_DRIFT' ? 'CONTRACT_DRIFT' : 'SOURCE_ANALYSIS_FAILED';
      const failures = candidates.map(item => ({id: item.id, code}));
      return {classified: [], errors: [...errors, ...failures]};
    }
  }
  return {classified, errors};
}

function audit(root) {
  const packaged = portableContracts(root);
  if (packaged) return packaged;
  return {
    version: manifest.version,
    utilities: manifest.utilities.map(item => ({...item, sha256: findUtility(root, item)})),
    contracts: manifest.contracts.map(item => ({...item, sha256: findGenerator(root, item)})),
  };
}

if (process.argv[2] === '--audit') {
  process.stdout.write(JSON.stringify(audit(process.argv[3])));
} else {
  const request = JSON.parse(fs.readFileSync(0, 'utf8'));
  const frontendRoot = process.argv[2] || request.frontend_root;
  process.stdout.write(JSON.stringify(classify({...request, frontend_root: frontendRoot})));
}
