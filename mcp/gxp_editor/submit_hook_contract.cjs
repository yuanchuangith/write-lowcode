'use strict';

const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');

const ELEMENT_KEY = 'AfterSubmit';
const DEFINITION = 'src/core/common/ActionDesign/Element/Page/BeforeSubmitBackend.tsx';
const REQUEST = 'src/core/common/base/onRequest.ts';
const CONTRACT_LITERALS = new Set(["'BeforeSubmitBackend'", '"BeforeSubmitBackend"',
  "'/api/bizflows_design/submit_form'", '"/api/bizflows_design/submit_form"', '`/api/bizflows_design/submit_form`']);

function source(root, relative) {
  const file = fs.realpathSync(path.resolve(root, relative));
  if (!file.startsWith(root + path.sep) || fs.statSync(file).size > 256 * 1024) {
    throw new Error('Native save hook source is outside the verified reading scope');
  }
  const bytes = fs.readFileSync(file);
  return {text: bytes.toString('utf8'), evidence: {path: relative, sha256: crypto.createHash('sha256').update(bytes).digest('hex')}};
}

function contractCode(text) {
  return text.replace(/"(?:\\[\s\S]|[^"\\])*"|'(?:\\[\s\S]|[^'\\])*'|`(?:\\[\s\S]|[^`\\])*`|\/\/[^\r\n]*|\/\*[\s\S]*?\*\//g,
    token => CONTRACT_LITERALS.has(token) ? token : token.replace(/[^\r\n]/g, ' '));
}

function describeSubmitHook(elementFor, frontendRoot) {
  try {
    const packageManifest = path.join(frontendRoot, 'compiler-package.json');
    if (fs.existsSync(packageManifest)) {
      const portable = JSON.parse(fs.readFileSync(packageManifest, 'utf8'));
      const contract = portable.contracts?.submit_hook;
      if (!contract || contract.element_key !== ELEMENT_KEY || contract.runtime_verified !== false ||
          !['supported', 'unavailable'].includes(contract.status)) {
        throw new Error('Portable save hook contract is missing or invalid');
      }
      return {...contract};
    }
  } catch {
    return {element_key: ELEMENT_KEY, caller_language: 'js', target_language: 'csharp',
      positional_parameters: false, output_bindings: false, runtime_verified: false,
      status: 'unavailable', reason: 'native_submit_hook_contract_unverified'};
  }
  const common = {element_key: ELEMENT_KEY, caller_language: 'js', target_language: 'csharp',
    positional_parameters: false, output_bindings: false, runtime_verified: false};
  try {
    const root = fs.realpathSync(frontendRoot);
    const definition = source(root, DEFINITION);
    const request = source(root, REQUEST);
    const element = elementFor(ELEMENT_KEY);
    const generated = element.generateJsCode({actionName: {value: 'fixtureMethod'}}, {}, {}, {refId: 'fixtureRef'});
    const definitionCode = contractCode(definition.text);
    const requestCode = contractCode(request.text);
    const registration = /^[\t ]*setPageGlobalVariable\s*\(\s*inbiz,\s*['"]BeforeSubmitBackend['"],\s*\{\s*actionId:\s*refId,\s*methodName,\s*globalVariables,?\s*\}\s*\)/m;
    const forwarding = /^[\t ]*(?:var|let|const)\s+beforeSubmit\s*=\s*getPageGlobalVariable\(\s*inbiz,\s*['"]BeforeSubmitBackend['"]\s*\)/m;
    const transport = /\brequest\.post\(\s*gxpUrl\s*\+\s*['"`]\/api\/bizflows_design\/submit_form['"`]\s*,\s*\{\s*data,?\s*\}\s*\)/;
    if (element.key !== ELEMENT_KEY || element.inputParams?.length !== 1 ||
        element.inputParams[0].key !== 'actionName' || element.outputParams?.length !== 0 ||
        generated.trim() !== "relatedAttributes.AfterSubmit(inbiz,'fixtureRef','fixtureMethod',self.globalVariables);" ||
        !registration.test(definitionCode) || !forwarding.test(requestCode) ||
        !/^[\t ]*beforeSubmit:\s*beforeSubmit\b/m.test(requestCode) || !transport.test(requestCode)) {
      return {...common, status: 'unavailable', reason: 'native_submit_hook_contract_changed'};
    }
    return {...common, status: 'supported', stage: 'backend_save_registration',
      source_evidence: [definition.evidence, request.evidence]};
  } catch {
    return {...common, status: 'unavailable', reason: 'native_submit_hook_contract_unverified'};
  }
}

module.exports = {describeSubmitHook, ELEMENT_KEY, REQUEST};
