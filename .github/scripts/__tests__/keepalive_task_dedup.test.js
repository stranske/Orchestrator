'use strict';

const assert = require('node:assert/strict');
const { test } = require('node:test');

const { buildTaskProgressSnapshot } = require('../keepalive_loop.js');
const { stripCollapsibleDetails } = require('../issue_scope_parser.js');

test('stripCollapsibleDetails removes embedded issue task checklists', () => {
  const body = [
    '### Tasks',
    '- [ ] visible task',
    '<details><summary>Issue</summary>',
    '### Tasks',
    '- [ ] hidden duplicate',
    '</details>',
  ].join('\n');
  assert.equal(stripCollapsibleDetails(body).includes('hidden duplicate'), false);
  assert.equal(stripCollapsibleDetails(body).includes('visible task'), true);
});

test('buildTaskProgressSnapshot ignores unchecked duplicates inside collapsed issue text', () => {
  const shared = 'Wire stated-repair readers before broke_later is written';
  const body = [
    '<!-- auto-status-summary:start -->',
    '#### Tasks',
    `- [x] ${shared}`,
    '#### Acceptance criteria',
    '- [x] Named test passes',
    '<!-- auto-status-summary:end -->',
    '<details>',
    '<summary>Full Issue Text</summary>',
    '### Tasks',
    `- [ ] ${shared}`,
    '- [ ] Named test passes',
    '</details>',
  ].join('\n');
  const snap = buildTaskProgressSnapshot(body);
  assert.equal(snap.total, 2);
  assert.equal(snap.completed, 2);
});

test('buildTaskProgressSnapshot does not count duplicate text with mismatched checkbox state', () => {
  const shared = 'Wire stated-repair readers before broke_later is written';
  const body = [
    '<!-- auto-status-summary:start -->',
    '#### Tasks',
    `- [x] ${shared}`,
    '#### Acceptance criteria',
    '- [x] Named test passes',
    '<!-- auto-status-summary:end -->',
    '### Tasks',
    `- [ ] ${shared}`,
    '- [ ] Named test passes',
  ].join('\n');
  const snap = buildTaskProgressSnapshot(body);
  assert.equal(snap.total, 2);
  assert.equal(snap.completed, 2);
});