#!/usr/bin/env bash
set -euo pipefail
# local postgres + redis (ephemeral), then migrate + seed, then supervisord
export PGDATA=/var/lib/postgresql/data
if [ ! -d "$PGDATA/base" ]; then
  mkdir -p "$PGDATA" && chown -R postgres:postgres "$PGDATA"
  su postgres -c "initdb -D $PGDATA -A trust" >/dev/null
fi
su postgres -c "pg_ctl -D $PGDATA -o '-c listen_addresses=127.0.0.1' -l /var/log/tomato/pg.log start" >/dev/null
redis-server --daemonize yes --save '' --appendonly no --port 6379
sleep 3
su postgres -c "psql -c \"CREATE ROLE tomato LOGIN PASSWORD 'tomato' SUPERUSER\"" 2>/dev/null || true
su postgres -c "createdb -O tomato tomato" 2>/dev/null || true
export DATABASE_URL=${DATABASE_URL:-postgresql://tomato:tomato@127.0.0.1:5432/tomato}
export REDIS_URL=${REDIS_URL:-redis://127.0.0.1:6379/0}
# schema is owned by Alembic (never raw SQL): fresh and upgraded databases follow the same path
alembic upgrade head
python3 scripts/seed.py || true
exec supervisord -c /etc/supervisor/conf.d/tomato.conf
