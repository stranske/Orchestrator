'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');

const {
  buildTaskAppendix,
  buildTaskProgressSnapshot,
  dedupedSectionCounts,
  mergeDedupedActionableItems,
  parseKeepaliveChecklistSections,
  propagateCheckedTaskMirrors,
  maybeSyncCheckedTaskMirrorsToPr,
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

test('buildTaskAppendix omits stale Additional PR task mirrors when canonical tasks are checked', () => {
  const shared = 'Implement hold rotation in local_loop';
  const body = `
### Tasks
- [x] ${shared}
- [x] Detect capacity_shed hold refusal

### Additional PR tasks
- [ ] ${shared}
- [ ] Detect capacity_shed hold refusal

### Acceptance Criteria
- [x] Named tests pass
`;
  const sections = parseKeepaliveChecklistSections(body);
  const deduped = mergeDedupedActionableItems(sections);
  const taskCounts = dedupedSectionCounts(deduped, 'tasks');
  const appendix = buildTaskAppendix(sections, { total: 0, checked: 0, unchecked: 0 }, {}, {
    taskCounts,
  });
  assert.match(appendix, /\*\*Progress:\*\* 2\/2 tasks complete, 0 remaining/);
  assert.doesNotMatch(appendix, /### Additional PR tasks/);
  assert.doesNotMatch(appendix, /### Suggested Next Task/);
});

test('issue #2180 verbatim Additional PR mirrors do not block completion', () => {
  const holdDetect =
    'In `src/local_loop.py:1243` tell "agent on hold" from other start errors by the field that the launch already returns: `refused` is `capacity_shed` (`src/dispatcher.py:3589-3597`).';
  const holdRotate =
    "For a hold, choose the next agent with `_rotate_agent`, with the held agent among those tried, and start it in the same pass; repeat this while the next one is on hold too, at most until `MAX_AGENTS` were tried. Store the router's decision for the new agent as `src/local_loop.py:1206-1208` does.";
  const body = `
### Tasks
- [x] ${holdDetect}
- [x] ${holdRotate}

### Additional PR tasks
- [ ] ${holdDetect}
- [ ] ${holdRotate}

### Acceptance Criteria
- [x] Named test: tests/test_local_loop.py::test_an_agent_on_hold_is_replaced_in_the_same_pass
- [x] Named test: tests/test_local_loop.py::test_no_other_agent_hands_off_with_the_hold_named
- [x] Deliberate break, then revert
`;
  const sections = parseKeepaliveChecklistSections(body);
  const deduped = mergeDedupedActionableItems(sections);
  const taskCounts = dedupedSectionCounts(deduped, 'tasks');
  const appendix = buildTaskAppendix(sections, {}, {}, { taskCounts });
  assert.equal(taskCounts.total, 2);
  assert.equal(taskCounts.unchecked, 0);
  assert.match(appendix, /\*\*Progress:\*\* 2\/2 tasks complete, 0 remaining/);
  assert.doesNotMatch(appendix, /### Additional PR tasks/);
  assert.doesNotMatch(appendix, /### Suggested Next Task/);
});

test('maybeSyncCheckedTaskMirrorsToPr writes mirror checkboxes before agent prompt', async () => {
  const task = 'Implement hold rotation in local_loop';
  const body = `### Tasks\n- [x] ${task}\n\n### Additional PR tasks\n- [ ] ${task}\n`;
  let saved = body;
  const result = await maybeSyncCheckedTaskMirrorsToPr({
    github: {
      rest: {
        pulls: {
          update: async ({ body: next }) => {
            saved = next;
            return { data: {} };
          },
        },
      },
    },
    context: { repo: { owner: 'o', repo: 'r' } },
    prNumber: 1,
    pr: { body },
    core: null,
  });
  assert.equal(result.updated, true);
  assert.equal(result.mirrorsSynced, 1);
  assert.match(saved, /Additional PR tasks[\s\S]*\[x\]/);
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