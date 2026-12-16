# Working in this repo

This repo follows git flow, and every change lands through a pull request.

## Branches

- `master` holds released code only. Never commit to it directly.
- `develop` is the integration branch. Never commit to it directly either.
- `feature/<short-name>` for new work and `bugfix/<short-name>` for fixes: branch from `develop`, open a pull request into `develop`.
- `release/<version>`: branch from `develop` when it is ready to ship, open a pull request into `master`.
- `hotfix/<version>`: branch from `master` for an urgent fix to released code, open a pull request into `master`.

## Pull requests

- Before opening one, run `uv run pytest` and `uv run pyright`; both must pass.
- GitHub Actions (`.github/workflows/ci.yml`) runs the same two checks on every pull request into `develop` or `master`. Merge only when it is green.
- Merge with a merge commit (`gh pr merge --merge --delete-branch`), not squash or rebase, so the branch history stays visible.
- Claude may merge its own pull requests, including into `master`. If that causes problems, the fallback is that the user reviews and merges every pull request into `master`.

## Releases

- Every merge into `master` is a release. Right after the merge, tag the merge commit on `master` with an annotated tag `vMAJOR.MINOR.PATCH`, bump `version` in `pyproject.toml` on the release branch beforehand to match, and push the tag.
- Write release notes for every release: publish a GitHub Release on the tag (`gh release create vX.Y.Z --notes-file …`). Say what changed for someone using dstack, grouped as Added, Changed and Fixed, with the pull request numbers; leave out internal refactors.
- After a release or hotfix, merge `master` back into `develop` through a pull request so the two do not drift.
- The tags are the revert points: to undo a bad release, go back to the previous tag. `v0.1.0` is the first build.
- A release is not finished until all of these are done: tag pushed, GitHub Release published, merge-back PR opened, and the user's checkout updated (next section).

## The user's checkout

- This folder is where the user runs `dstack watch --ui`, so it always stays on `master` at the latest release. Never leave it on another branch.
- Do all branch work (feature, bugfix, release, hotfix) in a separate git worktree, never by checking out a branch here.
- Right after every merge into `master`, update this checkout: `git fetch --tags`, `git checkout master`, `git pull --ff-only`, `uv sync`. Keep the user's uncommitted changes (stash and pop them). Then tell the user the checkout is on the new tag, and that a running watcher must be restarted to pick it up.

## Test repository

- Every check against real GitHub or real headless Claude uses the existing private repo `dk2la/dstack-e2e-test`. Never create another test repository.
