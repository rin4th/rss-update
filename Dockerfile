# syntax=docker/dockerfile:1.6

FROM python:3.11-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build

COPY requirements.txt .
RUN pip install --prefix=/install --no-cache-dir -r requirements.txt


FROM python:3.11-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/usr/local/bin:$PATH

RUN groupadd --system app && useradd --system --gid app --home /app app

WORKDIR /app

COPY --from=builder /install /usr/local

COPY database.py rss_monitor.py telegram_source.py telegram_user.py digest.py curator.py taxonomy.py telegram_bot.py main.py login.py ./

RUN mkdir -p /app/data && chown -R app:app /app

USER app

VOLUME ["/app/data"]

CMD ["python", "main.py"]
