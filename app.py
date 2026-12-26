#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Xiaozhi Music API Cloud v1.4 (cho ESP32-S3 ES3C35P)
- Chay 24/7 mien phi tren Render ($PORT) hoac Hugging Face Spaces (Docker, port 7860).
- Da kiem thu thuc te voi yt-dlp[default] 2026 + Deno 2.x + YT_COOKIES:
  + Giai ma JS challenge YouTube bang Deno 2.x (--js-runtimes deno), tai am thanh YouTube trong ~2-5 giay.
  + Ho tro tim kiem YouTube, SoundCloud (du phong) va dan link truc tiep (https://...).
  + Chuyen doi MP3 128kbps 44.1kHz chuan cho ESP32-S3 + bo nho dem cache.
  + Giu nguyen ten bai tieng Viet co dau (X-Track-Title-UTF8).
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CACHE_DIR = Path(os.environ.get("MUSIC_CACHE_DIR", "/tmp/xiaozhi_music_cache"))
CACHE_DIR.mkdir(parents=True, exist_ok=True)
MAX_CACHE_FILES = 20
MP3_BITRATE = os.environ.get("MP3_BITRATE", "128k")
MAX_DURATION_SEC = int(os.environ.get("MAX_DURATION_SEC", "600"))  # Toi da 10 phut/bai
INSECURE_SSL = os.environ.get("YTDLP_NO_CHECK_CERT", "").strip() == "1"

COOKIES_PATH = Path("/tmp/yt_cookies.txt")
HAS_YT_COOKIES = bool(os.environ.get("YT_COOKIES", "").strip())
if HAS_YT_COOKIES:
    COOKIES_PATH.write_text(os.environ["YT_COOKIES"], encoding="utf-8")

HAS_DENO = shutil.which("deno") is not None
HAS_NODE = shutil.which("node") is not None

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


def strip_vi_accents(text: str) -> str:
    s = text.replace("đ", "d").replace("Đ", "D")
    s = unicodedata.normalize("NFKD", s)
    return "".join(ch for ch in s if not unicodedata.combining(ch)).strip()


def _parse_ytdlp_json(stdout: str, fallback_title: str) -> tuple[str, str, int]:
    title = fallback_title
    artist = ""
    duration = 0
    for line in (stdout or "").splitlines():
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                info = json.loads(line)
                title = info.get("title") or fallback_title
                artist = info.get("uploader") or info.get("artist") or ""
                duration = int(info.get("duration") or 0)
                break
            except Exception:
                pass
    return title, artist, duration


def _convert_to_mp3(src_file: Path, dst_mp3: Path, timeout_sec: int = 55) -> bool:
    """Chuyen file am thanh bat ky sang MP3 128kbps 44.1kHz bang ffmpeg."""
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-threads", "2",
        "-i", str(src_file),
        "-vn", "-ar", "44100", "-ac", "2", "-b:a", MP3_BITRATE,
        str(dst_mp3),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec)
    return proc.returncode == 0 and dst_mp3.exists() and dst_mp3.stat().st_size > 4096


def _js_runtime_args() -> list[str]:
    if HAS_DENO:
        return ["--js-runtimes", "deno"]
    if HAS_NODE:
        return ["--js-runtimes", "node"]
    return []


def run_ytdlp_search_download(query: str, out_mp3: Path) -> dict:
    """
    Tim va tai nhac/audio:
    - Neu query la URL (http/https): tai truc tiep URL do.
    - Neu CO YT_COOKIES: thu YouTube truoc (dung client mac dinh + Deno EJS), roi SoundCloud.
    - Neu KHONG CO YT_COOKIES: thu SoundCloud truoc, roi YouTube.
    """
    is_url = query.lower().startswith(("http://", "https://"))
    sc_fmt = "http_mp3_1_0/http_mp3_0_0/bestaudio[ext=mp3][protocol^=http]/bestaudio[ext=mp3]/bestaudio/best"
    js_args = _js_runtime_args()

    yt_extra = ["--max-downloads", "1", "-f", "bestaudio/best"] + js_args
    if not HAS_YT_COOKIES:
        yt_extra.extend(["--extractor-args", "youtube:player_client=android_vr,tv_embedded"])

    attempts: list[tuple[str, str, list[str], int]] = []
    if is_url:
        url_extra = ["-f", f"{sc_fmt}/bestaudio/best"] + js_args
        attempts.append(("direct_url", query, url_extra, 60))
    else:
        sc_main = (
            "soundcloud",
            f"scsearch2:{query}",
            ["--max-downloads", "1", "-f", sc_fmt],
            35,
        )
        ascii_q = strip_vi_accents(query)
        sc_ascii = (
            "soundcloud_ascii",
            f"scsearch2:{ascii_q}",
            ["--max-downloads", "1", "-f", sc_fmt],
            35,
        ) if ascii_q.lower() != query.lower() else None

        yt_main = (
            "youtube",
            f"ytsearch2:{query}",
            yt_extra,
            50,
        )

        if HAS_YT_COOKIES:
            attempts.append(yt_main)
            attempts.append(sc_main)
            if sc_ascii:
                attempts.append(sc_ascii)
        else:
            attempts.append(sc_main)
            if sc_ascii:
                attempts.append(sc_ascii)
            attempts.append(yt_main)

    errors: list[str] = []

    for source_name, search_spec, extra_args, timeout_sec in attempts:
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
            "--ignore-errors",
            "--force-ipv4",
            "--socket-timeout", "12",
            "--retries", "2",
            "--fragment-retries", "2",
            "--concurrent-fragments", "4",
            "--match-filter", f"duration <= {MAX_DURATION_SEC}",
            "--print-json",
            "-o", f"{tmp_stem}.%(ext)s",
        ]
        if INSECURE_SSL:
            cmd.append("--no-check-certificates")
        if (source_name == "youtube" or is_url) and COOKIES_PATH.exists():
            cmd.extend(["--cookies", str(COOKIES_PATH)])
        cmd.extend(extra_args)
        cmd.append(search_spec)

        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec)
            downloaded = [
                f for f in CACHE_DIR.glob(f"{tmp_stem.name}.*")
                if f.is_file()
                and f.stat().st_size > 4096
                and not f.name.endswith((".part", ".ytdl", ".json"))
            ]
            # Exit code 101 la MaxDownloadsReached khi --max-downloads 1 thanh cong
            if proc.returncode in (0, 101) and downloaded:
                src_file = downloaded[0]
                title, artist, duration = _parse_ytdlp_json(proc.stdout, query)

                if src_file.suffix.lower() == ".mp3":
                    shutil.move(str(src_file), str(out_mp3))
                else:
                    conv_mp3 = tmp_stem.with_suffix(".converted.mp3")
                    if not _convert_to_mp3(src_file, conv_mp3, timeout_sec=55):
                        errors.append(f"{source_name}: loi ffmpeg")
                        continue
                    shutil.move(str(conv_mp3), str(out_mp3))

                return {
                    "title": title,
                    "artist": artist,
                    "duration": duration,
                    "source": "soundcloud" if source_name.startswith("soundcloud") else source_name,
                    "bytes": out_mp3.stat().st_size,
                }

            stderr_tail = (proc.stderr or "").strip().splitlines()
            if stderr_tail:
                err_msg = stderr_tail[-1]
            elif proc.returncode == 0:
                err_msg = "khong tim thay bai phu hop (hoac bai dai hon gioi han thoi luong)"
            else:
                err_msg = f"yt-dlp exit {proc.returncode}"
            errors.append(f"{source_name}: {err_msg}")
        except subprocess.TimeoutExpired:
            errors.append(f"{source_name}: het thoi gian tai ({timeout_sec}s)")
        except Exception as e:
            errors.append(f"{source_name}: {e}")
        finally:
            for f in CACHE_DIR.glob(f"{tmp_stem.name}.*"):
                try:
                    f.unlink()
                except OSError:
                    pass

    detail = " | ".join(errors) if errors else "Khong tim thay bai hat phu hop."
    raise RuntimeError(f"Không tải được bài hát ({detail})")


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
  <h2>🎵 Xiaozhi Music & Audio API v1.4</h2>
  <p>Server đang hoạt động! Nhập tên bài hát/audio bất kỳ hoặc dán link YouTube/SoundCloud để xuất luồng MP3 128kbps chuẩn cho ESP32-S3 ES3C35P.</p>
  <div class="row">
    <input id="q" placeholder="Tên bài hát, audio hoặc link https://..." onkeydown="if(event.key==='Enter')searchSong()" />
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
  st.textContent = 'Đang tìm và tải MP3 128kbps... (mất 5-15 giây)';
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
            self.send_header("X-Track-Title-UTF8", urllib.parse.quote(title[:100], safe=""))
            folded = unicodedata.normalize("NFKD", title.replace("đ", "d").replace("Đ", "D"))
            safe_title = folded.encode("ascii", errors="ignore").decode("ascii")[:80]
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
            self._send_json({
                "ok": True,
                "service": "xiaozhi-music-api",
                "version": "1.4.0",
                "has_yt_cookies": HAS_YT_COOKIES,
                "has_deno": HAS_DENO,
                "has_node": HAS_NODE,
            })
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
    print(f"Xiaozhi Music API Cloud v1.4 listening on 0.0.0.0:{port} (YT_COOKIES={HAS_YT_COOKIES}, DENO={HAS_DENO})")
    server = ThreadingHTTPServer(("0.0.0.0", port), MusicAPIHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()


if __name__ == "__main__":
    main()
