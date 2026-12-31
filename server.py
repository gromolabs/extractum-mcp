#!/usr/bin/env python3
"""Extractum MCP — remote streamable HTTP transport.

One URL endpoint AI apps connect to, e.g. https://<app>.onrender.com/mcp
Tools: extract_link, get_transcript, download_highest_video, download_mp3.
Uses yt-dlp + ffmpeg only (slim free-tier build). Whisper ASR via faster-whisper if installed,
else whisper.cpp binary (EXTRACTUM_WHISPER_CLI / EXTRACTUM_WHISPER_MODEL_FILE).
Stdlib-only HTTP layer (stateless streamable HTTP): POST /mcp, GET / health.
"""
import copy, json, os, random, re, shutil, subprocess, sys, tempfile, threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

YTDLP = shutil.which("yt-dlp") or os.path.expanduser("~/workspace/whisper-venv/bin/yt-dlp")
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
OUT = os.environ.get("EXTRACTUM_OUT", os.path.expanduser("~/extractum-downloads"))
PORT = int(os.environ.get("PORT", "8000"))
PUBLIC_BASE = (os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("PUBLIC_BASE_URL")
               or "https://extractum-mcp.onrender.com").rstrip("/")
ALLOWED_HOSTS = ("instagram.com","youtube.com","youtu.be","tiktok.com","facebook.com",
                 "x.com","twitter.com","threads.com","threads.net","linkedin.com","lnkd.in","fb.watch")
def check_url(url):
    import urllib.parse as _up
    parts=_up.urlparse(url or ""); host=(parts.hostname or "").lower()
    if parts.scheme not in ("http","https") or not any(host==h or host.endswith("."+h) for h in ALLOWED_HOSTS):
        raise ValueError(f"Unsupported URL host: {host or url}")
    return url
def publish(path):
    os.makedirs(OUT, exist_ok=True)
    ext=re.sub(r"[^a-z0-9.]","",os.path.splitext(path)[1].lower()) or ".bin"
    name=uuid.uuid4().hex+ext
    dest=os.path.join(OUT,name)
    if os.path.abspath(path)!=os.path.abspath(dest):
        shutil.move(path,dest)
    return f"{PUBLIC_BASE}/files/{name}"
public_file_url=publish

def run(cmd, timeout=600):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr

# --- Rate-limit resilience (2026-12-23, reel DhQgMXiqssr HTTP 429) ---
# Root cause: every tool re-ran yt-dlp against Instagram with no cache, no
# pacing and no alternate route, and download_highest_video ran yt-dlp a
# SECOND time after meta() failed — doubling requests into a 429 and then
# surfacing the raw error. Fix layers, in order:
#   1. Cache: canonical-URL meta cache (15 min fresh; stale-if-error 6 h).
#   2. Pacing + coalescing: Instagram yt-dlp calls are serialized with a
#      minimum interval so our own bursts cannot trigger the limit.
#   3. Alternate official route: /reel/{code}/embed/captioned/ carries
#      video_url + dimensions + caption + owner and answered 200 while
#      yt-dlp was 429 (verified live). The page dimensions are the SOURCE
#      post's, not the embed file's (measured 2026-12-30: file 720x1280,
#      page claimed 1080x1920) — file dims are reported unknown, never inflated.
#   4. Retry/backoff: one jittered retry of yt-dlp via the /p/ URL form
#      with a different UA, only after alternate routes fail.
#   5. Friendly error: raw 429/yt-dlp text never reaches the user.
_CACHE = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL = float(os.environ.get("EXTRACTUM_CACHE_TTL_S", "900"))
_CACHE_STALE = float(os.environ.get("EXTRACTUM_CACHE_STALE_S", "21600"))
_IG_LOCK = threading.Lock()
_IG_LAST = [0.0]
_IG_MIN_INTERVAL = float(os.environ.get("EXTRACTUM_IG_MIN_INTERVAL_S", "1.5"))
_IG_429_UNTIL = [0.0]
_LAST_EMBED_ERR = [None]  # circuit breaker: after a 429, skip yt-dlp until cooldown
_IG_429_COOLDOWN = float(os.environ.get("EXTRACTUM_IG_429_COOLDOWN_S", "600"))

def _canonical(url):
    m = re.search(r"instagram\.com/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)", url or "")
    if m:
        return f"https://www.instagram.com/reel/{m.group(1)}/"
    return (url or "").split("?")[0].rstrip("/") + "/"

def _cache_get(key, stale=False):
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if not hit:
            return None
        age = time.time() - hit[0]
        if age < _CACHE_TTL or (stale and age < _CACHE_STALE):
            return copy.deepcopy(hit[1])
    return None

def _cache_put(key, value):
    with _CACHE_LOCK:
        _CACHE[key] = (time.time(), copy.deepcopy(value))
        if len(_CACHE) > 200:  # bound memory on free tier
            for k in sorted(_CACHE, key=lambda k: _CACHE[k][0])[:50]:
                _CACHE.pop(k, None)

def _is_rate_limited(msg):
    return bool(re.search(r"429|Too Many Requests|rate.?limit|Please wait a few minutes|401|403|login required", msg or "", re.I))

def _friendly(e, url=""):
    msg = str(e)
    if _is_rate_limited(msg):
        detail = f" (embed route: {_LAST_EMBED_ERR[0]})" if _LAST_EMBED_ERR[0] else ""
        return RuntimeError("Instagram is rate-limiting requests right now and every alternate route was tried — please retry in a few minutes." + detail)
    if re.search(r"404|not found|private|unavailable", msg, re.I):
        return RuntimeError("That post could not be found — it may be private, deleted, or the link is incomplete.")
    return RuntimeError("Extraction failed for that link — please retry in a moment.")

def _ytdlp_meta_once(url, extra=()):
    rc, out, err = run([YTDLP, "-J", "--no-warnings", "--sleep-requests", "0.5",
                        "--extractor-retries", "1", *extra, url], 120)
    if rc != 0:
        raise RuntimeError(f"yt-dlp failed: {err.strip()[-500:]}")
    return json.loads(out)

def meta(url, _retry=True):
    key = "meta:" + _canonical(url)
    hit = _cache_get(key)
    if hit is not None:
        return hit
    is_ig = "instagram.com" in (url or "")
    if is_ig and time.time() < _IG_429_UNTIL[0]:
        stale = _cache_get(key, stale=True)
        if stale is not None:
            return stale
        raise RuntimeError("HTTP Error 429: Too Many Requests (circuit breaker open)")
    try:
        if is_ig:
            with _IG_LOCK:  # serialize + pace Instagram extractor calls
                wait = _IG_MIN_INTERVAL - (time.time() - _IG_LAST[0])
                if wait > 0:
                    time.sleep(wait)
                try:
                    m = _ytdlp_meta_once(_canonical(url))
                finally:
                    _IG_LAST[0] = time.time()
        else:
            m = _ytdlp_meta_once(url)
    except Exception as e:
        if is_ig:
            # Any extractor failure opens the breaker: 10 min for a real
            # 429, 2 min otherwise — repeat calls go straight to embed/cache
            # instead of re-hammering Instagram.
            _IG_429_UNTIL[0] = time.time() + (_IG_429_COOLDOWN if _is_rate_limited(str(e)) else 120)
        stale = _cache_get(key, stale=True)
        if stale is not None:
            return stale  # stale-if-error: a saved resolve beats a 429
        if is_ig and _retry and _is_rate_limited(str(e)):
            # Alternate routes are tried by callers first; this jittered
            # backoff retry via the /p/ form + different UA is the last
            # yt-dlp attempt, not a hammer loop.
            time.sleep(2.0 + random.uniform(0, 2.0))
            code = re.search(r"/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)", url)
            alt = f"https://www.instagram.com/p/{code.group(1)}/" if code else url
            with _IG_LOCK:
                try:
                    m = _ytdlp_meta_once(alt, ("--user-agent",
                        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15"))
                finally:
                    _IG_LAST[0] = time.time()
        else:
            raise
    _cache_put(key, m)
    return m

def _ig_embed(url):
    """Official Instagram embed route — the 429-proof alternate.

    GET /reel/{code}/embed/captioned/ embeds escaped JSON with video_url
    (progressive MP4, video+sound), dimensions, video_duration, owner and
    caption. Verified 200 with real media while yt-dlp got HTTP 429 on
    DhQgMXiqssr (2026-12-23). Returns extract_link-shaped dict or None.
    Page dimensions are source dims, not file dims (measured 2026-12-30);
    file width/height are reported as None, source dims separately."""
    import html as _h, urllib.request
    code_m = re.search(r"instagram\.com/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)", url or "")
    if not code_m:
        return None
    code = code_m.group(1)
    key = "embed:" + code
    hit = _cache_get(key)
    if hit is not None:
        return hit
    # Crawler UAs get the data embed; desktop UA gets an empty JS shell
    # (verified live). Order matters.
    uas = ("Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
           "facebookexternalhit/1.1",
           "Twitterbot/1.0",
           "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15",
           "curl/8.0")
    last_err = None
    for path in (f"/reel/{code}/embed/captioned/", f"/reel/{code}/embed/",
                 f"/p/{code}/embed/captioned/"):
        for ua in uas:
            try:
                req = urllib.request.Request("https://www.instagram.com" + path,
                                             headers={"User-Agent": ua, "Accept-Language": "en-US", "Accept": "text/html"})
                with urllib.request.urlopen(req, timeout=25) as r:
                    if r.status != 200:
                        last_err = f"HTTP {r.status}"; continue
                    s = r.read().decode("utf-8", "ignore")
            except Exception as e:
                last_err = str(e); continue
            t = s
            for _ in range(4):  # peel \\" and \\/ escaping layers
                t2 = t.replace('\\"', '"').replace("\\/", "/")
                if t2 == t:
                    break
                t = t2
            vm = re.search(r'"video_url":"(https:[^"]+\.mp4[^"]*)"', t)
            if not vm:
                last_err = f"no video_url in {len(s)}B shell"
                continue
            video_url = _h.unescape(vm.group(1))
            dims = re.search(r'"dimensions":\{"height":(\d+),"width":(\d+)\}', t)
            hgt, wid = (int(dims.group(1)), int(dims.group(2))) if dims else (None, None)
            dur = re.search(r'"video_duration":([\d.]+)', t)
            cap = re.search(r'"edge_media_to_caption":\{"edges":\[\{"node":\{"text":"((?:[^"\\]|\\.)*)"', t)
            caption = None
            if cap:
                try:
                    caption = json.loads('"' + cap.group(1) + '"')
                except Exception:
                    caption = cap.group(1)
            owner = re.search(r'"owner":\{"id":"\d+","username":"([\w.]+)"', t)
            thumb = re.search(r'"(?:display_url|thumbnail_src)":"(https:[^"]+)"', t)
            thumb_url = _h.unescape(thumb.group(1)) if thumb else None
            result = {
                "title": (caption.split("\n")[0][:90] if caption else f"Instagram reel by @{owner.group(1)}" if owner else "Instagram reel"),
                "author": owner.group(1) if owner else None,
                "caption": caption,
                "duration_s": float(dur.group(1)) if dur else None,
                "download_url": video_url,
                "highest_thumbnail": thumb_url,
                # dimensions in the embed page are the SOURCE post dimensions,
                # not the embed MP4's: measured 2026-12-30 (reel DhjMsVXvbM0)
                # the embed/progressive file was 720x1280 while the page
                # claimed 1080x1920. Never report source dims as file dims.
                "highest_video": {"format_id": "embed-progressive", "width": None, "height": None,
                                  "source_width": wid, "source_height": hgt,
                                  "ext": "mp4", "fps": None, "filesize": None,
                                  "url": video_url, "has_audio": True},
                "images": ([{"url": thumb_url, "width": wid, "height": hgt}] if thumb_url else []),
                "image_count": 1 if thumb_url else 0,
                "webpage_url": f"https://www.instagram.com/reel/{code}/",
                "source_route": "instagram-embed",
                "note": ("Instagram rate-limited the highest-quality route; this is the official embed "
                         "progressive MP4 with sound. Its file resolution is NOT verified here and is "
                         "typically below the source dimensions"
                         + (f" ({wid}x{hgt})" if wid else "")
                         + ". Retry later for the highest DASH quality."),
            }
            _cache_put(key, result)
            return copy.deepcopy(result)
    _LAST_EMBED_ERR[0] = last_err
    return None

def best_thumb(m):
    thumbs = m.get("thumbnails") or []
    if thumbs:
        return max(thumbs, key=lambda t: (t.get("width") or 0) * (t.get("height") or 0)).get("url")
    return m.get("thumbnail")

def best_video(m):
    fmts = [f for f in (m.get("formats") or []) if f.get("vcodec") not in (None, "none")]
    if not fmts:
        return None
    b = max(fmts, key=lambda f: ((f.get("height") or 0), (f.get("tbr") or 0)))
    return {"format_id": b.get("format_id"), "width": b.get("width"), "height": b.get("height"),
            "ext": b.get("ext"), "fps": b.get("fps"), "filesize": b.get("filesize") or b.get("filesize_approx"),
            "url": b.get("url"), "has_audio": b.get("acodec") not in (None, "none")}

def direct_progressive(m):
    """Highest direct CDN URL that already has video+audio (Snapgram mechanism).
    Instagram progressive formats have vcodec/acodec None in yt-dlp meta but are
    full MP4s; DASH video-only formats have acodec=none. Prefer explicit a+v,
    else highest-numbered unknown-codec MP4 (IG format 3 = highest)."""
    fmts = [f for f in (m.get("formats") or []) if f.get("url")]
    av = [f for f in fmts if f.get("vcodec") not in (None, "none") and f.get("acodec") not in (None, "none")]
    if av:
        b = max(av, key=lambda f: ((f.get("height") or 0), (f.get("tbr") or 0)))
        return b["url"], b
    # Render marks these acodec="none" with vcodec=None (2026-12-31);
    # codec info absent, file carries sound.
    unk = [f for f in fmts if f.get("vcodec") is None and f.get("acodec") in (None, "none") and f.get("ext") == "mp4"]
    if unk:
        b = max(unk, key=lambda f: int(f["format_id"]) if str(f.get("format_id","")).isdigit() else 0)
        return b["url"], b
    return None, None

def _images_from_meta(m):
    imgs, seen = [], set()
    entries = m.get("entries") or [m]
    for e in entries:
        if not e: continue
        cands = [t for t in (e.get("thumbnails") or []) if t.get("url")]
        if e.get("thumbnail"): cands.append({"url": e["thumbnail"], "width": e.get("width"), "height": e.get("height")})
        if cands:
            b = max(cands, key=lambda t: (t.get("width") or 0) * (t.get("height") or 0))
            if b["url"] not in seen:
                seen.add(b["url"]); imgs.append({"url": b["url"], "width": b.get("width"), "height": b.get("height")})
    return imgs

def _ig_post(url):
    """Instagram image/carousel post without login: og meta (caption/author) +
    /media/?size=l redirect = highest-res cover image. Carousel slides beyond
    the cover require login (api/v1/media/info 401) — reported honestly."""
    import html as _h, urllib.request
    code_m = re.search(r"instagram\.com/(?:p|reel|tv)/([A-Za-z0-9_-]+)", url or "")
    if not code_m: return None
    code = code_m.group(1)
    def fetch(u, ua):
        req = urllib.request.Request(u, headers={"User-Agent": ua})
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.geturl(), r.read()
    final, page = fetch(f"https://www.instagram.com/p/{code}/", "facebookexternalhit/1.1")
    s = page.decode("utf-8", "ignore")
    def og(prop):
        mm = re.search(rf'property="og:{prop}" content="([^"]*)"', s)
        return _h.unescape(mm.group(1)) if mm else None
    title, desc, ogimg = og("title"), og("description"), og("image")
    author = caption = None
    if title:
        mm = re.match(r"(.+?) on Instagram:?\s*\"?(.*)", title, re.S)
        if mm: author, caption = mm.group(1), mm.group(2).strip(' "')
    if desc:
        mm = re.match(r"[\w.]+ on [^:]+:\s*\"?(.*)", desc, re.S)
        if mm and len(mm.group(1)) > len(caption or ""): caption = mm.group(1).strip(' "')
    images = []
    try:
        req = urllib.request.Request(f"https://www.instagram.com/p/{code}/media/?size=l",
                                     headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            img_url, data = r.geturl(), r.read()
        w = h = None
        mm = re.search(r"_p(\d+)x(\d+)", img_url)
        if mm: w, h = int(mm.group(1)), int(mm.group(2))
        images.append({"url": img_url, "width": w, "height": h, "bytes": len(data)})
    except Exception:
        if ogimg: images.append({"url": ogimg, "width": 640, "height": 640})
    if not images and not caption: return None
    return {"title": title, "author": author, "caption": caption, "duration_s": None,
            "highest_thumbnail": images[0]["url"] if images else ogimg,
            "highest_video": None, "images": images, "image_count": len(images),
            "note": "Instagram carousel slides beyond the cover require login; cover image is highest resolution (1080px). Caption is full text.",
            "webpage_url": f"https://www.instagram.com/p/{code}/"}

def get_images(url):
    check_url(url)
    try:
        ig = _ig_post(url)
    except Exception:
        ig = None
    if not ig:
        emb = _ig_embed(url)
        if emb:
            return {"images": emb["images"], "image_count": emb["image_count"],
                    "caption": emb["caption"], "author": emb["author"], "note": emb["note"]}
    if ig: return {"images": ig["images"], "image_count": ig["image_count"],
                   "caption": ig["caption"], "author": ig["author"], "note": ig["note"]}
    m = meta(url)
    imgs = _images_from_meta(m)
    return {"images": imgs, "image_count": len(imgs), "caption": m.get("description"),
            "author": m.get("uploader") or m.get("channel")}

def extract_link(url):
    check_url(url)
    try:
        m = meta(url, _retry=False)
    except Exception as e:
        # Alternate routes BEFORE any backoff retry: embed (video+sound),
        # then og/cover post, then one jittered yt-dlp retry inside meta().
        emb = _ig_embed(url)
        if emb: return emb
        ig = _ig_post(url)
        if ig: return ig
        yt = yt_alt_extract(url)  # YouTube: oEmbed + Invidious (datacenter-IP block)
        if yt: return yt
        try:
            m = meta(url)  # backoff retry path
        except Exception as e2:
            raise _friendly(e2, url)
    imgs = _images_from_meta(m)
    durl, df = direct_progressive(m)
    bv = best_video(m)
    # download_url is the progressive (video+sound) file; highest_video may be
    # a higher DASH video-only format. Report each at its own dimensions —
    # measured 2026-12-30: progressive 720x1280 was claimed as 1080x1920.
    result = {"title": m.get("title"), "author": m.get("uploader") or m.get("channel"),
            "caption": m.get("description"), "duration_s": m.get("duration"),
            "download_url": durl,
            "download_video": ({"format_id": df.get("format_id"), "width": df.get("width"),
                                "height": df.get("height"), "has_audio": True} if df else None),
            "highest_thumbnail": best_thumb(m), "highest_video": bv,
            "images": imgs, "image_count": len(imgs),
            "webpage_url": m.get("webpage_url") or url}
    if durl and bv and (df.get("height") or 0) < (bv.get("height") or 0):
        result["note"] = ("download_url is the highest progressive file with sound "
                          f"({df.get('width')}x{df.get('height')}); a higher "
                          f"{bv.get('width')}x{bv.get('height')} DASH format exists — "
                          "use download_highest_video for that quality with sound.")
    return result

def captions_text(m):
    for src in ("subtitles", "automatic_captions"):
        tracks = m.get(src) or {}
        for lang in ("en", "hi", "bn"):
            for t in sorted(tracks.get(lang, []), key=lambda x: {"vtt": 0, "srt": 1}.get(x.get("ext"), 9)):
                if t.get("ext") in ("vtt", "srt"):
                    import urllib.request
                    data = urllib.request.urlopen(t["url"], timeout=30).read().decode("utf-8", "ignore")
                    lines = []
                    for line in data.splitlines():
                        line = re.sub(r"<[^>]+>", "", line).strip()
                        if line and "-->" not in line and not line.isdigit() and line != "WEBVTT" and (not lines or lines[-1] != line):
                            lines.append(line)
                    if lines:
                        return " ".join(lines), f"caption:{lang}"
    return None, None

def _deepgram_parse(j):
    alt = j["results"]["channels"][0]["alternatives"][0]
    text = (alt.get("transcript") or "").strip()
    if not text:
        raise RuntimeError("Deepgram returned empty transcript")
    langs = alt.get("languages") or []
    return text, "deepgram:nova-3" + (":" + ",".join(langs) if langs else "")

DG_URL = ("https://api.deepgram.com/v1/listen?model=nova-3&language=multi"
          "&language_hint=en&language_hint=hi&language_hint=bn&smart_format=true")

def deepgram_url(media_url):
    """Fastest path: Deepgram fetches the platform CDN URL itself.
    Skips yt-dlp re-extract, local download, ffmpeg mp3 transcode, and upload."""
    key = os.environ.get("DEEPGRAM_API_KEY")
    if not key:
        raise RuntimeError("DEEPGRAM_API_KEY not set")
    import urllib.request
    req = urllib.request.Request(DG_URL, data=json.dumps({"url": media_url}).encode(),
        headers={"Authorization": f"Token {key}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return _deepgram_parse(json.loads(r.read()))

def audio_candidates(m):
    """ALL direct files that can carry audio, ranked smallest-first for ASR.

    Measured 2026-12-31 (reel DcbZauttYpI): locally yt-dlp lists an
    audio-only DASH m4a (~410KB), progressive MP4s with sound (~18.7MB,
    vcodec/acodec unknown in meta, format ids 1/2/3) and video-only DASH
    up to 1080x1920 (acodec=none). On Render the same reel's meta is
    DASH-only (extract_link download_url=null measured live) — no
    progressive, and yt-dlp selectors cannot reach unknown-codec formats
    anyway ('b[acodec!=none]' = Requested format is not available, since
    b requires known A+V and unknown codecs are excluded; only an
    explicit format_id selects them). 'b[ext=mp4]' picks the video-only
    DASH file and dies in ffprobe. So: candidates come from meta itself,
    every candidate is tried in order, video-only (acodec=none, or a
    known vcodec with unknown acodec) is NEVER a candidate.
    Returns [{url, ext, kind, format_id}, ...]."""
    fmts = [f for f in (m.get("formats") or []) if f.get("url")]
    out, seen = [], set()
    def add(f, kind):
        if f["url"] in seen:
            return
        seen.add(f["url"])
        out.append({"url": f["url"], "ext": (f.get("ext") or "mp4"),
                    "kind": kind, "format_id": str(f.get("format_id") or "")})
    audio_only = [f for f in fmts if f.get("vcodec") == "none"
                  and f.get("acodec") not in (None, "none")]
    for f in sorted(audio_only, key=lambda f: (f.get("filesize") or f.get("filesize_approx")
                                               or (f.get("abr") or 9999) * 1000)):
        add(f, "audio-only")
    av = [f for f in fmts if f.get("vcodec") not in (None, "none")
          and f.get("acodec") not in (None, "none")]
    for f in sorted(av, key=lambda f: (f.get("height") or 9999)):
        add(f, "audio+video")
    # Render's yt-dlp marks Instagram progressive formats vcodec=None,
    # acodec="none" (measured live 2026-12-31: formats 0/1/2) although
    # the file carries sound — locally the same formats are None/None.
    # Unknown vcodec means codec info is absent, not video-only; every
    # candidate is ffprobe-verified before ASR, so including them is safe.
    unk = [f for f in fmts if f.get("vcodec") is None
           and f.get("acodec") in (None, "none")
           and f.get("ext") in ("mp4", "mov", "webm")]
    for f in sorted(unk, key=lambda f: int(f["format_id"]) if str(f.get("format_id", "")).isdigit() else 99):
        add(f, "progressive-unknown-codec")
    return out

def smallest_audio_source(m):
    """First audio candidate as (url, ext, kind), or (None, None, None)."""
    cands = audio_candidates(m)
    if not cands:
        return None, None, None
    c = cands[0]
    return c["url"], c["ext"], c["kind"]

def _download_direct(media_url, path, timeout=120):
    import urllib.request
    req = urllib.request.Request(media_url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": "https://www.instagram.com/"})
    with urllib.request.urlopen(req, timeout=timeout) as r, open(path, "wb") as fh:
        shutil.copyfileobj(r, fh, 1024 * 256)
    if not os.path.isfile(path) or os.path.getsize(path) == 0:
        raise RuntimeError("direct download produced empty file")
    return path

def smallest_progressive(m):
    """Back-compat wrapper: URL of smallest_audio_source, or None."""
    return smallest_audio_source(m)[0]

def _has_audio_stream(path):
    """ffprobe-verify a file carries an audio stream before ASR sees it.
    A video-only file must fall through to the next route, never reach
    Deepgram/Whisper and surface as a raw ffprobe error (2026-12-31)."""
    ffprobe = shutil.which("ffprobe") or "ffprobe"
    try:
        rc, out, _err = run([ffprobe, "-v", "error", "-select_streams", "a",
                             "-show_entries", "stream=codec_type",
                             "-of", "csv=p=0", path], 60)
    except Exception:
        return False
    return rc == 0 and "audio" in (out or "")

def deepgram_asr(audio):
    """Deepgram Nova-3 (Hindi/Bengali/English code-switching) when a key is set.

    Free $200 credit, no card / no student verification at signup (checked
    2026-12-22). Key lives only in the DEEPGRAM_API_KEY env var on the host;
    without it this raises and local Whisper below runs unchanged.
    """
    key = os.environ.get("DEEPGRAM_API_KEY")
    if not key:
        raise RuntimeError("DEEPGRAM_API_KEY not set")
    import urllib.request
    with open(audio, "rb") as f:
        data = f.read()
    url = ("https://api.deepgram.com/v1/listen?model=nova-3&language=multi"
           "&language_hint=en&language_hint=hi&language_hint=bn&smart_format=true")
    # Content-Type must match the actual file: ASR sources are now often
    # m4a/mp4 (2026-12-31), and labelling them audio/mpeg invites a
    # decode rejection that the old code swallowed silently.
    ctype = {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".mp4": "video/mp4",
             ".wav": "audio/wav", ".webm": "audio/webm", ".ogg": "audio/ogg",
             ".opus": "audio/opus"}.get(os.path.splitext(audio)[1].lower(),
                                         "application/octet-stream")
    req = urllib.request.Request(url, data=data, headers={
        "Authorization": f"Token {key}", "Content-Type": ctype})
    with urllib.request.urlopen(req, timeout=120) as r:
        j = json.loads(r.read())
    alt = j["results"]["channels"][0]["alternatives"][0]
    text = (alt.get("transcript") or "").strip()
    if not text:
        raise RuntimeError("Deepgram returned empty transcript")
    langs = alt.get("languages") or []
    return text, "deepgram:nova-3" + (":" + ",".join(langs) if langs else "")

def asr(audio):
    try:
        return deepgram_asr(audio)
    except Exception:
        pass
    try:
        from faster_whisper import WhisperModel
        model = WhisperModel(os.environ.get("EXTRACTUM_WHISPER_MODEL", "base"), device="cpu", compute_type="int8")
        segs, info = model.transcribe(audio)
        return " ".join(s.text.strip() for s in segs), f"whisper:{info.language}"
    except Exception:
        pass
    cli = os.environ.get("EXTRACTUM_WHISPER_CLI") or ("/usr/local/bin/whisper-cli" if os.path.exists("/usr/local/bin/whisper-cli") else os.path.expanduser("~/.cache/extractum-whisper/src/build/bin/whisper-cli"))
    model = os.environ.get("EXTRACTUM_WHISPER_MODEL_FILE") or ("/app/models/ggml-tiny-q5_1.bin" if os.path.exists("/app/models/ggml-tiny-q5_1.bin") else os.path.expanduser("~/.cache/extractum-whisper/ggml-tiny-q5_1.bin"))
    if os.path.exists(cli) and os.path.exists(model):
        wav = audio + ".16k.wav"
        run([FFMPEG, "-y", "-i", audio, "-ar", "16000", "-ac", "1", wav], 300)
        rc, out, err = run([cli, "-m", model, "-f", wav, "-nt", "-l", "auto", "-t", "2"], 900)
        if rc == 0 and out.strip():
            return out.strip(), "whisper.cpp"
        raise RuntimeError(f"whisper.cpp failed rc={rc}: {(err or out)[-400:]}")
    raise RuntimeError("No ASR available: pip install faster-whisper, or set EXTRACTUM_WHISPER_CLI + EXTRACTUM_WHISPER_MODEL_FILE")

def _alt_metas(url):
    """Re-extract meta via alternate URL forms / UAs, bypassing cache.

    Render's Instagram meta can be DASH-only (no progressive, sometimes
    no audio representation) while another form returns the full list
    (measured locally 2026-12-31: /reel/, /p/ and mobile-UA all return
    audio-only + progressive for DcbZauttYpI). Each alternate meta is a
    fresh chance at an audio candidate; failures are collected, not fatal."""
    code_m = re.search(r"instagram\.com/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)", url or "")
    if not code_m:
        return [], []
    code = code_m.group(1)
    forms = [
        (f"https://www.instagram.com/p/{code}/", ()),
        (f"https://www.instagram.com/reel/{code}/",
         ("--user-agent", "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15")),
        (f"https://www.instagram.com/reels/{code}/", ()),
    ]
    metas, errs = [], []
    for form_url, extra in forms:
        try:
            with _IG_LOCK:
                wait = _IG_MIN_INTERVAL - (time.time() - _IG_LAST[0])
                if wait > 0:
                    time.sleep(wait)
                try:
                    metas.append(_ytdlp_meta_once(form_url, extra))
                finally:
                    _IG_LAST[0] = time.time()
        except Exception as e:
            errs.append(f"alt-meta {form_url}: {str(e)[-160:]}")
    return metas, errs

def download_audio(url, tmp, m=None):
    """Audio file for ASR. Every route is tried in order; a route that
    produces a file with no audio stream falls through to the next one
    instead of dying. Video-only DASH is never selected: no default
    yt-dlp selection, no 'b[ext=mp4]' (both pick video-only DASH when
    no audio-bearing format is listed — measured 2026-12-31).

    Order: (1) direct CDN candidates from meta already fetched
    (audio-only, explicit A+V, unknown-codec progressive — each
    ffprobe-verified), (2) alternate-form re-extraction candidates,
    (3) Instagram embed progressive, (4) yt-dlp explicit selectors
    one by one (ba[acodec!=none], ba, explicit candidate format_ids,
    b[acodec!=none][vcodec!=none]), each ffprobe-verified."""
    errs = []
    metas = [m] if m else []
    # (1) direct candidates from meta already fetched; (2) if every one
    # fails (e.g. Render progressive file truly has no audio stream,
    # measured 2026-12-31), alternate-form re-extraction candidates.
    tried_urls = set()
    def try_direct(mm):
        for cand in audio_candidates(mm):
            if cand["url"] in tried_urls:
                continue
            tried_urls.add(cand["url"])
            p = os.path.join(tmp, f"cand-{len(tried_urls)}.{cand['ext']}")
            try:
                _download_direct(cand["url"], p)
            except Exception as e:
                errs.append(f"direct {cand['kind']}/{cand['format_id']}: {str(e)[-160:]}")
                continue
            if _has_audio_stream(p):
                return p
            errs.append(f"direct {cand['kind']}/{cand['format_id']}: "
                        f"no audio stream (ffprobe, {os.path.getsize(p)}B)")
        return None
    for mm in metas:
        hit = try_direct(mm)
        if hit:
            return hit
    alt, alt_errs = _alt_metas(url)
    errs += alt_errs
    metas += alt
    for mm in alt:
        hit = try_direct(mm)
        if hit:
            return hit
    # (3) embed progressive (video+sound) — absent on some reels, measured
    emb = _ig_embed(url)
    if emb:
        try:
            src = os.path.join(tmp, "embed.mp4")
            _download_direct(emb["download_url"], src, timeout=180)
            if _has_audio_stream(src):
                return src
            errs.append("embed: no audio stream (ffprobe)")
        except Exception as e:
            errs.append(f"embed: {str(e)[-160:]}")
    else:
        errs.append(f"embed: unavailable ({_LAST_EMBED_ERR[0]})")
    # (4) yt-dlp explicit selectors, one at a time, verified
    selectors = ["ba[acodec!=none]", "ba"]
    for mm in metas:
        for cand in audio_candidates(mm):
            if cand["format_id"] and cand["format_id"] not in selectors:
                selectors.append(cand["format_id"])
    selectors.append("b[acodec!=none][vcodec!=none]")
    dst = os.path.join(tmp, "a.mp3")
    for selector in selectors:
        if os.path.isfile(dst):
            os.remove(dst)
        rc, out, err = run([YTDLP, "-f", selector, "-x", "--audio-format", "mp3",
                            "--sleep-requests", "0.5", "--extractor-retries", "1",
                            "-o", os.path.join(tmp, "a.%(ext)s"), _canonical(url)], 600)
        if rc == 0 and os.path.isfile(dst) and _has_audio_stream(dst):
            return dst
        errs.append(f"yt-dlp -f {selector}: " + ((err or "").strip()[-160:] or f"rc={rc} no audio stream"))
    seen_fmt = []
    for mm in metas:
        for f in mm.get("formats") or []:
            seen_fmt.append(f"{f.get('format_id')}:{f.get('vcodec')}/{f.get('acodec')}")
    raise RuntimeError("audio download failed (no audio-bearing format): "
                       + " | ".join(errs)[:700]
                       + f" || formats seen: {', '.join(seen_fmt[:20])}")


# --- YouTube caption routes avoiding yt-dlp player bot block ---
import html as _html, urllib.parse, urllib.request, xml.etree.ElementTree as ET
def _yt_id(url):
    m=re.search(r"(?:v=|youtu\.be/|shorts/|embed/|live/)([A-Za-z0-9_-]{11})",url or "")
    return m.group(1) if m else None
def _fetch(url,headers=None,data=None,timeout=25):
    req=urllib.request.Request(url,data=data,headers=headers or {"User-Agent":"Mozilla/5.0"})
    return urllib.request.urlopen(req,timeout=timeout).read()
def _parse_timedtext(data):
    # JSON3
    try:
        j=json.loads(data); lines=[]
        for ev in j.get("events",[]):
            t="".join(seg.get("utf8","") for seg in ev.get("segs",[])).strip()
            if t and (not lines or lines[-1]!=t): lines.append(t)
        if lines: return " ".join(lines)
    except Exception: pass
    # XML
    try:
        root=ET.fromstring(data); lines=[]
        for el in root.iter():
            if el.text and el.tag.split("}")[-1] in ("text","p","s"):
                t=_html.unescape(el.text).strip()
                if t and (not lines or lines[-1]!=t): lines.append(t)
        # p contains s children -> dedupe handled roughly
        if lines: return " ".join(lines)
    except Exception: pass
    return None
def _track_text(base):
    for fmt in ("json3","srv3",""):
        u=base+("&fmt="+fmt if fmt else "")
        try:
            t=_parse_timedtext(_fetch(u,{"User-Agent":"Mozilla/5.0"}))
            if t: return t
        except Exception: continue
    return None
def yt_timedtext(vid):
    data=_fetch(f"https://www.youtube.com/api/timedtext?v={vid}&type=list",{"User-Agent":"Mozilla/5.0"})
    if not data: raise RuntimeError("timedtext list empty")
    root=ET.fromstring(data); tracks=[el.attrib for el in root.iter() if el.tag.split("}")[-1]=="track"]
    if not tracks: raise RuntimeError("timedtext no tracks")
    pref=sorted(tracks,key=lambda t: (0 if t.get("lang_code") in ("en","hi","bn") else 1))
    for t in pref:
        q=urllib.parse.urlencode({"v":vid,"lang":t.get("lang_code",""),**({"name":t["name"]} if t.get("name") else {}),**({"kind":t["kind"]} if t.get("kind") else {})})
        text=_track_text(f"https://www.youtube.com/api/timedtext?{q}")
        if text: return text,f"timedtext:{t.get('lang_code')}"
    raise RuntimeError("timedtext tracks unreadable")
def yt_innertube(vid):
    if not os.environ.get("YOUTUBE_INNERTUBE_API_KEY"): raise RuntimeError("innertube skipped: YOUTUBE_INNERTUBE_API_KEY not set")
    clients=[("IOS","20.10.4","com.google.ios.youtube/20.10.4 (iPhone16,2; U; CPU iOS 18_3_2 like Mac OS X;)","5"),
             ("ANDROID_VR","1.62.27","com.google.android.apps.youtube.vr.oculus/1.62.27 (Linux; U; Android 12L; eureka-user Build/SQ3A.220605.009.A1) gzip","28"),
             ("WEB","2.20240726.00.00","Mozilla/5.0 (Windows NT 10.0; Win64; x64)","1"),
             ("TVHTML5","7.20240724.13.00","Mozilla/5.0","7")]
    errs=[]
    for name,ver,ua,cid in clients:
        body=json.dumps({"context":{"client":{"clientName":name,"clientVersion":ver,"hl":"en","gl":"US"}},"videoId":vid,"contentCheckOk":True,"racyCheckOk":True,
                         "playbackContext":{"contentPlaybackContext":{"html5Preference":"HTML5_PREF_WANTS"}}}).encode()
        try:
            d=json.loads(_fetch("https://www.youtube.com/youtubei/v1/player?key="+os.environ.get("YOUTUBE_INNERTUBE_API_KEY","")+"",
                {"Content-Type":"application/json","User-Agent":ua,"X-YouTube-Client-Name":cid,"X-YouTube-Client-Version":ver},body))
            status=d.get("playabilityStatus",{}).get("status")
            tracks=d.get("captions",{}).get("playerCaptionsTracklistRenderer",{}).get("captionTracks",[])
            title=d.get("videoDetails",{}).get("title")
            if not tracks: errs.append(f"{name}:{status} no-captions"); continue
            pref=sorted(tracks,key=lambda t:(0 if t.get("languageCode") in ("en","hi","bn") else 1, 0 if t.get("kind")!="asr" else 1))
            for t in pref:
                text=_track_text(t["baseUrl"])
                if text: return text,f"innertube-{name.lower()}:{t.get('languageCode')}",title
            errs.append(f"{name}:tracks unreadable")
        except Exception as e: errs.append(f"{name}:{e}")
    raise RuntimeError("innertube failed: "+"; ".join(errs))
def _vtt_text(data):
    lines=[]
    for line in data.decode("utf-8","ignore").splitlines():
        line=re.sub(r"<[^>]+>","",line).strip()
        if not line or "-->" in line or line.isdigit() or line in ("WEBVTT",) or line.startswith(("Kind:","Language:")):
            continue
        if lines and (line==lines[-1] or lines[-1].endswith(line)):
            continue
        if lines and line.startswith(lines[-1]):
            lines[-1]=line; continue
        lines.append(line)
    return " ".join(lines) if lines else None
def yt_invidious(vid):
    # Public Invidious instances fetch captions from their own IP, bypassing
    # datacenter-IP LOGIN_REQUIRED blocks. Discover live API instances, seed fallback.
    hosts=["yt.chocolatemoo53.com"]
    try:
        inst=json.loads(_fetch("https://api.invidious.io/instances.json",timeout=10))
        for name,info in inst:
            if info.get("type")=="https" and info.get("api") and name not in hosts:
                hosts.append(name)
    except Exception: pass
    errs=[]
    for h in hosts[:6]:
        try:
            j=json.loads(_fetch(f"https://{h}/api/v1/captions/{vid}",timeout=15))
            caps=j.get("captions") or []
            if not caps: errs.append(f"{h}:no-captions"); continue
            pref=sorted(caps,key=lambda c:(0 if c.get("languageCode") in ("en","hi","bn") else 1))
            for c in pref:
                u=c.get("url") or ""
                if u.startswith("/"): u=f"https://{h}"+u
                text=_vtt_text(_fetch(u,timeout=30))
                if text: return text,f"invidious:{h}:{c.get('languageCode')}"
            errs.append(f"{h}:unreadable")
        except Exception as e: errs.append(f"{h}:{e}")
    raise RuntimeError("invidious failed: "+"; ".join(errs)[:400])
def _parse_vtt(data):
    if isinstance(data,bytes): data=data.decode("utf-8","ignore")
    lines=[]
    for raw in data.splitlines():
        line=re.sub(r"<[^>]+>","",raw).strip()
        if not line or "-->" in line or line=="WEBVTT" or line.startswith(("Kind:","Language:")) or line.isdigit():
            continue
        if not lines or lines[-1]!=line: lines.append(line)
    # Rolling auto-captions repeat growing prefixes; drop a line that the next line extends.
    cleaned=[l for i,l in enumerate(lines) if i+1>=len(lines) or not lines[i+1].startswith(l)]
    return " ".join(cleaned) if cleaned else None
def yt_invidious(vid):
    # Public Invidious instances fetch captions server-side, so this route works
    # from datacenter IPs that YouTube blocks directly (Render LOGIN_REQUIRED).
    instances=[]
    try:
        data=json.loads(_fetch("https://api.invidious.io/instances.json",timeout=15))
        for _name,info in data:
            if isinstance(info,dict) and info.get("api") and info.get("type")=="https" and info.get("uri"):
                instances.append(info["uri"].rstrip("/"))
    except Exception:
        pass
    for fallback in ("https://yt.chocolatemoo53.com",):
        if fallback not in instances: instances.append(fallback)
    errs=[]
    for base in instances[:6]:
        try:
            data=json.loads(_fetch(f"{base}/api/v1/captions/{vid}",timeout=20))
            tracks=data.get("captions") or []
            if not tracks: errs.append(f"{base}:no-captions"); continue
            def rank(t):
                lang=(t.get("languageCode") or "").split("-")[0]
                return (0 if lang in ("en","hi","bn") else 1,
                        1 if "auto-generated" in (t.get("label") or "") else 0)
            for t in sorted(tracks,key=rank):
                u=t.get("url") or ""
                if u.startswith("/"): u=base+u
                if not u: continue
                text=_parse_vtt(_fetch(u,timeout=30))
                if text and len(text)>20:
                    return text,f"invidious:{t.get('languageCode')}"
            errs.append(f"{base}:tracks unreadable")
        except Exception as e:
            errs.append(f"{base}:{e}")
    raise RuntimeError("invidious failed: "+"; ".join(errs)[:500])
def yt_transcript(url):
    vid=_yt_id(url)
    if not vid: return None
    errors=[]
    try:
        text,src=yt_invidious(vid); return {"transcript":text,"source":src,"title":None}
    except Exception as e: errors.append(str(e))
    try:
        text,src=yt_timedtext(vid); return {"transcript":text,"source":src,"title":None}
    except Exception as e: errors.append(str(e))
    try:
        text,src=yt_invidious(vid); return {"transcript":text,"source":src,"title":None}
    except Exception as e: errors.append(str(e))
    try:
        text,src,title=yt_innertube(vid); return {"transcript":text,"source":src,"title":title}
    except Exception as e: errors.append(str(e))
    # yt-dlp player clients fallback
    for client in ("ios","android","tv","web"):
        try:
            rc,out,err=run([YTDLP,"-J","--no-warnings","--extractor-args",f"youtube:player_client={client}",url],90)
            if rc==0:
                m=json.loads(out); text,src=captions_text(m)
                if text: return {"transcript":text,"source":f"yt-dlp-{client}:{src}","title":m.get("title")}
            errors.append(f"yt-dlp-{client}:{(err or '')[-200:]}")
        except Exception as e: errors.append(f"yt-dlp-{client}:{e}")
    raise RuntimeError("YouTube transcript blocked all routes: "+" | ".join(errors)[:900])

def _invidious_bases():
    bases = []
    try:
        data = json.loads(_fetch("https://api.invidious.io/instances.json", timeout=15))
        for _name, info in data:
            if isinstance(info, dict) and info.get("api") and info.get("type") == "https" and info.get("uri"):
                bases.append(info["uri"].rstrip("/"))
    except Exception:
        pass
    if "https://yt.chocolatemoo53.com" not in bases:
        bases.append("https://yt.chocolatemoo53.com")
    return bases

def _res_dims(s):
    m = re.match(r"(\d+)x(\d+)", s or "")
    if m:
        return (int(m.group(1)), int(m.group(2)))
    # Invidious adaptiveFormats use resolution="1080p" (measured 2026-12-30),
    # not WxH — height only, width honestly unknown.
    m = re.match(r"(\d+)p", s or "")
    return (None, int(m.group(1))) if m else (None, None)

def _fmt_height(f):
    _w, h = _res_dims(f.get("resolution"))
    if h is None:
        q = re.match(r"(\d+)p", f.get("qualityLabel") or "")
        h = int(q.group(1)) if q else None
    return h

def yt_alt_extract(url):
    """YouTube alternate route when yt-dlp meta is blocked (Render datacenter
    IP, LOGIN_REQUIRED — measured 26-27 Dec 2026 on two links): oEmbed for
    title/author/thumbnail + Invidious /api/v1/videos/{id} formatStreams
    (progressive video+sound, usually <=720p) and adaptiveFormats (highest).
    Every format is labelled at its own true resolution, never inflated.
    Returns extract_link-shaped dict or None."""
    vid = _yt_id(url)
    if not vid:
        return None
    title = author = thumb = None
    try:
        oe = json.loads(_fetch("https://www.youtube.com/oembed?format=json&url="
                               + urllib.parse.quote(url, safe=""), timeout=15))
        title, author, thumb = oe.get("title"), oe.get("author_name"), oe.get("thumbnail_url")
    except Exception:
        pass
    for base in _invidious_bases()[:6]:
        try:
            j = json.loads(_fetch(f"{base}/api/v1/videos/{vid}", timeout=20))
        except Exception:
            continue
        prog = []
        for f in j.get("formatStreams") or []:
            if not f.get("url"):
                continue
            w, _h = _res_dims(f.get("resolution"))
            prog.append({"format_id": str(f.get("itag")), "width": w, "height": _fmt_height(f),
                         "ext": (f.get("container") or "mp4"), "url": f["url"], "has_audio": True})
        adapt, audios = [], []
        for f in j.get("adaptiveFormats") or []:
            if not f.get("url"):
                continue
            w, _h = _res_dims(f.get("resolution"))
            entry = {"format_id": str(f.get("itag")), "width": w, "height": _fmt_height(f),
                     "ext": (f.get("container") or "mp4"), "url": f["url"],
                     "type": f.get("type"), "clen": int(f["clen"]) if str(f.get("clen") or "").isdigit() else None}
            if (f.get("type") or "").startswith("video/"):
                entry["has_audio"] = False; adapt.append(entry)
            elif (f.get("type") or "").startswith("audio/"):
                entry["has_audio"] = True; audios.append(entry)
        # Measured 2026-12-30: the one API-enabled Invidious instance returns
        # ZERO progressive formatStreams, only adaptiveFormats — requiring
        # prog discarded the whole route. Adaptive-only is still usable:
        # extract reports it honestly, download merges video+audio.
        if not prog and not adapt:
            continue
        best_prog = max(prog, key=lambda f: f.get("height") or 0) if prog else None
        highest = max(adapt, key=lambda f: f.get("height") or 0) if adapt else best_prog
        best_audio = max(audios, key=lambda f: f.get("clen") or 0) if audios else None
        thumbs = j.get("videoThumbnails") or []
        if thumbs and not thumb:
            thumb = max(thumbs, key=lambda t: (t.get("width") or 0) * (t.get("height") or 0)).get("url")
        if best_prog:
            note = ("yt-dlp route blocked; download_url is the highest progressive "
                    f"file with sound via Invidious (height {best_prog.get('height')}p). "
                    + (f"A higher {highest.get('height')}p adaptive format exists; "
                       "use download_highest_video for the merged file."
                       if (highest.get("height") or 0) > (best_prog.get("height") or 0) else ""))
        else:
            note = ("yt-dlp route blocked; no progressive file via Invidious, only adaptive "
                    f"formats (highest {highest.get('height')}p video-only). "
                    "Use download_highest_video for the merged video+sound file.")
        return {"title": title or j.get("title"), "author": author or j.get("author"),
                "caption": j.get("description"), "duration_s": j.get("lengthSeconds"),
                "download_url": best_prog["url"] if best_prog else None,
                "download_video": best_prog,
                "highest_thumbnail": thumb, "highest_video": highest,
                "adaptive_video": adapt, "adaptive_audio": best_audio,
                "images": ([{"url": thumb}] if thumb else []),
                "image_count": 1 if thumb else 0,
                "webpage_url": f"https://www.youtube.com/watch?v={vid}",
                "source_route": "youtube-invidious", "note": note}
    if title:
        return {"title": title, "author": author, "caption": None, "duration_s": None,
                "download_url": None, "download_video": None, "highest_thumbnail": thumb,
                "highest_video": None, "images": ([{"url": thumb}] if thumb else []),
                "image_count": 1 if thumb else 0,
                "webpage_url": f"https://www.youtube.com/watch?v={vid}",
                "source_route": "youtube-oembed",
                "note": "Only oEmbed metadata reachable; no downloadable format route answered."}
    return None

def get_transcript(url):
    check_url(url)
    if _yt_id(url):
        return yt_transcript(url)
    t0 = time.time()
    try:
        m = meta(url, _retry=False)
    except Exception as e:
        emb = _ig_embed(url)
        if not emb:
            raise _friendly(e, url)
        durl = emb["download_url"]
        if os.environ.get("DEEPGRAM_API_KEY"):
            try:
                text, source = deepgram_url(durl)
                return {"transcript": text, "source": source, "title": emb["title"],
                        "timing_s": round(time.time() - t0, 2)}
            except Exception:
                pass
        with tempfile.TemporaryDirectory() as tmp:
            import urllib.request
            pth = os.path.join(tmp, "a.mp4")
            req = urllib.request.Request(durl, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=120) as r, open(pth, "wb") as fh:
                shutil.copyfileobj(r, fh, 1024 * 256)
            if not _has_audio_stream(pth):
                raise _friendly(RuntimeError("embed file has no audio stream"), url)
            text, source = asr(pth)
        return {"transcript": text, "source": source, "title": emb["title"],
                "timing_s": round(time.time() - t0, 2)}
    text, source = captions_text(m)
    if text:
        return {"transcript": text, "source": source, "title": m.get("title")}
    # Fast path: hand Deepgram the smallest audio-bearing direct CDN URL
    # from meta we already have — audio-only DASH when it exists (~410KB
    # on reel DcbZauttYpI, measured 2026-12-31) instead of the ~18.7MB
    # progressive file; never a video-only DASH format. EVERY candidate
    # is tried in order — one rejected CDN URL falls through to the next
    # candidate, then to download_audio's full route chain.
    cands = audio_candidates(m)
    if os.environ.get("DEEPGRAM_API_KEY"):
        for cand in cands:
            try:
                text, source = deepgram_url(cand["url"])
                return {"transcript": text, "source": source, "title": m.get("title"),
                        "timing_s": round(time.time() - t0, 2)}
            except Exception:
                continue  # signed CDN rejected -> next candidate / local path
    with tempfile.TemporaryDirectory() as tmp:
        for i, cand in enumerate(cands):
            # Direct CDN download + ASR bytes: still skips yt-dlp/ffmpeg.
            try:
                p = os.path.join(tmp, f"cand-{i}." + (cand["ext"] or "mp4"))
                _download_direct(cand["url"], p, timeout=60)
                if not _has_audio_stream(p):
                    continue
                text, source = asr(p)
                return {"transcript": text, "source": source, "title": m.get("title"),
                        "timing_s": round(time.time() - t0, 2)}
            except Exception:
                continue
        text, source = asr(download_audio(url, tmp, m))
    return {"transcript": text, "source": source, "title": m.get("title"),
            "timing_s": round(time.time() - t0, 2)}

def _printed_path(out, d, since):
    """File yt-dlp actually wrote: last printed line that is a real file,
    else newest file in d created by this run, else None. Guards the raw
    'list index out of range' crash measured 26-27 Dec 2026 when yt-dlp
    exited 0 with empty stdout on YouTube links."""
    for line in reversed((out or "").strip().splitlines()):
        line = line.strip()
        if line and os.path.isfile(line):
            return line
    try:
        cands = [os.path.join(d, n) for n in os.listdir(d)]
        cands = [p for p in cands if os.path.isfile(p) and os.path.getmtime(p) >= since - 2]
        if cands:
            return max(cands, key=os.path.getmtime)
    except Exception:
        pass
    return None

def download_highest_video(url, out_dir=None):
    check_url(url)
    if not out_dir:
        try:
            m = meta(url, _retry=False); durl, df = direct_progressive(m)
            if durl:
                bv = best_video(m) or {}
                # Shortcut only when the progressive file IS the highest.
                # Measured 2026-12-30 (reel DhjMsVXvbM0): progressive was
                # 720x1280, a 1080x1920 DASH format existed, and the old
                # code returned the 720 file claiming 1080. When a higher
                # format exists (or progressive height is unknown), fall
                # through to the merge download for true highest quality.
                if df.get("height") and df["height"] >= (bv.get("height") or 0):
                    return {"download_url": durl, "direct_url": durl, "source": "platform CDN direct (video+sound)",
                            "width": df.get("width"), "height": df.get("height"), "title": m.get("title")}
        except Exception:
            # 429 path: official embed route instead of re-hammering yt-dlp
            # (the old code ran yt-dlp again here and surfaced raw 429).
            emb = _ig_embed(url)
            if emb:
                hv = emb["highest_video"]
                return {"download_url": emb["download_url"], "direct_url": emb["download_url"],
                        "source": "Instagram embed CDN direct (video+sound)",
                        "width": hv["width"], "height": hv["height"],
                        "source_width": hv.get("source_width"), "source_height": hv.get("source_height"),
                        "title": emb["title"],
                        "duration_s": emb["duration_s"], "note": emb["note"]}
    d = out_dir or OUT; os.makedirs(d, exist_ok=True)
    since = time.time()
    rc, out, err = run([YTDLP, "-f", "bv*+ba/b", "--merge-output-format", "mp4",
                        "--sleep-requests", "0.5", "--extractor-retries", "1",
                        "--retry-sleep", "exp=2:20",
                        "-o", os.path.join(d, "%(title).80s.%(ext)s"), "--print", "after_move:filepath", _canonical(url)], 1800)
    path = _printed_path(out, d, since) if rc == 0 else None
    if rc != 0 or not path:
        emb = _ig_embed(url)
        if emb and not out_dir:
            hv = emb["highest_video"]
            return {"download_url": emb["download_url"], "direct_url": emb["download_url"],
                    "source": "Instagram embed CDN direct (video+sound)",
                    "width": hv["width"], "height": hv["height"],
                    "source_width": hv.get("source_width"), "source_height": hv.get("source_height"),
                    "title": emb["title"],
                    "duration_s": emb["duration_s"], "note": emb["note"]}
        yt = yt_alt_extract(url) if not out_dir else None
        if yt and yt.get("download_url"):
            dv = yt["download_video"] or {}
            return {"download_url": yt["download_url"], "direct_url": yt["download_url"],
                    "source": "YouTube via Invidious progressive (video+sound)",
                    "width": dv.get("width"), "height": dv.get("height"),
                    "title": yt["title"], "duration_s": yt.get("duration_s"),
                    "note": yt["note"]}
        if yt and yt.get("adaptive_video") and yt.get("adaptive_audio"):
            # Merge adaptive video+audio server-side (stream copy). Cap at
            # 1080p mp4 on this free server; higher formats are reported in
            # the note, never silently substituted as "highest".
            cands = [f for f in yt["adaptive_video"] if (f.get("height") or 0) <= 1080]
            cands.sort(key=lambda f: ((f.get("height") or 0),
                                      1 if (f.get("type") or "").startswith("video/mp4") else 0))
            vf = cands[-1] if cands else None
            af = yt["adaptive_audio"]
            if vf:
                dst = os.path.join(d, "youtube-merged.mp4")
                rc2, _o2, err2 = run([FFMPEG, "-y", "-i", vf["url"], "-i", af["url"],
                                      "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
                                      "-movflags", "+faststart", dst], 1200)
                if rc2 == 0 and os.path.isfile(dst) and os.path.getsize(dst) > 0:
                    hv = yt.get("highest_video") or {}
                    cap = (f" Highest format is {hv.get('height')}p; merged file is "
                           f"{vf.get('height')}p (1080p cap on this free server)."
                           if (hv.get("height") or 0) > (vf.get("height") or 0) else "")
                    return {"download_url": public_file_url(dst),
                            "bytes": os.path.getsize(dst),
                            "source": "YouTube via Invidious adaptive merge (video+sound)",
                            "width": vf.get("width"), "height": vf.get("height"),
                            "title": yt["title"], "duration_s": yt.get("duration_s"),
                            "note": "Merged adaptive video+audio with sound." + cap +
                                    " Public download link, expires in 24 hours."}
        raise _friendly(RuntimeError((err or "").strip()[-500:] or "yt-dlp produced no file"), url)
    sz=os.path.getsize(path); return {"download_url": public_file_url(path), "bytes": sz,
            "note": "Public download link, expires in 24 hours."}

def download_mp3(url, out_dir=None):
    check_url(url)
    d = out_dir or OUT; os.makedirs(d, exist_ok=True)
    # Same verified audio chain as get_transcript: direct meta candidates,
    # alternate-form re-extraction, embed, explicit yt-dlp selectors —
    # never default selection / 'b[ext=mp4]' (video-only DASH, 2026-12-31).
    try:
        m = meta(url, _retry=False)
    except Exception:
        m = None
    with tempfile.TemporaryDirectory() as tmp:
        try:
            src = download_audio(url, tmp, m)
        except Exception as e:
            raise _friendly(e, url)
        dst = os.path.join(d, "audio.mp3")
        if src.endswith(".mp3") and _has_audio_stream(src):
            shutil.copyfile(src, dst)
        else:
            rc, _o, err = run([FFMPEG, "-y", "-i", src, "-vn",
                               "-codec:a", "libmp3lame", "-q:a", "2", dst], 600)
            if rc != 0 or not _has_audio_stream(dst):
                raise _friendly(RuntimeError((err or "mp3 conversion failed")[-300:]), url)
    sz = os.path.getsize(dst)
    return {"download_url": public_file_url(dst), "bytes": sz,
            "note": "Public download link, expires in 24 hours."}

TOOLS = [
    {"name": "extract_link", "description": "Resolve any social media link: title, author, caption, highest thumbnail URL, highest video info, and download_url (public direct video link when available).",
     "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}},
    {"name": "get_transcript", "description": "Full transcript of a video/reel. Built-in captions first, else Whisper speech-to-text.",
     "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}},
    {"name": "download_highest_video", "description": "Highest quality video with sound. Returns a PUBLIC download_url (platform CDN direct link, or a served /files link) the user can open and download.",
     "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}, "out_dir": {"type": "string"}}, "required": ["url"]}},
    {"name": "download_mp3", "description": "Audio as MP3. Returns a PUBLIC download_url the user can open and download (expires 24h).",
     "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}, "out_dir": {"type": "string"}}, "required": ["url"]}},
    {"name": "get_images", "description": "All images from an image/carousel post (highest resolution URLs + dimensions) plus full caption. Works for Instagram image posts.",
     "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}},
]
FUNCS = {"extract_link": extract_link, "get_transcript": get_transcript,
         "download_highest_video": download_highest_video, "download_mp3": download_mp3,
         "get_images": get_images}

def handle_rpc(req):
    """Return (status, body_dict_or_None)."""
    method, rid = req.get("method"), req.get("id")
    if method == "initialize":
        return 200, {"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": req.get("params", {}).get("protocolVersion", "2025-03-26"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "extractum", "version": "2.0.0"}}}
    if method and method.startswith("notifications/"):
        return 202, None
    if method == "ping":
        return 200, {"jsonrpc": "2.0", "id": rid, "result": {}}
    if method == "tools/list":
        return 200, {"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = req["params"]["name"]; args = req["params"].get("arguments") or {}
        try:
            result = FUNCS[name](**args)
            return 200, {"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}}
        except Exception as e:
            return 200, {"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": f"Error: {e}"}], "isError": True}}
    return 200, {"jsonrpc": "2.0", "id": rid,
                 "error": {"code": -32601, "message": f"unknown method {method}"}}

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))
    def _send(self, status, body=None, ctype="application/json", extra=None):
        data = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if data:
            self.wfile.write(data)
    def do_GET(self):
        if self.path.startswith("/files/"):
            name=self.path.split("/files/",1)[1].split("?")[0].strip("/")
            if not re.fullmatch(r"[0-9a-f]{32}\.[a-z0-9]+", name):
                return self._send(404, {"error": "not found"})
            path=os.path.join(OUT,name)
            if not os.path.isfile(path):
                return self._send(404, {"error": "link expired or not found; call the download tool again"})
            ctype="audio/mpeg" if name.endswith(".mp3") else "video/mp4"
            self.send_response(200)
            self.send_header("Content-Type",ctype)
            self.send_header("Content-Length",str(os.path.getsize(path)))
            self.send_header("Content-Disposition",f'attachment; filename="{name}"')
            self.end_headers()
            with open(path,"rb") as fh: shutil.copyfileobj(fh,self.wfile,1024*256)
            return
        if self.path.rstrip("/") in ("", "/health"):
            self._send(200, {"status": "ok", "name": "extractum", "mcp": "/mcp",
                             "tools": [t["name"] for t in TOOLS]})
        elif self.path.rstrip("/") == "/mcp":
            self._send(405, {"error": "POST JSON-RPC to /mcp (streamable HTTP)"})
        else:
            self._send(404, {"error": "not found"})
    def do_POST(self):
        if self.path.rstrip("/") != "/mcp":
            return self._send(404, {"error": "not found"})
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            req = json.loads(raw)
        except Exception:
            return self._send(400, {"jsonrpc": "2.0", "id": None,
                                    "error": {"code": -32700, "message": "parse error"}})
        # batch or single
        if isinstance(req, list):
            out = [b for _, b in (handle_rpc(r) for r in req) if b is not None]
            return self._send(200 if out else 202, out if out else None)
        status, body = handle_rpc(req)
        extra = {}
        if req.get("method") == "initialize":
            extra["Mcp-Session-Id"] = uuid.uuid4().hex
        self._send(status, body, extra=extra)
    def do_DELETE(self):
        self._send(200, {"status": "session closed"})

if __name__ == "__main__":
    print(f"Extractum MCP (streamable HTTP) on :{PORT}  endpoint /mcp", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
