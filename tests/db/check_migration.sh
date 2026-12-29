#!/bin/bash
set -e

cd tests/db

# Run the pre-migration step with a released mlflow from PyPI in an isolated environment, pinning
# its dependencies to the locked versions. The bound keeps out releases newer than this fork, whose
# database revisions it cannot upgrade from; raise it after syncing with upstream.
locked=$(mktemp)
uv export --quiet --locked --no-default-groups --extra db --group db-test \
  --no-emit-workspace --no-hashes --output-file "$locked" > /dev/null
uv run --quiet --isolated --no-project --with 'mlflow<3.19' --with-requirements "$locked" \
  python check_migration.py pre-migration
# Run the post-migration step with mlflow from the repository
uv run --no-sync mlflow db upgrade $MLFLOW_TRACKING_URI
uv run --no-sync python check_migration.py post-migration
