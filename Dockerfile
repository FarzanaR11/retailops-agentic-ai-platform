FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000 \
    PAYMENTS_INTERNAL_PORT=9000 \
    PAYMENTS_BASE_URL=http://127.0.0.1:9000 \
    BONUS_STORAGE_ROOT=/app/bonus_data

COPY requirements-prod.txt ./
RUN pip install --no-cache-dir -r requirements-prod.txt

COPY . .
RUN mkdir -p /app/bonus_data

EXPOSE 8000
CMD ["python", "scripts/supervise.py"]
