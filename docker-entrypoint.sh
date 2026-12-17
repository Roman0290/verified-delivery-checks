#!/bin/sh
# Start the front door. The harness repo inside the image is not a git checkout, so the ledger names
# product commits only (each product has its own repository under SIMHOURS_WORKDIR).
set -e
: "${SIMHOURS_WORKDIR:=/tmp/work}"
export HARNESS_WORKDIR="$SIMHOURS_WORKDIR"
mkdir -p "$SIMHOURS_WORKDIR"
git config --global init.defaultBranch main
git config --global --add safe.directory '*'
if [ -z "$SIMHOURS_SIGNING_SECRET" ] && [ -z "$SIMHOURS_SECRET" ]; then
  echo "WARNING: no SIMHOURS_SIGNING_SECRET: accepting unsigned calls (sandbox network only)" >&2
  export ALLOW_UNSIGNED=1
fi
exec python -m harness.server
