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
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>YouTube → MP3</title>
<style>
  :root {
    --bg: #0d1017;
    --card: #151a23;
    --border: #262d3b;
    --text: #e7ebf3;
    --muted: #8b95a7;
    --accent: #ff3b5c;
    --accent-2: #ff7a3d;
    --ok: #3ddc97;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    min-height: 100vh;
    display: grid;
    place-items: center;
    padding: 24px;
    background:
      radial-gradient(900px 500px at 15% -10%, rgba(255,59,92,.18), transparent 60%),
      radial-gradient(700px 400px at 100% 0%, rgba(255,122,61,.12), transparent 55%),
      var(--bg);
    color: var(--text);
    font-family: ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
  }
  .wrap { width: 100%; max-width: 620px; }
  .brand { display: flex; align-items: center; gap: 12px; margin-bottom: 22px; }
  .logo {
    width: 46px; height: 46px; border-radius: 13px;
    display: grid; place-items: center;
    background: linear-gradient(135deg, var(--accent), var(--accent-2));
    box-shadow: 0 8px 24px rgba(255,59,92,.35);
    flex: none;
  }
  .logo svg { width: 24px; height: 24px; }
  h1 { font-size: 1.35rem; margin: 0; letter-spacing: -.02em; }
  .brand p { margin: 2px 0 0; color: var(--muted); font-size: .85rem; }
  .card {
    background: linear-gradient(180deg, rgba(255,255,255,.03), transparent), var(--card);
    border: 1px solid var(--border);
    border-radius: 18px;
    padding: 22px;
    box-shadow: 0 24px 60px rgba(0,0,0,.35);
  }
  label { display: block; font-size: .82rem; font-weight: 600; color: var(--muted); margin-bottom: 8px; letter-spacing: .02em; }
  .row { display: flex; gap: 10px; }
  input[type=url] {
    flex: 1; min-width: 0;
    background: #0e131c;
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 14px 15px;
    color: var(--text);
    font-size: .95rem;
    outline: none;
    transition: border-color .15s, box-shadow .15s;
  }
  input[type=url]:focus { border-color: var(--accent); box-shadow: 0 0 0 4px rgba(255,59,92,.14); }
  input[type=url]::placeholder { color: #5b6475; }
  select {
    background: #0e131c;
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 14px 12px;
    color: var(--text);
    font-size: .9rem;
    outline: none;
    cursor: pointer;
  }
  .options { display: grid; grid-template-columns: 1fr 150px; gap: 10px; margin-top: 12px; }
  @media (max-width: 480px) { .options { grid-template-columns: 1fr; } }
  button {
    width: 100%;
    margin-top: 14px;
    border: none;
    border-radius: 12px;
    padding: 15px 18px;
    font-size: 1rem;
    font-weight: 700;
    color: #fff;
    cursor: pointer;
    background: linear-gradient(135deg, var(--accent), var(--accent-2));
    box-shadow: 0 10px 30px rgba(255,59,92,.3);
    transition: transform .12s, opacity .15s, box-shadow .15s;
    display: flex; align-items: center; justify-content: center; gap: 10px;
  }
  button:hover:not(:disabled) { transform: translateY(-1px); box-shadow: 0 14px 34px rgba(255,59,92,.4); }
  button:disabled { opacity: .6; cursor: not-allowed; }
  .spinner {
    width: 17px; height: 17px; border-radius: 50%;
    border: 2.5px solid rgba(255,255,255,.35);
    border-top-color: #fff;
    animation: spin .8s linear infinite;
    display: none;
  }
  button.loading .spinner { display: block; }
  @keyframes spin { to { transform: rotate(360deg); } }
  .status {
    margin-top: 16px;
    border-radius: 12px;
    padding: 13px 15px;
    font-size: .9rem;
    display: none;
    line-height: 1.5;
    word-break: break-word;
  }
  .status.show { display: block; }
  .status.info { background: rgba(255,59,92,.1); border: 1px solid rgba(255,59,92,.3); color: #ffc9d3; }
  .status.ok { background: rgba(61,220,151,.1); border: 1px solid rgba(61,220,151,.3); color: #b8f5dc; }
  .status.err { background: rgba(255,122,61,.1); border: 1px solid rgba(255,122,61,.35); color: #ffd6c4; }
  .status a { color: var(--ok); font-weight: 700; }
  .timer { color: var(--muted); font-variant-numeric: tabular-nums; white-space: nowrap; }
  .status-head { display: flex; justify-content: space-between; gap: 10px; font-weight: 600; }
  .status-sub { margin-top: 4px; color: var(--muted); font-size: .82rem; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .status-note { margin-top: 6px; color: var(--muted); font-size: .8rem; line-height: 1.45; }
  .progress { height: 8px; background: #0e131c; border: 1px solid var(--border); border-radius: 99px; overflow: hidden; margin-top: 10px; }
  .progress > div { height: 100%; width: 0; background: linear-gradient(90deg, var(--accent), var(--accent-2)); transition: width .4s ease; }
  .progress.indeterminate > div { width: 35%; animation: slide 1.2s ease-in-out infinite; }
  @keyframes slide { 0% { margin-left: -35%; } 100% { margin-left: 100%; } }
  .foot { margin-top: 18px; text-align: center; color: #5b6475; font-size: .76rem; line-height: 1.6; }
  kbd { background:#0e131c; border:1px solid var(--border); border-radius:5px; padding:1px 6px; font-size:.72rem; }
</style>
</head>
<body>
<div class="wrap">
  <div class="brand">
    <div class="logo" aria-hidden="true">
      <svg viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
        <path d="M9 18V6l10-2v12"/><circle cx="6" cy="18" r="3"/><circle cx="19" cy="16" r="3"/>
      </svg>
    </div>
    <div>
      <h1>YouTube → MP3</h1>
      <p>Cole o link do vídeo ou da playlist, escolha a qualidade e baixe.</p>
    </div>
  </div>

  <form class="card" id="form">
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
      <span id="btn-label">Baixar MP3</span>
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
    btnLabel.textContent = loading ? 'Processando…' : 'Baixar MP3';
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
    print(f"\n  YouTube → MP3 rodando em http://127.0.0.1:{port}\n")
    app.run(host="127.0.0.1", port=port, debug=False, threaded=True)
