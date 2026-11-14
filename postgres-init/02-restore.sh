#!/bin/sh
# Restore Foo Corp's data on first start, if dumps are present.
set -e
for pair in mattermost:mmuser gitea:gitea redmine:redmine; do
  db=${pair%%:*}; owner=${pair#*:}; file=/seed/$db.sql.gz
  if [ -f "$file" ]; then
    echo "restoring $db"
    gunzip -c "$file" | psql -q -v ON_ERROR_STOP=1 -U "$owner" -d "$db" >/dev/null
  fi
done
