FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=UTC

WORKDIR /app

COPY VANTEX_requirements.txt ./VANTEX_requirements.txt
RUN python -m pip install --no-cache-dir -r VANTEX_requirements.txt

COPY VANTEX_main.py ./VANTEX_main.py

EXPOSE 8000

CMD ["sh", "-c", "uvicorn VANTEX_main:app --host 0.0.0.0 --port ${PORT:-8000}"]
