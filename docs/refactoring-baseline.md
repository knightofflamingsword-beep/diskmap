# Refactoring baseline

Baseline commit: `ac563893b76ea60a1c123972c21861913473428c` (`Import diskmap master`, 2026-12-18).

The original `main` branch is kept unchanged as the rollback point. Refactoring work is isolated on `refactor/architecture`.

## CI baseline

The existing GitHub Actions run for the baseline commit completed successfully:

- Python: 3.12.16
- `compileall`: passed
- `pytest -q`: **340 passed in 4.55s**
- Workflow run: [#1](https://github.com/knightofflamingsword-beep/diskmap/actions/runs/50314158099)

The 340-test count supersedes the earlier estimate of 315 in the refactoring proposal.

## Structural baseline

| Metric | Baseline |
| --- | ---: |
| `import *` statements | 33 (initial inventory estimate) |
| Mutable/global state references | about 88 |
| `monkeypatch` calls in tests | about 482 |
| `_browse` length | about 362 lines |
| Dedicated `FakeScreen` characterization tests for `_browse` | 0 |

The structural figures are inventory estimates from the initial review and should be treated as approximate until the corresponding modules are migrated. The existing suite covers navigation/filter/selection helpers and main-menu exit behaviour, but does not exercise the browser event loop with a fake terminal.

## Behavioural invariants for the browser

The new characterization tests capture these existing behaviours before the browser loop is refactored:

- navigation updates the current visible row;
- `v` starts and commits a range, while Space toggles a single marked path;
- the name filter retains matching paths and their ancestor directories;
- active move/copy/delete work blocks rename operations;
- archive creation blocks actions that could modify its source files;
- quitting through the main menu is already covered by the existing smoke-style test in `test_app_safety_guards.py`.

No runtime behaviour or user-facing text is intentionally changed in this preparation step.
