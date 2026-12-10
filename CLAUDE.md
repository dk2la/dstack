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
- Merge with a merge commit (`gh pr merge --merge --delete-branch`), not squash or rebase, so the branch history stays visible.
- Claude may merge its own pull requests, including into `master`. If that causes problems, the fallback is that the user reviews and merges every pull request into `master`.

## Releases

- Every merge into `master` is a release. Right after the merge, tag the merge commit on `master` with an annotated tag `vMAJOR.MINOR.PATCH`, bump `version` in `pyproject.toml` on the release branch beforehand to match, and push the tag.
- After a release or hotfix, merge `master` back into `develop` through a pull request so the two do not drift.
- The tags are the revert points: to undo a bad release, go back to the previous tag. `v0.1.0` is the first build.
