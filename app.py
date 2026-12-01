import glob
import html
import io
import urllib.request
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
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
IG_POST = re.compile(r"instagram\.com/(?:[^/?#]+/)?(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)")


def ig_photos(url: str):
    """Photo posts: yt-dlp only handles video, so read the image from Instagram's public embed page.
    Returns (list of full-size image URLs, uploader) — empty list if nothing found."""
    m = IG_POST.search(url)
    if not m:
        return [], None
    req = urllib.request.Request(f"https://www.instagram.com/p/{m.group(1)}/embed/captioned/",
                                 headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    page = urllib.request.urlopen(req, timeout=20).read().decode("utf-8", "ignore")
    out = []
    for tag in re.findall(r'<img[^>]*class="EmbeddedMediaImage"[^>]*>', page):
        src = re.search(r'\ssrc="([^"]+)"', tag)
        if src:
            u = html.unescape(src.group(1))
            if u not in out:
                out.append(u)
    who = re.search(r'shared by (?:&#064;|@)([A-Za-z0-9_.]+)', page)
    return out, (who.group(1) if who else None)


def is_ig(url: str) -> bool:
    return "instagram.com" in (urlparse(url).hostname or "")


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


@app.get("/api/version")
def version():
    return jsonify(version="ig-photos-2")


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
        # Instagram photo post (no video): fall back to the embed page
        if is_ig(url) and "no video" in str(e).lower():
            why = ""
            try:
                photos, who = ig_photos(url)
                if not photos:
                    why = "no image on the embed page"
            except Exception as ex:
                photos, who = [], None
                why = str(ex)[:120]
            if photos:
                return jsonify(uploader=who, items=[{"index": i, "title": f"Photo {i + 1}", "thumbnail": u,
                                                     "type": "image", "duration": None} for i, u in enumerate(photos)])
            return jsonify(error="Instagram photo post could not be read (" + why + ")."), 400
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

    # Instagram photo posts come from the embed page; saved as JPG
    if mode == "image" and is_ig(url):
        try:
            photos, _ = ig_photos(url)
            if 0 <= index < len(photos):
                req = urllib.request.Request(photos[index], headers={"User-Agent": UA})
                raw = urllib.request.urlopen(req, timeout=30).read()
                code = (IG_POST.search(url).group(1)) if IG_POST.search(url) else "instagram"
                name = f"{code}_{index + 1}.jpg"
                try:
                    from PIL import Image
                    buf = io.BytesIO()
                    Image.open(io.BytesIO(raw)).convert("RGB").save(buf, "JPEG", quality=95)
                    raw = buf.getvalue()
                except Exception:
                    name = f"{code}_{index + 1}.webp"
                resp = send_file(io.BytesIO(raw), mimetype=mimetypes.guess_type(name)[0], as_attachment=True, download_name=name)
                resp.headers["X-Filename"] = name
                return resp
        except Exception:
            pass  # fall through to yt-dlp (photos inside video carousels etc.)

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
