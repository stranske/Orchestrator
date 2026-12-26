'use strict';

// Orchestrator#2099: checked tasks in the canonical section must not reappear as unchecked echoes.
const assert = require('node:assert/strict');
const { test } = require('node:test');

const {
  buildTaskAppendix,
  buildTaskProgressSnapshot,
  parseKeepaliveChecklistSections,
} = require('../keepalive_loop.js');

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

test('buildTaskProgressSnapshot drops persisted Additional PR task echoes', () => {
  const task1 =
    'In `src/value_chain_monitor.py:4775`, take the count for `LANE_ARM_CAPABILITIES` and `STALL_HOOK_CAPABILITIES` from the same functions the weekly row uses, and only when one of them is asked for.';
  const body = [
    '### Tasks',
    `- [x] ${task1}`,
    `- [x] ${TASK_B}`,
    '',
    '### Additional PR tasks',
    '',
    `- [ ] ${task1}`,
    `- [ ] ${TASK_B}`,
    '',
    '### Acceptance Criteria',
    '- [x] Named test passes.',
  ].join('\n');

  const snap = buildTaskProgressSnapshot(body);
  assert.equal(snap.total, 3);
  assert.equal(snap.completed, 3);
});

test('buildTaskAppendix omits echoed Additional PR tasks and reports deduped progress', () => {
  const task1 =
    'In `src/value_chain_monitor.py:4775`, take the count for `LANE_ARM_CAPABILITIES` and `STALL_HOOK_CAPABILITIES` from the same functions the weekly row uses, and only when one of them is asked for.';
  const body = [
    '### Scope',
    '`src/value_chain_monitor.py`',
    '',
    '### Tasks',
    `- [x] ${task1}`,
    `- [x] ${TASK_B}`,
    '',
    '### Additional PR tasks',
    '',
    `- [ ] ${task1}`,
    `- [ ] ${TASK_B}`,
    '',
    '### Acceptance Criteria',
    '- [x] Named test passes.',
  ].join('\n');
  const staleCounts = { total: 5, checked: 3, unchecked: 2 };
  const sections = parseKeepaliveChecklistSections(body);
  const appendix = buildTaskAppendix(sections, staleCounts, {}, { prBody: body });
  assert.match(appendix, /\*\*Progress:\*\* 3\/3 tasks complete, 0 remaining/);
  assert.doesNotMatch(appendix, /### Additional PR tasks/);
  assert.doesNotMatch(appendix, /^- \[ \]/m);
});