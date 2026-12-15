#!/bin/sh
# Run by the postgres image once, on an empty data volume. The gateway signs in as this role, which
# owns nothing: the schema's owner, `proxy`, migrates and grants it what it needs.
psql -v ON_ERROR_STOP=1 -v password="$GATEWAY_PASSWORD" \
  --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
CREATE ROLE gateway LOGIN PASSWORD :'password';
SQL
