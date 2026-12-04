# Profile README setup

## Local setup

```zsh
cd profile-readme
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r cache/requirements.txt
python -m pip install -r cache/requirements-test.txt
python -m unittest -v
```

Store `ACCESS_TOKEN` in your shell keychain or enter it silently for this shell. Never paste it in chat or save it in the repository:

```zsh
export USER_NAME=idklevi
export ACCESS_TOKEN="$(security find-generic-password -a "$USER" -s github-profile-readme -w)"
python today.py --diagnose
python today.py --verbose
```

Store token once in macOS Keychain with `security add-generic-password -a "$USER" -s github-profile-readme -w`; macOS prompts securely. The command above reads it directly into process environment. For interactive use, unset the variable and run `python today.py --diagnose`; the script prompts without echo.

The script requires Python 3.10+ and `requests`. Classic and fine-grained PATs work if they can read all queried resources. Public repository history needs no extra repository grant. Private history needs repository metadata and contents read access. `viewer`, public profile, followers and repository listing need authenticated account access; classic PATs generally need `read:user` and `repo` for private repositories. GitHub may change fine-grained permission mapping. Test with `--diagnose`.

## Commands

Regression suite validates every GraphQL operation against the checked-in GitHub public schema snapshot before workflow generation. Refresh `tests/fixtures/github-schema.graphql.gz` from the [official public schema](https://docs.github.com/public/fpt/schema.docs.graphql) when GitHub changes its schema.

- `python today.py --diagnose`: verify token identity via GraphQL `viewer`, list repositories, query one authored commit. Does not write SVGs.
- `python today.py --verbose`: generate with request attempts and flushed progress.
- `python today.py --preview`: offline generation from checked-in last-known-good statistics.

## Metric definitions and limits

- Uptime: age from September 17, 2005, in `Asia/Kolkata`.
- Repos: repositories reported as owned by authenticated viewer. Includes archived repositories; excludes contributed-only repositories.
- Contributed repos: currently discovered, accessible repositories with at least one authored commit on their current default branch.
- Stars: current total stars across owned repositories.
- Commits: distinct authored commit object IDs across discovered repositories' current default branches. This differs from GitHub contribution calendar, which uses its own inclusion rules.
- Lines: sum of GitHub commit `additions` and `deletions` for those same unique authored commits. Net = added minus deleted. GitHub's commit stats can be unavailable for some commits; generation fails rather than substituting zero.
- Followers: current profile follower total.
- Automated profile updates do not author commits in these repository histories because attribution filters use `viewer.id`, not the Actions bot.

Repository listing uses `OWNER`, `COLLABORATOR` and `ORGANIZATION_MEMBER`. It does not discover every public repository where the user made an unaccepted contribution or has no current affiliation. Deleted, transferred away, inaccessible, or unreachable repositories are excluded once absent from listing. Empty repositories contribute zero. Archived repositories remain counted and scanned. Default-branch history only is included.

## Cache and privacy

Local cache is stored under `~/.cache/profile-readme/` (or `$XDG_CACHE_HOME`). It contains hashed repository and commit IDs, available additions/deletions, missing-stat markers, branch head IDs and resumable cursors. It is excluded from this repository. Corrupt or older schema cache is discarded and rebuilt. Each history page is written atomically. Changed heads trigger a full scan pinned to that immutable SHA: filtered history pages alone cannot prove that remaining ancestry is unchanged. Same-head histories use cache; unresolved statistics get capped rechecks. Page budget is 1,000 per run and resumes next run.

GitHub Actions does not cache history. CI cache writes stay in runner temporary storage and disappear after the run, avoiding public Actions cache exposure. CI logs use hashed repository IDs. Private repository statistics still appear only as aggregates in public SVGs; do not enable private metrics if aggregates themselves are sensitive. Tokens are read from `ACCESS_TOKEN` environment and never serialized or logged.

## Actions setup and reactivation

Set repository Actions variable `USER_NAME=idklevi` and secret `ACCESS_TOKEN`. Workflow uses read-only repository permission for generation. Publication uses the workflow's `GITHUB_TOKEN` with contents write permission. `workflow_dispatch` supports manual runs. Scheduled runs use daily cron but GitHub may delay schedules during load and may disable scheduling after repository inactivity. After publication, open **Actions → README build → Enable workflow**. This requires a maintainer and cannot be changed by this local edit.

Review local changes, publish them manually, then run `workflow_dispatch`. Inspect logs for viewer identity, repository count, completed history, SVG validation and publication. No push occurs from local commands. If publication conflicts or fails, inspect the run before rerunning; the workflow never resets generated files.

## Troubleshooting

- HTTP 401: token invalid or expired; replace Actions secret.
- HTTP 403: check token access and rate-limit response. Rate limits wait only within the 8-minute deadline.
- GraphQL permission error: grant the minimum read permissions above and rerun `--diagnose`.
- Missing history: repository may be inaccessible, empty, archived, or lack a reachable default-branch commit. Generation reports errors; it does not invent zeros.
- Slow first run: server-side author filtering reduces unrelated history; changed-head scans remain full for correctness. Stable heads use cache locally.
- Preview mismatch: `--preview` uses last generated values; it makes no network calls.
