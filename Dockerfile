# One production image: web, tick, Slack Socket Mode listener, and delivery worker.
# The test target includes development dependencies; the final image does not.

FROM python:3.13-slim AS build
COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY app/pyproject.toml app/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY app/ ./
RUN DJANGO_SECRET_KEY=build .venv/bin/python manage.py collectstatic --noinput

FROM build AS test
RUN uv sync --frozen --no-install-project \
    && useradd --system --uid 1000 app \
    && chown -R app /app
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
USER app
CMD ["python", "-m", "pytest", "-q"]

FROM python:3.13-slim AS runtime
RUN useradd --system --uid 1000 app
WORKDIR /app
COPY --from=build --chown=app /app /app
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
USER app
EXPOSE 8000
# Only web migrates. Bot workers wait for the migrations required by their image.
# A failed migration prevents this container from accepting traffic.
CMD ["sh", "-c", "python manage.py migrate --noinput && exec gunicorn assassins.wsgi --bind 0.0.0.0:8000 --workers 2 --access-logfile -"]
