'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const { loadAgentRegistry, resolveExecutionProfile } = require('../agent_registry.js');

const registryPath = path.resolve(__dirname, '../../agents/registry.yml');
const modelTablePath = path.resolve(__dirname, '../../../src/model_table.py');

function expectedHostedCodexFallback(table, profileId) {
  const kind = table.execution_profile_work_kinds?.[profileId];
  assert.ok(kind, `active Codex profile ${profileId} must map to a work kind in src/model_table.py`);
  const tier = table.work_kinds?.[kind]?.tier;
  assert.ok(tier, `work kind ${kind} must map to a tier in src/model_table.py`);
  const codex = table.providers?.codex;
  assert.ok(codex, 'src/model_table.py must define providers.codex');
  const expected =
    codex.surface_fallbacks?.hosted ||
    codex.tier_fallbacks?.[tier] ||
    codex.fallback;
  assert.ok(expected, `the shared model table must pin a hosted Codex fallback for ${profileId}`);
  return expected;
}

test('active Codex profiles resolve the shared fallback for hosted caller inputs', () => {
  const source = fs.readFileSync(modelTablePath, 'utf8');
  const tableJson = source.match(/^TABLE_JSON = r"""([\s\S]+?)^"""  # END AGENT MODEL TABLE$/m);
  assert.ok(tableJson, 'src/model_table.py must contain the embedded model table');
  const table = JSON.parse(tableJson[1]);

  const { execution_profiles: profiles } = loadAgentRegistry({ registryPath });
  const activeCodexIds = Object.keys(profiles).filter(
    id => profiles[id].agent === 'codex' && profiles[id].lifecycle === 'active',
  );
  assert.ok(activeCodexIds.length, 'the registry must contain active Codex profiles');

  const actual = Object.fromEntries(activeCodexIds.map(
    id => [id, resolveExecutionProfile(id, { registryPath }).fallback_model],
  ));
  const expected = Object.fromEntries(
    activeCodexIds.map(id => [id, expectedHostedCodexFallback(table, id)]),
  );
  assert.deepEqual(actual, expected);
});
