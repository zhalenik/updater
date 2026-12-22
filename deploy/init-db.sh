#!/bin/sh
set -eu
# Called only by the postgres image on first initialization of an empty data directory.
export UPDATER_DB_SECRET="$(cat /run/updater/app_password)"
psql -v ON_ERROR_STOP=1 --username postgres --dbname updater <<'SQL'
\getenv app_password UPDATER_DB_SECRET
CREATE ROLE updater LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD :'app_password';
REVOKE ALL ON DATABASE updater FROM PUBLIC;
ALTER DATABASE updater OWNER TO updater;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE,CREATE ON SCHEMA public TO updater;
SQL
unset UPDATER_DB_SECRET
