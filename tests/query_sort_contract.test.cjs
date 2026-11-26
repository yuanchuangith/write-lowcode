'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {createRequire} = require('node:module');
const {readSortDirections, extractSortDirections} = require('../mcp/gxp_editor/native_compiler/query_contract.cjs');
const frontend = process.env.GXP_TEST_FRONTEND_REPO || 'G:/hoyi/updateComponents/gxp2.components';
const available = fs.existsSync(path.join(frontend, 'node_modules/@babel/parser'));

test('sort options are extracted from the native source, never from a plugin whitelist', {skip: !available}, () => {
  const load = createRequire(path.join(frontend, 'package.json'));
  const parser = load('@babel/parser');
  const traverse = load('@babel/traverse').default;
  const source = values => `const column = {dataIndex:'sort', editData:{component:'Select',
    componentProps:{options:[${values.map(value => `{value:${value}}`).join(',')}]}}};`;
  assert.deepEqual(readSortDirections(frontend), ['asc', 'desc']);
  assert.deepEqual(extractSortDirections(source(["'up'", "'down'"]), parser, traverse), ['up', 'down']);
  assert.throws(() => extractSortDirections(source(['getDirection()']), parser, traverse), /not a string literal/);
  assert.throws(() => extractSortDirections(source(["'asc'", "'asc'"]), parser, traverse), /duplicate/);
  assert.throws(() => extractSortDirections(source(["'asc'"]) + source(["'desc'"]).replace('column', 'other'),
    parser, traverse), /ambiguous/);
  assert.throws(() => extractSortDirections('const ignored = {};', parser, traverse), /missing/);
});
