# Marketplace Receiver Workflow Template

## Table of Contents
- [Placeholders](#placeholders)
- [Layout A Receiver](#layout-a-receiver)
- [Layout B Receiver](#layout-b-receiver)
- [Payload Contract](#payload-contract)
- [Concurrency and Loops](#concurrency-and-loops)
- [Troubleshooting](#troubleshooting)

## Checklist

- [ ] Decide layout (A = hub-only, B = nested monorepo)
- [ ] Copy the matching receiver template into marketplace's `.github/workflows/update-plugin-version.yml`
- [ ] Replace placeholders
- [ ] Verify payload contract matches what plugin's notify workflow sends
- [ ] Test with a dummy dispatch before going live

The receiver workflow lives in the **marketplace** repo and listens for the
`plugin-updated` dispatch events that plugin repos send. It updates
`marketplace.json` and commits the change. CPV's marketplace uses the Layout
A variant. Both templates are drop-in and work with the notify workflow in
`notify-workflow-template.md`.

---

## Placeholders

| Placeholder | Description | Example |
|-------------|-------------|---------|
| `<PAT_SECRET_NAME>`  | Secret name holding the PAT | `MARKETPLACE_PAT` |
| `<DEFAULT_BRANCH>`   | Marketplace default branch | `main` |
| `<PYTHON_VERSION>`   | Python runtime for jq/python steps | `3.12` |
| `<PLUGIN_SUBDIR>`    | For Layout B: directory under `plugins/` | `plugins/my-plugin` |

The PAT stored here must belong to a user with **write** access to the
marketplace repo. It does not need, and must not be given, a bypass of branch
protection: the receiver opens a pull request and the repository's required
checks decide the merge.

---

## Layout A Receiver

Use this when each plugin lives in its own GitHub repo and the marketplace
references it with the canonical **nested** source object
`{"name": "...", "source": {"source": "github", "repo": "owner/plugin"}}`.
(The flat form `{"source": "github", "repo": "..."}` with a top-level `repo`
sibling is rejected by CPV's validator as `RC-MKPL-UNKNOWN-FIELD` — and the
parser below reads `source.repo`, so it requires the nested object.) The
receiver fetches `.claude-plugin/plugin.json` from the plugin repo via the
GitHub API and writes the `version` field into `marketplace.json`.

Install at `.github/workflows/update-plugin-version.yml` in the marketplace repo.

```yaml
name: Update plugin version

on:
  repository_dispatch:
    types: [plugin-updated]
  workflow_dispatch:
    inputs:
      plugin:
        description: Plugin name to refresh (leave blank for all)
        required: false

permissions:
  contents: write

# Serialize concurrent dispatches so two plugins updating at once do not
# fight over marketplace.json.
concurrency:
  group: update-plugin-version
  cancel-in-progress: false

jobs:
  update:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout marketplace
        uses: actions/checkout@v4
        with:
          token: ${{ secrets.MARKETPLACE_PAT }}
          fetch-depth: 1

      - name: Configure git
        run: |
          git config user.name  "github-actions[bot]"
          git config user.email "github-actions[bot]@users.noreply.github.com"

      - name: Setup python
        uses: actions/setup-python@v5
        with:
          python-version: '<PYTHON_VERSION>'

      - name: Resolve target plugin
        id: target
        env:
          PLUGIN_FROM_DISPATCH: ${{ github.event.client_payload.plugin }}
          VERSION_FROM_DISPATCH: ${{ github.event.client_payload.version }}
          PLUGIN_FROM_MANUAL: ${{ inputs.plugin }}
        run: |
          set -euo pipefail
          PLUGIN="${PLUGIN_FROM_DISPATCH:-$PLUGIN_FROM_MANUAL}"
          VERSION="${VERSION_FROM_DISPATCH:-}"
          if [[ -z "$PLUGIN" ]]; then
            echo "No plugin name in payload; aborting." >&2
            exit 1
          fi
          # SECURITY: both PLUGIN and VERSION originate from the dispatch
          # client_payload (untrusted) and later land in a commit message via
          # ${{ steps.target.outputs.* }} interpolation. Constrain them to safe
          # shapes here so a crafted payload cannot inject into that run-script.
          if [[ ! "$PLUGIN" =~ ^[a-z0-9][a-z0-9-]*$ ]]; then
            echo "Plugin name '$PLUGIN' is not a valid plugin slug; aborting." >&2
            exit 1
          fi
          if [[ -n "$VERSION" && ! "$VERSION" =~ ^[0-9A-Za-z.+-]+$ ]]; then
            echo "Version '$VERSION' has unexpected characters; aborting." >&2
            exit 1
          fi
          echo "plugin=$PLUGIN"   >> "$GITHUB_OUTPUT"
          echo "version=$VERSION" >> "$GITHUB_OUTPUT"

      - name: Fetch version from plugin repo if missing
        id: fetch
        if: steps.target.outputs.version == ''
        env:
          GH_TOKEN: ${{ secrets.MARKETPLACE_PAT }}
          PLUGIN: ${{ steps.target.outputs.plugin }}
        run: |
          set -euo pipefail
          # Find the plugin entry to get owner/repo
          OWNER_REPO=$(python3 - <<'PY'
          import json, os
          data = json.load(open('.claude-plugin/marketplace.json'))
          plugin = os.environ['PLUGIN']
          for p in data.get('plugins', []):
              if p.get('name') == plugin:
                  src = p.get('source', {})
                  if isinstance(src, dict) and src.get('source') == 'github':
                      print(src.get('repo', ''))
                  break
          PY
          )
          if [[ -z "$OWNER_REPO" ]]; then
            echo "Plugin $PLUGIN not found as github source; nothing to do."
            echo "version=" >> "$GITHUB_OUTPUT"
            exit 0
          fi
          VERSION=$(gh api "repos/$OWNER_REPO/contents/.claude-plugin/plugin.json" --jq '.content' \
            | base64 -d \
            | python3 -c "import sys,json; print(json.load(sys.stdin).get('version',''))")
          # SECURITY: this version is read from a remote plugin.json (the plugin
          # author controls it) and is interpolated into a commit message later,
          # so constrain it to a safe shape before exporting it.
          if [[ -n "$VERSION" && ! "$VERSION" =~ ^[0-9A-Za-z.+-]+$ ]]; then
            echo "Fetched version '$VERSION' has unexpected characters; aborting." >&2
            exit 1
          fi
          echo "version=$VERSION" >> "$GITHUB_OUTPUT"

      - name: Update marketplace.json
        env:
          PLUGIN: ${{ steps.target.outputs.plugin }}
          VERSION: ${{ steps.target.outputs.version || steps.fetch.outputs.version }}
        run: |
          set -euo pipefail
          if [[ -z "$VERSION" ]]; then
            echo "No version resolved; skipping."
            exit 0
          fi
          python3 - <<'PY'
          import json, os
          path = '.claude-plugin/marketplace.json'
          data = json.load(open(path))
          plugin  = os.environ['PLUGIN']
          version = os.environ['VERSION']
          for p in data.get('plugins', []):
              if p.get('name') == plugin:
                  old = p.get('version', '')
                  if old != version:
                      p['version'] = version
                      print(f'updated {plugin}: {old} -> {version}')
                  else:
                      print(f'{plugin} already at {version}')
                  break
          with open(path, 'w') as f:
              json.dump(data, f, indent=2)
              f.write('\n')
          PY

      - name: Commit and push if changed
      - name: Validate, open a pull request, merge when checks pass
        env:
          # Pass values through the environment, not ${{ }} interpolation in the
          # run-script, so a crafted name or version cannot inject into the shell.
          GH_TOKEN: ${{ secrets.MARKETPLACE_PAT }}
          PLUGIN: ${{ steps.target.outputs.plugin }}
          VERSION: ${{ steps.target.outputs.version || steps.fetch.outputs.version }}
        run: |
          set -euo pipefail
          if git diff --quiet -- .claude-plugin/marketplace.json; then
            echo "No changes."
            exit 0
          fi
          # Validate BEFORE any branch reaches GitHub: nothing invalid is pushed.
          python3 - <<'PY'
          import json, os
          data = json.load(open('.claude-plugin/marketplace.json'))
          entry = [p for p in data.get('plugins', []) if p.get('name') == os.environ['PLUGIN']]
          if len(entry) != 1 or entry[0].get('version') != os.environ['VERSION']:
              raise SystemExit('marketplace.json does not hold exactly one entry at the new version')
          PY
          # The marketplace's own pull request check compares the README table
          # with marketplace.json, so regenerate it in the same commit and run
          # the same check locally before the push.
          if [ -f scripts/render_readme_table.py ]; then
            python3 scripts/render_readme_table.py
            python3 scripts/render_readme_table.py --check
            git add README.md
          else
            echo "::warning::scripts/render_readme_table.py not found; the README table was not regenerated."
          fi
          BRANCH="cpv-marketplace-update/${PLUGIN}-${VERSION}-${GITHUB_RUN_ID}"
          git checkout -b "$BRANCH"
          git add .claude-plugin/marketplace.json
          # Only the two files this step edits may be in the commit.
          if git status --porcelain | grep -v -e ' .claude-plugin/marketplace.json$' -e ' README.md$' | grep -q .; then
            echo "::error::Unexpected changes in the working tree; refusing to commit them."
            exit 1
          fi
          git commit -m "chore: bump $PLUGIN to $VERSION"
          git push origin "$BRANCH"
          gh pr create --base <DEFAULT_BRANCH> --head "$BRANCH" \
            --title "chore: bump $PLUGIN to $VERSION" \
            --body "Automatic version update. Merges only after the required checks pass."
          if ! gh pr merge "$BRANCH" --auto --squash; then
            echo "::error::Auto-merge could not be enabled. Allow auto-merge in the repository settings; the pull request stays open and nothing was merged."
            exit 1
          fi
```

---

## Layout B Receiver

Use this when plugins live as subdirectories inside the marketplace repo
(Layout B nested single-repo). Each plugin has its own
`plugins/<name>/.claude-plugin/plugin.json`. The receiver reads the local
file instead of calling the GitHub API.

Install at `.github/workflows/update-plugin-version.yml` in the marketplace repo.

```yaml
name: Update plugin version (layout B)

on:
  repository_dispatch:
    types: [plugin-updated]
  workflow_dispatch:
    inputs:
      plugin:
        description: Plugin name to refresh
        required: false

permissions:
  contents: write

concurrency:
  group: update-plugin-version
  cancel-in-progress: false

jobs:
  update:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout marketplace
        uses: actions/checkout@v4
        with:
          token: ${{ secrets.MARKETPLACE_PAT }}

      - name: Configure git
        run: |
          git config user.name  "github-actions[bot]"
          git config user.email "github-actions[bot]@users.noreply.github.com"

      - name: Resolve version from local plugin.json
        id: resolve
        env:
          PLUGIN: ${{ github.event.client_payload.plugin }}
        run: |
          set -euo pipefail
          if [[ -z "$PLUGIN" ]]; then
            echo "No plugin name; aborting." >&2
            exit 1
          fi
          # SECURITY: $PLUGIN comes from the dispatch client_payload, so treat it
          # as untrusted. Reject anything that is not a plain plugin name (lower-
          # case letters, digits, hyphen) BEFORE it reaches a path or Python — a
          # value like "x'); __import__('os').system('…'); #" would otherwise
          # break out of the open('…') string literal below and run code in this
          # runner, which holds MARKETPLACE_PAT with write access.
          if [[ ! "$PLUGIN" =~ ^[a-z0-9][a-z0-9-]*$ ]]; then
            echo "Plugin name '$PLUGIN' is not a valid plugin slug; aborting." >&2
            exit 1
          fi
          FILE="plugins/$PLUGIN/.claude-plugin/plugin.json"
          if [[ ! -f "$FILE" ]]; then
            echo "Plugin file $FILE not found; aborting." >&2
            exit 1
          fi
          # Pass the path via the environment (FILE=) instead of string-
          # interpolating it into the -c program, so the value can never be
          # parsed as Python source even if validation above ever changed.
          VERSION=$(FILE="$FILE" python3 -c "import json, os; print(json.load(open(os.environ['FILE']))['version'])")
          if [[ -n "$VERSION" && ! "$VERSION" =~ ^[0-9A-Za-z.+-]+$ ]]; then
            echo "Version '$VERSION' has unexpected characters; aborting." >&2
            exit 1
          fi
          echo "plugin=$PLUGIN"   >> "$GITHUB_OUTPUT"
          echo "version=$VERSION" >> "$GITHUB_OUTPUT"

      - name: Update marketplace.json entry
        env:
          PLUGIN: ${{ steps.resolve.outputs.plugin }}
          VERSION: ${{ steps.resolve.outputs.version }}
        run: |
          set -euo pipefail
          python3 - <<'PY'
          import json, os
          path = '.claude-plugin/marketplace.json'
          data = json.load(open(path))
          plugin  = os.environ['PLUGIN']
          version = os.environ['VERSION']
          for p in data.get('plugins', []):
              if p.get('name') == plugin:
                  if p.get('version') != version:
                      p['version'] = version
                      print(f'updated {plugin} -> {version}')
                  break
          with open(path, 'w') as f:
              json.dump(data, f, indent=2)
              f.write('\n')
          PY

      - name: Commit if changed
      - name: Validate, open a pull request, merge when checks pass
        env:
          # Pass values through the environment, not ${{ }} interpolation in the
          # run-script, so a crafted name or version cannot inject into the shell.
          GH_TOKEN: ${{ secrets.MARKETPLACE_PAT }}
          PLUGIN: ${{ steps.resolve.outputs.plugin }}
          VERSION: ${{ steps.resolve.outputs.version }}
        run: |
          set -euo pipefail
          if git diff --quiet -- .claude-plugin/marketplace.json; then
            echo "No changes."
            exit 0
          fi
          # Validate BEFORE any branch reaches GitHub: nothing invalid is pushed.
          python3 - <<'PY'
          import json, os
          data = json.load(open('.claude-plugin/marketplace.json'))
          entry = [p for p in data.get('plugins', []) if p.get('name') == os.environ['PLUGIN']]
          if len(entry) != 1 or entry[0].get('version') != os.environ['VERSION']:
              raise SystemExit('marketplace.json does not hold exactly one entry at the new version')
          PY
          # The marketplace's own pull request check compares the README table
          # with marketplace.json, so regenerate it in the same commit and run
          # the same check locally before the push.
          if [ -f scripts/render_readme_table.py ]; then
            python3 scripts/render_readme_table.py
            python3 scripts/render_readme_table.py --check
            git add README.md
          else
            echo "::warning::scripts/render_readme_table.py not found; the README table was not regenerated."
          fi
          BRANCH="cpv-marketplace-update/${PLUGIN}-${VERSION}-${GITHUB_RUN_ID}"
          git checkout -b "$BRANCH"
          git add .claude-plugin/marketplace.json
          # Only the two files this step edits may be in the commit.
          if git status --porcelain | grep -v -e ' .claude-plugin/marketplace.json$' -e ' README.md$' | grep -q .; then
            echo "::error::Unexpected changes in the working tree; refusing to commit them."
            exit 1
          fi
          git commit -m "chore: sync $PLUGIN to $VERSION"
          git push origin "$BRANCH"
          gh pr create --base <DEFAULT_BRANCH> --head "$BRANCH" \
            --title "chore: sync $PLUGIN to $VERSION" \
            --body "Automatic version update. Merges only after the required checks pass."
          if ! gh pr merge "$BRANCH" --auto --squash; then
            echo "::error::Auto-merge could not be enabled. Allow auto-merge in the repository settings; the pull request stays open and nothing was merged."
            exit 1
          fi
```

---

## Payload Contract

Both receivers read these fields from `github.event.client_payload`:

| Field | Required | Source | Used for |
|-------|----------|--------|----------|
| `plugin`       | yes | plugin's `plugin.json` `name`    | marketplace.json lookup |
| `version`      | yes | plugin's `plugin.json` `version` | marketplace.json write |
| `ref`          | no  | `${{ github.sha }}`              | commit message, audit log |
| `source_repo`  | no  | `${{ github.repository }}`       | audit log |
| `triggered_by` | no  | `${{ github.actor }}`            | audit log |

The notify workflow in `notify-workflow-template.md` emits all five fields.
If `version` is missing (older templates), Layout A receiver falls back to
fetching it from the plugin repo's `plugin.json` via the GitHub API.

---

## Concurrency and Loops

- The receiver must NOT use `[skip ci]` in its commit subject: the required
  checks must run on the pull request, or auto-merge waits forever.
- `concurrency.group: update-plugin-version` with `cancel-in-progress: false`
  serializes simultaneous dispatches from different plugins, so two plugins
  releasing at the same second do not overwrite each other's branch.
- The PAT needs write access and the `pull-requests: write` scope. It needs no
  bypass of branch protection, and none should be granted.

---

## Troubleshooting

- **Receiver fires but nothing changes** — the plugin's version in
  `marketplace.json` already matches `plugin.json`. That is the idempotent
  no-op case; it is intentional.
- **Pull request does not merge** — the receiver never writes to the default
  branch and never uses an admin bypass: it opens a pull request from a
  `cpv-marketplace-update/` branch and enables auto-merge, so the repository's
  required checks decide. Auto-merge must be allowed in the marketplace repo
  settings (`allow_auto_merge`), and the marketplace validation workflow must
  run on `pull_request`. If the repository also checks that a README table
  matches marketplace.json, regenerate the table in the same commit.
- **Receiver never fires** — check the marketplace repo Actions tab for any
  `repository_dispatch` event. If none arrives, the PAT is wrong or the
  notify workflow is on a non-default branch.
- **Wrong version written** — Layout A fetches from the default branch of
  the plugin repo. If you push a tag but not the bumped `plugin.json` to
  the default branch, the fetched version is stale. CPV's `publish.py`
  commits to default branch FIRST, then tags, so this is already correct.
- **Infinite loop** — receiver commit re-triggers the notify workflow on
  the marketplace. Fix: exclude marketplace.json from the notify's
  `paths:` filter (see `notify-workflow-template.md`).
