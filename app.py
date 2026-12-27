#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Xiaozhi Media API Cloud v2.1.1 (Nhac v1.5 + Video AVI 30fps v1.2.2 + Auto-Sync Link Co Dinh)
- Chay 24/7 tren Render (lam tram co dinh + Nhac MP3) va tren Termux Android (stream YouTube AVI 30fps).
- Sua loi 403 Forbidden khi ffmpeg mo link googlevideo.com:
  + Truyen dung User-Agent va HTTP headers tu yt-dlp (-J) sang ffmpeg + -reconnect.
  + Kiem tra byte dau tien (RIFF) truoc khi tra 200 OK; neu bi 403 tu dong chuyen sang pipe yt-dlp -> ffmpeg.
"""

import base64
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
import unicodedata
import urllib.parse
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_VERSION = "2.1.1"
MUSIC_VERSION = "1.5.0"
VIDEO_VERSION = "1.2.2"

TMP_ROOT = Path(tempfile.gettempdir())
CACHE_DIR = Path(os.environ.get("MUSIC_CACHE_DIR", str(TMP_ROOT / "xiaozhi_music_cache")))
CACHE_DIR.mkdir(parents=True, exist_ok=True)
MAX_CACHE_FILES = 20
MP3_BITRATE = os.environ.get("MP3_BITRATE", "128k")
MAX_DURATION_SEC = int(os.environ.get("MAX_DURATION_SEC", "600"))
MIN_DURATION_SEC = int(os.environ.get("MIN_DURATION_SEC", "35"))
INSECURE_SSL = os.environ.get("YTDLP_NO_CHECK_CERT", "").strip() == "1"
VIDEO_SYNC_KEY = os.environ.get("VIDEO_SYNC_KEY", "").strip()

VIDEO_PRESETS = {
    "hd": {"w": 480, "h": 320, "fps": 30, "q": "10"},
    "smooth": {"w": 320, "h": 214, "fps": 30, "q": "10"},
}

COOKIES_PATH = TMP_ROOT / "yt_cookies.txt"
COOKIES_HASH_PATH = TMP_ROOT / "yt_cookies.sha256"
VIDEO_NODE_PATH = TMP_ROOT / "xiaozhi_video_node.json"

UA_BROWSER = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

HAS_DENO = shutil.which("deno") is not None
HAS_NODE = shutil.which("node") is not None
HAS_FFMPEG = shutil.which("ffmpeg") is not None
HAS_YTDLP = shutil.which("yt-dlp") is not None

CACHE_LOCK = threading.Lock()
NODE_LOCK = threading.Lock()
TRACK_META: dict[str, dict] = {}
VIDEO_NODE: dict = {"url": "", "updated_at": 0.0}

AVOID_KEYWORDS = [
    "remix", "vinahouse", "tiktok", "tik tok", "hot trend",
    "speed up", "sped up", "nightcore", "slowed", "reverb",
    "karaoke", "beat", "instrumental", "mashup", "nonstop",
    "dj ", " 8d", "8d ", "cover", "live", "lofi", "piano version",
    "guitar version", "nhac che", "nhạc chế", "parody",
]

PREFER_KEYWORDS = [
    "official music video", "official mv", "official audio", "official video",
    "official", "mv", "lyric", "lyrics", "vietsub", "audio",
]


# =========================
# Video Node Registry (Auto-Sync Termux -> Render)
# =========================
def _load_video_node():
    global VIDEO_NODE
    if VIDEO_NODE_PATH.exists():
        try:
            data = json.loads(VIDEO_NODE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("url"), str):
                VIDEO_NODE = {
                    "url": data.get("url", "").rstrip("/"),
                    "updated_at": float(data.get("updated_at") or 0.0),
                }
        except Exception:
            pass


def _validate_node_url(raw_url: str) -> str:
    u = (raw_url or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(u)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("URL phải bắt đầu bằng https://")
    host = (parsed.hostname or "").lower()
    if host in ("localhost", "127.0.0.1", "0.0.0.0") or host.endswith(".local"):
        raise ValueError("Không chấp nhận địa chỉ nội bộ")
    return f"{parsed.scheme}://{parsed.netloc}"


def set_video_node(raw_url: str) -> dict:
    clean = _validate_node_url(raw_url)
    now = time.time()
    with NODE_LOCK:
        VIDEO_NODE["url"] = clean
        VIDEO_NODE["updated_at"] = now
        try:
            VIDEO_NODE_PATH.write_text(json.dumps(VIDEO_NODE), encoding="utf-8")
        except Exception:
            pass
    return get_video_node_status()


def get_video_node_status() -> dict:
    with NODE_LOCK:
        url = VIDEO_NODE.get("url") or ""
        updated_at = float(VIDEO_NODE.get("updated_at") or 0.0)
    age = int(max(0, time.time() - updated_at)) if updated_at > 0 else -1
    return {
        "video_node": url,
        "updated_at": int(updated_at),
        "age_sec": age,
        "online": bool(url) and (age >= 0 and age <= 900),
    }


_load_video_node()


# =========================
# Cookies & Runtime Helpers
# =========================
def _get_raw_cookies_env() -> str:
    for key in ("YT_COOKIES", "YTDLP_COOKIES_B64", "YTDLP_COOKIES"):
        val = os.environ.get(key, "").strip()
        if val:
            return val
    return ""


def _decode_cookies_env() -> bytes | None:
    raw = _get_raw_cookies_env()
    if not raw:
        return None
    if raw.startswith("# Netscape") or ("\t" in raw and "youtube.com" in raw):
        return raw.encode("utf-8")
    compact = re.sub(r"\s+", "", raw)
    try:
        decoded = base64.b64decode(compact, validate=True)
        decoded.decode("utf-8")
        return decoded
    except Exception:
        return None


def ensure_cookies_file() -> str | None:
    data = _decode_cookies_env()
    if not data:
        return None
    digest = hashlib.sha256(data).hexdigest()
    prev = ""
    if COOKIES_HASH_PATH.exists():
        try:
            prev = COOKIES_HASH_PATH.read_text(encoding="utf-8").strip()
        except Exception:
            prev = ""
    if not COOKIES_PATH.exists() or prev != digest:
        COOKIES_PATH.write_bytes(data)
        COOKIES_HASH_PATH.write_text(digest, encoding="utf-8")
    return str(COOKIES_PATH)


def inspect_cookies() -> dict:
    raw_present = bool(_get_raw_cookies_env())
    data = _decode_cookies_env()
    if not data:
        return {
            "cookies_configured": raw_present,
            "cookies_valid_utf8": False,
            "cookies_lines": 0,
            "has_yt_auth": False,
        }
    text = data.decode("utf-8", errors="ignore")
    lines = [
        ln for ln in text.splitlines()
        if ln.strip() and not ln.lstrip().startswith("#") and "\t" in ln
    ]
    auth_keys = {"LOGIN_INFO", "SAPISID", "__Secure-3PAPISID", "SID", "HSID"}
    has_auth = False
    for ln in lines:
        cols = ln.split("\t")
        if len(cols) >= 7 and "youtube.com" in cols[0] and cols[5] in auth_keys:
            has_auth = True
            break
    return {
        "cookies_configured": True,
        "cookies_valid_utf8": True,
        "cookies_lines": len(lines),
        "has_yt_auth": has_auth,
    }


def _js_runtime_args() -> list[str]:
    if HAS_DENO:
        return ["--js-runtimes", "deno"]
    if HAS_NODE:
        return ["--js-runtimes", "node"]
    return []


def get_ytdlp_version() -> str:
    try:
        r = subprocess.run(["yt-dlp", "--version"], capture_output=True, text=True, timeout=5)
        return r.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


ensure_cookies_file()


# =========================
# Music API v1.5 Logic
# =========================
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
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-threads", "2",
        "-i", str(src_file),
        "-vn", "-ar", "44100", "-ac", "2", "-b:a", MP3_BITRATE,
        str(dst_mp3),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec)
    return proc.returncode == 0 and dst_mp3.exists() and dst_mp3.stat().st_size > 4096


def _score_candidate(entry: dict, query: str, idx: int) -> float:
    title_raw = (entry.get("title") or "").lower()
    title_ascii = strip_vi_accents(title_raw)
    uploader = (entry.get("uploader") or entry.get("channel") or "").lower()
    q_raw = query.lower()
    q_ascii = strip_vi_accents(q_raw)
    dur = entry.get("duration")

    if isinstance(dur, (int, float)) and dur > 0:
        if dur > MAX_DURATION_SEC:
            return -10000.0
        if dur < MIN_DURATION_SEC:
            return -5000.0

    score = 100.0 - idx * 4.0

    for kw in AVOID_KEYWORDS:
        kw_clean = kw.strip()
        user_asked = (kw_clean in q_raw) or (kw_clean in q_ascii)
        in_title = (kw in title_raw) or (kw in title_ascii)
        if in_title and not user_asked:
            score -= 65.0
        elif in_title and user_asked:
            score += 35.0

    for kw in PREFER_KEYWORDS:
        if kw in title_raw or kw in title_ascii:
            score += 18.0
            break

    if uploader.endswith("- topic") or "official" in uploader or "vevo" in uploader:
        score += 22.0

    if isinstance(dur, (int, float)) and 120 <= dur <= 390:
        score += 10.0

    return score


def _pick_best_url(search_prefix: str, query: str, use_cookies: bool, timeout_sec: int = 18) -> str | None:
    cmd = [
        "yt-dlp",
        "--flat-playlist",
        "--dump-single-json",
        "--no-warnings",
        "--force-ipv4",
        "--socket-timeout", "10",
    ]
    if INSECURE_SSL:
        cmd.append("--no-check-certificates")
    ck = ensure_cookies_file() if use_cookies else None
    if ck:
        cmd.extend(["--cookies", ck])
    cmd.append(f"{search_prefix}6:{query}")

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec)
        if proc.returncode != 0 or not (proc.stdout or "").strip():
            return None
        data = json.loads(proc.stdout)
        entries = [e for e in (data.get("entries") or []) if isinstance(e, dict)]
        if not entries:
            return None

        best_entry = None
        best_score = -9999.0
        for idx, entry in enumerate(entries):
            sc = _score_candidate(entry, query, idx)
            if sc > best_score:
                best_score = sc
                best_entry = entry

        if not best_entry or best_score <= -4000.0:
            return None

        url = best_entry.get("webpage_url") or best_entry.get("url")
        if url and url.startswith(("http://", "https://")):
            return url
        vid = best_entry.get("id")
        if vid and search_prefix == "ytsearch":
            return f"https://www.youtube.com/watch?v={vid}"
    except Exception:
        return None
    return None


def run_ytdlp_search_download(query: str, out_mp3: Path) -> dict:
    is_url = query.lower().startswith(("http://", "https://"))
    sc_fmt = "http_mp3_1_0/http_mp3_0_0/bestaudio[ext=mp3][protocol^=http]/bestaudio[ext=mp3]/bestaudio/best"
    js_args = _js_runtime_args()
    ck = ensure_cookies_file()
    has_ck = ck is not None

    yt_extra_base = ["-f", "bestaudio/best"] + js_args
    if not has_ck:
        yt_extra_base.extend(["--extractor-args", "youtube:player_client=android_vr,tv_embedded"])

    attempts: list[tuple[str, str, list[str], int]] = []
    if is_url:
        url_extra = ["-f", f"{sc_fmt}/bestaudio/best"] + js_args
        attempts.append(("direct_url", query, url_extra, 60))
    else:
        ascii_q = strip_vi_accents(query)

        if has_ck:
            yt_picked = _pick_best_url("ytsearch", query, use_cookies=True, timeout_sec=18)
            if yt_picked:
                attempts.append(("youtube", yt_picked, yt_extra_base, 50))
            else:
                attempts.append(("youtube", f"ytsearch2:{query}", ["--max-downloads", "1"] + yt_extra_base, 50))

            attempts.append(("soundcloud", f"scsearch2:{query}", ["--max-downloads", "1", "-f", sc_fmt], 35))
            if ascii_q.lower() != query.lower():
                attempts.append(("soundcloud_ascii", f"scsearch2:{ascii_q}", ["--max-downloads", "1", "-f", sc_fmt], 35))
        else:
            sc_picked = _pick_best_url("scsearch", query, use_cookies=False, timeout_sec=15)
            if sc_picked:
                attempts.append(("soundcloud", sc_picked, ["-f", sc_fmt], 35))
            else:
                attempts.append(("soundcloud", f"scsearch2:{query}", ["--max-downloads", "1", "-f", sc_fmt], 35))
            if ascii_q.lower() != query.lower():
                attempts.append(("soundcloud_ascii", f"scsearch2:{ascii_q}", ["--max-downloads", "1", "-f", sc_fmt], 35))
            attempts.append(("youtube", f"ytsearch2:{query}", ["--max-downloads", "1"] + yt_extra_base, 50))

    errors: list[str] = []

    for source_name, target_spec, extra_args, timeout_sec in attempts:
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
        if (source_name == "youtube" or is_url) and ck:
            cmd.extend(["--cookies", ck])
        cmd.extend(extra_args)
        cmd.append(target_spec)

        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec)
            downloaded = [
                f for f in CACHE_DIR.glob(f"{tmp_stem.name}.*")
                if f.is_file()
                and f.stat().st_size > 4096
                and not f.name.endswith((".part", ".ytdl", ".json"))
            ]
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


# =========================
# Video AVI 30fps v1.2.2 Logic (403-proof headers + pipe fallback)
# =========================
def sanitize_avi_filename(name: str) -> str:
    clean = re.sub(r'[\\/:*?"<>|]+', " ", name or "video").strip()
    clean = re.sub(r"\s+", " ", clean)
    return (clean[:80] or "video") + ".avi"


def validate_vid(v: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{6,20}", v or ""):
        raise ValueError("Video ID không hợp lệ")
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


def search_video_innertube(q: str, limit: int) -> list[dict]:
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


def search_video_yt_html(q: str, limit: int) -> list[dict]:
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


def video_ytdlp_base_args(player_clients: str | None = None) -> list[str]:
    args = ["yt-dlp", "--no-warnings", "--no-playlist", "--force-ipv4"]
    args.extend(_js_runtime_args())
    if INSECURE_SSL:
        args.append("--no-check-certificates")
    if player_clients:
        args.extend(["--extractor-args", f"youtube:player_client={player_clients}"])
    ck = ensure_cookies_file()
    if ck:
        args.extend(["--cookies", ck])
    return args


def get_video_client_candidates() -> list[str | None]:
    if ensure_cookies_file():
        return [None, "web", "tv_downgraded,web", "android_vr,tv_embedded"]
    # Try default client (uses nodejs/deno EJS) first, then android_vr/tv_embedded
    return [None, "android_vr,tv_embedded", "tv_embedded,web"]


def search_video_ytdlp(q: str, limit: int) -> list[dict]:
    cmd = video_ytdlp_base_args(None) + ["--flat-playlist", "--dump-single-json", f"ytsearch{limit}:{q}"]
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


def search_youtube_videos(q: str, limit: int) -> tuple[str, list[dict]]:
    errors = []
    for name, fn in [
        ("innertube", search_video_innertube),
        ("yt_html", search_video_yt_html),
        ("yt_dlp", search_video_ytdlp),
    ]:
        try:
            items = fn(q, limit)
            if items:
                return name, items
        except Exception as exc:
            errors.append(f"{name}: {exc}")
    raise RuntimeError("Không tìm được video YouTube (" + "; ".join(errors)[:240] + ")")


def build_ffmpeg_avi_cmd(
    input_src: str,
    output_dst: str,
    preset: str,
    pipe_out: bool = False,
    start_sec: int = 0,
    http_headers: dict | None = None,
) -> list[str]:
    p = VIDEO_PRESETS[preset]
    vf = (
        f"scale={p['w']}:{p['h']}:force_original_aspect_ratio=decrease,"
        f"pad={p['w']}:{p['h']}:(ow-iw)/2:(oh-ih)/2,fps={p['fps']}"
    )
    cmd = ["ffmpeg", "-loglevel", "error", "-y"]
    is_http = input_src.startswith(("http://", "https://"))
    if is_http:
        cmd.extend(["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"])
        if http_headers:
            ua = http_headers.get("User-Agent") or http_headers.get("user-agent")
            if ua:
                cmd.extend(["-user_agent", str(ua)])
            hdr_lines = []
            for k, v in http_headers.items():
                if k.lower() == "user-agent":
                    continue
                hdr_lines.append(f"{k}: {v}")
            if hdr_lines:
                cmd.extend(["-headers", "\r\n".join(hdr_lines) + "\r\n"])
    if start_sec > 0 and input_src != "pipe:0":
        cmd.extend(["-ss", str(start_sec)])
    cmd.extend(["-i", input_src])
    if start_sec > 0 and input_src == "pipe:0":
        cmd.extend(["-ss", str(start_sec)])
    cmd.extend([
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
    return lines[-1][:220] if lines else fallback


def resolve_youtube_stream_info(vid: str) -> tuple[str, dict, str | None]:
    """Lay link truc tiep + http_headers chinh xac tu yt-dlp de ffmpeg khong bi 403."""
    url = f"https://www.youtube.com/watch?v={vid}"
    last_err = ""
    for clients in get_video_client_candidates():
        res = subprocess.run(
            video_ytdlp_base_args(clients) + [
                "--dump-single-json",
                "-f", "best[height<=360][ext=mp4]/best[height<=360]/worst",
                url,
            ],
            capture_output=True,
            text=True,
            timeout=35,
        )
        if res.returncode == 0 and res.stdout.strip():
            try:
                info = json.loads(res.stdout)
                direct = info.get("url") or ""
                headers = info.get("http_headers") or {}
                if not direct:
                    req_fmts = info.get("requested_formats") or []
                    if req_fmts and req_fmts[0].get("url"):
                        direct = req_fmts[0]["url"]
                        headers = req_fmts[0].get("http_headers") or headers
                if direct:
                    return direct, headers, clients
            except Exception as e:
                last_err = str(e)
        else:
            last_err = short_err(res.stderr, "Không lấy được luồng YouTube")
    raise RuntimeError(f"Không lấy được luồng YouTube: {last_err}")


# =========================
# Unified Web UI (Nhac + Video + Trang thai Tram Dien Thoai)
# =========================
HOME_HTML = r"""<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Xiaozhi Music & Video AVI API · ESP32-S3</title>
<style>
  body { margin: 0; font-family: system-ui, -apple-system, sans-serif; background: #FFF0F5; color: #4A1D33; padding: 18px; }
  .wrap { max-width: 720px; margin: 0 auto; background: #FFFFFF; border: 1px solid #FBCFE8; border-radius: 18px; padding: 20px; box-shadow: 0 6px 20px rgba(236,72,153,0.08); }
  h2 { margin: 0 0 6px; color: #DB2777; }
  p { color: #9D4D72; font-size: 14px; margin: 0 0 12px; }
  .pill { display: inline-block; font-size: 12px; padding: 4px 10px; border-radius: 999px; background: #FCE7F3; color: #9D174D; margin-bottom: 12px; }
  .tabs { display: flex; gap: 8px; margin-bottom: 16px; }
  .tab { flex: 1; padding: 10px 14px; border-radius: 12px; border: 1px solid #F9A8D4; background: #FFF5F8; color: #9D174D; font-weight: 600; cursor: pointer; }
  .tab.active { background: #EC4899; color: #fff; border-color: #EC4899; }
  .row { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 12px; }
  input, select { padding: 11px 14px; border-radius: 12px; border: 1px solid #F9A8D4; font-size: 15px; background: #fff; color: #4A1D33; }
  input { flex: 1; min-width: 200px; }
  button.go { padding: 11px 18px; border: none; border-radius: 12px; background: #EC4899; color: #fff; font-weight: 600; cursor: pointer; }
  button.go:hover { background: #DB2777; }
  button.go:disabled { opacity: 0.5; }
  .box { margin-top: 10px; padding: 12px; border-radius: 12px; background: #FFF5F8; border: 1px solid #FBCFE8; font-size: 13px; }
  code { color: #BE185D; word-break: break-all; }
  audio { width: 100%; margin-top: 12px; }
  .card { display: flex; gap: 12px; background: #FFF9FB; border: 1px solid #FBCFE8; border-radius: 14px; padding: 10px; margin-top: 10px; align-items: center; }
  .card img { width: 120px; height: 68px; object-fit: cover; border-radius: 8px; flex-shrink: 0; }
  .info { flex: 1; min-width: 0; }
  .title { font-weight: 600; margin-bottom: 4px; word-break: break-word; }
  .meta { font-size: 13px; color: #9D4D72; margin-bottom: 8px; }
  .actions { display: flex; gap: 8px; flex-wrap: wrap; }
  .btn-stream, .btn-dl { display: inline-block; color: #fff; text-decoration: none; padding: 6px 12px; border-radius: 10px; font-size: 13px; font-weight: 600; }
  .btn-stream { background: #EC4899; }
  .btn-dl { background: #F472B6; }
  .hidden { display: none; }
</style>
</head>
<body>
<div class="wrap">
  <h2>Xiaozhi Music (v1.5) &amp; Video AVI 30fps (v2.1.1)</h2>
  <p>Link cố định 2-trong-1 cho ESP32-S3: Nhạc MP3 + tự động nối về điện thoại ở nhà để stream Video AVI 30fps.</p>
  <div class="pill" id="nodePill">Đang kiểm tra trạm điện thoại...</div>
  <div class="tabs">
    <button class="tab active" id="tMusic" onclick="switchTab('music')">🎵 Nhạc MP3 (v1.5)</button>
    <button class="tab" id="tVideo" onclick="switchTab('video')">🎬 Video AVI 30fps</button>
  </div>

  <div id="paneMusic">
    <div class="row">
      <input id="mq" placeholder="Tên bài hát hoặc link https://..." onkeydown="if(event.key==='Enter')searchSong()" />
      <button class="go" id="mbtn" onclick="searchSong()">Tìm &amp; Phát</button>
    </div>
    <div class="box" id="mstatus">Endpoint nhạc ESP32: <code id="mApi"></code></div>
    <audio id="player" controls style="display:none;"></audio>
  </div>

  <div id="paneVideo" class="hidden">
    <div class="row">
      <input id="vq" placeholder="Nhập tên video YouTube..." onkeydown="if(event.key==='Enter')searchVideo()" />
      <select id="vpreset">
        <option value="smooth">320x214 · 30fps (Stream mượt)</option>
        <option value="hd">480x320 · 30fps (Nét)</option>
      </select>
      <button class="go" id="vbtn" onclick="searchVideo()">Tìm Video</button>
    </div>
    <div class="box" id="vstatus">Endpoint stream cố định: <code id="vApi"></code></div>
    <div id="vlist"></div>
  </div>
</div>
<script>
document.getElementById('mApi').textContent = location.origin + '/api/play?q=';
document.getElementById('vApi').textContent = location.origin + '/api/video/stream?v=<id>&preset=smooth&start=0';

function esc(s) {
  return String(s || '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
fetch('/api/video/endpoint').then(r => r.json()).then(d => {
  const pill = document.getElementById('nodePill');
  if (d.video_node) {
    pill.textContent = (d.online ? '🟢 Trạm điện thoại đang online: ' : '🟡 Trạm điện thoại (cập nhật ' + d.age_sec + 's trước): ') + d.video_node;
  } else {
    pill.textContent = '⚪ Chạy trực tiếp tại máy chủ này (chưa gắn trạm điện thoại từ xa)';
  }
}).catch(() => {});

function switchTab(which) {
  document.getElementById('paneMusic').classList.toggle('hidden', which !== 'music');
  document.getElementById('paneVideo').classList.toggle('hidden', which !== 'video');
  document.getElementById('tMusic').classList.toggle('active', which === 'music');
  document.getElementById('tVideo').classList.toggle('active', which === 'video');
}
async function searchSong() {
  const q = document.getElementById('mq').value.trim();
  if (!q) return;
  const btn = document.getElementById('mbtn');
  const st = document.getElementById('mstatus');
  const pl = document.getElementById('player');
  btn.disabled = true;
  st.textContent = 'Đang tìm bản gốc và tải MP3 128kbps...';
  try {
    const r = await fetch('/api/search?q=' + encodeURIComponent(q));
    const d = await r.json();
    if (!d.ok) throw new Error(d.error || 'Lỗi tìm nhạc');
    st.innerHTML = `<b>${esc(d.title)}</b> (${esc(d.source)}, ${(d.bytes/1024/1024).toFixed(2)} MB)<br>Link stream: <code>${esc(location.origin + d.stream_url)}</code>`;
    pl.style.display = 'block';
    pl.src = d.stream_url;
    pl.play().catch(() => {});
  } catch (e) {
    st.textContent = 'Lỗi: ' + e.message;
  } finally {
    btn.disabled = false;
  }
}
async function searchVideo() {
  const q = document.getElementById('vq').value.trim();
  if (!q) return;
  const preset = document.getElementById('vpreset').value;
  const btn = document.getElementById('vbtn');
  const st = document.getElementById('vstatus');
  const box = document.getElementById('vlist');
  btn.disabled = true;
  st.textContent = 'Đang tìm trên YouTube...';
  box.innerHTML = '';
  try {
    const r = await fetch('/api/video/search?q=' + encodeURIComponent(q));
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || ('HTTP ' + r.status));
    st.textContent = 'Tìm thấy ' + (d.count || 0) + ' video:';
    (d.results || []).forEach(v => {
      const sUrl = '/api/video/stream?v=' + encodeURIComponent(v.id) + '&preset=' + encodeURIComponent(preset);
      const dUrl = '/api/video/download?v=' + encodeURIComponent(v.id) + '&preset=' + encodeURIComponent(preset) + '&title=' + encodeURIComponent(v.title);
      const el = document.createElement('div');
      el.className = 'card';
      el.innerHTML = `<img src="${esc(v.thumbnail)}" alt=""><div class="info">
        <div class="title">${esc(v.title)}</div>
        <div class="meta">${esc(v.channel)} · ${esc(v.duration_text)}</div>
        <div class="actions">
          <a class="btn-stream" href="${sUrl}">Stream AVI (ESP32)</a>
          <a class="btn-dl" href="${dUrl}">Tải file AVI</a>
        </div>
      </div>`;
      box.appendChild(el);
    });
  } catch (e) {
    st.textContent = 'Lỗi tìm kiếm: ' + e.message;
  } finally {
    btn.disabled = false;
  }
}
</script>
</body>
</html>
"""

OFFLINE_NODE_HTML = """<!doctype html><html lang="vi"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Trạm điện thoại chưa bật</title>
<style>body{font-family:system-ui,sans-serif;background:#FFF0F5;color:#4A1D33;padding:24px;text-align:center}
.box{max-width:460px;margin:40px auto;background:#fff;border:1px solid #FBCFE8;border-radius:16px;padding:24px}
h3{color:#DB2777;margin-top:0}code{background:#FCE7F3;padding:3px 8px;border-radius:6px}</style></head>
<body><div class="box"><h3>Trạm điện thoại ở nhà chưa kết nối</h3>
<p>Hãy mở Termux trên điện thoại cũ và chạy lệnh <code>bash start_termux.sh</code>, đợi 5 giây rồi tải lại trang này.</p>
<p><a href="/">Về trang chính</a></p></div></body></html>"""


class MediaAPIHandler(BaseHTTPRequestHandler):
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

    def _send_redirect(self, target_url: str):
        self.send_response(302)
        self.send_header("Location", target_url)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()

    def _maybe_redirect_to_node(self, raw_path_and_query: str, qs: dict) -> bool:
        if (qs.get("local", ["0"])[0] or "0").strip() == "1":
            return False
        node = get_video_node_status()
        if node["video_node"]:
            sep = "&" if "?" in raw_path_and_query else "?"
            target = f"{node['video_node']}{raw_path_and_query}{sep}local=1"
            self._send_redirect(target)
            return True
        return False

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

    def _handle_register(self, url_val: str, key_val: str):
        if VIDEO_SYNC_KEY and key_val != VIDEO_SYNC_KEY:
            self._send_json({"ok": False, "detail": "Sai khóa đồng bộ"}, 403)
            return
        try:
            st = set_video_node(url_val)
            self._send_json({"ok": True, **st})
        except ValueError as e:
            self._send_json({"ok": False, "detail": str(e)}, 400)

    def _pump_avi_process(self, proc: subprocess.Popen, start: int, yt_proc: subprocess.Popen | None = None) -> bool:
        first_chunk = proc.stdout.read(32768) if proc.stdout else b""
        if not first_chunk or not first_chunk.startswith(b"RIFF"):
            try:
                proc.kill()
            except Exception:
                pass
            proc.wait()
            if yt_proc:
                try:
                    yt_proc.kill()
                except Exception:
                    pass
                yt_proc.wait()
            return False

        try:
            self.send_response(200)
            self.send_header("Content-Type", "video/x-msvideo")
            self.send_header("X-Video-Start-Sec", str(start))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(first_chunk)
            while True:
                chunk = proc.stdout.read(32768)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            try:
                proc.kill()
            except Exception:
                pass
            proc.wait()
            if yt_proc:
                try:
                    yt_proc.kill()
                except Exception:
                    pass
                yt_proc.wait()
        return True

    def _handle_video_stream(self, qs: dict):
        if self._maybe_redirect_to_node(self.path, qs):
            return
        v = (qs.get("v", [""])[0] or "").strip()
        preset = (qs.get("preset", ["smooth"])[0] or "smooth").strip()
        start_raw = (qs.get("start", ["0"])[0] or "0").strip()
        try:
            vid = validate_vid(v)
            if preset not in VIDEO_PRESETS:
                raise ValueError("Preset chỉ hỗ trợ hd hoặc smooth")
            start = max(0, min(36000, int(start_raw)))
        except ValueError as e:
            self._send_json({"detail": str(e)}, 400)
            return

        # Buoc 1: Thu stream truc tiep bang ffmpeg voi dung HTTP headers tu yt-dlp (tua -ss cuc nhanh)
        used_clients = None
        try:
            direct_url, headers, used_clients = resolve_youtube_stream_info(vid)
            ff_cmd = build_ffmpeg_avi_cmd(
                direct_url, "", preset, pipe_out=True, start_sec=start, http_headers=headers
            )
            proc = subprocess.Popen(ff_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if self._pump_avi_process(proc, start):
                return
        except Exception:
            pass

        # Buoc 2 (Du phong chong 403): Pipe thang yt-dlp -o - -> ffmpeg -i pipe:0
        url = f"https://www.youtube.com/watch?v={vid}"
        yt_cmd = video_ytdlp_base_args(used_clients) + [
            "-f", "best[height<=360][ext=mp4]/best[height<=360]/worst",
            "-o", "-",
            url,
        ]
        ff_pipe_cmd = build_ffmpeg_avi_cmd("pipe:0", "", preset, pipe_out=True, start_sec=start)
        yt_proc = subprocess.Popen(yt_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        ff_proc = subprocess.Popen(ff_pipe_cmd, stdin=yt_proc.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if yt_proc.stdout:
            yt_proc.stdout.close()
        if self._pump_avi_process(ff_proc, start, yt_proc=yt_proc):
            return

        self._send_json({"detail": "Không thể mở luồng video YouTube (403/timeout)"}, 502)

    def _handle_video_download(self, qs: dict):
        if self._maybe_redirect_to_node(self.path, qs):
            return
        v = (qs.get("v", [""])[0] or "").strip()
        preset = (qs.get("preset", ["hd"])[0] or "hd").strip()
        title = (qs.get("title", ["video"])[0] or "video").strip()
        start_raw = (qs.get("start", ["0"])[0] or "0").strip()
        try:
            vid = validate_vid(v)
            if preset not in VIDEO_PRESETS:
                raise ValueError("Preset chỉ hỗ trợ hd hoặc smooth")
            start = max(0, min(36000, int(start_raw)))
        except ValueError as e:
            self._send_json({"detail": str(e)}, 400)
            return

        url = f"https://www.youtube.com/watch?v={vid}"
        tmpdir = tempfile.mkdtemp(prefix="esp32_avi_")
        raw_path = os.path.join(tmpdir, "src.mp4")
        avi_path = os.path.join(tmpdir, "out.avi")
        try:
            last_err = ""
            downloaded = False
            for clients in get_video_client_candidates():
                dl_cmd = video_ytdlp_base_args(clients) + [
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
                self._send_json({"detail": f"Không tải được nguồn YouTube: {last_err}"}, 502)
                return

            ff_cmd = build_ffmpeg_avi_cmd(raw_path, avi_path, preset, pipe_out=False, start_sec=start)
            ff = subprocess.run(ff_cmd, capture_output=True, text=True, timeout=180)
            if ff.returncode != 0 or not os.path.exists(avi_path):
                self._send_json({"detail": f"Lỗi chuyển đổi FFmpeg: {short_err(ff.stderr, 'ffmpeg error')}"}, 500)
                return

            size = os.path.getsize(avi_path)
            filename = sanitize_avi_filename(title)
            self.send_response(200)
            self.send_header("Content-Type", "video/x-msvideo")
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{urllib.parse.quote(filename)}")
            self.send_header("X-Video-Title-UTF8", urllib.parse.quote(title or vid))
            self.send_header("X-Video-Start-Sec", str(start))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            with open(avi_path, "rb") as f:
                while True:
                    chunk = f.read(32768)
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        break
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/video/register":
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = self.rfile.read(min(length, 4096)) if length > 0 else b"{}"
            try:
                data = json.loads(body.decode("utf-8", errors="ignore"))
            except Exception:
                data = {}
            self._handle_register(str(data.get("url", "")), str(data.get("key", "")))
            return
        self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            data = HOME_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/video":
            node = get_video_node_status()
            if node["video_node"]:
                self._send_redirect(node["video_node"] + "/")
            else:
                data = OFFLINE_NODE_HTML.encode("utf-8")
                self.send_response(503)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            return

        if path == "/api/video/register":
            self._handle_register(
                (qs.get("url", [""])[0] or "").strip(),
                (qs.get("key", [""])[0] or "").strip(),
            )
            return

        if path == "/api/video/endpoint":
            self._send_json({"ok": True, **get_video_node_status()})
            return

        if path == "/api/ping":
            ck = inspect_cookies()
            self._send_json({
                "ok": True,
                "service": "xiaozhi-media-api",
                "version": MUSIC_VERSION,
                "combined_version": APP_VERSION,
                "video_version": VIDEO_VERSION,
                "has_yt_cookies": ck["cookies_valid_utf8"],
                "has_yt_auth": ck["has_yt_auth"],
                "cookies_lines": ck["cookies_lines"],
                "has_deno": HAS_DENO,
                "has_node": HAS_NODE,
                "video_presets": list(VIDEO_PRESETS.keys()),
                **get_video_node_status(),
            })
            return

        if path == "/health":
            ck = inspect_cookies()
            self._send_json({
                "status": "ok",
                "version": APP_VERSION,
                "music_version": MUSIC_VERSION,
                "video_version": VIDEO_VERSION,
                "ffmpeg": HAS_FFMPEG,
                "deno": HAS_DENO,
                "node": HAS_NODE,
                "yt_dlp": HAS_YTDLP,
                "yt_dlp_version": get_ytdlp_version(),
                **ck,
                **get_video_node_status(),
                "presets": list(VIDEO_PRESETS.keys()),
            })
            return

        # --- Music API v1.5 ---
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

        # --- Video AVI 30fps v1.2.2 ---
        if path == "/api/video/search":
            q = (qs.get("q", [""])[0] or "").strip()
            if not q or len(q) > 120:
                self._send_json({"detail": "Tham số q không hợp lệ"}, 400)
                return
            try:
                limit = max(1, min(15, int((qs.get("limit", ["8"])[0] or "8").strip())))
            except ValueError:
                limit = 8
            try:
                source, items = search_youtube_videos(q, limit)
                self._send_json({"query": q, "source": source, "count": len(items), "results": items})
            except Exception as e:
                self._send_json({"detail": str(e)}, 502)
            return

        if path == "/api/video/stream":
            self._handle_video_stream(qs)
            return

        if path == "/api/video/download":
            self._handle_video_download(qs)
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not found")


def main():
    port = int(os.environ.get("PORT", "7860"))
    ck = inspect_cookies()
    print(
        f"Xiaozhi Media API Cloud v{APP_VERSION} (Music {MUSIC_VERSION} + Video {VIDEO_VERSION}) "
        f"listening on 0.0.0.0:{port} (COOKIES={ck['cookies_valid_utf8']}, AUTH={ck['has_yt_auth']}, DENO={HAS_DENO}, NODE={HAS_NODE})"
    )
    server = ThreadingHTTPServer(("0.0.0.0", port), MediaAPIHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()


if __name__ == "__main__":
    main()
