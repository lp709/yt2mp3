"""Baixador de vídeos e playlists do YouTube → MP3.

Uso:
    ./run.sh            # inicia o servidor em http://127.0.0.1:5000
    python app.py       # alternativa (com o venv ativado)
"""

import os
import re
import shutil
import tempfile
import threading
import time
import uuid
import zipfile
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from flask import Flask, jsonify, render_template_string, request, send_file
import imageio_ffmpeg
import yt_dlp

app = Flask(__name__)

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()

# Limita quantos jobs rodam ao mesmo tempo.
_SLOTS = threading.Semaphore(2)

# Limite de vídeos por playlist (protege disco/tempo).
try:
    MAX_PLAYLIST = max(1, int(os.environ.get("MAX_PLAYLIST", "200")))
except ValueError:
    MAX_PLAYLIST = 200

# Quanto tempo um arquivo pronto fica disponível para (re)download.
JOB_TTL = 60 * 60  # 1 hora

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,}$")
_VIDEO_PATH_RE = re.compile(r"^/(?:shorts|live|embed)/[A-Za-z0-9_-]{6,}$")
_ALLOWED_HOSTS = {"youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}

JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()


class PlaylistError(Exception):
    pass


# ------------------------------------------------------------------- utils


def _normalize_url(raw: str) -> str | None:
    """Valida o link e remove ruído (ex.: playlist automática "RD..." de mixes)."""
    url = (raw or "").strip()
    if not url:
        return None
    try:
        parsed = urlparse(url)
    except ValueError:
        return None

    if parsed.scheme not in ("http", "https"):
        return None

    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host not in _ALLOWED_HOSTS:
        return None

    path = parsed.path.rstrip("/") or "/"
    query = parse_qs(parsed.query, keep_blank_values=True)

    if host == "youtu.be":
        video_id = path.lstrip("/")
        if not _VIDEO_ID_RE.match(video_id):
            return None
        # Link curto sempre é um vídeo; ignora list/índice acidentais.
        return urlunparse(parsed._replace(path="/" + video_id, query="", fragment=""))

    if path == "/watch":
        if not query.get("v"):
            return None
        playlist_id = (query.get("list") or [""])[0]
        if playlist_id.upper().startswith("RD"):
            # Mix/rádio automático do YouTube: baixar só o vídeo, não a "playlist".
            for key in ("list", "start_radio", "index", "pp"):
                query.pop(key, None)
            parsed = parsed._replace(query=urlencode(query, doseq=True))
        return urlunparse(parsed)

    if path == "/playlist":
        if not query.get("list"):
            return None
        return urlunparse(parsed)

    if _VIDEO_PATH_RE.match(path):
        return urlunparse(parsed)

    return None


def _looks_like_playlist(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return "/playlist" in parsed.path or bool(parse_qs(parsed.query).get("list"))


def _safe_filename(name: str) -> str:
    name = re.sub(r"[\\/:*?\"<>|\r\n\t]+", "_", name or "audio").strip(" .")
    # Limita por bytes (nomes de arquivo no Linux têm limite de 255 bytes).
    name = name.encode("utf-8")[:120].decode("utf-8", "ignore").strip(" .")
    return name or "audio"


def _error_message(exc: Exception) -> str:
    msg = str(exc)
    msg = re.sub(r"\x1b\[[0-9;]*m", "", msg)  # remove cores de terminal
    for line in msg.splitlines():
        line = line.strip()
        if line.startswith("ERROR:"):
            return line[6:].strip()
    return msg.strip() or "Falha ao baixar o vídeo."


def _purge_stale_jobs():
    now = time.time()
    with JOBS_LOCK:
        for job_id, job in list(JOBS.items()):
            if job["status"] == "working":
                continue
            age_ref = job.get("finished") or job["created"]
            if now - age_ref <= JOB_TTL:
                continue
            JOBS.pop(job_id, None)
            workdir = job.get("workdir")
            if workdir:
                shutil.rmtree(workdir, ignore_errors=True)


def _cleanup_loop():
    while True:
        time.sleep(300)
        try:
            _purge_stale_jobs()
        except Exception:  # noqa: BLE001
            app.logger.exception("falha na limpeza de jobs antigos")


threading.Thread(target=_cleanup_loop, daemon=True, name="yt2mp3-cleaner").start()


# ---------------------------------------------------------------- job worker


def _probe(job: dict):
    """Descobre título e quantidade de vídeos antes de baixar."""
    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "extract_flat": True,
        "playlistend": MAX_PLAYLIST + 1,
        "socket_timeout": 30,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(job["url"], download=False) or {}

    job["title"] = info.get("title") or job["title"]
    entries = info.get("entries")
    if entries is not None:
        entries = [entry for entry in entries if entry]
        job["is_playlist"] = True
        if not entries:
            raise PlaylistError("Essa playlist não tem vídeos públicos.")
        # playlist_count costuma trazer o total real, mesmo além da primeira página.
        count = max(info.get("playlist_count") or 0, len(entries))
        job["playlist_total"] = count
        if count > MAX_PLAYLIST:
            # Playlist grande: baixa só os primeiros MAX_PLAYLIST vídeos.
            job["truncated"] = True
            job["total"] = MAX_PLAYLIST
        else:
            job["total"] = len(entries)
    else:
        job["is_playlist"] = False
        job["total"] = 1


def _unique_names(mp3s: list[str]):
    used: set[str] = set()
    for path in mp3s:
        base = os.path.basename(path)
        name = base
        counter = 2
        stem, ext = os.path.splitext(base)
        while name.lower() in used:
            name = f"{stem} ({counter}){ext}"
            counter += 1
        used.add(name.lower())
        yield path, name


def _package(job: dict, mp3s: list[str]):
    workdir = job["workdir"]
    if job["is_playlist"] or len(mp3s) > 1:
        job["current"] = "Compactando arquivos…"
        job["frac"] = 0.0
        zip_name = _safe_filename(job["title"] or "playlist") + ".zip"
        zip_path = os.path.join(workdir, zip_name)
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as zf:
            for path, name in _unique_names(sorted(mp3s, key=os.path.basename)):
                zf.write(path, arcname=name)
        job["path"] = zip_path
        job["filename"] = zip_name
        job["is_zip"] = True
    else:
        path = mp3s[0]
        job["path"] = path
        job["filename"] = os.path.basename(path)
        job["is_zip"] = False

    job["completed"] = len(mp3s)
    job["frac"] = 0.0
    job["phase"] = "done"
    job["finished"] = time.time()
    job["status"] = "done"


def _fail(job: dict, message: str):
    job["status"] = "error"
    job["phase"] = "error"
    job["error"] = message
    job["frac"] = 0.0
    job["finished"] = time.time()
    if job.get("workdir"):
        shutil.rmtree(job["workdir"], ignore_errors=True)
        job["workdir"] = None


def _run_job(job: dict):
    workdir = job["workdir"]
    try:
        job["status"] = "working"
        job["phase"] = "probe"
        try:
            _probe(job)
        except PlaylistError:
            raise
        except yt_dlp.utils.DownloadError as exc:
            # A sondagem pode falhar; guarda a mensagem e tenta o download mesmo assim.
            job["probe_error"] = _error_message(exc)
            job["total"] = job["total"] or None
        except Exception:
            app.logger.warning("sondagem falhou para %s", job["url"], exc_info=True)
        job["phase"] = "download"
        seen: set[str] = set()

        def progress_hook(d):
            info = d.get("info_dict") or {}
            if d.get("status") == "downloading":
                title = info.get("title")
                if title:
                    job["current"] = title
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                if total:
                    job["frac"] = min(1.0, (d.get("downloaded_bytes") or 0) / total)
            elif d.get("status") == "finished":
                job["frac"] = 0.0
                key = str(info.get("id") or info.get("webpage_url") or info.get("title") or "")
                if key and key not in seen:
                    seen.add(key)
                    job["completed"] = len(seen)
                if info.get("title"):
                    job["current"] = info["title"]

        def postprocessor_hook(d):
            job["converting"] = d.get("status") == "started"

        if job["is_playlist"]:
            outtmpl = os.path.join(workdir, "%(playlist_index)03d - %(title).150B.%(ext)s")
        else:
            outtmpl = os.path.join(workdir, "%(title).180B.%(ext)s")

        ydl_opts = {
            "format": "bestaudio/best",
            "outtmpl": outtmpl,
            "noplaylist": False,
            "ignoreerrors": bool(job["is_playlist"] or _looks_like_playlist(job["url"])),
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "ffmpeg_location": FFMPEG,
            "writethumbnail": True,
            "retries": 3,
            "fragment_retries": 3,
            "socket_timeout": 30,
            "playlistend": MAX_PLAYLIST,
            "progress_hooks": [progress_hook],
            "postprocessor_hooks": [postprocessor_hook],
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": job["quality"],
                },
                {"key": "FFmpegMetadata", "add_metadata": True},
                {"key": "EmbedThumbnail"},
            ],
        }

        started = time.time()
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(job["url"], download=True)

        if info and not job["is_playlist"]:
            job["title"] = info.get("title") or job["title"]

        mp3s = [
            os.path.join(workdir, name)
            for name in os.listdir(workdir)
            if name.lower().endswith(".mp3") and not name.startswith(".")
        ]
        if not mp3s:
            raise yt_dlp.utils.DownloadError(
                job.get("probe_error")
                or "Nenhum áudio pôde ser baixado. Verifique se o conteúdo é público e tem áudio."
            )

        _package(job, mp3s)

        app.logger.info(
            "ok: %s (%d arquivo(s), %.1fs)",
            job["filename"],
            len(mp3s),
            time.time() - started,
        )

    except PlaylistError as exc:
        _fail(job, str(exc))
    except yt_dlp.utils.DownloadError as exc:
        _fail(job, _error_message(exc))
    except Exception as exc:  # noqa: BLE001
        app.logger.exception("erro inesperado no job %s", job["id"])
        _fail(job, f"Erro inesperado: {exc}")
    finally:
        job["converting"] = False
        _SLOTS.release()


# ------------------------------------------------------------------- rotas


HTML = r"""<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#040706">
<meta name="color-scheme" content="dark">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<title>Youtube2Mp3</title>
<style>
  :root {
    color-scheme: dark;
    --bg: #040706;
    --bg-2: #071009;
    --glass: rgba(10, 24, 16, .55);
    --glass-strong: rgba(16, 34, 23, .72);
    --border: rgba(0, 255, 140, .18);
    --border-strong: rgba(0, 255, 140, .40);
    --text: #eafff3;
    --muted: #79a48d;
    --accent: #00ff8c;
    --accent-2: #2bffc3;
    --ok: #00ff9d;
    --shadow: 0 30px 80px rgba(0, 0, 0, .65);
  }
  * { box-sizing: border-box; }
  html {
    min-height: 100%;
    background-color: #040706;
    overflow-x: hidden;
    -webkit-text-size-adjust: 100%;
    text-size-adjust: 100%;
  }
  body {
    margin: 0;
    min-height: 100vh;
    min-height: 100svh;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: flex-start;
    padding: clamp(14px, 4vw, 24px);
    padding-top: max(clamp(14px, 4vw, 24px), env(safe-area-inset-top));
    padding-bottom: max(clamp(14px, 4vw, 24px), env(safe-area-inset-bottom));
    padding-left: max(clamp(14px, 4vw, 24px), env(safe-area-inset-left));
    padding-right: max(clamp(14px, 4vw, 24px), env(safe-area-inset-right));
    background-color: #040706;
    background-image:
      radial-gradient(900px 560px at 12% -12%, rgba(0,255,140,.22), transparent 62%),
      radial-gradient(760px 480px at 108% 6%, rgba(0,255,170,.14), transparent 58%),
      radial-gradient(700px 600px at 50% 120%, rgba(0,120,80,.25), transparent 65%),
      linear-gradient(180deg, #040706 0%, #030504 100%);
    background-repeat: no-repeat;
    color: var(--text);
    font-family: ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
    overflow-x: hidden;
    overflow-wrap: break-word;
    -webkit-tap-highlight-color: transparent;
    -webkit-font-smoothing: antialiased;
    -moz-osx-font-smoothing: grayscale;
  }
  /* Bolhas líquidas ao fundo (liquid glass). Sem filter: blur para evitar
     artefactos brancos no Safari do iPhone. */
  body::before, body::after {
    content: "";
    position: fixed;
    z-index: 0;
    width: 52vmax; height: 52vmax;
    border-radius: 50%;
    pointer-events: none;
    opacity: .55;
    -webkit-transform: translateZ(0);
    transform: translateZ(0);
  }
  body::before {
    top: -22vmax; left: -16vmax;
    background: radial-gradient(circle at 35% 35%, rgba(0,255,150,.50) 0%, rgba(0,255,150,.16) 38%, rgba(0,255,150,.04) 64%, rgba(0,255,150,0) 100%);
    animation: drift1 16s ease-in-out infinite alternate;
  }
  body::after {
    bottom: -26vmax; right: -18vmax;
    background: radial-gradient(circle at 60% 40%, rgba(0,255,190,.38) 0%, rgba(0,255,190,.14) 38%, rgba(0,255,190,.04) 64%, rgba(0,255,190,0) 100%);
    animation: drift2 20s ease-in-out infinite alternate;
  }
  @keyframes drift1 {
    from { transform: translate3d(0, 0, 0) scale(1); }
    to   { transform: translate3d(6vmax, 4vmax, 0) scale(1.15); }
  }
  @keyframes drift2 {
    from { transform: translate3d(0, 0, 0) scale(1.1); }
    to   { transform: translate3d(-5vmax, -3vmax, 0) scale(.95); }
  }
  .wrap {
    width: 100%;
    max-width: 620px;
    min-width: 0;
    position: relative;
    z-index: 1;
    flex: 1;
    display: flex;
    flex-direction: column;
  }
  .brand { display: flex; align-items: center; gap: clamp(10px, 3vw, 14px); margin-bottom: clamp(16px, 4vw, 24px); flex: none; }
  .logo {
    width: clamp(44px, 12vw, 50px);
    height: clamp(44px, 12vw, 50px);
    border-radius: 16px;
    display: grid; place-items: center;
    background: linear-gradient(140deg, rgba(0,255,140,.95), rgba(0,170,110,.85));
    border: 1px solid rgba(180,255,220,.55);
    box-shadow:
      0 10px 34px rgba(0,255,140,.35),
      inset 0 1px 0 rgba(255,255,255,.45),
      inset 0 -8px 18px rgba(0,80,50,.40);
    backdrop-filter: blur(8px);
    -webkit-backdrop-filter: blur(8px);
    flex: none;
  }
  .logo svg { width: 55%; height: 55%; filter: drop-shadow(0 2px 6px rgba(0,60,30,.5)); }
  h1 { font-size: clamp(1.15rem, 4.5vw, 1.4rem); margin: 0; letter-spacing: -.02em; text-shadow: 0 0 24px rgba(0,255,140,.25); }
  .brand p { margin: 3px 0 0; color: var(--muted); font-size: clamp(.78rem, 3vw, .85rem); line-height: 1.4; }
  .card {
    position: relative;
    isolation: isolate;
    background:
      linear-gradient(165deg, rgba(255,255,255,.10) 0%, rgba(255,255,255,.02) 28%, rgba(0,30,18,.10) 100%),
      var(--glass);
    border: 1px solid var(--border);
    border-radius: clamp(20px, 5vw, 26px);
    padding: clamp(18px, 4.5vw, 24px);
    margin-top: auto;
    margin-bottom: auto;
    box-shadow:
      var(--shadow),
      0 0 70px rgba(0,255,140,.06),
      inset 0 1px 0 rgba(255,255,255,.14);
    backdrop-filter: blur(24px) saturate(150%);
    -webkit-backdrop-filter: blur(24px) saturate(150%);
  }
  /* Reflexo de vidro no topo do cartão. */
  .card::before {
    content: "";
    position: absolute;
    inset: 0;
    border-radius: inherit;
    pointer-events: none;
    background:
      radial-gradient(120% 80% at 8% -20%, rgba(255,255,255,.16), transparent 45%),
      radial-gradient(90% 60% at 100% 0%, rgba(0,255,150,.12), transparent 55%);
    opacity: .9;
  }
  .card > * { position: relative; z-index: 1; }
  label { display: block; font-size: clamp(.78rem, 3vw, .82rem); font-weight: 600; color: #9fd6b8; margin-bottom: 8px; letter-spacing: .02em; }
  .row { display: flex; gap: 10px; }
  input[type=url], select {
    width: 100%;
    background-color: #06110b;
    border: 1px solid rgba(0,255,140,.16);
    border-radius: 14px;
    color: var(--text);
    outline: none;
    font-family: inherit;
    -webkit-appearance: none;
    appearance: none;
    color-scheme: dark;
    background-clip: padding-box;
    box-shadow: inset 0 1px 0 rgba(255,255,255,.04);
    transition: border-color .18s, box-shadow .18s, background-color .18s;
  }
  input[type=url] { flex: 1; min-width: 0; padding: 15px 16px; font-size: 1rem; }
  input[type=url]:focus, select:focus {
    border-color: var(--accent);
    background-color: #07160d;
    box-shadow:
      0 0 0 4px rgba(0,255,140,.12),
      0 0 30px rgba(0,255,140,.18),
      inset 0 1px 0 rgba(255,255,255,.06);
  }
  input[type=url]::placeholder { color: #4f7a63; }
  /* iOS: evita o fundo branco do autofill do Safari. */
  input:-webkit-autofill,
  input:-webkit-autofill:hover,
  input:-webkit-autofill:focus {
    -webkit-text-fill-color: var(--text);
    -webkit-box-shadow: 0 0 0 1000px #06110b inset;
    caret-color: var(--text);
  }
  select {
    padding: 15px 40px 15px 14px;
    font-size: 1rem;
    cursor: pointer;
    background-image:
      linear-gradient(45deg, transparent 50%, #7dffd4 50%),
      linear-gradient(135deg, #7dffd4 50%, transparent 50%);
    background-position:
      calc(100% - 20px) 50%,
      calc(100% - 14px) 50%;
    background-size: 6px 6px, 6px 6px;
    background-repeat: no-repeat;
  }
  select option { background: #07110b; color: var(--text); }
  .options { display: grid; grid-template-columns: 1fr; gap: 12px; margin-top: 14px; }
  button {
    width: 100%;
    min-height: 52px;
    margin-top: 16px;
    border: 1px solid rgba(160,255,210,.35);
    border-radius: 14px;
    padding: 16px 18px;
    font-family: inherit;
    font-size: clamp(.95rem, 3.6vw, 1rem);
    font-weight: 800;
    color: #03150c;
    letter-spacing: .01em;
    cursor: pointer;
    touch-action: manipulation;
    -webkit-appearance: none;
    appearance: none;
    position: relative;
    overflow: hidden;
    background: linear-gradient(135deg, #00ff9d 0%, #00d97e 48%, #26ffc4 100%);
    box-shadow:
      0 14px 40px rgba(0,255,140,.35),
      0 0 24px rgba(0,255,140,.22),
      inset 0 1px 0 rgba(255,255,255,.55),
      inset 0 -10px 22px rgba(0,110,70,.30);
    transition: transform .12s, box-shadow .18s, filter .18s;
    display: flex; align-items: center; justify-content: center; gap: 10px;
  }
  /* Brilho que atravessa o botão ao passar o rato. */
  button::after {
    content: "";
    position: absolute;
    top: 0; left: -60%;
    width: 45%; height: 100%;
    background: linear-gradient(100deg, transparent, rgba(255,255,255,.55), transparent);
    transform: skewX(-18deg);
    transition: left .55s ease;
  }
  button:hover:not(:disabled) {
    transform: translateY(-2px);
    filter: brightness(1.05);
    box-shadow:
      0 18px 50px rgba(0,255,140,.45),
      0 0 40px rgba(0,255,140,.30),
      inset 0 1px 0 rgba(255,255,255,.60);
  }
  button:hover:not(:disabled)::after { left: 120%; }
  button:active:not(:disabled) { transform: translateY(0) scale(.99); }
  button:disabled { opacity: .6; cursor: not-allowed; }
  .spinner {
    width: 17px; height: 17px; border-radius: 50%;
    border: 2.5px solid rgba(0,40,20,.28);
    border-top-color: #03150c;
    animation: spin .8s linear infinite;
    display: none;
  }
  button.loading .spinner { display: block; }
  @keyframes spin { to { transform: rotate(360deg); } }
  .status {
    margin-top: 16px;
    border-radius: 14px;
    padding: 13px 15px;
    font-size: clamp(.85rem, 3.2vw, .9rem);
    display: none;
    line-height: 1.5;
    word-break: break-word;
    overflow-wrap: anywhere;
    backdrop-filter: blur(12px);
    -webkit-backdrop-filter: blur(12px);
  }
  .status.show { display: block; }
  .status.info { background: rgba(0,255,140,.08); border: 1px solid rgba(0,255,140,.28); color: #c8ffe6; }
  .status.ok { background: rgba(0,255,150,.10); border: 1px solid rgba(0,255,150,.40); color: #d4ffee; box-shadow: inset 0 0 24px rgba(0,255,140,.05); }
  .status.err { background: rgba(255,90,60,.10); border: 1px solid rgba(255,110,80,.38); color: #ffd3c9; }
  .status a { color: #00ffb2; font-weight: 800; text-underline-offset: 2px; text-decoration-thickness: 2px; }
  .timer { color: var(--muted); font-variant-numeric: tabular-nums; white-space: nowrap; }
  .status-head { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 6px 10px; font-weight: 600; }
  .status-sub { margin-top: 4px; color: var(--muted); font-size: .82rem; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 100%; }
  .status-note { margin-top: 6px; color: var(--muted); font-size: .8rem; line-height: 1.45; }
  .progress {
    height: 9px;
    background: rgba(0,0,0,.45);
    border: 1px solid rgba(0,255,140,.18);
    border-radius: 99px;
    overflow: hidden;
    margin-top: 10px;
    box-shadow: inset 0 1px 4px rgba(0,0,0,.6);
  }
  .progress > div {
    height: 100%; width: 0;
    background: linear-gradient(90deg, #00d97e, #00ffb2 60%, #7dffd4);
    box-shadow: 0 0 16px rgba(0,255,160,.65);
    transition: width .4s ease;
  }
  .progress.indeterminate > div { width: 35%; animation: slide 1.2s ease-in-out infinite; }
  @keyframes slide { 0% { margin-left: -35%; } 100% { margin-left: 100%; } }
  .foot { margin-top: clamp(14px, 4vw, 20px); text-align: center; color: #5f8a74; font-size: clamp(.7rem, 2.8vw, .76rem); line-height: 1.6; padding: 0 4px; flex: none; }
  kbd { background: rgba(2,12,7,.7); border: 1px solid rgba(0,255,140,.18); border-radius: 6px; padding: 1px 6px; font-size: .72rem; }

  /* Telemóvel: ajustes finos para caber bem e ser confortável ao toque. */
  @media (max-width: 640px) {
    body { padding-top: max(18px, env(safe-area-inset-top)); }
    .wrap { max-width: 100%; }
    .brand { align-items: flex-start; }
    .brand p { max-width: 34ch; }
    input[type=url], select { font-size: 16px; } /* evita o zoom automático no iOS */
    .options { margin-top: 12px; }
    button { min-height: 54px; }
    .status { padding: 12px 13px; }
    .foot { max-width: 42ch; margin-left: auto; margin-right: auto; }
  }
  @media (max-width: 380px) {
    body { padding-left: max(10px, env(safe-area-inset-left)); padding-right: max(10px, env(safe-area-inset-right)); }
    .brand { gap: 10px; }
    .logo { border-radius: 14px; }
    .card { padding: 16px 14px; }
    button { padding-left: 12px; padding-right: 12px; }
  }
  /* iPhone/Safari: fundo estático e leve para não “piscar” branco nem
     engasgar durante o scroll elástico. */
  @supports (-webkit-touch-callout: none) {
    body::before, body::after { animation: none; }
  }
  @media (prefers-reduced-motion: reduce) {
    body::before, body::after { animation: none; }
    button::after { display: none; }
  }

  /* ================= Hacker / terminal ================= */
  /* Chuva digital (Matrix) atrás do vidro. */
  #matrix {
    position: fixed;
    inset: 0;
    width: 100%;
    height: 100%;
    z-index: 0;
    pointer-events: none;
    opacity: .26;
  }
  /* Vinheta CRT. */
  html::before {
    content: "";
    position: fixed;
    inset: 0;
    z-index: 4;
    pointer-events: none;
    background: radial-gradient(120% 95% at 50% 50%, transparent 55%, rgba(0, 0, 0, .55) 100%);
  }
  /* Linhas de scan. */
  html::after {
    content: "";
    position: fixed;
    inset: 0;
    z-index: 5;
    pointer-events: none;
    background: repeating-linear-gradient(
      to bottom,
      rgba(0, 0, 0, 0) 0px,
      rgba(0, 0, 0, 0) 2px,
      rgba(0, 0, 0, .20) 3px,
      rgba(0, 0, 0, 0) 4px
    );
    opacity: .35;
  }
  ::selection { background: rgba(0, 255, 140, .30); color: #eafff3; }
  h1, label, .hud, .foot, .status, button, .timer, kbd {
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace;
  }
  h1 {
    text-shadow:
      0 0 18px rgba(0, 255, 140, .40),
      1px 0 0 rgba(0, 255, 200, .22),
      -1px 0 0 rgba(0, 120, 90, .35);
  }
  h1::after {
    content: "_";
    color: var(--accent);
    animation: blink 1.1s steps(1) infinite;
  }
  @keyframes blink { 50% { opacity: 0; } }
  .hud {
    display: flex;
    align-items: center;
    gap: 8px;
    margin: 0 0 16px;
    padding-bottom: 12px;
    border-bottom: 1px dashed rgba(0, 255, 140, .18);
    color: #59c98e;
    font-size: .72rem;
    letter-spacing: .08em;
    text-transform: uppercase;
    -webkit-user-select: none;
    user-select: none;
  }
  .hud .dot {
    width: 8px; height: 8px;
    border-radius: 50%;
    background: var(--accent);
    box-shadow: 0 0 10px var(--accent);
    animation: pulse 2s ease-in-out infinite;
    flex: none;
  }
  .hud .cursor { animation: blink 1.1s steps(1) infinite; color: var(--accent); }
  @keyframes pulse { 0%, 100% { opacity: 1; } 50% { opacity: .35; } }
  /* Cantos técnicos no cartão de vidro. */
  .card::after {
    content: "";
    position: absolute;
    inset: 9px;
    border-radius: calc(clamp(20px, 5vw, 26px) - 7px);
    pointer-events: none;
    background:
      linear-gradient(rgba(0,255,140,.60), rgba(0,255,140,.60)) left top / 16px 1px no-repeat,
      linear-gradient(rgba(0,255,140,.60), rgba(0,255,140,.60)) left top / 1px 16px no-repeat,
      linear-gradient(rgba(0,255,140,.60), rgba(0,255,140,.60)) right top / 16px 1px no-repeat,
      linear-gradient(rgba(0,255,140,.60), rgba(0,255,140,.60)) right top / 1px 16px no-repeat,
      linear-gradient(rgba(0,255,140,.60), rgba(0,255,140,.60)) left bottom / 16px 1px no-repeat,
      linear-gradient(rgba(0,255,140,.60), rgba(0,255,140,.60)) left bottom / 1px 16px no-repeat,
      linear-gradient(rgba(0,255,140,.60), rgba(0,255,140,.60)) right bottom / 16px 1px no-repeat,
      linear-gradient(rgba(0,255,140,.60), rgba(0,255,140,.60)) right bottom / 1px 16px no-repeat;
    opacity: .55;
  }
  button { text-transform: uppercase; letter-spacing: .06em; }
  .foot {
    text-align: left;
    border-left: 1px solid rgba(0, 255, 140, .18);
    padding-left: 10px;
  }
  @media (max-width: 640px) {
    #matrix { opacity: .18; }
    html::after { opacity: .25; }
    .foot { max-width: none; margin-left: 0; margin-right: 0; }
  }
</style>
</head>
<body>
<canvas id="matrix" aria-hidden="true"></canvas>
<div class="wrap">
  <div class="brand">
    <div class="logo" aria-hidden="true">
      <svg viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
        <path d="M9 18V6l10-2v12"/><circle cx="6" cy="18" r="3"/><circle cx="19" cy="16" r="3"/>
      </svg>
    </div>
    <div>
      <h1>Youtube2Mp3</h1>
      <p>Cole o link do vídeo ou da playlist, escolha a qualidade e baixe.</p>
    </div>
  </div>

  <form class="card" id="form">
    <div class="hud" aria-hidden="true"><span class="dot"></span>root@youtube2mp3:~$ <span class="cursor">▊</span></div>
    <label for="url">Link do vídeo ou playlist</label>
    <div class="row">
      <input id="url" name="url" type="url" required
             placeholder="https://www.youtube.com/watch?v=... ou /playlist?list=..."
             autocomplete="off" spellcheck="false" autofocus>
    </div>

    <div class="options">
      <div>
        <label for="quality">Qualidade do MP3</label>
        <select id="quality" name="quality">
          <option value="320">320 kbps (melhor)</option>
          <option value="256">256 kbps</option>
          <option value="192" selected>192 kbps (recomendado)</option>
          <option value="128">128 kbps</option>
          <option value="96">96 kbps</option>
        </select>
      </div>
    </div>

    <button id="btn" type="submit">
      <span class="spinner"></span>
      <span id="btn-label">BAIXAR MP3</span>
    </button>

    <div class="status" id="status"></div>
  </form>

  <p class="foot">
    Playlists são entregues em um arquivo <strong>.zip</strong> (até {{ max_playlist }} vídeos por download;
    playlists maiores baixam só os {{ max_playlist }} primeiros).<br>
    O arquivo fica disponível para rebaixar por 1 hora.<br>
    Baixe apenas conteúdo que você tem direito de usar.
  </p>
</div>

<script>
  const form = document.getElementById('form');
  const input = document.getElementById('url');
  const quality = document.getElementById('quality');
  const btn = document.getElementById('btn');
  const btnLabel = document.getElementById('btn-label');
  const statusBox = document.getElementById('status');

  let timerId = null;

  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, c => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    }[c]));
  }

  function setStatus(kind, html) {
    statusBox.className = 'status show ' + kind;
    statusBox.innerHTML = html;
  }

  function clearStatus() {
    statusBox.className = 'status';
    statusBox.innerHTML = '';
  }

  function setLoading(loading) {
    btn.disabled = loading;
    btn.classList.toggle('loading', loading);
    btnLabel.textContent = loading ? 'PROCESSANDO…' : 'BAIXAR MP3';
  }

  function startTimer() {
    const started = Date.now();
    clearInterval(timerId);
    timerId = setInterval(() => {
      const el = document.getElementById('elapsed');
      if (el) el.textContent = Math.floor((Date.now() - started) / 1000) + 's';
    }, 500);
  }

  function stopTimer() { clearInterval(timerId); }

  function renderWorking(job) {
    const total = job.total;
    const completed = job.completed || 0;
    let head, sub = '', bar;
    const elapsed = '<span class="timer">(<span id="elapsed">0s</span>)</span>';

    if (job.status === 'queued') {
      head = 'Na fila… ' + elapsed;
    } else if (job.phase === 'probe') {
      head = 'Analisando link… ' + elapsed;
    } else if (job.converting) {
      head = 'Convertendo áudio… ' + elapsed;
      sub = job.current ? escapeHtml(job.current) : '';
    } else {
      const n = total ? Math.min(completed + 1, total) : completed + 1;
      head = (total ? 'Baixando ' + n + ' de ' + total : 'Baixando vídeo ' + n) + ' ' + elapsed;
      sub = job.current ? escapeHtml(job.current) : '';
    }

    if (total) {
      const pct = Math.max(0, Math.min(100, job.percent || 0));
      bar = '<div class="progress"><div style="width:' + pct + '%"></div></div>';
    } else {
      bar = '<div class="progress indeterminate"><div></div></div>';
    }

    let note = '';
    if (job.truncated) {
      note = '<div class="status-note">⚠️ Playlist com ' +
        (job.playlist_total ? job.playlist_total + ' vídeos' : 'mais de ' + total + ' vídeos') +
        ' — baixando apenas os primeiros ' + total + '.</div>';
    }

    setStatus('info',
      '<div class="status-head"><span>' + head + '</span>' +
      '<span>' + (total ? Math.round(job.percent || 0) + '%' : '') + '</span></div>' +
      bar +
      (sub ? '<div class="status-sub">' + sub + '</div>' : '') +
      note);
  }

  function fileUrl(jobId) {
    return '/api/jobs/' + encodeURIComponent(jobId) + '/file';
  }

  function triggerDownload(jobId, filename) {
    const link = document.createElement('a');
    link.href = fileUrl(jobId);
    link.download = filename || 'audio.mp3';
    document.body.appendChild(link);
    link.click();
    link.remove();
  }

  async function pollJob(jobId) {
    const res = await fetch('/api/jobs/' + encodeURIComponent(jobId), { cache: 'no-store' });
    if (!res.ok) {
      const error = new Error('O download expirou. Tente novamente.');
      error.fatal = true;
      throw error;
    }
    const job = await res.json();

    if (job.status === 'error') {
      const error = new Error(job.error || 'Falha no download.');
      error.fatal = true;
      throw error;
    }

    if (job.status === 'done') {
      const doneName = escapeHtml(job.filename || 'audio.mp3');
      const count = job.completed || job.total || 1;
      const href = fileUrl(jobId);
      const note = job.truncated
        ? '<div class="status-note">⚠️ Playlist com ' +
          (job.playlist_total ? job.playlist_total + ' vídeos' : 'mais de ' + count + ' vídeos') +
          ' — ' +
          (count >= job.total
            ? 'baixados os primeiros ' + count
            : 'baixados ' + count + ' dos primeiros ' + job.total) +
          '.</div>'
        : '';
      setStatus('ok',
        '✅ Pronto! ' +
        (job.is_zip
          ? '<strong>' + count + ' MP3</strong> em <strong>' + doneName + '</strong>'
          : '<strong>' + doneName + '</strong>') +
        ' — <a href="' + href + '" download="' + doneName + '">baixar o arquivo</a>' +
        ' <span class="timer">(disponível por 1 hora)</span>' + note);
      triggerDownload(jobId, job.filename);
      input.value = '';
      input.focus();
      return true;
    }

    renderWorking(job);
    return false;
  }

  async function waitJob(jobId) {
    let failures = 0;
    for (;;) {
      try {
        if (await pollJob(jobId)) return;
        failures = 0;
      } catch (err) {
        if (err.fatal || ++failures >= 4) throw err;
        await new Promise(resolve => setTimeout(resolve, 1200));
        continue;
      }
      await new Promise(resolve => setTimeout(resolve, 900));
    }
  }

  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (btn.disabled) return;

    const url = input.value.trim();
    if (!url) return;

    clearStatus();
    stopTimer();
    setLoading(true);
    setStatus('info', 'Iniciando…');
    startTimer();

    try {
      const res = await fetch('/api/jobs', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ url, quality: quality.value })
      });

      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || 'Não foi possível iniciar o download.');

      await waitJob(data.id);
    } catch (err) {
      setStatus('err', '⚠️ ' + escapeHtml(err.message || 'Não foi possível baixar esse vídeo.'));
    } finally {
      stopTimer();
      setLoading(false);
    }
  });

  // Chuva digital estilo Matrix, em canvas, atrás do vidro.
  (function () {
    var canvas = document.getElementById('matrix');
    if (!canvas) return;
    var ctx = canvas.getContext('2d');
    var reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    var glyphs = 'アイウエオカキクケコサシスセソタチツテトナニヌネノハヒフヘホマミムメモヤユヨラリルレロワヲン0123456789ABCDEF<>[]{}/|=+*#$%&';
    var fontSize = 16;
    var width = 0, height = 0, columns = 0, drops = [];
    var last = 0;

    function resize() {
      width = window.innerWidth;
      height = window.innerHeight;
      var dpr = Math.min(window.devicePixelRatio || 1, 2);
      canvas.width = Math.floor(width * dpr);
      canvas.height = Math.floor(height * dpr);
      canvas.style.width = width + 'px';
      canvas.style.height = height + 'px';
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      fontSize = width < 480 ? 13 : 16;
      columns = Math.ceil(width / fontSize);
      drops = [];
      for (var i = 0; i < columns; i++) drops.push(Math.random() * -40);
      ctx.fillStyle = '#040706';
      ctx.fillRect(0, 0, width, height);
    }

    function draw(ts) {
      var frame = 1000 / 20;
      if (ts && ts - last < frame) { requestAnimationFrame(draw); return; }
      last = ts || 0;
      ctx.fillStyle = 'rgba(4, 7, 6, 0.10)';
      ctx.fillRect(0, 0, width, height);
      ctx.font = fontSize + 'px ui-monospace, Menlo, monospace';
      for (var i = 0; i < columns; i++) {
        var x = i * fontSize;
        var y = drops[i] * fontSize;
        if (y > 0 && y < height + fontSize) {
          var ch = glyphs.charAt((Math.random() * glyphs.length) | 0);
          ctx.fillStyle = Math.random() > 0.97 ? '#d8ffe9' : '#00ff8c';
          ctx.fillText(ch, x, y);
        }
        if (y > height && Math.random() > 0.975) drops[i] = 0;
        drops[i] += 0.6 + Math.random() * 0.8;
      }
      requestAnimationFrame(draw);
    }

    function start() {
      resize();
      if (reduce) {
        // Sem animação: desenha uma vez, bem discreto.
        ctx.fillStyle = '#040706';
        ctx.fillRect(0, 0, width, height);
        ctx.font = fontSize + 'px ui-monospace, Menlo, monospace';
        for (var i = 0; i < columns; i++) {
          ctx.fillStyle = 'rgba(0, 255, 140, 0.30)';
          ctx.fillText(glyphs.charAt((Math.random() * glyphs.length) | 0), i * fontSize, Math.random() * height);
        }
        return;
      }
      requestAnimationFrame(draw);
    }

    var resizeTimer;
    window.addEventListener('resize', function () {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(resize, 200);
    }, { passive: true });

    start();
  })();

</script>
</body>
</html>
"""


@app.get("/")
def index():
    return render_template_string(HTML, max_playlist=MAX_PLAYLIST)


@app.post("/api/jobs")
def create_job():
    _purge_stale_jobs()

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = {}
    raw_url = data.get("url")
    url = _normalize_url(raw_url) if isinstance(raw_url, str) else None
    quality = str(data.get("quality") or "192")

    if not url:
        return jsonify(error="Informe um link válido de vídeo ou playlist do YouTube."), 400
    if quality not in {"96", "128", "192", "256", "320"}:
        quality = "192"

    if not _SLOTS.acquire(blocking=False):
        return jsonify(error="Já há downloads em andamento. Aguarde um instante e tente novamente."), 429

    try:
        workdir = tempfile.mkdtemp(prefix="yt2mp3-")
    except OSError as exc:
        _SLOTS.release()
        return jsonify(error=f"Não foi possível criar a pasta temporária: {exc}"), 500
    job = {
        "id": uuid.uuid4().hex,
        "url": url,
        "quality": quality,
        "status": "queued",
        "phase": "queued",
        "total": None,
        "completed": 0,
        "frac": 0.0,
        "converting": False,
        "current": "",
        "title": "",
        "error": None,
        "probe_error": None,
        "path": None,
        "filename": None,
        "is_zip": False,
        "is_playlist": False,
        "truncated": False,
        "playlist_total": None,
        "created": time.time(),
        "finished": None,
        "workdir": workdir,
    }

    with JOBS_LOCK:
        JOBS[job["id"]] = job

    try:
        threading.Thread(
            target=_run_job, args=(job,), daemon=True, name=f"yt2mp3-{job['id'][:8]}"
        ).start()
    except Exception as exc:  # noqa: BLE001
        with JOBS_LOCK:
            JOBS.pop(job["id"], None)
        shutil.rmtree(workdir, ignore_errors=True)
        _SLOTS.release()
        app.logger.exception("não foi possível iniciar o job")
        return jsonify(error=f"Não foi possível iniciar o download: {exc}"), 500

    return jsonify(id=job["id"]), 202


@app.get("/api/jobs/<job_id>")
def job_status(job_id):
    _purge_stale_jobs()
    job = JOBS.get(job_id)
    if not job:
        return jsonify(error="Job não encontrado ou expirado."), 404

    percent = None
    if job["status"] == "done":
        percent = 100
    elif job["total"]:
        percent = min(100, round((job["completed"] + job["frac"]) / job["total"] * 100))

    return jsonify(
        status=job["status"],
        phase=job["phase"],
        total=job["total"],
        completed=job["completed"],
        percent=percent,
        current=job["current"],
        title=job["title"],
        converting=job["converting"],
        error=job["error"],
        filename=job["filename"],
        is_zip=job["is_zip"],
        truncated=job["truncated"],
        playlist_total=job["playlist_total"],
    )


@app.get("/api/jobs/<job_id>/file")
def job_file(job_id):
    job = JOBS.get(job_id)
    if not job or job["status"] != "done" or not job.get("path"):
        return jsonify(error="Arquivo não disponível."), 404

    return send_file(
        job["path"],
        mimetype="application/zip" if job["is_zip"] else "audio/mpeg",
        as_attachment=True,
        download_name=job["filename"],
        max_age=0,
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    print(f"\n  Youtube2Mp3 rodando em http://127.0.0.1:{port}\n")
    app.run(host="127.0.0.1", port=port, debug=False, threaded=True)
