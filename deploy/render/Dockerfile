# Deploy image for hosts that build from a Git repo with a Dockerfile and run the
# container as a single web service (Render, Fly, Koyeb, Cloud Run, ...).
#
# Four FastAPI services + edge router, with Postgres (pgvector) and Redis inside the
# container on ephemeral storage. Set DATABASE_URL / REDIS_URL to managed services for
# durability; set GEMINI_API_KEY / GROQ_API_KEY / OPENAI_API_KEY for real providers.
FROM python:3.11-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/packages/shared \
    PORT=8080 \
    PGDATA=/data/pg \
    HOME=/home/tomato \
    TOMATO_EVAL_HOOKS=1

# pgvector comes from the PGDG repo over HTTPS (Debian's own repo has no pgvector package).
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl gnupg \
 && curl -fsSL https://www.postgresql.org/media/keys/ACCC4CF8.asc | gpg --dearmor -o /usr/share/keyrings/pgdg.gpg \
 && echo "deb [signed-by=/usr/share/keyrings/pgdg.gpg] https://apt.postgresql.org/pub/repos/apt bookworm-pgdg main" > /etc/apt/sources.list.d/pgdg.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends \
      postgresql-15 postgresql-client-15 postgresql-15-pgvector redis-server supervisor \
 && rm -rf /var/lib/apt/lists/* \
 && useradd -m -u 1000 tomato

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY packages/shared ./packages/shared
COPY services ./services
COPY apps/docs ./apps/docs
COPY infrastructure/postgres ./infrastructure/postgres
COPY infrastructure/cloudrun ./infrastructure/cloudrun
COPY scripts ./scripts
COPY alembic.ini ./

COPY deploy/render/supervisord.conf /etc/supervisor/conf.d/tomato.conf
COPY deploy/render/supervisord-lite.conf /etc/supervisor/conf.d/tomato-lite.conf
COPY deploy/render/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh \
 && mkdir -p /data/pg /data/redis /var/log/tomato /app/logs \
 && chown -R tomato:tomato /data /var/log/tomato /app

USER tomato
EXPOSE 8080
CMD ["/entrypoint.sh"]
