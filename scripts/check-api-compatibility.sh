#!/usr/bin/env bash
# Compare the working tree with the latest release reachable from the base commit.
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"
release=$(git describe --tags --first-parent --abbrev=0 --match 'v[0-9]*' --exclude '*-*' "${1:-HEAD}")
echo "Checking API compatibility with $release"

# Build each schema with its own locked osrlib. The website adapts schemas for
# Docs MD, so compare the server exports before those changes.
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir "$work/release"
git archive "$release" | tar -x -C "$work/release"
(
    cd "$work/release"
    unset VIRTUAL_ENV UV_PROJECT_ENVIRONMENT
    uv run --locked --no-dev python -m bxapi.openapi
) > "$work/base.json"
uv run --locked python -m bxapi.openapi > "$work/current.json"

# An upgrade of osrlib can add values to the models in responses, which oasdiff reports as breaks. The file for the
# latest release lists the ones the next release accepts. A new release leaves the file unused.
accepted=".github/accepted-api-changes/$release.txt"
[[ -f "$accepted" ]] || accepted=/dev/null

# Client generators use operationId as a method name. Treat a rename as a break.
go run github.com/oasdiff/oasdiff@v1.45.0 breaking "$work/base.json" "$work/current.json" \
    --allow-external-refs=false --severity-levels .github/oasdiff-levels.txt --err-ignore "$accepted" --fail-on ERR
