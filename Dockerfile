FROM python:3.11-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONPATH=/app/packages/shared
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY packages/shared ./packages/shared
COPY services ./services
COPY apps/docs ./apps/docs
COPY infrastructure/postgres ./infrastructure/postgres
COPY scripts ./scripts
COPY alembic.ini ./alembic.ini
EXPOSE 8080 8081 8082 8083
# one image, service chosen at runtime: gateway | control | worker | agent
CMD ["python3", "-m", "uvicorn", "services.gateway.main:app", "--host", "0.0.0.0", "--port", "8080"]
