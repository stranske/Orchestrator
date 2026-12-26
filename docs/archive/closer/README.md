# Archived closer in-tree contracts

The Orchestrator repository retired the local `src/closer_*.py` coordinator stack in:

- `0ff92fe3` (2026-11-03) ([#1114](https://github.com/stranske/Orchestrator/pull/1114))
- `bc077c6f` (2026-11-08)

Fleet merge → verify → close now runs in **closer-core** outside this tree. The markdown files here
describe the removed modules and install paths; they are kept for history only. Former paths under
`docs/CLOSER_*.md`, `docs/closer-*.md`, `docs/ops/CLOSER_*.md`, and `docs/deployment/CLOSER_*.md`
were relocated here in [#2031](https://github.com/stranske/Orchestrator/pull/2031) (issue
[#1983](https://github.com/stranske/Orchestrator/issues/1983)). Current placement and surviving entry
points are summarized in [ARCHITECTURE.md](../../ARCHITECTURE.md) under **Local closer (outside this
tree)**; the **Retired closer entry-point caller inventory (2026-11-21)** table lives in
[`docs/archive/2026-12-24-architecture-history.md`](../2026-12-24-architecture-history.md#retired-closer-entry-point-caller-inventory-2026-11-21).