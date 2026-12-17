FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV DATA_ROOT=/data
# Unraid's convention: run as nobody:users and create files the way its shares expect
ENV PUID=99 PGID=100 UMASK=000

WORKDIR /app

RUN pip install --no-cache-dir flask gunicorn

COPY app.py db.py settings.py worker.py run.py check_delete_isolation.py ./
COPY templates templates
COPY static static

RUN mkdir -p /data

EXPOSE 5000

ENV POTATO_DB=/config/potato.db
RUN mkdir -p /config && python check_delete_isolation.py

CMD ["python", "run.py"]