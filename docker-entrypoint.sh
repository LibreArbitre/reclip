#!/bin/sh
set -e

# One worker only: jobs live in the memory of the process. Threads serve the
# status polls while /api/info waits for yt-dlp.
set -- gunicorn -b "${HOST:-0.0.0.0}:${PORT:-8899}" -w 1 --threads 8 \
    --timeout 600 --access-logfile - app:app

if [ "$(id -u)" = "0" ]; then
    # A volume created by an older image belongs to root: hand it over,
    # then drop root for good.
    chown -R reclip:reclip /app/downloads
    export HOME=/home/reclip
    exec setpriv --reuid=reclip --regid=reclip --init-groups "$@"
fi

exec "$@"
