# One image, two roles: web (default CMD: migrate, then gunicorn) and tick (overrides the command).

FROM python:3.13-slim AS build
COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY app/pyproject.toml app/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY app/ ./
RUN DJANGO_SECRET_KEY=build .venv/bin/python manage.py collectstatic --noinput

FROM python:3.13-slim
RUN useradd --system --uid 1000 app
WORKDIR /app
COPY --from=build --chown=app /app /app
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
USER app
EXPOSE 8000
# Migrations run on every web start, before gunicorn takes traffic. If they fail, the
# container exits, the health check never passes, and ECS keeps the old version running.
CMD ["sh", "-c", "python manage.py migrate --noinput && exec gunicorn assassins.wsgi --bind 0.0.0.0:8000 --workers 2 --access-logfile -"]
