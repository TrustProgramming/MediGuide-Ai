FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

COPY python_backend/requirements.txt /app/python_backend/requirements.txt
RUN pip install --no-cache-dir -r /app/python_backend/requirements.txt \
    && python -m playwright install --with-deps chromium

COPY . /app

EXPOSE 10000

CMD ["sh", "-c", "python -c \"from alembic.config import Config; from alembic import command; config = Config(); config.set_main_option('script_location', 'python_backend/migrations'); command.upgrade(config, 'head')\" && uvicorn python_backend.app.main:app --host 0.0.0.0 --port ${PORT:-10000}"]
