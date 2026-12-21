#!/usr/bin/env bash
# Build a sign-off comment for a Release-type ticket from your "verified on FT" task comments.
#
# Usage:
#   ./scripts/run_release_comment_draft.sh LINUX-123            # preview only
#   ./scripts/run_release_comment_draft.sh LINUX-123 --post     # post verification comment(s) + separate sign-off
#   ./scripts/run_release_comment_draft.sh LINUX-123 --post comments  # verification only
#   ./scripts/run_release_comment_draft.sh LINUX-123 --post signoff   # sign-off only
#   ./scripts/run_release_comment_draft.sh DEVOPS-456 --post    # start from the release key
#   ./scripts/run_release_comment_draft.sh LINUX-123 --separate-reporter "Rupesh" --separate-reporter "Amit" --post comments
#   ./scripts/run_release_comment_draft.sh LINUX-123 --separate-reporter "Rupesh" --separate-reporter "Amit" --post signoff
#   ./scripts/run_release_comment_draft.sh LINUX-123 --separate-reporter "Rupesh"
#   ./scripts/run_release_comment_draft.sh LINUX-123 --separate-reporter "Rupesh" --post
#
# Jenkins (String parameter JIRA_ID, boolean POST_COMMENT):
#   bash "$WORKSPACE/scripts/run_release_comment_draft.sh" "${JIRA_ID}" ${POST_COMMENT:+--post}

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$SCRIPT_DIR"

if [[ -z "${1:-}" ]]; then
  echo "Usage: $0 JIRA-KEY [--post [all|comments|signoff]] [--only-given] [--separate-reporter NAME]" >&2
  exit 1
fi

if [[ ! -d "$SCRIPT_DIR/.vendor/requests" ]]; then
  echo "Missing dependencies. Run once:" >&2
  echo "  python3 -m pip install --target $SCRIPT_DIR/.vendor -r $SCRIPT_DIR/requirements.txt" >&2
  exit 1
fi
export PYTHONPATH="$SCRIPT_DIR/.vendor${PYTHONPATH:+:$PYTHONPATH}"

exec python3 release_comment_draft.py "$@"
