FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg curl ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir yt-dlp
WORKDIR /app
COPY app.py ./
COPY static ./static
ENV PORT=8080 MAX_MB=200 MAX_DURATION=1800
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s CMD curl -f http://127.0.0.1:${PORT}/health || exit 1
CMD ["python3","app.py"]
