# Pluto live captioner: listens to a live channel, writes who-said-what cues.
FROM python:3.11-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY captioner.py .
ENV MODEL_DIR=/models PORT=8765
VOLUME /models
EXPOSE 8765
CMD ["python", "captioner.py"]
