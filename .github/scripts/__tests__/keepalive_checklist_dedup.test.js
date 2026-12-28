'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');

const {
  buildTaskProgressSnapshot,
  dedupedSectionCounts,
  mergeDedupedActionableItems,
  parseKeepaliveChecklistSections,
  propagateCheckedTaskMirrors,
} = require('../keepalive_loop.js');

test('unchecked tasks outside auto-status-summary do not duplicate canonical tasks', () => {
  const sharedTask =
    'In src/local_loop.py tell agent on hold from other start errors via capacity_shed';
  const body = `
<!-- auto-status-summary:start -->
### Tasks
- [x] ${sharedTask}
- [x] For a hold, rotate to the next agent in the same pass

### Acceptance Criteria
- [x] Named test passes
<!-- auto-status-summary:end -->

Issue body mirror (unchecked stale copies):
- [ ] ${sharedTask}
- [ ] For a hold, rotate to the next agent in the same pass
`;
  const snapshot = buildTaskProgressSnapshot(body);
  assert.equal(snapshot.total, 3, 'expected 2 tasks + 1 acceptance, not duplicated additions');
  assert.equal(snapshot.completed, 3);
});

test('checked tasks in scope sections are not duplicated by stale issue mirrors', () => {
  const sharedTask =
    'In `src/local_loop.py:1243` tell "agent on hold" from other start errors via capacity_shed';
  const body = `
### Tasks
- [x] ${sharedTask}
- [x] For a hold, rotate to the next agent in the same pass

### Acceptance Criteria
- [x] Named test passes

Stale unchecked copies outside any auto-status block:
- [ ] ${sharedTask}
- [ ] For a hold, rotate to the next agent in the same pass
`;
  const snapshot = buildTaskProgressSnapshot(body);
  assert.equal(snapshot.total, 3);
  assert.equal(snapshot.completed, 3);
});

test('deduped task counts ignore stale unchecked mirrors in Additional PR tasks', () => {
  const body = `
### Tasks
- [x] Implement hold rotation in local_loop
- [x] Detect capacity_shed hold refusal

### Additional PR tasks
- [ ] Implement hold rotation in local_loop
- [ ] Detect capacity_shed hold refusal

### Acceptance Criteria
- [x] Named tests pass
`;
  const sections = parseKeepaliveChecklistSections(body);
  const deduped = mergeDedupedActionableItems(sections);
  const taskCounts = dedupedSectionCounts(deduped, 'tasks');
  assert.equal(taskCounts.total, 2);
  assert.equal(taskCounts.unchecked, 0);
});

test('propagateCheckedTaskMirrors checks duplicate task lines', () => {
  const task = 'Implement hold rotation in local_loop';
  const body = `
### Tasks
- [x] ${task}

### Additional PR tasks
- [ ] ${task}
`;
  const { body: synced, updated } = propagateCheckedTaskMirrors(body);
  assert.equal(updated, 1);
  assert.match(synced, /Additional PR tasks[\s\S]*\[x\]/);
});