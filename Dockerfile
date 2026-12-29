FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates gcc libc6-dev libffi-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY main.py .

RUN mkdir -p /app/cache/subs /app/cache/tts /app/cache/audio /app/cache/demo /app/cache/jobs /app/cache/hls

EXPOSE 10000

CMD ["sh", "-c", "uvicorn app.stremio_addon:app --host 0.0.0.0 --port ${PORT:-10000} --timeout-keep-alive 35"]
