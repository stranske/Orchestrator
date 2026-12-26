'use strict';

// Orchestrator#2099: checked tasks in the canonical section must not reappear as unchecked echoes.
const assert = require('node:assert/strict');
const { test } = require('node:test');

const { buildTaskProgressSnapshot } = require('../keepalive_loop.js');

const TASK_A = 'In src/value_chain_monitor.py:4775, route lane counts from weekly row functions.';
const TASK_B = 'Return None when the record cannot be read.';

test('buildTaskProgressSnapshot ignores unchecked issue echoes of checked tasks', () => {
  const body = [
    '### Tasks',
    `- [x] ${TASK_A}`,
    `- [x] ${TASK_B}`,
    '',
    '### Acceptance Criteria',
    '- [x] Named test passes.',
    '',
    '<!-- auto-status-summary:start -->',
    '**Progress:** 8/12',
    '<!-- auto-status-summary:end -->',
    '',
    `- [ ] ${TASK_A}`,
    `- [ ] ${TASK_B}`,
  ].join('\n');

  const snap = buildTaskProgressSnapshot(body);
  assert.equal(snap.total, 3, 'two tasks plus one acceptance, not issue echoes');
  assert.equal(snap.completed, 3);
});