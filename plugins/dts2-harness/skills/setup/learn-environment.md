> Directory edition: do not run bundled scripts or hooks, a package launcher, or a download piped into a shell. Do not read tokens or credential files from the machine. Carry out the step with Read, Edit, Grep, Glob, and git or gh, and write the files the step names.

# Setup — Learn environment (optional, never blocks)

Read from `SKILL.md` after Personal knowledge, before the interview. Ask once; nothing here blocks setup.

A learn environment is a notebook MCP server the user studies the project in: sources go in, questions come back with citations. The template's `learn_env: notebooklm` is only the recommended default, so ask even when the key is present, unless step 1 finds a registration.

1. Detect first. Run `claude mcp list` and look for `gemini-notebook-mcp`, `notebooklm` or `gemini-notebook-api`; if `nlm` is on PATH, run `nlm doctor`. A registration already present means no install: record its value and continue.
2. Ask once with AskUserQuestion: `Learn environment: notebooklm (recommended), gemini-notebook-api, or none?`
   - `notebooklm` (default): the community server notebooklm-mcp-cli (PyPI `notebooklm-mcp-cli`, Python 3.11+, github.com/jacob-bd/gemini-notebook-mcp-cli), 55 tools including `notebook_query`, `source_add` and `studio_create`. Say this risk line with the offer: `It uses undocumented Google internal APIs with your browser cookies, may break without notice, and its author says it may not align with Google's Terms of Service.`
   - `gemini-notebook-api`: Google's official remote MCP server (Public Preview) at `https://notebook.googleapis.com/mcp`. Personal Google accounts only (not Workspace yet), needs a Google Cloud project, 8 tools to create, get, list and update notebooks and sources, no querying, and its access token expires after 1 hour.
   - `none`: record it and continue.
3. Install or register only after an explicit yes to a second question that names the command; it is a user-scope MCP install outside this project. Silence or a vague reply means no.
   - notebooklm: `uv tool install notebooklm-mcp-cli` (or `a package launcher install notebooklm-mcp-cli`; both work on Windows, macOS and Linux), then tell the user to run `nlm login` themselves (browser sign-in; cookies stay on their machine and expire every few weeks: `nlm login` again or the `refresh_auth` tool), then `nlm setup add claude-code` (or `claude mcp add --scope user gemini-notebook-mcp notebooklm-mcp`). To save context, mention `NOTEBOOKLM_DISABLED_GROUPS` (comma-separated groups such as `studio,sharing,research`).
   - gemini-notebook-api: the user runs, in their own terminal, `gcloud services enable notebook.googleapis.com --project=<project>`, `gcloud auth application-default login --scopes="https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/notebook"`, then `claude mcp add gemini-notebook-api --transport http https://notebook.googleapis.com/mcp --header "Authorization: Bearer $(gcloud auth application-default print-access-token)" --header "x-goog-user-project: <project>"`. Re-run the last command when the token expires.
4. A missing tool (`uv`, `a package launcher`, `gcloud`) or a failed install prints one line, `Learn environment not installed (<reason>); continuing without it.`, records the choice anyway, and setup continues.
5. Record the choice as `learn_env: notebooklm | gemini-notebook-api | none` in `.claude/dts2-harness.local.md`: set that one key in place if the file exists, otherwise Part 2 writes it when it copies the template.

No credentials: never write cookies, tokens, project IDs or any credential into the repo, `.harness/` or the local settings file, and never ask the user to paste a token into chat. Sign-in happens in the user's browser or terminal. Sources: pypi.org/project/notebooklm-mcp-cli and developers.google.com/notebook/docs/mcp.
