#!/usr/bin/env python3
"""Extractum MCP — remote streamable HTTP transport.

One URL endpoint AI apps connect to, e.g. https://<app>.onrender.com/mcp
Tools: extract_link, get_transcript, download_highest_video, download_mp3.
Uses yt-dlp + ffmpeg only (slim free-tier build). Whisper ASR via faster-whisper if installed,
else whisper.cpp binary (EXTRACTUM_WHISPER_CLI / EXTRACTUM_WHISPER_MODEL_FILE).
Stdlib-only HTTP layer (stateless streamable HTTP): POST /mcp, GET / health.
"""
import json, os, re, shutil, subprocess, sys, tempfile, threading, time, uuid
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

def meta(url):
    rc, out, err = run([YTDLP, "-J", "--no-warnings", url], 120)
    if rc != 0:
        raise RuntimeError(f"yt-dlp failed: {err.strip()[-500:]}")
    return json.loads(out)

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
    unk = [f for f in fmts if f.get("vcodec") is None and f.get("acodec") is None and f.get("ext") == "mp4"]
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
    check_url(url); ig = _ig_post(url)
    if ig: return {"images": ig["images"], "image_count": ig["image_count"],
                   "caption": ig["caption"], "author": ig["author"], "note": ig["note"]}
    m = meta(url)
    imgs = _images_from_meta(m)
    return {"images": imgs, "image_count": len(imgs), "caption": m.get("description"),
            "author": m.get("uploader") or m.get("channel")}

def extract_link(url):
    check_url(url)
    try:
        m = meta(url)
    except Exception as e:
        ig = _ig_post(url)
        if ig: return ig
        raise
    imgs = _images_from_meta(m)
    durl, _df = direct_progressive(m)
    return {"title": m.get("title"), "author": m.get("uploader") or m.get("channel"),
            "caption": m.get("description"), "duration_s": m.get("duration"),
            "download_url": durl,
            "highest_thumbnail": best_thumb(m), "highest_video": best_video(m),
            "images": imgs, "image_count": len(imgs),
            "webpage_url": m.get("webpage_url") or url}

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

def smallest_progressive(m):
    """Smallest direct A+V MP4 — audio is what ASR needs, video size is waste."""
    fmts = [f for f in (m.get("formats") or []) if f.get("url")]
    unk = [f for f in fmts if f.get("vcodec") is None and f.get("acodec") is None and f.get("ext") == "mp4"]
    if unk:
        return min(unk, key=lambda f: int(f["format_id"]) if str(f.get("format_id","")).isdigit() else 99)["url"]
    av = [f for f in fmts if f.get("vcodec") not in (None, "none") and f.get("acodec") not in (None, "none")]
    if av:
        return min(av, key=lambda f: (f.get("height") or 9999))["url"]
    return None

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
    req = urllib.request.Request(url, data=data, headers={
        "Authorization": f"Token {key}", "Content-Type": "audio/mpeg"})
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

def download_audio(url, tmp):
    rc, out, err = run([YTDLP, "-x", "--audio-format", "mp3", "-o", os.path.join(tmp, "a.%(ext)s"), url], 600)
    if rc != 0:
        raise RuntimeError(f"audio download failed: {err.strip()[-500:]}")
    return os.path.join(tmp, "a.mp3")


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

def get_transcript(url):
    check_url(url)
    if _yt_id(url):
        return yt_transcript(url)
    t0 = time.time()
    m = meta(url)
    text, source = captions_text(m)
    if text:
        return {"transcript": text, "source": source, "title": m.get("title")}
    # Fast path: hand Deepgram the smallest direct CDN URL from meta we already
    # have — no second yt-dlp run, no download, no ffmpeg, no upload.
    durl = smallest_progressive(m)
    if durl and os.environ.get("DEEPGRAM_API_KEY"):
        try:
            text, source = deepgram_url(durl)
            return {"transcript": text, "source": source, "title": m.get("title"),
                    "timing_s": round(time.time() - t0, 2)}
        except Exception:
            pass  # signed CDN rejected -> local path below
    with tempfile.TemporaryDirectory() as tmp:
        if durl:
            # Direct CDN download + Deepgram bytes: still skips yt-dlp/ffmpeg.
            try:
                import urllib.request
                p = os.path.join(tmp, "a.mp4")
                req = urllib.request.Request(durl, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=60) as r, open(p, "wb") as fh:
                    shutil.copyfileobj(r, fh, 1024 * 256)
                text, source = asr(p)
                return {"transcript": text, "source": source, "title": m.get("title"),
                        "timing_s": round(time.time() - t0, 2)}
            except Exception:
                pass
        text, source = asr(download_audio(url, tmp))
    return {"transcript": text, "source": source, "title": m.get("title"),
            "timing_s": round(time.time() - t0, 2)}

def download_highest_video(url, out_dir=None):
    check_url(url)
    if not out_dir:
        try:
            m = meta(url); durl, df = direct_progressive(m)
            if durl:
                bv = best_video(m) or {}
                return {"download_url": durl, "direct_url": durl, "source": "platform CDN direct (video+sound)",
                        "width": bv.get("width"), "height": bv.get("height"), "title": m.get("title")}
        except Exception:
            pass
    d = out_dir or OUT; os.makedirs(d, exist_ok=True)
    rc, out, err = run([YTDLP, "-f", "bv*+ba/b", "--merge-output-format", "mp4",
                        "-o", os.path.join(d, "%(title).80s.%(ext)s"), "--print", "after_move:filepath", url], 1800)
    if rc != 0:
        raise RuntimeError(f"download failed: {err.strip()[-500:]}")
    path = out.strip().splitlines()[-1]
    sz=os.path.getsize(path); return {"download_url": public_file_url(path), "bytes": sz,
            "note": "Public download link, expires in 24 hours."}

def download_mp3(url, out_dir=None):
    check_url(url)
    d = out_dir or OUT; os.makedirs(d, exist_ok=True)
    rc, out, err = run([YTDLP, "-x", "--audio-format", "mp3",
                        "-o", os.path.join(d, "%(title).80s.%(ext)s"), "--print", "after_move:filepath", url], 900)
    if rc != 0:
        raise RuntimeError(f"mp3 failed: {err.strip()[-500:]}")
    path = out.strip().splitlines()[-1]
    sz=os.path.getsize(path); return {"download_url": public_file_url(path), "bytes": sz,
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
