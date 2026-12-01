/**
 * Contract assertion for the MCP tool cases (shared by every case set).
 *
 * The case contract travels in `vars.contract` as one JSON string: promptfoo
 * flattens arrays inside `vars`, so a structured contract would lose its
 * lists. This file is the single place that knows how to read it — the
 * economics set and the ITSF set must not drift into two copies.
 *
 * The check is deterministic: field presence, exact values and "at least"
 * comparisons. No LLM-as-judge, so a run is reproducible.
 *
 * Usage in a promptfoo config:
 *
 *     assert:
 *       - type: javascript
 *         value: file://./assertions/contract.js
 */

function parseExpect(raw) {
  try {
    const parsed = JSON.parse(raw || '{}');
    return parsed && typeof parsed === 'object' ? parsed : {};
  } catch (e) {
    return {};
  }
}

/** Extract the tool payload out of the MCP provider's content blocks. */
function parsePayload(raw) {
  let text = raw || '';
  try {
    const blocks = JSON.parse(text);
    if (Array.isArray(blocks) && blocks.length && blocks[0].text) {
      text = blocks[0].text;
    }
  } catch (e) {
    // Not JSON — the output is used as a string.
  }
  try {
    const payload = JSON.parse(text);
    return payload && typeof payload === 'object' ? payload : null;
  } catch (e) {
    return null;
  }
}

function checkList(payload, key, needles, problems) {
  const list = payload[key];
  if (!Array.isArray(list)) {
    problems.push(`нет списка: ${key}`);
    return;
  }
  for (const needle of needles) {
    const found = list.some(
      (item) => typeof item === 'string' && item.includes(needle),
    );
    if (!found) {
      problems.push(`в ${key} нет «${needle}»: ${JSON.stringify(list).slice(0, 200)}`);
    }
  }
}

module.exports = function contractAssertion(output, context) {
  const expect = parseExpect(context && context.vars ? context.vars.expect : '{}');
  const raw = output || '';
  const problems = [];

  if (expect.status === 'error') {
    const needle = expect.error_contains || '';
    if (needle && !raw.includes(needle)) {
      problems.push(`ожидалась ошибка с "${needle}", получено: ${raw.slice(0, 200)}`);
    }
  } else {
    const payload = parsePayload(raw);
    if (!payload) {
      problems.push(`ответ не JSON: ${raw.slice(0, 200)}`);
    } else {
      for (const [key, value] of Object.entries(expect.json_contains || {})) {
        if (!(key in payload)) {
          problems.push(`нет обязательного поля: ${key}`);
        } else if (payload[key] !== value) {
          problems.push(`${key}: ожидалось ${value}, получено ${payload[key]}`);
        }
      }
      for (const [key, value] of Object.entries(expect.json_path_equals || {})) {
        if (!(key in payload)) {
          problems.push(`нет поля: ${key}`);
        } else if (JSON.stringify(payload[key]) !== JSON.stringify(value)) {
          problems.push(
            `${key}: ожидалось ${JSON.stringify(value)}, получено ${JSON.stringify(payload[key])}`,
          );
        }
      }
      for (const [key, value] of Object.entries(expect.json_gte || {})) {
        if (!(key in payload)) {
          problems.push(`нет поля: ${key}`);
        } else if (typeof payload[key] !== 'number' || payload[key] < value) {
          problems.push(`${key}: ожидалось не меньше ${value}, получено ${payload[key]}`);
        }
      }
      for (const [key, needles] of Object.entries(expect.json_contains_list || {})) {
        checkList(payload, key, needles, problems);
      }
    }
  }

  if (problems.length === 0) {
    return { pass: true, score: 1, reason: 'контракт выполнен' };
  }
  return { pass: false, score: 0, reason: problems.join('; ') };
};
