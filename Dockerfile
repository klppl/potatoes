FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV DATA_ROOT=/data

WORKDIR /app

RUN pip install --no-cache-dir flask

COPY app.py .
COPY templates templates

RUN mkdir -p /data

EXPOSE 5000

CMD ["python", "app.py"]