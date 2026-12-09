### Tasks
Complete these in order. Mark checkbox done ONLY after implementation is verified:

- [x] Write the Evidence run record: locate it with `gh pr checks 1649 --repo stranske/Orchestrator --json name,state,link`, read it with `gh run view`, and record the regenerated head SHA and named check conclusion.
- [x] Alongside the Evidence run record located with `gh pr checks 1649 --repo stranske/Orchestrator --json name,state,link`, write the local test record with the repository test command, exit status, deliberate-break failing and restored outputs for the named gate, and each output’s revision.
- [ ] Alongside the Evidence run record located with `gh pr checks 1649 --repo stranske/Orchestrator --json name,state,link`, write the #1649 classification record from the next completed `sync-core` round after regeneration, including the classified head SHA.

### Additional PR tasks

- [x] Write the Evidence run record: locate it with `gh pr checks 1649 --repo stranske/Orchestrator --json name,state,link`, read it with `gh run view`, and record the regenerated head SHA and named check conclusion.
- [x] Alongside the Evidence run record located with `gh pr checks 1649 --repo stranske/Orchestrator --json name,state,link`, write the local test record with the repository test command, exit status, deliberate-break failing and restored outputs for the named gate, and each output’s revision.
- [ ] Alongside the Evidence run record located with `gh pr checks 1649 --repo stranske/Orchestrator --json name,state,link`, write the #1649 classification record from the next completed `sync-core` round after regeneration, including the classified head SHA.
- [ ] `gh pr checks 1649 --repo stranske/Orchestrator --json name,state,link` and `gh run view` identify an Evidence check that passed on the recorded regenerated head SHA.
- [x] The local test record includes the exact repository test command and an exit status of zero.
- [x] The deliberate-break record shows the named gate failing with the reported behavior restored and passing after the break is reverted, and identifies each output’s revision.
- [ ] The next completed `sync-core` round classifies the regenerated #1649 head without the finding and records the classified head SHA.

### Acceptance Criteria
The PR is complete when ALL of these are satisfied:

- [ ] `gh pr checks 1649 --repo stranske/Orchestrator --json name,state,link` and `gh run view` identify an Evidence check that passed on the recorded regenerated head SHA.
- [x] The local test record includes the exact repository test command and an exit status of zero.
- [x] The deliberate-break record shows the named gate failing with the reported behavior restored and passing after the break is reverted, and identifies each output’s revision.
- [ ] The next completed `sync-core` round classifies the regenerated #1649 head without the finding and records the classified head SHA.
