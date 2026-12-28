FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    OMP_NUM_THREADS=2 \
    ORT_LOGGING_LEVEL=3 \
    HOST=0.0.0.0

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

# Bake 5-speaker Vietnamese Piper v3 VITS+BigVGAN ONNX model directly into image for 0ms cold-start!
RUN mkdir -p /app/models \
    && curl -fsSL "https://huggingface.co/CakeByVPBank/piper-pgl-v4-vi_VN-version39_epoch39/resolve/main/vi_VN-csa-voice-piper-v3-medium.onnx.json" \
       -o /app/models/vi_VN-piper-v3.onnx.json \
    && curl -fsSL "https://huggingface.co/CakeByVPBank/piper-pgl-v4-vi_VN-version39_epoch39/resolve/main/vi_VN-csa-voice-piper-v3-medium.onnx" \
       -o /app/models/vi_VN-piper-v3.onnx

COPY app ./app
COPY main.py .

RUN mkdir -p /app/cache/subs /app/cache/tts /app/cache/audio /app/cache/demo /app/cache/jobs

EXPOSE 10000

CMD ["sh", "-c", "uvicorn app.stremio_addon:app --host 0.0.0.0 --port ${PORT:-10000} --timeout-keep-alive 35"]
