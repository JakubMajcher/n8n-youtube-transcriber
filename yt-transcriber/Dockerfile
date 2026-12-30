FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir "yt-dlp[default,deno]"

WORKDIR /app
COPY app.py /app/app.py

EXPOSE 8790
CMD ["python", "/app/app.py"]
