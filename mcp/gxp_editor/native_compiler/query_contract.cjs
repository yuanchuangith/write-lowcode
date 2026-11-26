'use strict';

// Read UI option literals without running the component or its hooks.
const fs = require('node:fs');
const path = require('node:path');
const {createRequire} = require('node:module');
const SORT_SOURCE = 'src/core/common/ActionDesign/Element/Database/Model/DBModelSort.tsx';

function keyOf(property) {
  if (property?.key?.type === 'Identifier') return property.key.name;
  if (property?.key?.type === 'StringLiteral') return property.key.value;
  return '';
}

function propertyValue(object, key) {
  if (object?.type !== 'ObjectExpression') return null;
  const matches = object.properties.filter(property => keyOf(property) === key);
  return matches.length === 1 ? matches[0].value : null;
}

function extractSortDirections(source, parser, traverse) {
  const ast = parser.parse(source, {sourceType: 'module', plugins: ['typescript', 'jsx']});
  const choices = [];
  traverse(ast, {
    ObjectExpression(p) {
      const field = propertyValue(p.node, 'dataIndex');
      if (field?.type !== 'StringLiteral' || field.value !== 'sort') return;
      const editor = propertyValue(p.node, 'editData');
      if (propertyValue(editor, 'component')?.value !== 'Select') return;
      const props = propertyValue(editor, 'componentProps');
      const options = propertyValue(props, 'options');
      if (options?.type !== 'ArrayExpression' || !options.elements.length) {
        throw new Error('Native query sort options are not static literals');
      }
      const values = options.elements.map(option => {
        const value = propertyValue(option, 'value');
        if (value?.type !== 'StringLiteral' || !value.value) {
          throw new Error('Native query sort option is not a string literal');
        }
        return value.value;
      });
      if (new Set(values).size !== values.length) {
        throw new Error('Native query sort options contain duplicate values');
      }
      choices.push(values);
    },
  });
  if (choices.length !== 1) throw new Error('Native query sort option source is missing or ambiguous');
  return choices[0];
}

function readSortDirections(frontendRoot) {
  const load = createRequire(path.join(frontendRoot, 'package.json'));
  return extractSortDirections(fs.readFileSync(path.join(frontendRoot, SORT_SOURCE), 'utf8'),
    load('@babel/parser'), load('@babel/traverse').default);
}

module.exports = {readSortDirections, extractSortDirections};
