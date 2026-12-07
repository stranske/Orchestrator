'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const { loadAgentRegistry, resolveExecutionProfile } = require('../agent_registry.js');

const registryPath = path.resolve(__dirname, '../../agents/registry.yml');
const modelTablePath = path.resolve(__dirname, '../../../src/model_table.py');

test('active Codex profiles resolve the shared fallback for hosted caller inputs', () => {
  const source = fs.readFileSync(modelTablePath, 'utf8');
  const tableJson = source.match(/^TABLE_JSON = r"""([\s\S]+?)^"""  # END AGENT MODEL TABLE$/m);
  assert.ok(tableJson, 'src/model_table.py must contain the embedded model table');
  const expectedFallback = JSON.parse(tableJson[1]).providers.codex.fallback;
  assert.ok(expectedFallback, 'the shared model table must pin a Codex fallback');

  const { execution_profiles: profiles } = loadAgentRegistry({ registryPath });
  const activeCodexIds = Object.keys(profiles).filter(
    id => profiles[id].agent === 'codex' && profiles[id].lifecycle === 'active',
  );
  assert.ok(activeCodexIds.length, 'the registry must contain active Codex profiles');

  const actual = Object.fromEntries(activeCodexIds.map(
    id => [id, resolveExecutionProfile(id, { registryPath }).fallback_model],
  ));
  const expected = Object.fromEntries(activeCodexIds.map(id => [id, expectedFallback]));
  assert.deepEqual(actual, expected);
});
