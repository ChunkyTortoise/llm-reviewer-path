#!/usr/bin/env bash
# Put a Neon branch's direct connection string in $GITHUB_ENV under the name given as $1.
# create-branch-action also returns it, but unmasked, and Actions prints step env values.
set -euo pipefail
uri=$(curl -sSf -G -H "Authorization: Bearer ${NEON_API_KEY}" \
  --data-urlencode "branch_id=${BRANCH_ID}" \
  --data-urlencode "database_name=neondb" \
  --data-urlencode "role_name=neondb_owner" \
  --data-urlencode "pooled=false" \
  "https://console.neon.tech/api/v2/projects/${PROJECT_ID}/connection_uri" | jq -er .uri)
password=${uri#*://*:}
password=${password%%@*}
echo "::add-mask::${uri}"
echo "::add-mask::${password}"
echo "$1=${uri}" >> "$GITHUB_ENV"
