### Changed

- A cloud thread (Claude Code on the web) can now merge its own pull request into a protected branch without a lanes `merge-go.md`, which a cloud thread never has. The merge guard lets it through only when the PR is named by number or URL, the command pins the live head (`--match-head-commit <sha>`, or `-f sha=<sha>` on `gh api .../pulls/<n>/merge`), every required status check of the base is green on that head, and the command uses no `--auto`, `--admin` or `--delete-branch`. Anywhere else the merge-go rule is unchanged. Set `DTS2_CLOUD_MERGE=0` to turn the cloud path off.
- A cloud thread can no longer delete a branch or tag through `gh api` (`DELETE .../git/refs/...`). Force-push and a direct push to a protected branch stay refused everywhere.

### Fixed

- The merge guard no longer refuses every merge in a cloud thread with "cannot tell which branch this PR merges into". When `gh pr view` fails (GraphQL is blocked there), it reads the base branch and head commit of a PR named by number or URL from the REST API, taking the repository from `-R`, the PR URL or the `origin` remote (https, ssh and proxy-style URLs). If it still cannot tell, it keeps refusing.
