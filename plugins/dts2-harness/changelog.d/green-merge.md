### Changed

- Any agent, local or remote (Claude Code on the web, Codex cloud, GitHub Copilot agent, Cursor background agents), can now merge its own pull request into a protected branch without a lanes `merge-go.md`. The merge guard lets it through when the merge names the PR by number or URL, pins the exact head sha (`--match-head-commit <sha>`, or `-f sha=<sha>` on `gh api .../pulls/<n>/merge`), and every required status check of the base (for example `test` and `lint`) is green on that head. The PR must also touch none of the policy's `auto_merge_never_paths` (workflows, `policy.json`, `settings*.json`, `.env*`, migrations), for `gh pr merge` and REST merges alike; those need a per-PR approval. Native auto-merge, `--admin`, `--delete-branch`, ref deletion and force-push stay refused, and anywhere else the merge-go rule is unchanged. Set `DTS2_GREEN_MERGE=0` to opt out.
- No agent can delete a branch or tag through `gh api` (`DELETE .../git/refs/...`) any more. Force-push and a direct push to a protected branch stay refused.

### Fixed

- The merge guard no longer refuses every merge with "cannot tell which branch this PR merges into" when `gh pr view` (GraphQL) is unavailable. It then reads the base branch and head commit of a PR named by number or URL from the REST API, taking the repository from `-R`, the PR URL, the repository `gh repo set-default` chose (`remote.<name>.gh-resolved`) or the `origin` remote (https, ssh and proxy-style URLs). If it still cannot tell, it keeps refusing.
