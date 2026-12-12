import os
import re
import sys
import time
import uuid
import glob
import json
import subprocess
import tempfile
import threading
from urllib.parse import urlparse
from flask import Flask, request, jsonify, send_file, render_template

# Force stdout/stderr flush for Docker logging
sys.stdout.reconfigure(line_buffering=True)
sys.stderr.reconfigure(line_buffering=True)

app = Flask(__name__)
DOWNLOAD_DIR = os.path.join(os.path.dirname(__file__), "downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

jobs = {}
jobs_lock = threading.Lock()


def _env_int(name, default, minimum=1):
    try:
        return max(minimum, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


# Downloads running at the same time; the others wait for a free slot
MAX_CONCURRENT = _env_int("RECLIP_MAX_CONCURRENT", 3)
# Jobs accepted but not finished (running + waiting); beyond that: HTTP 429
MAX_PENDING = _env_int("RECLIP_MAX_PENDING", 20)
# Files and finished jobs are deleted after this many hours
RETENTION_SECONDS = _env_int("RECLIP_RETENTION_HOURS", 3) * 3600
CLEANUP_INTERVAL = 600

download_slots = threading.BoundedSemaphore(MAX_CONCURRENT)

FORMAT_ID_RE = re.compile(r"[A-Za-z0-9_.=-]{1,80}")

AUDIO_FORMATS = ["mp3", "aac", "opus", "flac", "wav", "m4a"]


def _clean_url(raw):
    """Return the URL if it is a plain http(s) URL, else None.

    The URL ends up on the yt-dlp command line: anything that is not an
    http(s) URL (in particular a value starting with "-") is rejected.
    """
    if not isinstance(raw, str):
        return None
    url = raw.strip()
    if not url or any(c.isspace() or ord(c) < 32 for c in url):
        return None
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return url


def _clean_format_id(raw):
    """Return the format id if it looks like a yt-dlp format id, else None."""
    if isinstance(raw, int) and not isinstance(raw, bool):
        raw = str(raw)
    if isinstance(raw, str) and FORMAT_ID_RE.fullmatch(raw):
        return raw
    return None


def parse_ytdlp_json(stdout):
    """Parse yt-dlp ``-j`` output: one JSON object per line.

    Some extractors emit several videos even with ``--no-playlist``; a plain
    ``json.loads`` then fails with "Extra data". Return the first object.
    """
    for line in stdout.splitlines():
        line = line.strip()
        if line:
            return json.loads(line)
    raise ValueError("yt-dlp returned no data")


def _remove_quietly(path):
    try:
        os.remove(path)
    except OSError:
        pass


def cleanup_expired(now=None):
    """Drop finished jobs and downloaded files older than the retention."""
    now = now or time.time()
    limit = now - RETENTION_SECONDS
    with jobs_lock:
        expired = [
            (job_id, job) for job_id, job in jobs.items()
            if job["status"] != "downloading" and job.get("finished", now) < limit
        ]
        for job_id, _ in expired:
            del jobs[job_id]
        known = {job.get("file") for job in jobs.values()}
        active = tuple(
            job_id + "." for job_id, job in jobs.items() if job["status"] == "downloading"
        )
    for _, job in expired:
        if job.get("file"):
            _remove_quietly(job["file"])
    # Files left by a previous run of the app, or by a failed download
    for path in glob.glob(os.path.join(DOWNLOAD_DIR, "*")):
        if path in known or (active and os.path.basename(path).startswith(active)):
            continue
        try:
            if os.path.isfile(path) and os.path.getmtime(path) < limit:
                os.remove(path)
        except OSError:
            pass


def _cleanup_loop():
    while True:
        try:
            cleanup_expired()
        except Exception as e:  # never let the janitor thread die
            print(f"cleanup error: {e}", file=sys.stderr)
        time.sleep(CLEANUP_INTERVAL)


threading.Thread(target=_cleanup_loop, daemon=True, name="reclip-cleanup").start()


def _cookie_to_tmp(cookie_content):
    """Write cookie content to a temp file in Netscape format, return path. Caller must clean up."""
    if not cookie_content:
        return None

    # If JSON (EditThisCookie export), convert to Netscape format
    try:
        parsed = json.loads(cookie_content)
        if isinstance(parsed, list):
            lines = ["# Netscape HTTP Cookie File", ""]
            for c in parsed:
                domain = c.get("domain", "")
                flag = "TRUE" if domain.startswith(".") else "FALSE"
                path = c.get("path", "/")
                secure = "TRUE" if c.get("secure", False) else "FALSE"
                exp = c.get("expirationDate") or c.get("expiry") or 0
                expiry = str(int(float(exp))) if exp else "0"
                name = c.get("name", "")
                value = c.get("value", "")
                if domain and name:
                    http_only = "#HttpOnly_" if c.get("httpOnly", False) else ""
                    lines.append(f"{http_only}{domain}\t{flag}\t{path}\t{secure}\t{expiry}\t{name}\t{value}")
            cookie_content = "\n".join(lines)
    except (json.JSONDecodeError, ValueError, KeyError):
        pass  # Not JSON, assume already Netscape format

    fd, path = tempfile.mkstemp(suffix=".txt", prefix="reclip_cookies_")
    try:
        os.write(fd, cookie_content.encode("utf-8"))
        os.close(fd)
        return path
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        if os.path.exists(path):
            os.remove(path)
        return None


def _cleanup_cookie(path):
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


def run_download(job_id, url, format_choice, format_id, audio_format="mp3", audio_format_id=None, cookie_content=None):
    job = jobs[job_id]
    # Wait for a free slot: the job stays "downloading" for the client meanwhile
    with download_slots:
        try:
            _run_download(job, job_id, url, format_choice, format_id, audio_format, audio_format_id, cookie_content)
        except Exception as e:  # a job must never stay "downloading" forever
            job["status"] = "error"
            job["error"] = str(e)
        finally:
            job["finished"] = time.time()


def _run_download(job, job_id, url, format_choice, format_id, audio_format, audio_format_id, cookie_content):
    out_template = os.path.join(DOWNLOAD_DIR, f"{job_id}.%(ext)s")

    cmd = ["yt-dlp", "--no-playlist", "--remote-components", "ejs:npm", "-o", out_template]

    # Add cookies if provided
    cookie_path = None
    if cookie_content:
        cookie_path = _cookie_to_tmp(cookie_content)
        if cookie_path:
            cmd += ["--cookies", cookie_path]

    if format_choice == "audio":
        safe_audio_fmt = audio_format if audio_format in AUDIO_FORMATS else "mp3"
        cmd += ["-x", "--audio-format", safe_audio_fmt]
    elif format_id:
        # Use specific audio format ID if provided, otherwise fallback to bestaudio
        if audio_format_id:
            cmd += ["-f", f"{format_id}+{audio_format_id}/best", "--merge-output-format", "mp4"]
        else:
            cmd += ["-f", f"{format_id}+bestaudio/best", "--merge-output-format", "mp4"]
    else:
        cmd += ["-f", "bestvideo+bestaudio/best", "--merge-output-format", "mp4"]

    # "--" ends option parsing: the URL can never be read as a yt-dlp flag
    cmd += ["--", url]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            job["status"] = "error"
            job["error"] = result.stderr.strip().split("\n")[-1]
            return

        files = glob.glob(os.path.join(DOWNLOAD_DIR, f"{job_id}.*"))
        if not files:
            job["status"] = "error"
            job["error"] = "Download completed but no file was found"
            return

        if format_choice == "audio":
            safe_audio_fmt = audio_format if audio_format in AUDIO_FORMATS else "mp3"
            target = [f for f in files if f.endswith(f".{safe_audio_fmt}")]
            chosen = target[0] if target else files[0]
        else:
            target = [f for f in files if f.endswith(".mp4")]
            chosen = target[0] if target else files[0]

        for f in files:
            if f != chosen:
                _remove_quietly(f)

        job["file"] = chosen
        ext = os.path.splitext(chosen)[1]
        title = job.get("title", "").strip()
        if title:
            safe_title = "".join(c for c in title if c not in r'\/:*?"<>|').strip()[:100].strip()
            job["filename"] = f"{safe_title}{ext}" if safe_title else os.path.basename(chosen)
        else:
            job["filename"] = os.path.basename(chosen)
        job["status"] = "done"
    except subprocess.TimeoutExpired:
        job["status"] = "error"
        job["error"] = "Download timed out (5 min limit)"
    except Exception as e:
        job["status"] = "error"
        job["error"] = str(e)
    finally:
        # Session cookies must never outlive the yt-dlp call, even on timeout
        _cleanup_cookie(cookie_path)
        if job["status"] != "done":
            for f in glob.glob(os.path.join(DOWNLOAD_DIR, f"{job_id}.*")):
                _remove_quietly(f)


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/info", methods=["POST"])
def get_info():
    data = request.get_json(silent=True) or {}
    url = _clean_url(data.get("url"))
    if not url:
        return jsonify({"error": "Invalid or missing URL (http/https only)"}), 400

    cmd = ["yt-dlp", "--no-playlist", "--remote-components", "ejs:npm", "-j"]
    cookie_content = data.get("cookie")
    cookie_path = None
    if cookie_content:
        cookie_path = _cookie_to_tmp(cookie_content)
        if cookie_path:
            cmd += ["--cookies", cookie_path]
    # "--" ends option parsing: the URL can never be read as a yt-dlp flag
    cmd += ["--", url]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            return jsonify({"error": result.stderr.strip().split("\n")[-1]}), 400

        info = parse_ytdlp_json(result.stdout)

        # Build quality options — group by height+codec, keep best tbr per group
        best_by_key = {}
        for f in info.get("formats", []):
            height = f.get("height")
            vcodec = f.get("vcodec", "none")
            if height and vcodec != "none":
                codec_label = vcodec.split(".")[0]
                key = (height, codec_label)
                tbr = f.get("tbr") or 0
                if key not in best_by_key or tbr > (best_by_key[key].get("tbr") or 0):
                    best_by_key[key] = f

        formats = []
        for (height, codec_label), f in sorted(best_by_key.items(), key=lambda x: (-x[0][0], x[0][1])):
            formats.append({
                "id": f["format_id"],
                "label": f"{height}p",
                "height": height,
                "codec": codec_label,
            })

        # Build audio-only format options — deduplicate by codec, keep best bitrate
        audio_formats = []
        codec_best = {}  # track best bitrate per codec
        for f in info.get("formats", []):
            vcodec = f.get("vcodec", "none")
            acodec = f.get("acodec", "none")
            if vcodec == "none" and acodec != "none":
                abr = f.get("abr") or f.get("tbr") or 0
                # Normalize codec name (opus, mp4a, etc)
                codec_key = acodec.lower().split(".")[0] if acodec else "unknown"
                # Keep only the best bitrate per codec
                if codec_key not in codec_best or abr > codec_best[codec_key]["abr"]:
                    codec_best[codec_key] = {
                        "id": f["format_id"],
                        "codec": codec_key,
                        "abr": int(abr) if abr else 0,
                    }

        # Build clean list (max 4-5 options)
        for codec_key, data in sorted(codec_best.items(), key=lambda x: -x[1]["abr"]):
            label = f"{codec_key}" if data["abr"] == 0 else f"{codec_key} {data['abr']}kb"
            audio_formats.append({
                "id": data["id"],
                "codec": codec_key,
                "abr": data["abr"],
                "label": label,
            })

        # Limit to top 4 options
        audio_formats = audio_formats[:4]

        return jsonify({
            "title": info.get("title", ""),
            "thumbnail": info.get("thumbnail", ""),
            "duration": info.get("duration"),
            "uploader": info.get("uploader", ""),
            "formats": formats,
            "audio_formats": audio_formats,
        })
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Timed out fetching video info"}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    finally:
        # Session cookies must never outlive the yt-dlp call, even on timeout
        _cleanup_cookie(cookie_path)


@app.route("/api/download", methods=["POST"])
def start_download():
    data = request.get_json(silent=True) or {}
    url = _clean_url(data.get("url"))
    format_choice = data.get("format", "video")
    format_id = _clean_format_id(data.get("format_id"))
    audio_format = data.get("audio_format", "mp3")
    audio_format_id = _clean_format_id(data.get("audio_format_id"))
    title = data.get("title", "")
    if not isinstance(title, str):
        title = ""
    cookie_content = data.get("cookie")

    if not url:
        return jsonify({"error": "Invalid or missing URL (http/https only)"}), 400

    if audio_format not in AUDIO_FORMATS:
        audio_format = "mp3"

    job_id = uuid.uuid4().hex[:10]
    with jobs_lock:
        pending = sum(1 for j in jobs.values() if j["status"] == "downloading")
        if pending >= MAX_PENDING:
            return jsonify({"error": "Too many downloads in progress, try again in a minute"}), 429
        jobs[job_id] = {"status": "downloading", "url": url, "title": title}

    thread = threading.Thread(
        target=run_download,
        args=(job_id, url, format_choice, format_id, audio_format, audio_format_id, cookie_content),
    )
    thread.daemon = True
    thread.start()

    return jsonify({"job_id": job_id})


@app.route("/api/status/<job_id>")
def check_status(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    return jsonify({
        "status": job["status"],
        "error": job.get("error"),
        "filename": job.get("filename"),
    })


@app.route("/api/file/<job_id>")
def download_file(job_id):
    job = jobs.get(job_id)
    if not job or job["status"] != "done" or not os.path.isfile(job.get("file", "")):
        return jsonify({"error": "File not ready"}), 404
    return send_file(job["file"], as_attachment=True, download_name=job.get("filename"))


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8899))
    host = os.environ.get("HOST", "127.0.0.1")
    app.run(host=host, port=port)