FROM python:3.14-slim@sha256:38252129834048ebaf378a26f982717f92dc6328708291e8638eb3d9c5940e58 AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/venv/bin:$PATH"

RUN useradd --create-home --uid 1000 app

WORKDIR /app


# Installs what the app needs to run into /venv, the one directory the final stage takes.
FROM base AS builder

RUN python -m venv /venv

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt


# Local development and tests (compose.override.yaml): the tools on top, and the whole repo.
FROM builder AS dev

COPY requirements-dev.txt .
RUN pip install --no-cache-dir -r requirements-dev.txt

COPY . .

# Swagger UI's files into /static, not ReDoc's, with placeholder settings (docs/adr/0019).
RUN DJANGO_SECRET_KEY=collectstatic POSTGRES_DB=collectstatic POSTGRES_USER=collectstatic \
    POSTGRES_PASSWORD=collectstatic POSTGRES_HOST=collectstatic CELERY_BROKER_URL=collectstatic \
    PULSE_WEBHOOK_URL=collectstatic PULSE_WEBHOOK_SECRET=collectstatic PULSE_JWT_SECRET=collectstatic \
    PULSE_SECRETS_KEY=collectstatic \
    python manage.py collectstatic --no-input --ignore '*.html' \
        --ignore 'drf_spectacular_sidecar/redoc/*'

USER app

EXPOSE 8000


# What is published. The last stage, so a plain `docker build .` produces it.
FROM base AS runtime

COPY --from=builder /venv /venv

COPY manage.py gunicorn.conf.py ./
COPY accounts/ accounts/
COPY apikeys/ apikeys/
COPY audit/ audit/
COPY config/ config/
COPY core/ core/
COPY monitors/ monitors/
COPY notifications/ notifications/
COPY orgs/ orgs/
COPY teams/ teams/

# Swagger UI's files into /static, not ReDoc's, with placeholder settings (docs/adr/0019).
RUN DJANGO_SECRET_KEY=collectstatic POSTGRES_DB=collectstatic POSTGRES_USER=collectstatic \
    POSTGRES_PASSWORD=collectstatic POSTGRES_HOST=collectstatic CELERY_BROKER_URL=collectstatic \
    PULSE_WEBHOOK_URL=collectstatic PULSE_WEBHOOK_SECRET=collectstatic PULSE_JWT_SECRET=collectstatic \
    PULSE_SECRETS_KEY=collectstatic \
    python manage.py collectstatic --no-input --ignore '*.html' \
        --ignore 'drf_spectacular_sidecar/redoc/*'

USER app

EXPOSE 8000

CMD ["gunicorn", "config.wsgi:application"]
