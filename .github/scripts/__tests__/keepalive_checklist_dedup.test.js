'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');

const { buildTaskProgressSnapshot } = require('../keepalive_loop.js');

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