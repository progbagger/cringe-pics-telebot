#!/usr/bin/env bash
set -euo pipefail
umask 077

port=${DEPLOY_PORT:-22}
if ! [[ ${DEPLOY_SHA:-} =~ ^[0-9a-f]{40}$ && ${DEPLOY_HOST:-} =~ ^[A-Za-z0-9][A-Za-z0-9.:-]*$ &&
       ${DEPLOY_USER:-} == deploy-cringe-pics && $port =~ ^[1-9][0-9]{0,4}$ && $port -le 65535 &&
       -n ${DEPLOY_SSH_KEY:-} && -n ${DEPLOY_SSH_KNOWN_HOSTS:-} ]]; then
    echo 'Check the deployment SHA and the Deploy environment secrets.' >&2
    exit 1
fi

directory=$(mktemp -d)
trap 'rm -f -- "$directory/key" "$directory/known_hosts"; rmdir -- "$directory"' EXIT
printf '%s\n' "$DEPLOY_SSH_KEY" > "$directory/key"
printf '%s\n' "$DEPLOY_SSH_KNOWN_HOSTS" > "$directory/known_hosts"
unset DEPLOY_SSH_KEY DEPLOY_SSH_KNOWN_HOSTS

ssh -F /dev/null -T -o BatchMode=yes -o StrictHostKeyChecking=yes -o IdentitiesOnly=yes \
    -o "UserKnownHostsFile=$directory/known_hosts" -o GlobalKnownHostsFile=/dev/null \
    -o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=3 \
    -i "$directory/key" -p "$port" "$DEPLOY_USER@$DEPLOY_HOST" deploy "$DEPLOY_SHA" </dev/null
