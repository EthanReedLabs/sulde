# Repository Instructions

## Branch and worktree discipline

- `main` is release-only. Do not commit feature, repair, experiment, or task
  changes directly to `main`.
- Start task branches from `dev` and use a repository-local
  `.worktrees/<task>` worktree.
- Merge a task branch into `dev` only after its scoped tests and evidence pass.
- Merge `dev` into `main` only after the integrated `dev` tree passes the
  release-level verification and both worktrees are clean.
- Do not merge failed, experimental, interrupted, or superseded candidates.
  Preserve any useful conclusions in the task handoff instead.
