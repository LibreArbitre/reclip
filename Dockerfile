FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg curl unzip && \
    rm -rf /var/lib/apt/lists/*

# Install Deno (yt-dlp needs it for YouTube JS challenges)
RUN curl -fsSL https://deno.land/install.sh | sh && \
    mv /root/.deno/bin/deno /usr/local/bin/deno

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt gunicorn

# Install latest yt-dlp from GitHub (PyPI is often outdated)
RUN pip install --no-cache-dir --upgrade https://github.com/yt-dlp/yt-dlp/archive/master.tar.gz

COPY . .

# The app runs as an unprivileged user (the entrypoint drops root)
RUN useradd -m -u 1000 reclip && \
    mkdir -p /app/downloads && \
    chown -R reclip:reclip /app/downloads

EXPOSE 8899
ENV HOST=0.0.0.0 \
    PORT=8899

ENTRYPOINT ["sh", "/app/docker-entrypoint.sh"]
