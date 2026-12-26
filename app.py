import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.parse
import urllib.request
from urllib.parse import quote

from fastapi import BackgroundTasks, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse

app = FastAPI(title="ESP32-S3 YouTube to AVI API", version="1.1.0")

PRESETS = {
    "hd": {"w": 480, "h": 320, "fps": 30, "q": "10"},
    "smooth": {"w": 320, "h": 214, "fps": 30, "q": "10"},
}

COOKIES_PATH = "/tmp/yt_cookies.txt"
UA_BROWSER = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def ensure_cookies_file() -> str | None:
    b64 = os.environ.get("YTDLP_COOKIES_B64", "").strip()
    if not b64:
        return None
    if not os.path.exists(COOKIES_PATH):
        try:
            with open(COOKIES_PATH, "wb") as f:
                f.write(base64.b64decode(b64))
        except Exception:
            return None
    return COOKIES_PATH


def ytdlp_base_args(player_clients: str | None = None) -> list[str]:
    args = ["yt-dlp", "--no-warnings", "--no-playlist"]
    if player_clients:
        args.extend(["--extractor-args", f"youtube:player_client={player_clients}"])
    ck = ensure_cookies_file()
    if ck:
        args.extend(["--cookies", ck])
    return args


def sanitize_filename(name: str) -> str:
    clean = re.sub(r'[\\/:*?"<>|]+', " ", name or "video").strip()
    clean = re.sub(r"\s+", " ", clean)
    return (clean[:80] or "video") + ".avi"


def validate_vid(v: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{6,20}", v):
        raise HTTPException(status_code=400, detail="Video ID không hợp lệ")
    return v


def parse_duration_text(text: str) -> int:
    if not text:
        return 0
    parts = [p for p in text.strip().split(":") if p.isdigit()]
    if not parts:
        return 0
    total = 0
    for p in parts:
        total = total * 60 + int(p)
    return total


def extract_video_renderers(obj, out: list[dict], limit: int) -> None:
    if len(out) >= limit:
        return
    if isinstance(obj, dict):
        vr = obj.get("videoRenderer")
        if isinstance(vr, dict) and vr.get("videoId"):
            vid = vr["videoId"]
            title_obj = vr.get("title") or {}
            title = title_obj.get("simpleText") or "".join(
                r.get("text", "") for r in (title_obj.get("runs") or [])
            )
            owner_obj = vr.get("ownerText") or vr.get("longBylineText") or {}
            channel = owner_obj.get("simpleText") or "".join(
                r.get("text", "") for r in (owner_obj.get("runs") or [])
            )
            dur_obj = vr.get("lengthText") or {}
            dur_text = dur_obj.get("simpleText") or "".join(
                r.get("text", "") for r in (dur_obj.get("runs") or [])
            )
            if title:
                out.append({
                    "id": vid,
                    "title": title.strip(),
                    "channel": channel.strip(),
                    "duration_sec": parse_duration_text(dur_text),
                    "duration_text": dur_text.strip() or "--:--",
                    "thumbnail": f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg",
                })
                return
        for v in obj.values():
            extract_video_renderers(v, out, limit)
            if len(out) >= limit:
                return
    elif isinstance(obj, list):
        for item in obj:
            extract_video_renderers(item, out, limit)
            if len(out) >= limit:
                return


def search_via_innertube(q: str, limit: int) -> list[dict]:
    payload = json.dumps({
        "context": {
            "client": {
                "clientName": "WEB",
                "clientVersion": "2.20250101.00.00",
                "hl": "vi",
                "gl": "VN",
            }
        },
        "query": q,
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://www.youtube.com/youtubei/v1/search?prettyPrint=false",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": UA_BROWSER,
            "Accept-Language": "vi-VN,vi;q=0.9,en;q=0.8",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=12) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="ignore"))
    items: list[dict] = []
    extract_video_renderers(data, items, limit)
    return items


def search_via_yt_html(q: str, limit: int) -> list[dict]:
    url = f"https://www.youtube.com/results?search_query={urllib.parse.quote_plus(q)}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA_BROWSER,
            "Accept-Language": "vi-VN,vi;q=0.9,en;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=12) as resp:
        html = resp.read().decode("utf-8", errors="ignore")
    m = re.search(r"var\s+ytInitialData\s*=\s*(\{.*?\});\s*</script>", html, re.S)
    if not m:
        return []
    data = json.loads(m.group(1))
    items: list[dict] = []
    extract_video_renderers(data, items, limit)
    return items


def search_via_ytdlp(q: str, limit: int) -> list[dict]:
    cmd = ytdlp_base_args(None) + ["--flat-playlist", "--dump-single-json", f"ytsearch{limit}:{q}"]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if not res.stdout.strip():
        raise RuntimeError((res.stderr or "yt-dlp search failed").strip().splitlines()[-1])
    data = json.loads(res.stdout)
    items: list[dict] = []
    for e in data.get("entries") or []:
        vid = e.get("id")
        if not vid:
            continue
        dur = e.get("duration") or 0
        mins, secs = divmod(int(dur), 60)
        items.append({
            "id": vid,
            "title": e.get("title") or vid,
            "channel": e.get("channel") or e.get("uploader") or "",
            "duration_sec": int(dur),
            "duration_text": f"{mins:02d}:{secs:02d}" if dur else "--:--",
            "thumbnail": f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg",
        })
    return items[:limit]


def build_ffmpeg_avi_cmd(
    input_src: str,
    output_dst: str,
    preset: str,
    pipe_out: bool = False,
    start_sec: int = 0,
) -> list[str]:
    p = PRESETS[preset]
    vf = (
        f"scale={p['w']}:{p['h']}:force_original_aspect_ratio=decrease,"
        f"pad={p['w']}:{p['h']}:(ow-iw)/2:(oh-ih)/2,fps={p['fps']}"
    )
    cmd = ["ffmpeg", "-loglevel", "error", "-y"]
    if start_sec > 0:
        cmd.extend(["-ss", str(start_sec)])
    cmd.extend([
        "-i", input_src,
        "-vf", vf,
        "-c:v", "mjpeg",
        "-q:v", p["q"],
        "-c:a", "pcm_s16le",
        "-ar", "16000",
        "-ac", "1",
    ])
    if pipe_out:
        cmd.extend(["-f", "avi", "pipe:1"])
    else:
        cmd.append(output_dst)
    return cmd


def short_err(stderr: str, fallback: str) -> str:
    lines = [ln.strip() for ln in (stderr or "").splitlines() if ln.strip()]
    return lines[-1][:200] if lines else fallback


@app.get("/health")
def health():
    return {
        "status": "ok",
        "version": "1.1.0",
        "ffmpeg": shutil.which("ffmpeg") is not None,
        "yt_dlp": shutil.which("yt-dlp") is not None,
        "cookies_configured": bool(os.environ.get("YTDLP_COOKIES_B64", "").strip()),
        "presets": list(PRESETS.keys()),
    }


@app.get("/api/video/search")
def search_youtube(
    q: str = Query(..., min_length=1, max_length=120),
    limit: int = Query(8, ge=1, le=15),
):
    errors = []
    for name, fn in [
        ("innertube", search_via_innertube),
        ("yt_html", search_via_yt_html),
        ("yt_dlp", search_via_ytdlp),
    ]:
        try:
            items = fn(q, limit)
            if items:
                return {"query": q, "source": name, "count": len(items), "results": items}
        except Exception as exc:
            errors.append(f"{name}: {exc}")

    raise HTTPException(
        status_code=502,
        detail="Không tìm được video YouTube (" + "; ".join(errors)[:240] + ")",
    )


@app.get("/api/video/download")
def download_avi(
    background_tasks: BackgroundTasks,
    v: str = Query(...),
    preset: str = Query("hd", pattern="^(hd|smooth)$"),
    title: str = Query("video"),
    start: int = Query(0, ge=0, le=36000),
):
    vid = validate_vid(v)
    url = f"https://www.youtube.com/watch?v={vid}"

    tmpdir = tempfile.mkdtemp(prefix="esp32_avi_")
    raw_path = os.path.join(tmpdir, "src.mp4")
    avi_path = os.path.join(tmpdir, "out.avi")

    try:
        last_err = ""
        downloaded = False
        for clients in ("tv_embedded,web", "android,web", None):
            dl_cmd = ytdlp_base_args(clients) + [
                "-f", "best[height<=360][ext=mp4]/best[height<=360]/worst",
                "-o", raw_path,
                url,
            ]
            dl = subprocess.run(dl_cmd, capture_output=True, text=True, timeout=120)
            if dl.returncode == 0 and os.path.exists(raw_path):
                downloaded = True
                break
            last_err = short_err(dl.stderr, "Không tải được nguồn YouTube")

        if not downloaded:
            raise HTTPException(status_code=502, detail=f"Không tải được nguồn YouTube: {last_err}")

        ff_cmd = build_ffmpeg_avi_cmd(raw_path, avi_path, preset, pipe_out=False, start_sec=start)
        ff = subprocess.run(ff_cmd, capture_output=True, text=True, timeout=180)
        if ff.returncode != 0 or not os.path.exists(avi_path):
            raise HTTPException(status_code=500, detail=f"Lỗi chuyển đổi FFmpeg: {short_err(ff.stderr, 'ffmpeg error')}")
    except Exception:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise

    filename = sanitize_filename(title)
    background_tasks.add_task(shutil.rmtree, tmpdir, True)
    return FileResponse(
        avi_path,
        media_type="video/x-msvideo",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
            "X-Video-Title-UTF8": quote(title or vid),
            "X-Video-Start-Sec": str(start),
        },
    )


@app.get("/api/video/stream")
def stream_avi(
    v: str = Query(...),
    preset: str = Query("smooth", pattern="^(hd|smooth)$"),
    start: int = Query(0, ge=0, le=36000),
):
    vid = validate_vid(v)
    url = f"https://www.youtube.com/watch?v={vid}"

    direct_url = ""
    last_err = ""
    for clients in ("tv_embedded,web", "android,web", None):
        get_url = subprocess.run(
            ytdlp_base_args(clients) + ["-g", "-f", "best[height<=360]/worst", url],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if get_url.returncode == 0 and get_url.stdout.strip():
            direct_url = get_url.stdout.strip().splitlines()[0]
            break
        last_err = short_err(get_url.stderr, "Không lấy được luồng YouTube")

    if not direct_url:
        raise HTTPException(status_code=502, detail=f"Không lấy được luồng YouTube: {last_err}")

    ff_cmd = build_ffmpeg_avi_cmd(direct_url, "", preset, pipe_out=True, start_sec=start)

    def iter_stream():
        proc = subprocess.Popen(ff_cmd, stdout=subprocess.PIPE)
        try:
            while True:
                chunk = proc.stdout.read(32768)
                if not chunk:
                    break
                yield chunk
        finally:
            proc.kill()
            proc.wait()

    return StreamingResponse(
        iter_stream(),
        media_type="video/x-msvideo",
        headers={"X-Video-Start-Sec": str(start)},
    )


@app.get("/", response_class=HTMLResponse)
def home():
    return """<!doctype html>
<html lang="vi">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>YouTube sang AVI cho ESP32-S3</title>
<style>
  body{font-family:system-ui,sans-serif;background:#FFF0F5;color:#4A1D33;margin:0;padding:18px}
  .wrap{max-width:720px;margin:auto}
  h2{color:#DB2777;margin:0 0 12px}
  .bar{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:16px}
  input,select,button{padding:10px 14px;border-radius:12px;border:1px solid #F9A8D4;font-size:15px}
  input{flex:1;min-width:200px}
  button{background:#EC4899;color:#fff;border:none;cursor:pointer;font-weight:600}
  button:hover{background:#DB2777}
  .card{display:flex;gap:12px;background:#fff;border:1px solid #FBCFE8;border-radius:14px;padding:10px;margin-bottom:10px;align-items:center}
  .card img{width:120px;height:68px;object-fit:cover;border-radius:8px;flex-shrink:0}
  .info{flex:1;min-width:0}
  .title{font-weight:600;margin-bottom:4px;word-break:break-word}
  .meta{font-size:13px;color:#9D4D72;margin-bottom:8px}
  .btn-dl{display:inline-block;background:#F472B6;color:#fff;text-decoration:none;padding:6px 12px;border-radius:10px;font-size:13px;font-weight:600}
</style>
</head>
<body>
<div class="wrap">
  <h2>Tìm YouTube &amp; chuyển AVI cho ESP32-S3</h2>
  <div class="bar">
    <input id="q" placeholder="Nhập tên video YouTube..." onkeydown="if(event.key==='Enter')go()">
    <select id="preset">
      <option value="hd">480x320 · 30fps (Nét)</option>
      <option value="smooth">320x214 · 30fps (Siêu mượt)</option>
    </select>
    <button onclick="go()">Tìm kiếm</button>
  </div>
  <div id="status"></div>
  <div id="list"></div>
</div>
<script>
function esc(s){
  return String(s||'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
async function go(){
  const q = document.getElementById('q').value.trim();
  if(!q) return;
  const preset = document.getElementById('preset').value;
  document.getElementById('status').textContent = 'Đang tìm trên YouTube...';
  document.getElementById('list').innerHTML = '';
  try{
    const r = await fetch('/api/video/search?q=' + encodeURIComponent(q));
    const d = await r.json().catch(()=>({}));
    if(!r.ok) throw new Error(d.detail || ('HTTP ' + r.status));
    document.getElementById('status').textContent = 'Tìm thấy ' + (d.count || 0) + ' video:';
    const box = document.getElementById('list');
    (d.results || []).forEach(v => {
      const dl = '/api/video/download?v=' + encodeURIComponent(v.id)
               + '&preset=' + encodeURIComponent(preset)
               + '&title=' + encodeURIComponent(v.title);
      const el = document.createElement('div');
      el.className = 'card';
      el.innerHTML = `<img src="${esc(v.thumbnail)}" alt=""><div class="info">
        <div class="title">${esc(v.title)}</div>
        <div class="meta">${esc(v.channel)} · ${esc(v.duration_text)}</div>
        <a class="btn-dl" href="${dl}">Tải AVI cho ESP32-S3</a>
      </div>`;
      box.appendChild(el);
    });
  }catch(e){
    document.getElementById('status').textContent = 'Lỗi tìm kiếm: ' + e.message;
  }
}
</script>
</body>
</html>"""
