#!/usr/bin/env python3
"""Extractum MCP — remote streamable HTTP transport.

One URL endpoint AI apps connect to, e.g. https://<app>.onrender.com/mcp
Tools: extract_link, get_transcript, download_highest_video, download_mp3.
Uses yt-dlp + ffmpeg only (slim free-tier build). Whisper ASR via faster-whisper if installed,
else whisper.cpp binary (EXTRACTUM_WHISPER_CLI / EXTRACTUM_WHISPER_MODEL_FILE).
Stdlib-only HTTP layer (stateless streamable HTTP): POST /mcp, GET / health.
"""
import json, os, re, shutil, subprocess, sys, tempfile, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

YTDLP = shutil.which("yt-dlp") or os.path.expanduser("~/workspace/whisper-venv/bin/yt-dlp")
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
OUT = os.environ.get("EXTRACTUM_OUT", os.path.expanduser("~/extractum-downloads"))
PORT = int(os.environ.get("PORT", "8000"))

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
            "ext": b.get("ext"), "fps": b.get("fps"), "filesize": b.get("filesize") or b.get("filesize_approx")}

def extract_link(url):
    m = meta(url)
    return {"title": m.get("title"), "author": m.get("uploader") or m.get("channel"),
            "caption": m.get("description"), "duration_s": m.get("duration"),
            "highest_thumbnail": best_thumb(m), "highest_video": best_video(m),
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

def asr(audio):
    try:
        from faster_whisper import WhisperModel
        model = WhisperModel(os.environ.get("EXTRACTUM_WHISPER_MODEL", "base"), device="cpu", compute_type="int8")
        segs, info = model.transcribe(audio)
        return " ".join(s.text.strip() for s in segs), f"whisper:{info.language}"
    except Exception:
        pass
    cli = os.environ.get("EXTRACTUM_WHISPER_CLI") or os.path.expanduser("~/.cache/extractum-whisper/src/build/bin/whisper-cli")
    model = os.environ.get("EXTRACTUM_WHISPER_MODEL_FILE") or os.path.expanduser("~/.cache/extractum-whisper/ggml-base-q5_1.bin")
    if os.path.exists(cli) and os.path.exists(model):
        wav = audio + ".16k.wav"
        run([FFMPEG, "-y", "-i", audio, "-ar", "16000", "-ac", "1", wav], 300)
        rc, out, err = run([cli, "-m", model, "-f", wav, "-nt", "-l", "auto"], 900)
        if rc == 0 and out.strip():
            return out.strip(), "whisper.cpp"
    raise RuntimeError("No ASR available: pip install faster-whisper, or set EXTRACTUM_WHISPER_CLI + EXTRACTUM_WHISPER_MODEL_FILE")

def download_audio(url, tmp):
    rc, out, err = run([YTDLP, "-x", "--audio-format", "mp3", "-o", os.path.join(tmp, "a.%(ext)s"), url], 600)
    if rc != 0:
        raise RuntimeError(f"audio download failed: {err.strip()[-500:]}")
    return os.path.join(tmp, "a.mp3")

def get_transcript(url):
    m = meta(url)
    text, source = captions_text(m)
    if text:
        return {"transcript": text, "source": source, "title": m.get("title")}
    with tempfile.TemporaryDirectory() as tmp:
        text, source = asr(download_audio(url, tmp))
    return {"transcript": text, "source": source, "title": m.get("title")}

def download_highest_video(url, out_dir=None):
    d = out_dir or OUT; os.makedirs(d, exist_ok=True)
    rc, out, err = run([YTDLP, "-f", "bv*+ba/b", "--merge-output-format", "mp4",
                        "-o", os.path.join(d, "%(title).80s.%(ext)s"), "--print", "after_move:filepath", url], 1800)
    if rc != 0:
        raise RuntimeError(f"download failed: {err.strip()[-500:]}")
    path = out.strip().splitlines()[-1]
    return {"path": path, "bytes": os.path.getsize(path)}

def download_mp3(url, out_dir=None):
    d = out_dir or OUT; os.makedirs(d, exist_ok=True)
    rc, out, err = run([YTDLP, "-x", "--audio-format", "mp3",
                        "-o", os.path.join(d, "%(title).80s.%(ext)s"), "--print", "after_move:filepath", url], 900)
    if rc != 0:
        raise RuntimeError(f"mp3 failed: {err.strip()[-500:]}")
    path = out.strip().splitlines()[-1]
    return {"path": path, "bytes": os.path.getsize(path)}

TOOLS = [
    {"name": "extract_link", "description": "Resolve any social media link: title, author, caption, highest thumbnail URL, highest video info.",
     "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}},
    {"name": "get_transcript", "description": "Full transcript of a video/reel. Built-in captions first, else Whisper speech-to-text.",
     "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}},
    {"name": "download_highest_video", "description": "Download highest available quality video with sound (merged MP4) on the server.",
     "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}, "out_dir": {"type": "string"}}, "required": ["url"]}},
    {"name": "download_mp3", "description": "Download audio as MP3 on the server.",
     "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}, "out_dir": {"type": "string"}}, "required": ["url"]}},
]
FUNCS = {"extract_link": extract_link, "get_transcript": get_transcript,
         "download_highest_video": download_highest_video, "download_mp3": download_mp3}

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
