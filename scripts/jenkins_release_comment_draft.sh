#!/usr/bin/env bash
# Jenkins build step for release_comment_draft.py (manual trigger).
#
# Jenkins parameters:
#   JIRA_ID             String   task key (LINUX-123) or release key (DEVOPS-456)
#   POST_MODE           Choice   none | all | comments | signoff     (none = preview only)
#   SEPARATE_REPORTERS  String   optional, comma-separated names to post as their own comment(s)
#   ONLY_GIVEN          Boolean  use only JIRA_ID, not every task linked to the release
#
# Secrets (outside Git): $JIRA_SYNC_SECRETS_DIR/.env   (default /opt/jira-sheet-sync-secrets)
# Archive release_comment_preview.html as a build artifact to view the preview.

set -euo pipefail

WORKSPACE="${WORKSPACE:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
SECRETS_DIR="${JIRA_SYNC_SECRETS_DIR:-/opt/jira-sheet-sync-secrets}"
cd "$WORKSPACE"

JIRA_ID="${JIRA_ID:-}"
if [[ -z "$JIRA_ID" ]]; then
  echo "Missing Jenkins parameter JIRA_ID." >&2
  exit 1
fi
if [[ ! -f "$SECRETS_DIR/.env" ]]; then
  echo "Missing $SECRETS_DIR/.env — see JENKINS.md" >&2
  exit 1
fi
cp "$SECRETS_DIR/.env" "$WORKSPACE/.env"

if [[ ! -d "$WORKSPACE/.vendor/requests" ]]; then
  echo "Installing Python dependencies into .vendor ..."
  python3 -m pip install --target "$WORKSPACE/.vendor" -r "$WORKSPACE/requirements.txt"
fi

ARGS=()
case "${POST_MODE:-none}" in
  all|comments|signoff) ARGS+=(--post "${POST_MODE}") ;;
  none|"") ;;
  *) echo "Invalid POST_MODE '${POST_MODE}'" >&2; exit 1 ;;
esac
if [[ "${ONLY_GIVEN:-false}" == "true" ]]; then
  ARGS+=(--only-given)
fi
IFS=',' read -ra REPORTERS <<< "${SEPARATE_REPORTERS:-}"
for r in "${REPORTERS[@]}"; do
  r="$(echo "$r" | xargs)"
  [[ -n "$r" ]] && ARGS+=(--separate-reporter "$r")
done

chmod +x "$WORKSPACE/scripts/run_release_comment_draft.sh"
# key first, then flags (--post takes an optional value)
bash "$WORKSPACE/scripts/run_release_comment_draft.sh" "$JIRA_ID" "${ARGS[@]}"
