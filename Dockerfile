FROM python:3.11-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONPATH=/app/shared
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY shared ./shared
COPY services ./services
COPY admin ./admin
COPY db ./db
COPY scripts ./scripts
EXPOSE 8080 8081 8082 8083
# one image, service chosen at runtime: gateway | control | worker | agent
CMD ["python3", "-m", "uvicorn", "services.gateway.main:app", "--host", "0.0.0.0", "--port", "8080"]
