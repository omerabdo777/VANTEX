FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 TZ=UTC \
    AUTO_SCAN_GLOBAL_CONCURRENCY=4 AUTO_SCAN_PER_EXCHANGE_CONCURRENCY=1
WORKDIR /app
RUN python -m pip install --no-cache-dir \
    'aiogram>=3.7,<4' 'ccxt>=4.4,<5' 'fastapi>=0.115,<1' \
    'httpx>=0.27,<1' 'aiohttp>=3.9,<4' 'uvicorn[standard]>=0.30,<1' 'tzdata>=2024.1'
COPY main.py ./main.py
EXPOSE 8000
CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000}"]
