#!/bin/bash
# Restore the wiki database on first start, if a dump is present.
set -euo pipefail
if [ -f /seed/bookstack.sql.gz ]; then
  echo "restoring bookstack"
  gunzip -c /seed/bookstack.sql.gz | mariadb -uroot -p"$MARIADB_ROOT_PASSWORD" "$MARIADB_DATABASE"
fi
