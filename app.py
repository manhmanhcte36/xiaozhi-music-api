#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Xiaozhi Music API Cloud v1.0 (cho ESP32-S3 ES3C35P)
- Chay 24/7 mien phi tren Hugging Face Spaces (Docker, port 7860) hoac Render ($PORT).
- Tim nhac Viet/Quoc te bang yt-dlp (tu dong thu YouTube -> SoundCloud neu IP cloud bi YouTube chan bot).
- Chuyen doi sang MP3 128kbps 44.1kHz chuan cho bo giai ma MP3 tren ESP32-S3, co bo nho dem (cache).
- Ho tro bien moi truong YT_COOKIES (tuy chon) neu muon dang nhap cookies YouTube tren cloud.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CACHE_DIR = Path(os.environ.get("MUSIC_CACHE_DIR", "/tmp/xiaozhi_music_cache"))
CACHE_DIR.mkdir(parents=True, exist_ok=True)
MAX_CACHE_FILES = 20
MP3_BITRATE = os.environ.get("MP3_BITRATE", "128k")
MAX_DURATION_SEC = int(os.environ.get("MAX_DURATION_SEC", "600"))  # Toi da 10 phut/bai

COOKIES_PATH = Path("/tmp/yt_cookies.txt")
if os.environ.get("YT_COOKIES", "").strip():
    COOKIES_PATH.write_text(os.environ["YT_COOKIES"], encoding="utf-8")

CACHE_LOCK = threading.Lock()
TRACK_META: dict[str, dict] = {}


def cleanup_cache_locked():
    mp3s = sorted(CACHE_DIR.glob("*.mp3"), key=lambda p: p.stat().st_mtime)
    while len(mp3s) > MAX_CACHE_FILES:
        old = mp3s.pop(0)
        try:
            old.unlink()
        except OSError:
            pass


def make_track_id(query: str) -> str:
    norm = re.sub(r"\s+", " ", query.strip().lower())
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]


def run_ytdlp_search_download(query: str, out_mp3: Path) -> dict:
    """
    Thu tim va tai nhac qua 2 nguon:
      1) YouTube (ytsearch1:) voi android_vr client (it bi chan bot)
      2) Tu dong chuyen sang SoundCloud (scsearch1:) neu IP cloud bi YouTube yeu cau xac minh
    """
    attempts = [
        ("youtube", f"ytsearch1:{query}", ["--extractor-args", "youtube:player_client=android_vr,tv_embedded,web"]),
        ("soundcloud", f"scsearch1:{query}", []),
    ]

    last_err = "Không tìm thấy bài hát phù hợp."
    for source_name, search_spec, extra_args in attempts:
        tmp_stem = CACHE_DIR / f"tmp_{out_mp3.stem}_{source_name}"
        for f in CACHE_DIR.glob(f"{tmp_stem.name}.*"):
            try:
                f.unlink()
            except OSError:
                pass

        cmd = [
            "yt-dlp",
            "--no-playlist",
            "--no-warnings",
            "--match-filter", f"duration <= {MAX_DURATION_SEC}",
            "-f", "bestaudio/best",
            "-x",
            "--audio-format", "mp3",
            "--audio-quality", MP3_BITRATE,
            "--postprocessor-args", f"ffmpeg:-ar 44100 -ac 2 -b:a {MP3_BITRATE}",
            "--print-json",
            "-o", f"{tmp_stem}.%(ext)s",
        ]
        if source_name == "youtube" and COOKIES_PATH.exists():
            cmd.extend(["--cookies", str(COOKIES_PATH)])
        cmd.extend(extra_args)
        cmd.append(search_spec)

        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=75)
            produced = tmp_stem.with_suffix(".mp3")
            if proc.returncode == 0 and produced.exists() and produced.stat().st_size > 4096:
                title = query
                artist = ""
                duration = 0
                for line in proc.stdout.splitlines():
                    line = line.strip()
                    if line.startswith("{") and line.endswith("}"):
                        try:
                            info = json.loads(line)
                            title = info.get("title") or query
                            artist = info.get("uploader") or info.get("artist") or ""
                            duration = int(info.get("duration") or 0)
                            break
                        except Exception:
                            pass
                shutil.move(str(produced), str(out_mp3))
                return {
                    "title": title,
                    "artist": artist,
                    "duration": duration,
                    "source": source_name,
                    "bytes": out_mp3.stat().st_size,
                }
            stderr_tail = (proc.stderr or "").strip().splitlines()
            last_err = stderr_tail[-1] if stderr_tail else f"yt-dlp exit {proc.returncode}"
        except subprocess.TimeoutExpired:
            last_err = f"Hết thời gian tải từ {source_name}."
        except Exception as e:
            last_err = str(e)
        finally:
            for f in CACHE_DIR.glob(f"{tmp_stem.name}.*"):
                try:
                    f.unlink()
                except OSError:
                    pass

    raise RuntimeError(f"Không tải được bài hát ({last_err})")


def ensure_track_mp3(query: str) -> tuple[str, Path, dict]:
    tid = make_track_id(query)
    mp3_path = CACHE_DIR / f"{tid}.mp3"
    with CACHE_LOCK:
        if mp3_path.exists() and mp3_path.stat().st_size > 4096:
            mp3_path.touch()
            meta = TRACK_META.get(tid, {
                "title": query,
                "artist": "",
                "duration": 0,
                "source": "cache",
                "bytes": mp3_path.stat().st_size,
            })
            return tid, mp3_path, meta

    meta = run_ytdlp_search_download(query, mp3_path)
    with CACHE_LOCK:
        TRACK_META[tid] = meta
        cleanup_cache_locked()
    return tid, mp3_path, meta


TEST_HTML = r"""<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Xiaozhi Music API · ESP32-S3</title>
<style>
  body { margin: 0; font-family: system-ui, -apple-system, sans-serif; background: #0B1120; color: #F1F5F9; padding: 20px; }
  .wrap { max-width: 560px; margin: 0 auto; background: #131C31; border: 1px solid #263554; border-radius: 18px; padding: 20px; }
  h2 { margin: 0 0 8px; color: #38BDF8; }
  p { color: #94A3B8; font-size: 14px; line-height: 1.5; }
  .row { display: flex; gap: 8px; margin-top: 14px; }
  input { flex: 1; padding: 12px; border-radius: 12px; border: 1px solid #263554; background: #090E1A; color: #fff; font-size: 15px; }
  button { padding: 12px 18px; border: none; border-radius: 12px; background: linear-gradient(135deg, #0284C7, #4F46E5); color: #fff; font-weight: 600; cursor: pointer; }
  button:disabled { opacity: 0.5; }
  .box { margin-top: 14px; padding: 12px; border-radius: 12px; background: #090E1A; border: 1px solid #263554; font-size: 13px; }
  code { color: #38BDF8; word-break: break-all; }
  audio { width: 100%; margin-top: 12px; }
</style>
</head>
<body>
<div class="wrap">
  <h2>🎵 Xiaozhi Music API (Cloud 24/7)</h2>
  <p>Server đang hoạt động! Nhập tên bài hát bất kỳ để kiểm tra tìm kiếm và xuất luồng MP3 128kbps chuẩn cho ESP32-S3 ES3C35P.</p>
  <div class="row">
    <input id="q" placeholder="Ví dụ: Sơn Tùng Lạc Trôi, Lofi chill..." onkeydown="if(event.key==='Enter')searchSong()" />
    <button id="btn" onclick="searchSong()">Tìm & Phát</button>
  </div>
  <div class="box" id="status">Sẵn sàng. API endpoint cho ESP32: <code id="apiUrl"></code></div>
  <audio id="player" controls style="display:none;"></audio>
</div>
<script>
document.getElementById('apiUrl').textContent = location.origin + '/api/play?q=';
async function searchSong() {
  const q = document.getElementById('q').value.trim();
  if (!q) return;
  const btn = document.getElementById('btn');
  const st = document.getElementById('status');
  const pl = document.getElementById('player');
  btn.disabled = true;
  st.textContent = 'Đang tìm và chuyển đổi sang MP3 128kbps... (mất 3-10 giây)';
  try {
    const r = await fetch('/api/search?q=' + encodeURIComponent(q));
    const d = await r.json();
    if (!d.ok) throw new Error(d.error || 'Lỗi tìm nhạc');
    st.innerHTML = `<b>${d.title}</b> (${d.source}, ${(d.bytes/1024/1024).toFixed(2)} MB)<br>Link stream: <code>${location.origin}${d.stream_url}</code>`;
    pl.style.display = 'block';
    pl.src = d.stream_url;
    pl.play().catch(() => {});
  } catch (e) {
    st.textContent = 'Lỗi: ' + e.message;
  } finally {
    btn.disabled = false;
  }
}
</script>
</body>
</html>
"""


class MusicAPIHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stdout.write(f"[{time.strftime('%H:%M:%S')}] {self.client_address[0]} - {fmt % args}\n")
        sys.stdout.flush()

    def _send_json(self, obj: dict, status: int = 200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def _stream_mp3(self, mp3_path: Path, title: str = ""):
        size = mp3_path.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Content-Length", str(size))
        self.send_header("Accept-Ranges", "none")
        if title:
            safe_title = title.encode("ascii", errors="ignore").decode("ascii")[:80]
            if safe_title:
                self.send_header("X-Track-Title", safe_title)
        self.end_headers()
        with mp3_path.open("rb") as f:
            while True:
                chunk = f.read(16384)
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    break

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            data = TEST_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/ping":
            self._send_json({"ok": True, "service": "xiaozhi-music-api", "version": "1.0.0"})
            return

        if path == "/api/search":
            q = (qs.get("q", [""])[0] or "").strip()
            if not q:
                self._send_json({"ok": False, "error": "Thiếu tham số q (tên bài hát)."}, 400)
                return
            try:
                tid, mp3_path, meta = ensure_track_mp3(q)
                self._send_json({
                    "ok": True,
                    "id": tid,
                    "title": meta["title"],
                    "artist": meta["artist"],
                    "duration": meta["duration"],
                    "source": meta["source"],
                    "bytes": meta["bytes"],
                    "stream_url": f"/api/stream?id={tid}",
                })
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, 500)
            return

        if path == "/api/play":
            q = (qs.get("q", [""])[0] or "").strip()
            if not q:
                self._send_json({"ok": False, "error": "Thiếu tham số q."}, 400)
                return
            try:
                tid, mp3_path, meta = ensure_track_mp3(q)
                self._stream_mp3(mp3_path, meta.get("title", q))
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, 500)
            return

        if path == "/api/stream":
            tid = re.sub(r"[^a-f0-9]", "", (qs.get("id", [""])[0] or "").lower())
            mp3_path = CACHE_DIR / f"{tid}.mp3"
            if tid and mp3_path.exists():
                meta = TRACK_META.get(tid, {})
                self._stream_mp3(mp3_path, meta.get("title", tid))
            else:
                self.send_error(HTTPStatus.NOT_FOUND, "Track not found in cache")
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not found")


def main():
    port = int(os.environ.get("PORT", "7860"))
    print(f"Xiaozhi Music API Cloud v1.0 listening on 0.0.0.0:{port}")
    server = ThreadingHTTPServer(("0.0.0.0", port), MusicAPIHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()


if __name__ == "__main__":
    main()
