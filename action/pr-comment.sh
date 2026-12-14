#!/usr/bin/env bash
# Post the Markdown report as a pull request comment, or update the one posted before.
# Run by action.yml (comment: true).
#
# Env: HX_CODE (hx check exit code), HX_REPORT (Markdown report file), GH_TOKEN, and GitHub's
# default variables.
set -euo pipefail

warn() { echo "::warning title=Heurix comment::$*"; }

case "$GITHUB_EVENT_NAME" in
  pull_request | pull_request_target) ;;
  *) exit 0 ;;
esac
if ! command -v gh >/dev/null; then
  warn "The GitHub CLI (gh) is needed to comment. GitHub-hosted runners have it."
  exit 0
fi

pr="$(python3 -c 'import json, os; print(json.load(open(os.environ["GITHUB_EVENT_PATH"]))["pull_request"]["number"])')"
marker="<!-- heurix-check -->"
existing="$(gh api --paginate "repos/$GITHUB_REPOSITORY/issues/$pr/comments" \
  --jq ".[] | select(.body | startswith(\"$marker\")) | .id" 2>/dev/null | head -n1 || true)"

# A clean pull request gets no comment, but an earlier comment is updated to say it's fixed.
if [ "$HX_CODE" = 0 ] && [ -z "$existing" ]; then
  exit 0
fi

payload="${RUNNER_TEMP:-/tmp}/heurix-comment.json"
python3 - "$marker" "$HX_REPORT" "$payload" <<'PY'
import json
import sys

marker, report, payload = sys.argv[1:]
with open(report, encoding="utf-8") as f:
    body = f"{marker}\n{f.read()}"
with open(payload, "w", encoding="utf-8") as f:
    json.dump({"body": body}, f)
PY

if [ -n "$existing" ] &&
  gh api -X PATCH "repos/$GITHUB_REPOSITORY/issues/comments/$existing" --input "$payload" >/dev/null 2>&1; then
  exit 0
fi
if ! gh api -X POST "repos/$GITHUB_REPOSITORY/issues/$pr/comments" --input "$payload" >/dev/null; then
  warn "Couldn't comment on #$pr. The job needs 'pull-requests: write', and pull requests from forks get a read-only token. The report is in the job summary."
fi
