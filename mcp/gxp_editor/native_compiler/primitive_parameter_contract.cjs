'use strict';

// Read data already attached to static native Select elements. Never render a
// component, call onParamsChange, or evaluate an option/value accessor.
function dataProperty(value, key) {
  if (!value || typeof value !== 'object') return undefined;
  const descriptor = Object.getOwnPropertyDescriptor(value, key);
  return descriptor?.enumerable && Object.hasOwn(descriptor, 'value') ? descriptor.value : undefined;
}

function primitiveOptions(parameter, selectComponent) {
  const type = dataProperty(parameter, 'type');
  if (!['string', 'number'].includes(type)) return null;
  const widget = dataProperty(parameter, 'componentType');
  if (dataProperty(widget, 'type') !== selectComponent) return null;
  const props = dataProperty(widget, 'props');
  if (!props || dataProperty(props, 'mode') != null ||
      dataProperty(props, 'labelInValue') === true || dataProperty(props, 'fieldNames') != null) return null;
  const options = dataProperty(props, 'options');
  if (!Array.isArray(options) || !options.length) return null;

  const values = [];
  for (let index = 0; index < options.length; index++) {
    const option = dataProperty(options, String(index));
    const value = dataProperty(option, 'value');
    if (typeof value !== type || type === 'number' && !Number.isFinite(value) ||
        dataProperty(option, 'options') !== undefined || values.includes(value)) return null;
    values.push(value);
  }
  return {value_type: type, allowed_values: values};
}

function primitiveParameterContract(elements, selectComponent) {
  const primitiveEnums = [];
  const strictInputs = [];
  for (const element of elements) {
    if (!element || typeof dataProperty(element, 'onParamsChange') === 'function') continue;
    const elementKey = dataProperty(element, 'key');
    if (typeof elementKey !== 'string' || !elementKey) continue;
    // This node's complete, static input declaration and generator were audited
    // together. Do not assume other nodes have an exhaustive static schema.
    const inputParameters = dataProperty(element, 'inputParams');
    if (elementKey === 'OpenMessageDialog' && Array.isArray(inputParameters)) {
      const keys = inputParameters.map(parameter => dataProperty(parameter, 'key'));
      if (keys.length && keys.every(key => typeof key === 'string' && key) && new Set(keys).size === keys.length) {
        strictInputs.push({element_key: elementKey, allowed_keys: keys});
      }
    }
    for (const [nativeSection, section] of [['inputParams', 'inputParams'], ['outputParams', 'outputParams']]) {
      const parameters = dataProperty(element, nativeSection);
      if (!Array.isArray(parameters)) continue;
      for (const parameter of parameters) {
        const key = dataProperty(parameter, 'key');
        if (typeof key !== 'string' || !key) continue;
        const choices = primitiveOptions(parameter, selectComponent);
        if (!choices) continue;
        primitiveEnums.push({element_key: elementKey, section, parameter_key: key,
          required: dataProperty(parameter, 'required') === true, ...choices});
      }
    }
  }
  return {schema_version: 1, primitive_enums: primitiveEnums, strict_input_parameters: strictInputs};
}

module.exports = {primitiveParameterContract};
