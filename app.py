import glob
import mimetypes
import os
import re
import shutil
import tempfile
from urllib.parse import urlparse

import yt_dlp
from flask import Flask, after_this_request, jsonify, request, send_file, send_from_directory

BASE = os.path.dirname(os.path.abspath(__file__))
STATIC = BASE
app = Flask(__name__, static_folder=None)
PUBLIC_FILES = {"sw.js", "manifest.webmanifest", "icon-192.png", "icon-512.png"}

# Optional: Netscape-format cookies file (needed for Instagram stories / login-gated posts)
COOKIES_FILE = os.environ.get("COOKIES_FILE")

ALLOWED_HOSTS = (
    "tiktok.com", "instagram.com", "facebook.com", "fb.watch",
    "twitter.com", "x.com", "pinterest.com", "pin.it",
    "youtube.com", "youtu.be", "reddit.com", "snapchat.com",
)
IMAGE_EXTS = {"jpg", "jpeg", "png", "webp", "heic"}


@app.after_request
def add_cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    resp.headers["Access-Control-Expose-Headers"] = "X-Filename"
    return resp


@app.route("/api/<path:_>", methods=["OPTIONS"])
def preflight(_):
    return "", 204


def allowed(url: str) -> bool:
    try:
        p = urlparse(url)
    except ValueError:
        return False
    host = (p.hostname or "").lower()
    return p.scheme in ("http", "https") and any(
        host == h or host.endswith("." + h) for h in ALLOWED_HOSTS
    )


def base_opts():
    opts = {"quiet": True, "no_warnings": True, "noplaylist": False}
    if COOKIES_FILE and os.path.exists(COOKIES_FILE):
        opts["cookiefile"] = COOKIES_FILE
    return opts


def clean_error(e: Exception) -> str:
    msg = re.sub(r"\x1b\[[0-9;]*m", "", str(e))
    low = msg.lower()
    if "login" in low or "cookies" in low or "private" in low or "story" in low or "stories" in low:
        return ("This content needs a logged-in session (stories and private/age-gated posts). "
                "The server owner can enable it by setting COOKIES_FILE.")
    return msg[:220]


@app.get("/")
def index():
    return send_from_directory(STATIC, "index.html")


@app.post("/api/info")
def info():
    url = ((request.get_json(silent=True) or {}).get("url") or "").strip()
    if not allowed(url):
        return jsonify(error="Please paste a valid link (TikTok, Instagram, Facebook, X, Pinterest, YouTube...)."), 400
    try:
        with yt_dlp.YoutubeDL(base_opts()) as ydl:
            data = ydl.extract_info(url, download=False)
    except Exception as e:
        return jsonify(error=clean_error(e)), 400

    entries = data.get("entries") if data.get("_type") == "playlist" else [data]
    items = []
    for i, e in enumerate(e for e in (entries or []) if e):
        ext = (e.get("ext") or "").lower()
        items.append({
            "index": i,
            "title": (e.get("title") or e.get("id") or "Media")[:120],
            "thumbnail": e.get("thumbnail"),
            "type": "image" if ext in IMAGE_EXTS else "video",
            "duration": e.get("duration"),
        })
    if not items:
        return jsonify(error="No downloadable media found at that link."), 404
    return jsonify(items=items, uploader=data.get("uploader") or data.get("channel"))


@app.post("/api/download")
def download():
    body = request.get_json(silent=True) or {}
    url = (body.get("url") or "").strip()
    index = int(body.get("index") or 0)
    mode = body.get("mode") or "video"
    if not allowed(url):
        return jsonify(error="Invalid link."), 400

    fmt = {
        "audio": "bestaudio[ext=m4a]/bestaudio/best",
        "image": "best",
    }.get(mode, "best[ext=mp4]/best")

    tmp = tempfile.mkdtemp(prefix="ms_")
    opts = base_opts()
    opts.update({
        "outtmpl": os.path.join(tmp, "%(id)s.%(ext)s"),
        "format": fmt,
        "playlist_items": str(index + 1),
    })
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.extract_info(url, download=True)
        files = [f for f in glob.glob(os.path.join(tmp, "*")) if not f.endswith((".part", ".ytdl"))]
        if not files:
            raise RuntimeError("Nothing was downloaded.")
        path = files[0]
    except Exception as e:
        shutil.rmtree(tmp, ignore_errors=True)
        return jsonify(error=clean_error(e)), 400

    @after_this_request
    def cleanup(resp):
        shutil.rmtree(tmp, ignore_errors=True)
        return resp

    name = os.path.basename(path)
    resp = send_file(path, mimetype=mimetypes.guess_type(name)[0] or "application/octet-stream",
                     as_attachment=True, download_name=name)
    resp.headers["X-Filename"] = name
    return resp


@app.get("/<path:name>")
def public_file(name):
    if name not in PUBLIC_FILES:
        return jsonify(error="Not found"), 404
    return send_from_directory(STATIC, name)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
