'use strict';

// #1262 linked a summary failure caused by an unsealed generated delivery.
// Exercise the consumer-owned renderer through its real environment and output
// files, so source text printed elsewhere in the log is not mistaken for an error.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawnSync } = require('node:child_process');
const { test } = require('node:test');
const { stableDeliverySealStatus } = require('../../actions/path-classifier/classify.js');
const deliveryContract = require('../sync_pr_lease_contract.js');

const renderer = path.resolve(__dirname, '..', 'gate_summary.py');
const head = '7ba7006dc3243a7bf0221d709e4de5562c89f042';
const repository = 'stranske/Orchestrator';

function summarize(t, record, extraEnv = {}, prepareArtifacts = () => {},
  { syncState = null, branch = 'sync/workflows-delivery', prHead = head } = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'gate-delivery-1262-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const eventPath = path.join(root, 'event.json');
  const outputPath = path.join(root, 'outputs');
  const summaryPath = path.join(root, 'summary.md');
  const artifactsRoot = path.join(root, 'artifacts');
  prepareArtifacts(artifactsRoot);
  const syncMetadata = syncState === null ? ''
    : `<!-- workflows-consumer-sync:v1 ${JSON.stringify({
      schema: 'workflows-consumer-sync-pr/v1',
      consumer_repo: repository,
      lifecycle_state: syncState,
    })} -->\n`;
  const sealMetadata = record === null ? ''
    : `<!-- sync-pr-delivery-record:v1 ${JSON.stringify(record)} -->`;
  fs.writeFileSync(eventPath, JSON.stringify({
    pull_request: {
      head: { ref: branch, sha: prHead, repo: { full_name: repository } },
      base: { repo: { full_name: repository } },
      body: syncMetadata + sealMetadata,
    },
  }));
  // Fix every renderer input explicitly; the outer CI job may supply its own.
  const result = spawnSync(process.env.PYTHON || 'python3', [renderer], {
    cwd: root,
    stdio: 'inherit',
    timeout: 30000,
    env: {
      ...process.env,
      GITHUB_EVENT_PATH: eventPath,
      GITHUB_OUTPUT: outputPath,
      GITHUB_STEP_SUMMARY: summaryPath,
      GATE_ARTIFACTS_ROOT: artifactsRoot,
      DOC_ONLY: 'true',
      RUN_CORE: 'false',
      REASON: 'docs_only',
      PYTHON_REQUIRED: 'false',
      PYTHON_RESULT: 'skipped',
      DOCS_GUARD_RESULT: 'success',
      DOCKER_RESULT: 'skipped',
      DOCKER_CHANGED: 'false',
      TEST_QUALITY_RESULT: 'skipped',
      ORCHESTRATOR_NODE_TESTS_RESULT: 'skipped',
      COMBINED_COVERAGE_STATUS: 'not-requested',
      COMBINED_COVERAGE_PERCENT: '',
      DELIVERY_SEAL_RESULT: 'success',
      ...extraEnv,
    },
  });
  assert.ifError(result.error);
  // Rendering succeeds; the workflow enforces the emitted state in a later step.
  assert.equal(result.status, 0, 'summary renderer failed');
  return {
    outputs: fs.readFileSync(outputPath, 'utf8'),
    summary: fs.readFileSync(summaryPath, 'utf8'),
  };
}

function deliveryRecord(overrides = {}) {
  return {
    schema: 'sync-pr-delivery-record/v1',
    repository,
    delivery_state: 'sealed',
    sealed_head_sha: head,
    lease_expires_at: new Date(Date.now() + 86400000).toISOString(),
    ...overrides,
  };
}

function pythonReceipts(artifactsRoot, {
  tests = 'success', format = 'success', shards = [1, 2, 3, 4, 5, 6],
  runtime = '3.14', attempt = 1,
} = {}) {
  for (const shard of shards) {
    const receiptDir = path.join(artifactsRoot, 'downloads',
      `gate-shard-${shard}-coverage-${runtime}-${attempt}`);
    fs.mkdirSync(receiptDir, { recursive: true });
    fs.writeFileSync(path.join(receiptDir, 'summary.json'), JSON.stringify({
      python_version: runtime,
      checks: {
        format: { outcome: shard === 6 ? format : 'success' },
        lint: { outcome: 'success' },
        type_check: { outcome: 'success' },
        tests: { outcome: shard === 6 ? tests : 'success' },
        coverage_minimum: { outcome: 'success' },
      },
    }));
  }
}

test('path classification rejects the staging delivery and permits its exact-head seal', () => {
  const now = '2026-11-08T20:15:00.000Z';
  const staging = deliveryRecord({
    durable_issue_url: `https://github.com/${repository}/issues/1`,
    plan_id: 'fixture-plan',
    generation: '1',
    desired_tree_hash: 'fixture-tree',
    source_commit: 'b'.repeat(40),
    delivery_state: 'staging',
    sealed_head_sha: '',
    lease_expires_at: '2026-11-09T00:00:00.000Z',
  });
  const classify = (record) => stableDeliverySealStatus({
    event_name: 'pull_request',
    event: { pull_request: {
      head: { ref: 'sync/workflows-delivery', sha: head, repo: { full_name: repository } },
      base: { repo: { full_name: repository } },
      body: deliveryContract.formatDeliveryRecord(record),
    } },
  }, { contract: deliveryContract, now });

  assert.deepEqual(classify(staging), {
    required: true, valid: false, reason: 'delivery_not_sealed:staging',
  });
  assert.deepEqual(classify({
    ...staging,
    delivery_state: 'sealed',
    review_started_at: '2026-11-08T20:00:00.000Z',
    sealed_at: '2026-11-08T20:10:00.000Z',
    sealed_head_sha: head,
  }), { required: true, valid: true, reason: 'current_unexpired' });
});

test('staging delivery reproduces the linked summary failure before any fast pass', (t) => {
  const result = summarize(t, deliveryRecord({ delivery_state: 'staging', sealed_head_sha: '' }));
  assert.match(result.outputs, /^state=failure$/m);
  assert.match(result.outputs,
    /^description=Generated delivery is not sealed: delivery state is staging\.$/m);
  assert.match(result.summary, /Maint 71 must complete bounded review settlement/);
  assert.doesNotMatch(result.outputs, /identity differs|rate.limit/i);
});

test('valid exact-head seal clears the delivery hold', (t) => {
  const result = summarize(t, deliveryRecord());
  assert.match(result.outputs, /^state=success$/m);
  assert.doesNotMatch(result.summary, /Generated delivery hold/);
});

test('bounded review settlement keeps both stable branches held until sealing', (t) => {
  const activeChecks = {
    DOC_ONLY: 'false',
    RUN_CORE: 'true',
    REASON: '',
    ORCHESTRATOR_NODE_TESTS_RESULT: 'success',
    TEST_QUALITY_RESULT: 'success',
  };
  for (const branch of ['sync/workflows-candidate', 'sync/workflows-delivery']) {
    for (const deliveryState of ['staging', 'reviewing', 'sealed']) {
      // Keep the exact head, valid lease, and successful jobs fixed: completing
      // review settlement must be what clears the hold reproduced in #1262.
      const result = summarize(t, deliveryRecord({ delivery_state: deliveryState }),
        activeChecks, undefined, { branch });
      const context = `${branch}: ${deliveryState}`;
      if (deliveryState === 'sealed') {
        assert.match(result.outputs, /^state=success$/m, context);
        assert.match(result.outputs, /^description=All Gate checks succeeded\.$/m, context);
        assert.doesNotMatch(result.summary, /Generated delivery hold|fast-pass/, context);
      } else {
        assert.match(result.outputs, /^state=failure$/m, context);
        assert.ok(result.outputs.split('\n').includes(
          `description=Generated delivery is not sealed: delivery state is ${deliveryState}.`),
        context);
        assert.match(result.summary, /Maint 71 must complete bounded review settlement/, context);
      }
    }
  }
});

test('an expired exact-head seal stays blocked until its lease is renewed', (t) => {
  const activeChecks = {
    DOC_ONLY: 'false',
    RUN_CORE: 'true',
    REASON: '',
    PYTHON_REQUIRED: 'true',
    PYTHON_RESULT: 'success',
    TEST_QUALITY_RESULT: 'success',
    ORCHESTRATOR_NODE_TESTS_RESULT: 'success',
  };
  // A sealed lifecycle value alone cannot recover the linked staging failure:
  // the exact-head seal must still be current when the summary is rendered.
  const expired = summarize(t,
    deliveryRecord({ lease_expires_at: '2000-01-01T00:00:00Z' }),
    activeChecks, pythonReceipts);
  assert.match(expired.outputs, /^state=failure$/m);
  assert.match(expired.outputs,
    /^description=Generated delivery is not sealed: delivery lease expired\.$/m);
  assert.match(expired.summary, /Generated delivery hold/);

  const renewed = summarize(t, deliveryRecord(), activeChecks, pythonReceipts);
  assert.match(renewed.outputs, /^state=success$/m);
  assert.match(renewed.outputs, /^description=All Gate checks succeeded\.$/m);
  assert.match(renewed.summary, /all 6 shards reported for Python 3\.14\./);
  assert.doesNotMatch(renewed.summary, /Generated delivery hold|fast-pass/);
});

test('delivery record controls the summary when sync metadata has a different lifecycle state', (t) => {
  // Regenerated PR #1247 retained staging sync metadata after its delivery record
  // was sealed. Check that envelope with active checks, plus the inverse case:
  // sync metadata claiming sealed must never clear a staging delivery hold.
  const activeChecks = {
    DOC_ONLY: 'false',
    RUN_CORE: 'true',
    REASON: '',
    ORCHESTRATOR_NODE_TESTS_RESULT: 'success',
  };
  for (const [syncState, deliveryState, expectedState] of [
    ['staging', 'sealed', 'success'],
    ['sealed', 'staging', 'failure'],
  ]) {
    const result = summarize(t, deliveryRecord({ delivery_state: deliveryState }),
      activeChecks, undefined, { syncState });
    assert.match(result.outputs, new RegExp(`^state=${expectedState}$`, 'm'));
    if (expectedState === 'success') {
      assert.match(result.outputs, /^description=All Gate checks succeeded\.$/m);
      assert.doesNotMatch(result.summary, /Generated delivery hold|fast-pass/);
    } else {
      assert.match(result.outputs,
        /^description=Generated delivery is not sealed: delivery state is staging\.$/m);
      assert.match(result.summary, /Generated delivery hold/);
    }
  }
});

test('the linked staging hold clears after the regenerated head is sealed', (t) => {
  const regeneratedHead = 'c0c5cb6aa8bf79aa855a54258c0ed423011cebeb';
  const activeChecks = {
    DOC_ONLY: 'false',
    RUN_CORE: 'true',
    REASON: 'code_changes',
    PYTHON_REQUIRED: 'true',
  };
  // Run 42500846882 failed the seal job and skipped the required checks.
  const skippedChecks = {
    ...activeChecks,
    DOCS_GUARD_RESULT: 'skipped',
    COMBINED_COVERAGE_STATUS: 'missing-gate-coverage-and-gate-coverage-trend',
  };
  const held = summarize(t,
    deliveryRecord({ delivery_state: 'staging', sealed_head_sha: '' }), {
      ...skippedChecks,
      DELIVERY_SEAL_RESULT: 'failure',
    });
  assert.match(held.outputs, /^state=failure$/m);
  assert.match(held.outputs,
    /^description=Generated delivery is not sealed: delivery state is staging\.$/m);
  assert.doesNotMatch(held.outputs, /waiting for rerun|Python CI artifacts missing/);
  assert.doesNotMatch(held.summary, /Combined coverage:|Python shard artifacts:/);

  const regeneratedEvent = { prHead: regeneratedHead, syncState: 'staging' };
  const regeneratedSeal = deliveryRecord({ sealed_head_sha: regeneratedHead });
  // Sealing clears the hold while the required shard receipts are still absent.
  const awaitingChecks = summarize(t, regeneratedSeal, {
    ...skippedChecks,
    DELIVERY_SEAL_RESULT: 'success',
  }, undefined, regeneratedEvent);
  assert.match(awaitingChecks.outputs, /^state=failure$/m);
  assert.match(awaitingChecks.outputs,
    /^description=Python CI artifacts missing: shard 1\/6 .*shard 6\/6 \(Python 3\.14\)\.$/m);
  assert.doesNotMatch(awaitingChecks.summary, /Generated delivery hold/);

  // Run 42518196137 passed the required checks after sealing the new head.
  const successfulChecks = {
    ...activeChecks,
    DELIVERY_SEAL_RESULT: 'success',
    PYTHON_RESULT: 'success',
    ORCHESTRATOR_NODE_TESTS_RESULT: 'success',
    TEST_QUALITY_RESULT: 'success',
    COMBINED_COVERAGE_STATUS: 'complete',
    COMBINED_COVERAGE_PERCENT: '87.84',
  };
  // A successful seal job and green CI jobs cannot replace the delivery record.
  const missing = summarize(t, null, successfulChecks, pythonReceipts, regeneratedEvent);
  assert.match(missing.outputs, /^state=failure$/m);
  assert.match(missing.outputs,
    /^description=Generated delivery is not sealed: missing delivery record\.$/m);

  const stale = summarize(t, deliveryRecord(), successfulChecks, pythonReceipts, regeneratedEvent);
  assert.match(stale.outputs, /^state=failure$/m);
  assert.match(stale.outputs,
    /^description=Generated delivery is not sealed: sealed head does not match the PR head\.$/m);

  // The recovered run downloaded both runtimes. A Python 3.13 receipt for
  // shard 6 cannot satisfy the required Python 3.14 shard 6 receipt.
  const incomplete = summarize(t, regeneratedSeal, successfulChecks,
    (root) => {
      pythonReceipts(root, { shards: [1, 2, 3, 4, 5], attempt: 2 });
      pythonReceipts(root, { runtime: '3.13', attempt: 2 });
    }, regeneratedEvent);
  assert.match(incomplete.outputs, /^state=failure$/m);
  assert.match(incomplete.outputs,
    /^description=Python CI artifacts missing: shard 6\/6 \(Python 3\.14\)\.$/m);
  assert.match(incomplete.summary, /Combined coverage: .*87\.84% from CI verify\.py aggregate\./);
  assert.doesNotMatch(incomplete.summary, /Generated delivery hold/);

  // An exact-head event seal does not override a failed seal job in this run.
  const failedSealJob = summarize(t, regeneratedSeal, {
    ...successfulChecks,
    DELIVERY_SEAL_RESULT: 'failure',
  }, pythonReceipts, regeneratedEvent);
  assert.match(failedSealJob.outputs, /^state=failure$/m);
  assert.match(failedSealJob.outputs, /^description=Generated delivery is not sealed:/m);
  assert.match(failedSealJob.summary, /Generated delivery hold/);

  // The recovery passed on attempt 2. A retained failed receipt from attempt 1
  // must not appear as the verdict for a shard that the rerun passed.
  const rerunReceipts = (root) => {
    pythonReceipts(root, { tests: 'failure' });
    pythonReceipts(root, { attempt: 2 });
    pythonReceipts(root, { runtime: '3.13', attempt: 2 });
  };
  const resealed = summarize(t, regeneratedSeal, successfulChecks, rerunReceipts, regeneratedEvent);
  assert.match(resealed.outputs, /^state=success$/m);
  assert.match(resealed.outputs, /^description=All Gate checks succeeded\.$/m);
  assert.match(resealed.summary, /all 6 shards reported for Python 3\.14\./);
  assert.match(resealed.summary, /^- Tests: ✅ success \(/m);
  for (const runtime of ['3.13', '3.14']) {
    const rows = resealed.summary.split('\n').filter((line) => line.startsWith(`| ${runtime} shard `));
    assert.equal(rows.length, 6, `Python ${runtime}`);
  }
  assert.match(resealed.summary, /Combined coverage: .*87\.84% from CI verify\.py aggregate\./);
  assert.doesNotMatch(resealed.summary, /Generated delivery hold|fast-pass/);
});

test('a sealed delivery retains successful shard receipts when only the failing shard is rerun', (t) => {
  const rerun = summarize(t, deliveryRecord(), {
    DOC_ONLY: 'false',
    RUN_CORE: 'true',
    REASON: 'code_changes',
    PYTHON_REQUIRED: 'true',
    PYTHON_RESULT: 'success',
  }, (root) => {
    pythonReceipts(root, { tests: 'failure' });
    pythonReceipts(root, { shards: [6], attempt: 2 });
  });

  assert.match(rerun.outputs, /^state=success$/m);
  assert.match(rerun.outputs, /^description=All Gate checks succeeded\.$/m);
  assert.match(rerun.summary, /all 6 shards reported for Python 3\.14\./);
  assert.match(rerun.summary, /^- Tests: ✅ success \(/m);
  assert.equal((rerun.summary.match(/^\| 3\.14 shard \d\/6 \|/gm) || []).length, 6);
});

test('failed seal job overrides a valid event seal', (t) => {
  const result = summarize(t, deliveryRecord(), { DELIVERY_SEAL_RESULT: 'failure' });
  assert.match(result.outputs, /^state=failure$/m);
  assert.match(result.summary, /Generated delivery hold/);
});

test('a staging hold cannot be classified as a cosmetic Python failure', (t) => {
  const activeChecks = {
    DOC_ONLY: 'false',
    RUN_CORE: 'true',
    REASON: '',
    PYTHON_REQUIRED: 'true',
    PYTHON_RESULT: 'failure',
  };
  const prepareArtifacts = (root) => pythonReceipts(root, { format: 'failure' });
  const held = summarize(t,
    deliveryRecord({ delivery_state: 'staging', sealed_head_sha: '' }),
    activeChecks, prepareArtifacts);
  assert.match(held.outputs, /^state=failure$/m);
  assert.match(held.outputs,
    /^description=Generated delivery is not sealed: delivery state is staging\.$/m);
  assert.match(held.outputs, /^cosmetic_failure=false$/m);
  assert.match(held.outputs, /^format_failure=false$/m);
  assert.match(held.outputs, /^failure_checks=$/m);

  const sealed = summarize(t, deliveryRecord(), activeChecks, prepareArtifacts);
  assert.match(sealed.outputs, /^state=failure$/m);
  assert.match(sealed.outputs, /^description=Python CI result: failure\.$/m);
  assert.match(sealed.outputs, /^cosmetic_failure=true$/m);
  assert.match(sealed.outputs, /^format_failure=true$/m);
  assert.match(sealed.outputs, /^failure_checks=format$/m);
});

test('sealing a delivery still requires Python shard receipts for active checks', (t) => {
  const result = summarize(t, deliveryRecord(), {
    DOC_ONLY: 'false',
    RUN_CORE: 'true',
    REASON: '',
    PYTHON_REQUIRED: 'true',
    PYTHON_RESULT: 'success',
  });
  assert.match(result.outputs, /^state=failure$/m);
  assert.match(result.outputs, /^description=Python CI artifacts missing:/m);
  assert.match(result.summary, /Python shard artifacts: .*missing/);
  assert.doesNotMatch(result.summary, /Generated delivery hold/);
});

test('sealed delivery preserves the Node job verdict for changes without Python', (t) => {
  for (const [jobResult, state, description] of [
    ['success', 'success', 'All Gate checks succeeded.'],
    ['failure', 'failure', 'Orchestrator node tests result: failure.'],
    ['cancelled', 'pending', 'Orchestrator node tests cancelled; waiting for rerun.'],
  ]) {
    const result = summarize(t, deliveryRecord(), {
      DOC_ONLY: 'false',
      RUN_CORE: 'true',
      REASON: '',
      ORCHESTRATOR_NODE_TESTS_RESULT: jobResult,
    });
    assert.match(result.outputs, new RegExp(`^state=${state}$`, 'm'), jobResult);
    assert.ok(result.outputs.split('\n').includes(`description=${description}`), jobResult);
    assert.doesNotMatch(result.summary, /Generated delivery hold/);
  }
});

test('exact-head sealing clears the staging hold with all required Python receipts', (t) => {
  const activeChecks = {
    DOC_ONLY: 'false',
    RUN_CORE: 'true',
    REASON: '',
    PYTHON_REQUIRED: 'true',
    PYTHON_RESULT: 'success',
    TEST_QUALITY_RESULT: 'success',
    ORCHESTRATOR_NODE_TESTS_RESULT: 'success',
  };
  const held = summarize(t,
    deliveryRecord({ delivery_state: 'staging', sealed_head_sha: '' }),
    activeChecks, pythonReceipts);
  assert.match(held.outputs, /^state=failure$/m);
  assert.match(held.outputs,
    /^description=Generated delivery is not sealed: delivery state is staging\.$/m);

  const sealed = summarize(t, deliveryRecord(), activeChecks, pythonReceipts);
  assert.match(sealed.outputs, /^state=success$/m);
  assert.match(sealed.outputs, /^description=All Gate checks succeeded\.$/m);
  assert.match(sealed.summary, /all 6 shards reported for Python 3\.14\./);
  assert.equal((sealed.summary.match(/\| 3\.14 shard \d\/6 \|/g) || []).length, 6);
  assert.doesNotMatch(sealed.summary, /Generated delivery hold|fast-pass|artifacts: .*missing/);
});

test('sealing exposes a failed or cancelled Python leg instead of clearing its verdict', (t) => {
  for (const [outcome, state, description] of [
    ['failure', 'failure', 'Python CI result: failure.'],
    ['cancelled', 'pending', 'Python CI cancelled; waiting for rerun.'],
  ]) {
    const activeChecks = {
      DOC_ONLY: 'false',
      RUN_CORE: 'true',
      REASON: '',
      PYTHON_REQUIRED: 'true',
      PYTHON_RESULT: outcome,
      TEST_QUALITY_RESULT: 'success',
      ORCHESTRATOR_NODE_TESTS_RESULT: 'success',
    };
    const prepareArtifacts = (root) => pythonReceipts(root, { tests: outcome });
    const held = summarize(t,
      deliveryRecord({ delivery_state: 'staging', sealed_head_sha: '' }),
      activeChecks, prepareArtifacts);
    assert.match(held.outputs, /^state=failure$/m);
    assert.match(held.outputs,
      /^description=Generated delivery is not sealed: delivery state is staging\.$/m);

    const sealed = summarize(t, deliveryRecord(), activeChecks, prepareArtifacts);
    assert.match(sealed.outputs, new RegExp(`^state=${state}$`, 'm'), outcome);
    assert.ok(sealed.outputs.split('\n').includes(`description=${description}`), outcome);
    assert.match(sealed.summary, /all 6 shards reported for Python 3\.14\./);
    assert.match(sealed.summary, new RegExp(`\\| 3\\.14 shard 6/6 \\|.* ${outcome} \\|`));
    assert.doesNotMatch(sealed.summary, /Generated delivery hold|fast-pass/);
    assert.match(sealed.outputs, /^cosmetic_failure=false$/m);
  }
});
