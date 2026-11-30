#!/usr/bin/env bash
set -euo pipefail

# Non-destructive upstream sync script for RGBMocap4linux fork.
# Policy:
#   - `main` is a pure mirror of `upstream/main` (Fast-forward only).
#   - `linux-port` is the long-term maintenance branch (absorbs `main` via Merge).
#   - Never runs destructive reset, force-push, or overwrites uncommitted changes.
#   - Never auto-pushes `linux-port` after merge (push manually after regression tests).

DRY_RUN=0
MAIN_BRANCH="main"
DEV_BRANCH="linux-port"

usage() {
  cat <<'EOF'
Usage: ./scripts/sync-upstream.sh [--dry-run] [-h|--help]

Sync upstream/main into local & origin main (FF-only), then merge main into linux-port.

Options:
  --dry-run    Fetch origin and upstream and print the planned actions without
               modifying any local branch, working tree, or remote branch.
  -h, --help   Show this help message.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "ERROR: Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

ROOT="$(git rev-parse --show-toplevel 2>/dev/null || true)"
if [[ -z "$ROOT" ]]; then
  echo "ERROR: Must be run inside the Git repository." >&2
  exit 1
fi
cd "$ROOT"

ORIG_BRANCH="$(git symbolic-ref --quiet --short HEAD || true)"

# 1. Require a completely clean working tree and no in-progress merge/rebase/cherry-pick
if [[ -f ".git/MERGE_HEAD" || -d ".git/rebase-merge" || -d ".git/rebase-apply" || -f ".git/CHERRY_PICK_HEAD" ]]; then
  echo "ERROR: A Git merge/rebase/cherry-pick is currently in progress. Finish or abort it first." >&2
  exit 1
fi

STATUS_OUT="$(git status --porcelain)"
if [[ -n "$STATUS_OUT" ]]; then
  echo "ERROR: Working tree is not clean. Commit or stash your changes before syncing:" >&2
  git status -sb >&2
  exit 1
fi

# 2. Verify remotes and required local branches exist
for remote in origin upstream; do
  if ! git remote get-url "$remote" >/dev/null 2>&1; then
    echo "ERROR: Required remote '$remote' is missing. Configure origin and upstream first." >&2
    exit 1
  fi
done

for br in "$MAIN_BRANCH" "$DEV_BRANCH"; do
  if ! git show-ref --verify --quiet "refs/heads/$br"; then
    echo "ERROR: Required local branch '$br' does not exist." >&2
    exit 1
  fi
done

# 3. Fetch latest refs from origin and upstream (safe even in --dry-run)
echo "[sync-upstream] Fetching origin and upstream..."
git fetch --prune origin
git fetch --prune upstream

if ! git show-ref --verify --quiet "refs/remotes/upstream/$MAIN_BRANCH"; then
  echo "ERROR: Remote branch 'upstream/$MAIN_BRANCH' was not found after fetch." >&2
  exit 1
fi

UPSTREAM_SHA="$(git rev-parse "refs/remotes/upstream/$MAIN_BRANCH")"
LOCAL_MAIN_SHA="$(git rev-parse "refs/heads/$MAIN_BRANCH")"
ORIGIN_MAIN_SHA="$(git rev-parse --verify "refs/remotes/origin/$MAIN_BRANCH" 2>/dev/null || true)"
LOCAL_DEV_SHA="$(git rev-parse "refs/heads/$DEV_BRANCH")"
ORIGIN_DEV_SHA="$(git rev-parse --verify "refs/remotes/origin/$DEV_BRANCH" 2>/dev/null || true)"

# 4. Guard against any non-upstream commits on local main or origin/main
LOCAL_MAIN_AHEAD="$(git rev-list --count "$UPSTREAM_SHA..$LOCAL_MAIN_SHA")"
if (( LOCAL_MAIN_AHEAD > 0 )); then
  echo "ERROR: Local '$MAIN_BRANCH' has $LOCAL_MAIN_AHEAD commit(s) not in upstream/$MAIN_BRANCH!" >&2
  echo "Refusing to overwrite. Inspect with: git log --oneline upstream/$MAIN_BRANCH..$MAIN_BRANCH" >&2
  echo "Preserve those commits on a recovery branch first (see docs/git-workflow.md)." >&2
  exit 1
fi

if [[ -n "$ORIGIN_MAIN_SHA" ]]; then
  ORIGIN_MAIN_AHEAD="$(git rev-list --count "$UPSTREAM_SHA..$ORIGIN_MAIN_SHA")"
  if (( ORIGIN_MAIN_AHEAD > 0 )); then
    echo "ERROR: Remote 'origin/$MAIN_BRANCH' has $ORIGIN_MAIN_AHEAD commit(s) not in upstream/$MAIN_BRANCH!" >&2
    echo "Refusing to force-push or overwrite. Inspect with: git log --oneline upstream/$MAIN_BRANCH..origin/$MAIN_BRANCH" >&2
    exit 1
  fi
fi

# 5. Check linux-port vs origin/linux-port divergence before merging
DEV_BEHIND_ORIGIN=0
DEV_AHEAD_ORIGIN=0
if [[ -n "$ORIGIN_DEV_SHA" ]]; then
  DEV_BEHIND_ORIGIN="$(git rev-list --count "$LOCAL_DEV_SHA..$ORIGIN_DEV_SHA")"
  DEV_AHEAD_ORIGIN="$(git rev-list --count "$ORIGIN_DEV_SHA..$LOCAL_DEV_SHA")"
fi

MAIN_BEHIND_UPSTREAM="$(git rev-list --count "$LOCAL_MAIN_SHA..$UPSTREAM_SHA")"
ORIGIN_MAIN_BEHIND=0
if [[ -n "$ORIGIN_MAIN_SHA" ]]; then
  ORIGIN_MAIN_BEHIND="$(git rev-list --count "$ORIGIN_MAIN_SHA..$UPSTREAM_SHA")"
else
  ORIGIN_MAIN_BEHIND=1
fi
DEV_BEHIND_UPSTREAM="$(git rev-list --count "$LOCAL_DEV_SHA..$UPSTREAM_SHA")"

ORIGIN_MAIN_DISP="${ORIGIN_MAIN_SHA:0:12}"
[[ -n "$ORIGIN_MAIN_DISP" ]] || ORIGIN_MAIN_DISP="<missing>"
echo ""
echo "=== Upstream Sync Summary ==="
echo "  current branch : ${ORIG_BRANCH:-DETACHED}"
echo "  upstream/$MAIN_BRANCH  : ${UPSTREAM_SHA:0:12}"
echo "  local $MAIN_BRANCH     : ${LOCAL_MAIN_SHA:0:12} (behind upstream by $MAIN_BEHIND_UPSTREAM)"
echo "  origin/$MAIN_BRANCH    : ${ORIGIN_MAIN_DISP} (behind upstream by $ORIGIN_MAIN_BEHIND)"
echo "  local $DEV_BRANCH : ${LOCAL_DEV_SHA:0:12} (missing $DEV_BEHIND_UPSTREAM upstream commit(s))"
if [[ -n "$ORIGIN_DEV_SHA" ]]; then
  echo "  origin/$DEV_BRANCH: ${ORIGIN_DEV_SHA:0:12} (local ahead=$DEV_AHEAD_ORIGIN, behind=$DEV_BEHIND_ORIGIN)"
else
  echo "  origin/$DEV_BRANCH: <not pushed yet>"
fi

if (( DEV_BEHIND_ORIGIN > 0 )); then
  echo ""
  echo "ERROR: Local '$DEV_BRANCH' is behind 'origin/$DEV_BRANCH' by $DEV_BEHIND_ORIGIN commit(s)." >&2
  echo "Pull or reconcile '$DEV_BRANCH' with 'origin/$DEV_BRANCH' before merging upstream." >&2
  exit 1
fi

if (( DRY_RUN == 1 )); then
  echo ""
  echo "[dry-run] Planned actions (no branches, working tree, or remotes modified):"
  if (( MAIN_BEHIND_UPSTREAM > 0 )); then
    echo "  1. Fast-forward local '$MAIN_BRANCH' by $MAIN_BEHIND_UPSTREAM commit(s) to ${UPSTREAM_SHA:0:12}."
  else
    echo "  1. Local '$MAIN_BRANCH' is already up to date with upstream/$MAIN_BRANCH."
  fi
  if (( ORIGIN_MAIN_BEHIND > 0 )); then
    echo "  2. Push '$MAIN_BRANCH' to 'origin/$MAIN_BRANCH'."
  else
    echo "  2. 'origin/$MAIN_BRANCH' is already up to date with upstream/$MAIN_BRANCH."
  fi
  if (( DEV_BEHIND_UPSTREAM > 0 )); then
    echo "  3. Switch to '$DEV_BRANCH' and merge '$MAIN_BRANCH' ($DEV_BEHIND_UPSTREAM new commit(s)):"
    git log --oneline "$LOCAL_DEV_SHA..$UPSTREAM_SHA" | sed 's/^/       /'
    echo "  4. Stop without pushing '$DEV_BRANCH' so regression tests can be run first."
  else
    echo "  3. '$DEV_BRANCH' already contains all commits from upstream/$MAIN_BRANCH."
  fi
  exit 0
fi

# 6. Fast-forward local main to upstream/main
if (( MAIN_BEHIND_UPSTREAM > 0 )); then
  echo ""
  echo "[sync-upstream] Fast-forwarding local '$MAIN_BRANCH' to upstream/$MAIN_BRANCH..."
  git checkout "$MAIN_BRANCH"
  git merge --ff-only "refs/remotes/upstream/$MAIN_BRANCH"
else
  echo ""
  echo "[sync-upstream] Local '$MAIN_BRANCH' is already at upstream/$MAIN_BRANCH."
fi

# 7. Push updated main to origin/main (only when needed)
if (( ORIGIN_MAIN_BEHIND > 0 )); then
  echo "[sync-upstream] Pushing '$MAIN_BRANCH' to origin/$MAIN_BRANCH..."
  if ! git push origin "$MAIN_BRANCH"; then
    git checkout "$DEV_BRANCH" >/dev/null 2>&1 || true
    echo "ERROR: Failed to push '$MAIN_BRANCH' to origin. Check GitHub auth/permissions and retry." >&2
    exit 1
  fi
else
  echo "[sync-upstream] 'origin/$MAIN_BRANCH' is already at upstream/$MAIN_BRANCH; skipping push."
fi

# 8. Switch to linux-port and merge latest main
if [[ "$(git symbolic-ref --quiet --short HEAD || true)" != "$DEV_BRANCH" ]]; then
  git checkout "$DEV_BRANCH"
fi

if (( DEV_BEHIND_UPSTREAM == 0 )); then
  echo "[sync-upstream] '$DEV_BRANCH' is already up to date with '$MAIN_BRANCH'. Nothing to merge."
  exit 0
fi

echo "[sync-upstream] Merging '$MAIN_BRANCH' into '$DEV_BRANCH'..."
if ! git merge --no-edit "$MAIN_BRANCH"; then
  echo "" >&2
  echo "==================================================================" >&2
  echo "MERGE CONFLICT: Manual conflict resolution is required on '$DEV_BRANCH'." >&2
  echo "Next steps:" >&2
  echo "  1. Inspect conflicted files:  git status" >&2
  echo "  2. Resolve conflicts carefully (preserve Linux adaptations & upstream logic)." >&2
  echo "  3. Stage resolved files:      git add <files>" >&2
  echo "  4. Complete the merge:        git commit" >&2
  echo "  5. Run regression tests, then push:  git push origin $DEV_BRANCH" >&2
  echo "  (Or abort safely without changes:    git merge --abort)" >&2
  echo "==================================================================" >&2
  exit 1
fi

echo ""
echo "[sync-upstream] Merge complete on '$DEV_BRANCH' (NOT pushed automatically)."
echo "Next steps:"
echo "  1. Check new upstream files for Windows-only APIs (python.exe, creationflags, psutil)."
echo "  2. Run regression tests (see docs/git-workflow.md)."
echo "  3. Push once verified:  git push origin $DEV_BRANCH"
