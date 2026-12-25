#!/usr/bin/env bash
# Entrypoint for a single-container deploy on a small (512 MB) free instance:
# local Postgres + Redis on ephemeral storage, Alembic migrations, demo seed, supervisord.
set -euo pipefail

export PGDATA="${PGDATA:-/data/pg}"
export PGBIN="${PGBIN:-/usr/lib/postgresql/15/bin}"
mkdir -p "$PGDATA" /data/redis /var/log/tomato /tmp

# 1. Postgres, tuned down so the whole stack fits in ~512 MB
if [ ! -d "$PGDATA/base" ]; then
  "$PGBIN/initdb" -D "$PGDATA" -A trust --username=tomato >/dev/null
fi
"$PGBIN/pg_ctl" -D "$PGDATA" \
  -o "-c listen_addresses=127.0.0.1 -p 5432 -k /tmp -c shared_buffers=32MB -c max_connections=20 -c work_mem=2MB -c maintenance_work_mem=16MB -c fsync=off -c synchronous_commit=off -c full_page_writes=off" \
  -l /var/log/tomato/pg.log -w start

# 1b. the app database (initdb only creates the superuser role)
"$PGBIN/createdb" -h 127.0.0.1 -p 5432 -U tomato tomato 2>/dev/null || true

# 2. Redis, capped
redis-server --daemonize yes --save '' --appendonly no --port 6379 --dir /data/redis \
  --maxmemory 32mb --maxmemory-policy allkeys-lru
sleep 2

export DATABASE_URL="${DATABASE_URL:-postgresql://tomato@127.0.0.1:5432/tomato}"
export REDIS_URL="${REDIS_URL:-redis://127.0.0.1:6379/0}"
export TOMATO_ENCRYPTION_KEY="${TOMATO_ENCRYPTION_KEY:-$(python3 -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')}"
export PORT="${PORT:-8080}"

# 3. Schema is owned by Alembic, then the demo seed
alembic upgrade head
python3 scripts/seed.py || true

# 4. Services + the public edge router on $PORT
CONF=/etc/supervisor/conf.d/tomato.conf
if [ "${TOMATO_LITE:-0}" = "1" ]; then
  CONF=/etc/supervisor/conf.d/tomato-lite.conf
fi
exec supervisord -c "$CONF"
