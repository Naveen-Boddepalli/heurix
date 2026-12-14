#!/usr/bin/env bash
# Open or update a pull request with the changes `hx fix` writes. Run by action.yml (fix-pr: true).
#
# Env: HX_PATH (directory hx checks), HX_BRANCH (branch for the fix), HX_DRIFT (drift findings),
# HX_REPORT (Markdown report file), GH_TOKEN, and GitHub's default variables.
set -euo pipefail

notice() { echo "::notice title=Heurix fix PR::$*"; }
fail() {
  echo "::error title=Heurix fix PR::$*"
  exit 1
}

case "$GITHUB_EVENT_NAME" in
  pull_request | pull_request_target)
    notice "Skipped on $GITHUB_EVENT_NAME events: run fix-pr on push, schedule or workflow_dispatch."
    exit 0
    ;;
esac
if [ "${GITHUB_REF_TYPE:-branch}" != branch ]; then
  notice "Skipped: $GITHUB_REF is not a branch."
  exit 0
fi
base="$GITHUB_REF_NAME"
branch="$HX_BRANCH"
if [ "$base" = "$branch" ]; then
  notice "Skipped on the fix branch itself."
  exit 0
fi
command -v gh >/dev/null || fail "The GitHub CLI (gh) is needed to open the pull request. GitHub-hosted runners have it."

server="${GITHUB_SERVER_URL:-https://github.com}"
repo_url="$server/$GITHUB_REPOSITORY.git"
gh_repo="${server#https://}/$GITHUB_REPOSITORY"
basic="$(printf 'x-access-token:%s' "$GH_TOKEN" | base64 | tr -d '\n')"
echo "::add-mask::$basic"
# Reset any credentials actions/checkout left, then authenticate with the action's token.
git_auth() {
  git -c "http.$server/.extraheader=" -c "http.$server/.extraheader=AUTHORIZATION: basic $basic" "$@"
}

top="$(git -C "$HX_PATH" rev-parse --show-toplevel)"
rel="$(python3 -c 'import os, sys; print(os.path.relpath(os.path.realpath(sys.argv[1]), os.path.realpath(sys.argv[2])))' "$HX_PATH" "$top")"

pr_url="$(gh pr list --repo "$gh_repo" --head "$branch" --base "$base" --state open --json url --jq '.[0].url // empty')"

if [ "$HX_DRIFT" = 0 ]; then
  if [ -n "$pr_url" ]; then
    gh pr close "$pr_url" --delete-branch \
      --comment "Heurix no longer finds drift on \`$base\`, so this pull request isn't needed."
    notice "No drift left: closed $pr_url."
  fi
  exit 0
fi

# Write the fix in a clean worktree of HEAD, so files earlier steps left in the checkout stay out of it.
work="${RUNNER_TEMP:-/tmp}/heurix-fix"
rm -rf "$work"
git -C "$top" worktree add --quiet --detach "$work" HEAD
trap 'git -C "$top" worktree remove --force "$work" >/dev/null 2>&1 || true' EXIT

hx fix --path "$work/$rel"
git -C "$work" add -A
if git -C "$work" diff --cached --quiet; then
  notice "hx fix found nothing to change."
  exit 0
fi
title="ci: sync generated CI configuration with the repository"
git -C "$work" -c user.name="github-actions[bot]" \
  -c user.email="41898282+github-actions[bot]@users.noreply.github.com" \
  commit --quiet --no-verify -m "$title" -m "Written by hx fix (Heurix)."

# The changes go in the job summary too, so they can be applied by hand if the push is refused.
{
  echo "### Heurix fix"
  echo
  echo "<details><summary>Changes on top of $(git -C "$work" rev-parse --short HEAD~1)</summary>"
  echo
  echo '`````diff'
  git -C "$work" show --format= HEAD | head -c 60000
  echo '`````'
  echo "</details>"
} >>"${GITHUB_STEP_SUMMARY:-/dev/null}"

new_tree="$(git -C "$work" rev-parse 'HEAD^{tree}')"
old_tree=""
if git_auth -C "$work" fetch --quiet --no-tags --depth=1 "$repo_url" "refs/heads/$branch" 2>/dev/null; then
  old_tree="$(git -C "$work" rev-parse 'FETCH_HEAD^{tree}')"
fi
if [ "$old_tree" = "$new_tree" ]; then
  if [ -n "$pr_url" ]; then
    notice "$pr_url already has these changes."
    echo "pull-request-url=$pr_url" >>"${GITHUB_OUTPUT:-/dev/null}"
  else
    notice "Branch $branch already has these changes and its pull request was closed, so no new one was opened. Delete the branch to get one."
  fi
  exit 0
fi

if ! out="$(git_auth -C "$work" push --quiet --force "$repo_url" "HEAD:refs/heads/$branch" 2>&1)"; then
  echo "$out"
  if grep -qi "create or update workflow" <<<"$out"; then
    fail "The token can't change files in .github/workflows (GitHub's built-in GITHUB_TOKEN never can). Pass a fine-grained personal access token with Contents, Pull requests and Workflows read and write, or a GitHub App token with the Workflows permission, as the token input. The changes are in the job summary."
  fi
  fail "Couldn't push $branch. The job needs 'contents: write' (and 'pull-requests: write') permissions. The changes are in the job summary."
fi

body="${RUNNER_TEMP:-/tmp}/heurix-pr-body.md"
{
  echo "Heurix found that the generated CI configuration on \`$base\` no longer matches the repository, and \`hx fix\` wrote these changes."
  echo
  cat "$HX_REPORT"
  echo
  echo "---"
  echo "This branch is rewritten on every run while drift remains, so commits pushed to it are replaced. Merge or close this pull request: once it's closed, later runs don't reopen the same changes."
} >"$body"

if [ -n "$pr_url" ]; then
  gh pr edit "$pr_url" --body-file "$body" >/dev/null
  notice "Updated $pr_url."
else
  if ! pr_url="$(gh pr create --repo "$gh_repo" --base "$base" --head "$branch" --title "$title" --body-file "$body" 2>&1)"; then
    echo "$pr_url"
    if grep -qi "not permitted to create or approve pull requests" <<<"$pr_url"; then
      fail "Pushed $branch, but GitHub Actions may not open pull requests in this repository. Turn on Settings > Actions > General > Allow GitHub Actions to create and approve pull requests, or pass a personal access token or GitHub App token as the token input."
    fi
    fail "Pushed $branch, but couldn't open the pull request."
  fi
  pr_url="$(tail -n1 <<<"$pr_url")"
  notice "Opened $pr_url."
fi
echo "pull-request-url=$pr_url" >>"${GITHUB_OUTPUT:-/dev/null}"
