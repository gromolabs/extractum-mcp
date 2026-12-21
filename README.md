# Extractum MCP — Remote HTTP (one link for any AI)

Extractum as a **remote MCP server**: a single URL endpoint, like the Facebook
Ad Library MCP link. Any MCP-capable AI app connects to the link — no local
install, no command, no config file editing on the user's machine.

**Your MCP link will look like:**

```
https://extractum-mcp.onrender.com/mcp
```

(exact name depends on the Render service name you pick:
`https://<app>.onrender.com/mcp`)

## Tools

| Tool | What it does |
|---|---|
| `extract_link` | Resolve any social link: title, author, caption, highest thumbnail URL, highest video info |
| `get_transcript` | Full transcript — built-in captions first, else Whisper speech-to-text |
| `download_highest_video` | Highest available quality video with sound (merged MP4, saved on server) |
| `download_mp3` | Audio as MP3 (saved on server) |

## Deploy free on Render (exact steps)

1. Put this folder in a GitHub repo (upload the files: `server.py`,
   `Dockerfile`, `render.yaml`, `railway.json`, `requirements.txt`, `README.md`).
2. Go to https://render.com → sign up free (GitHub login works).
3. **New +** → **Blueprint** → connect the repo → Render reads `render.yaml`
   and creates the `extractum-mcp` web service on the **free** plan.
   (Or: **New +** → **Web Service** → pick repo → Runtime: **Docker** → Free.)
4. Wait for the build (first build installs yt-dlp + ffmpeg only (slim build,
   a few minutes)). When it says **Live**, your link is:

   ```
   https://extractum-mcp.onrender.com/mcp
   ```

5. Check it: open `https://extractum-mcp.onrender.com/` in a browser —
   you should see `{"status": "ok", ...}`.

Railway alternative: https://railway.app → New Project → Deploy from GitHub
repo → it reads `railway.json`/`Dockerfile` → Settings → Networking →
Generate Domain → your link is `https://<app>.up.railway.app/mcp`.

## Connect an AI app (using the URL)

Claude Desktop / Cursor / any MCP client that supports remote servers:

```json
{
  "mcpServers": {
    "extractum": {
      "url": "https://extractum-mcp.onrender.com/mcp"
    }
  }
}
```

Claude.ai (web): Settings → Connectors → Add custom connector →
paste `https://extractum-mcp.onrender.com/mcp`.

Then just ask the AI: *"Use extractum to get the transcript of <link>"*.

## Honest limits (free tier)

- Render free service **sleeps** when idle; first call after sleep takes
  ~30–60s to wake, then it's fast.
- Instagram/Facebook sometimes block datacenter IPs or demand login —
  public posts usually work; private posts never do.
- Downloads save on the server (`/tmp/extractum-downloads`), not on your
  phone — the tool returns the server path + size. For files on your own
  machine, use the local stdio version (`extractum-mcp.zip`).
- Caption tracks are instant when the platform provides them. ASR
  (speech-to-text for videos with no captions) is NOT bundled in this slim
  deploy — faster-whisper made the free-tier Docker build time out.
  `get_transcript` still works via captions; for ASR, run the local
  version or add faster-whisper back on a paid/bigger instance.

## Run locally (test)

```bash
pip install -r requirements.txt   # + ffmpeg on PATH
python3 server.py                 # http://localhost:8000/mcp
curl http://localhost:8000/
curl -X POST http://localhost:8000/mcp -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"test","version":"1.0"}}}'
```

Optional env var: `YOUTUBE_INNERTUBE_API_KEY` — if unset, the Innertube transcript route is skipped gracefully (timedtext + yt-dlp routes still run).
