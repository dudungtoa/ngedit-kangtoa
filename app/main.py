import asyncio
import json
import os
import secrets
import shutil
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from app.video_engine import STYLE_PRESETS, render_video_async

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

APP_NAME = os.getenv("APP_NAME", "NgeditKangToa")
TEHNYAI_BASE_URL = os.getenv("TEHNYAI_BASE_URL", "https://tehnyaimelda.kangtoaproject.cloud/v1").rstrip("/")
TEHNYAI_API_KEY = os.getenv("TEHNYAI_API_KEY", "").strip()
TEHNYAI_MODEL = os.getenv("TEHNYAI_MODEL", "auto").strip()
VOICEBOX_BASE_URL = os.getenv("VOICEBOX_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
N8N_WEBHOOK_URL_ENV = os.getenv("N8N_WEBHOOK_URL", "").strip()
N8N_INBOUND_TOKEN = os.getenv("N8N_INBOUND_TOKEN", "ngedit-n8n-token").strip()

DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "ngedit.sqlite3"
TEMP_DIR = DATA_DIR / "temp_24h"
RENDERS_DIR = DATA_DIR / "renders_24h"
VOICES_DIR = DATA_DIR / "voices"

for d in (DATA_DIR, TEMP_DIR, RENDERS_DIR, VOICES_DIR):
    d.mkdir(parents=True, exist_ok=True)

app = FastAPI(title=APP_NAME)
templates = Jinja2Templates(directory=str(BASE_DIR / "app" / "templates"))
job_queue: asyncio.Queue[int] = asyncio.Queue()

KARAOKE_SCRIPTS = [
{
    "id": "hook_energi",
    "title": "Naskah 1 — Hook Clipper & Energi Tinggi (20 detik)",
    "duration_sec": 20,
    "text": (
        "Stop scroll dulu! Kebanyakan orang gagal bukan karena kurang pintar, "
        "tapi karena terlalu lama menunda langkah pertama. "
        "Coba perhatikan tiga detik awal video ini, dan lihat bagaimana perubahan kecil "
        "bisa bikin hasilnya melonjak drastis hari ini juga!"
    ),
},
{
    "id": "story_tenang",
    "title": "Naskah 2 — Storytelling & Intonasi Dinamis (22 detik)",
    "duration_sec": 22,
    "text": (
        "Pernah merasa sudah kerja keras seharian, tapi hasilnya masih jalan di tempat? "
        "Tenang, kamu tidak sendirian. Kadang yang perlu diubah bukan seberapa keras kita berlari, "
        "melainkan arah dan ritme langkah yang kita pilih setiap pagi."
    ),
},
]


def now_iso() -> str:
return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def get_db() -> sqlite3.Connection:
conn = sqlite3.connect(str(DB_PATH))
conn.row_factory = sqlite3.Row
return conn


def get_setting(conn: sqlite3.Connection, key: str, default: str = "") -> str:
row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
return row["value"] if row else default


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
conn.execute(
    "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
    (key, value, now_iso()),
)


def init_db() -> None:
conn = get_db()
try:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS voice_profiles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            script_id TEXT DEFAULT '',
            file_path TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS learned_skills (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category TEXT NOT NULL,
            rule_text TEXT NOT NULL,
            source_prompt TEXT DEFAULT '',
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS edit_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            prompt TEXT NOT NULL,
            style_preset TEXT NOT NULL,
            reference_url TEXT DEFAULT '',
            music_mood TEXT DEFAULT '',
            beat_bpm INTEGER DEFAULT 120,
            resolution TEXT NOT NULL DEFAULT '1080p',
            voice_profile_id INTEGER,
            source_video_path TEXT DEFAULT '',
            music_path TEXT DEFAULT '',
            output_video_path TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'queued',
            progress INTEGER NOT NULL DEFAULT 0,
            status_message TEXT DEFAULT 'Menunggu antrean...',
            plan_json TEXT DEFAULT '{}',
            captions_json TEXT DEFAULT '{}',
            error_message TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """
    )
    skill_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM learned_skills").fetchone()["cnt"]
    if skill_cnt == 0:
        conn.execute(
            "INSERT INTO learned_skills (category, rule_text, source_prompt, created_at) VALUES (?, ?, ?, ?)",
            (
                "Hook & Retensi",
                "Buka 3 detik pertama dengan pernyataan kontras atau pertanyaan memancing rasa penasaran tanpa basa-basi.",
                "Default Clipper Rule",
                now_iso(),
            ),
        )
    if TEHNYAI_API_KEY and not get_setting(conn, "tehnyai_api_key"):
        set_setting(conn, "tehnyai_api_key", TEHNYAI_API_KEY)
    if N8N_WEBHOOK_URL_ENV and not get_setting(conn, "n8n_webhook_url"):
        set_setting(conn, "n8n_webhook_url", N8N_WEBHOOK_URL_ENV)
    conn.commit()
finally:
    conn.close()


init_db()


def cleanup_24h_files(max_age_seconds: int = 86400) -> int:
now_ts = time.time()
deleted = 0
for folder in (TEMP_DIR, RENDERS_DIR):
    if not folder.exists():
        continue
    for item in folder.iterdir():
        if item.is_file():
            try:
                if (now_ts - item.stat().st_mtime) >= max_age_seconds:
                    item.unlink(missing_ok=True)
                    deleted += 1
            except Exception:
                pass
return deleted


async def periodic_cleanup_loop() -> None:
while True:
    cleanup_24h_files(86400)
    await asyncio.sleep(3600)


def update_job_progress(job_id: int, status: str, progress: int, message: str, **extra) -> None:
conn = get_db()
try:
    sets = ["status = ?", "progress = ?", "status_message = ?", "updated_at = ?"]
    vals: list = [status, progress, message, now_iso()]
    for k, v in extra.items():
        sets.append(f"{k} = ?")
        vals.append(v)
    vals.append(job_id)
    conn.execute(f"UPDATE edit_jobs SET {', '.join(sets)} WHERE id = ?", vals)
    conn.commit()
finally:
    conn.close()


async def ask_tehnyai_planner(
prompt: str,
style_preset: str,
reference_url: str,
music_mood: str,
beat_bpm: int,
skills: list[str],
revision_note: str = "",
) -> dict:
conn = get_db()
try:
    api_key = get_setting(conn, "tehnyai_api_key", TEHNYAI_API_KEY).strip()
    model = get_setting(conn, "tehnyai_model", TEHNYAI_MODEL).strip() or "auto"
finally:
    conn.close()

preset_info = STYLE_PRESETS.get(style_preset, STYLE_PRESETS["clipper_fast_hook"])
skills_block = "\n".join(f"- {s}" for s in skills[-15:]) or "- Gunakan pacing cepat dan hook kuat."

system_msg = (
    "Anda adalah Sutradara Video Pendek & Strategist Algoritma TikTok/Reels/Shorts. "
    "Balas HANYA dalam format JSON valid tanpa markdown ```json dengan struktur persis: "
    '{"hook":"teks hook 3 detik pertama","voiceover_script":"naskah narasi voiceover lengkap",'
    '"segments":[{"caption":"teks singkat di layar","duration":2.2}],'
    '"captions":{"tiktok":"caption + hashtag SEO","instagram_reels":"caption + hashtag","youtube_shorts":"judul + deskripsi SEO"},'
    '"new_skill":"1 kalimat aturan pembelajaran baru jika ini adalah revisi, atau kosong"}'
)

user_msg = (
    f"Instruksi Utama Pengguna: {prompt}\n"
    f"Preset Gaya: {preset_info['name']} ({preset_info['description']})\n"
    f"Link Video Referensi: {reference_url or 'Tidak ada'}\n"
    f"Suasana Musik & Beat: {music_mood or 'Energik'} ({beat_bpm} BPM)\n"
    f"Skill Terpelajari Sebelumnya:\n{skills_block}\n"
    f"Catatan Revisi Tambahan: {revision_note or 'Tidak ada'}"
)

if api_key:
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            r = await client.post(
                f"{TEHNYAI_BASE_URL}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system_msg},
                        {"role": "user", "content": user_msg},
                    ],
                },
            )
            r.raise_for_status()
            raw_text = r.json()["choices"][0]["message"]["content"].strip()
            cleaned = raw_text.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
            parsed = json.loads(cleaned)
            if isinstance(parsed, dict) and "segments" in parsed:
                return parsed
    except Exception:
        pass

words = [w for w in prompt.split() if w]
hook = " ".join(words[:7]).upper() or "RAHASIA KONTEN VIRAL HARI INI"
return {
    "hook": hook,
    "voiceover_script": f"{hook}. {prompt}. Simak sampai akhir agar tidak ketinggalan poin pentingnya!",
    "segments": [
        {"caption": hook[:45], "duration": 2.5},
        {"caption": "Ritme cepat selaras beat musik", "duration": 2.5},
        {"caption": "Poin inti yang langsung ke sasaran", "duration": 2.5},
        {"caption": "Simpan & bagikan sekarang!", "duration": 2.5},
    ],
    "captions": {
        "tiktok": f"{hook} — Simak sampai habis! #fyp #tips #kontenkreator #viral",
        "instagram_reels": f"{hook}\n\nSimpan video ini untuk referensi berikutnya. #reels #edukasi #kreator",
        "youtube_shorts": f"{hook} #Shorts",
    },
    "new_skill": f"Terapkan revisi: {revision_note[:120]}" if revision_note else "",
}


async def generate_voiceover_audio(voice_profile_path: Path | None, script_text: str, out_audio: Path) -> Path | None:
if not voice_profile_path or not voice_profile_path.exists() or not script_text.strip():
    return None
try:
    async with httpx.AsyncClient(timeout=45.0) as client:
        with voice_profile_path.open("rb") as f:
            r = await client.post(
                f"{VOICEBOX_BASE_URL}/api/clone",
                data={"text": script_text},
                files={"reference_audio": (voice_profile_path.name, f, "audio/webm")},
            )
        if r.status_code == 200 and r.content:
            out_audio.write_bytes(r.content)
            return out_audio
except Exception:
    pass
return None


async def notify_n8n_webhook(payload: dict) -> None:
conn = get_db()
try:
    hook_url = get_setting(conn, "n8n_webhook_url", N8N_WEBHOOK_URL_ENV).strip()
finally:
    conn.close()
if not hook_url:
    return
try:
    async with httpx.AsyncClient(timeout=15.0) as client:
        await client.post(hook_url, json=payload)
except Exception:
    pass


async def process_single_job(job_id: int, revision_note: str = "") -> None:
conn = get_db()
try:
    job = conn.execute("SELECT * FROM edit_jobs WHERE id = ?", (job_id,)).fetchone()
    if not job:
        return
    skills_rows = conn.execute("SELECT rule_text FROM learned_skills ORDER BY id DESC LIMIT 15").fetchall()
    skills = [r["rule_text"] for r in skills_rows]
    voice_row = None
    if job["voice_profile_id"]:
        voice_row = conn.execute("SELECT * FROM voice_profiles WHERE id = ?", (job["voice_profile_id"],)).fetchone()
finally:
    conn.close()

try:
    update_job_progress(job_id, "processing", 15, "Memvalidasi aset & membaca referensi gaya...")
    await asyncio.sleep(0.3)

    update_job_progress(job_id, "processing", 35, "LLM TehNyaiImelda menyusun skrip hook, timeline & caption SEO...")
    plan = await ask_tehnyai_planner(
        prompt=job["prompt"],
        style_preset=job["style_preset"],
        reference_url=job["reference_url"],
        music_mood=job["music_mood"],
        beat_bpm=job["beat_bpm"],
        skills=skills,
        revision_note=revision_note,
    )

    new_skill = (plan.get("new_skill") or "").strip()
    if new_skill and revision_note:
        conn = get_db()
        try:
            conn.execute(
                "INSERT INTO learned_skills (category, rule_text, source_prompt, created_at) VALUES (?, ?, ?, ?)",
                ("Revisi Pengguna", new_skill, revision_note[:200], now_iso()),
            )
            conn.commit()
        finally:
            conn.close()

    update_job_progress(job_id, "processing", 60, "Menyiapkan audio Voicebox & sinkronisasi beat...")
    vo_path = None
    if voice_row:
        vo_candidate = TEMP_DIR / f"vo_{job_id}_{secrets.token_hex(4)}.wav"
        vo_path = await generate_voiceover_audio(
            Path(voice_row["file_path"]),
            plan.get("voiceover_script", ""),
            vo_candidate,
        )

    update_job_progress(job_id, "processing", 82, f"Merender video {job['resolution']} lewat FFmpeg...")
    out_file = RENDERS_DIR / f"ngedit_{job_id}_{job['resolution']}_{secrets.token_hex(3)}.mp4"
    src_vid = Path(job["source_video_path"]) if job["source_video_path"] else None
    mus_aud = Path(job["music_path"]) if job["music_path"] else None

    await render_video_async(
        output_path=out_file,
        resolution=job["resolution"],
        preset_key=job["style_preset"],
        hook_text=plan.get("hook", ""),
        segments=plan.get("segments") or [],
        source_video=src_vid,
        voiceover_audio=vo_path,
        music_audio=mus_aud,
        beat_bpm=job["beat_bpm"] or 120,
    )

    captions = plan.get("captions") or {}
    update_job_progress(
        job_id,
        "completed",
        100,
        "Selesai! Video siap diunduh (tersimpan 24 jam).",
        output_video_path=str(out_file),
        plan_json=json.dumps(plan, ensure_ascii=False),
        captions_json=json.dumps(captions, ensure_ascii=False),
        error_message="",
    )

    await notify_n8n_webhook(
        {
            "event": "job.completed",
            "job_id": job_id,
            "title": job["title"],
            "resolution": job["resolution"],
            "download_url": f"/api/jobs/{job_id}/download",
            "captions": captions,
        }
    )
except Exception as exc:
    update_job_progress(
        job_id,
        "failed",
        100,
        "Proses gagal.",
        error_message=str(exc),
    )


async def worker_loop() -> None:
while True:
    job_id = await job_queue.get()
    try:
        await process_single_job(job_id)
    finally:
        job_queue.task_done()


@app.on_event("startup")
async def on_startup() -> None:
cleanup_24h_files(86400)
asyncio.create_task(periodic_cleanup_loop())
asyncio.create_task(worker_loop())


@app.get("/health")
def health():
return {"status": "ok", "app": APP_NAME}


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
return templates.TemplateResponse(
    request,
    "dashboard.html",
    {
        "app_name": APP_NAME,
        "presets": STYLE_PRESETS,
        "karaoke_scripts": KARAOKE_SCRIPTS,
    },
)


@app.get("/api/bootstrap")
def api_bootstrap():
conn = get_db()
try:
    jobs = conn.execute("SELECT * FROM edit_jobs ORDER BY id DESC LIMIT 20").fetchall()
    voices = conn.execute("SELECT id, name, script_id, created_at FROM voice_profiles ORDER BY id DESC").fetchall()
    skills = conn.execute("SELECT * FROM learned_skills ORDER BY id DESC LIMIT 50").fetchall()
    return {
        "ok": True,
        "presets": STYLE_PRESETS,
        "karaoke_scripts": KARAOKE_SCRIPTS,
        "jobs": [dict(j) for j in jobs],
        "voices": [dict(v) for v in voices],
        "skills": [dict(s) for s in skills],
        "settings": {
            "tehnyai_base_url": get_setting(conn, "tehnyai_base_url", TEHNYAI_BASE_URL),
            "has_tehnyai_key": bool(get_setting(conn, "tehnyai_api_key", TEHNYAI_API_KEY)),
            "tehnyai_model": get_setting(conn, "tehnyai_model", TEHNYAI_MODEL),
            "n8n_webhook_url": get_setting(conn, "n8n_webhook_url", N8N_WEBHOOK_URL_ENV),
        },
    }
finally:
    conn.close()


@app.post("/api/settings")
async def api_save_settings(request: Request):
body = await request.json()
conn = get_db()
try:
    if body.get("tehnyai_base_url"):
        set_setting(conn, "tehnyai_base_url", str(body["tehnyai_base_url"]).strip())
    if body.get("tehnyai_api_key"):
        set_setting(conn, "tehnyai_api_key", str(body["tehnyai_api_key"]).strip())
    if body.get("tehnyai_model"):
        set_setting(conn, "tehnyai_model", str(body["tehnyai_model"]).strip())
    if "n8n_webhook_url" in body:
        set_setting(conn, "n8n_webhook_url", str(body["n8n_webhook_url"] or "").strip())
    conn.commit()
    return {"ok": True}
finally:
    conn.close()


@app.post("/api/voices")
async def api_upload_voice(
name: str = Form(...),
script_id: str = Form(""),
audio: UploadFile = File(...),
):
clean_name = name.strip() or f"Suara_{int(time.time())}"
ext = Path(audio.filename or "sample.webm").suffix or ".webm"
target = VOICES_DIR / f"voice_{int(time.time())}_{secrets.token_hex(4)}{ext}"
with target.open("wb") as f:
    shutil.copyfileobj(audio.file, f)

conn = get_db()
try:
    cur = conn.execute(
        "INSERT INTO voice_profiles (name, script_id, file_path, created_at) VALUES (?, ?, ?, ?)",
        (clean_name, script_id, str(target), now_iso()),
    )
    conn.commit()
    return {"ok": True, "id": cur.lastrowid, "name": clean_name}
finally:
    conn.close()


@app.post("/api/jobs")
async def api_create_job(
title: str = Form(...),
prompt: str = Form(...),
style_preset: str = Form("clipper_fast_hook"),
reference_url: str = Form(""),
music_mood: str = Form("Energik & Fast Beat"),
beat_bpm: int = Form(120),
resolution: str = Form("1080p"),
voice_profile_id: str = Form(""),
video_file: UploadFile | None = File(None),
music_file: UploadFile | None = File(None),
):
res_clean = "1080p" if resolution == "1080p" else "720p"
vid_path = ""
mus_path = ""

if video_file and video_file.filename:
    ext = Path(video_file.filename).suffix or ".mp4"
    dst = TEMP_DIR / f"src_{int(time.time())}_{secrets.token_hex(4)}{ext}"
    with dst.open("wb") as f:
        shutil.copyfileobj(video_file.file, f)
    vid_path = str(dst)

if music_file and music_file.filename:
    ext = Path(music_file.filename).suffix or ".mp3"
    dst = TEMP_DIR / f"mus_{int(time.time())}_{secrets.token_hex(4)}{ext}"
    with dst.open("wb") as f:
        shutil.copyfileobj(music_file.file, f)
    mus_path = str(dst)

vp_id = int(voice_profile_id) if voice_profile_id.strip().isdigit() else None
ts = now_iso()

conn = get_db()
try:
    cur = conn.execute(
        """
        INSERT INTO edit_jobs (
            title, prompt, style_preset, reference_url, music_mood, beat_bpm,
            resolution, voice_profile_id, source_video_path, music_path,
            status, progress, status_message, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', 5, 'Masuk antrean render...', ?, ?)
        """,
        (
            title.strip() or "Proyek Video",
            prompt.strip(),
            style_preset,
            reference_url.strip(),
            music_mood.strip(),
            int(beat_bpm or 120),
            res_clean,
            vp_id,
            vid_path,
            mus_path,
            ts,
            ts,
        ),
    )
    job_id = cur.lastrowid
    conn.commit()
finally:
    conn.close()

await job_queue.put(job_id)
return {"ok": True, "job_id": job_id}


@app.post("/api/jobs/{job_id}/revise")
async def api_revise_job(job_id: int, request: Request):
body = await request.json()
revision_prompt = (body.get("revision_prompt") or "").strip()
new_resolution = (body.get("resolution") or "").strip()
if not revision_prompt:
    return JSONResponse({"ok": False, "error": "Tulis instruksi revisi terlebih dahulu."}, status_code=400)

conn = get_db()
try:
    job = conn.execute("SELECT * FROM edit_jobs WHERE id = ?", (job_id,)).fetchone()
    if not job:
        return JSONResponse({"ok": False, "error": "Job tidak ditemukan."}, status_code=404)
    updated_prompt = f"{job['prompt']}\n[Revisi]: {revision_prompt}"
    res_final = new_resolution if new_resolution in ("720p", "1080p") else job["resolution"]
    conn.execute(
        "UPDATE edit_jobs SET prompt = ?, resolution = ?, status = 'processing', progress = 10, "
        "status_message = 'Memproses revisi & melatih skill baru...', updated_at = ? WHERE id = ?",
        (updated_prompt, res_final, now_iso(), job_id),
    )
    conn.commit()
finally:
    conn.close()

asyncio.create_task(process_single_job(job_id, revision_note=revision_prompt))
return {"ok": True, "job_id": job_id}


@app.get("/api/jobs/{job_id}/download")
def api_download_job(job_id: int):
conn = get_db()
try:
    job = conn.execute("SELECT * FROM edit_jobs WHERE id = ?", (job_id,)).fetchone()
finally:
    conn.close()

if not job or not job["output_video_path"]:
    return JSONResponse({"ok": False, "error": "File hasil render belum tersedia."}, status_code=404)
path = Path(job["output_video_path"])
if not path.exists():
    return JSONResponse({"ok": False, "error": "File sudah terhapus otomatis (batas 24 jam)."}, status_code=410)
return FileResponse(path, media_type="video/mp4", filename=path.name)


@app.post("/api/n8n/trigger")
async def api_n8n_inbound(request: Request):
token = request.headers.get("X-N8N-Token", "").strip()
if token != N8N_INBOUND_TOKEN:
    return JSONResponse({"ok": False, "error": "Invalid X-N8N-Token"}, status_code=401)
body = await request.json()
ts = now_iso()
conn = get_db()
try:
    cur = conn.execute(
        """
        INSERT INTO edit_jobs (
            title, prompt, style_preset, reference_url, music_mood, beat_bpm,
            resolution, status, progress, status_message, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', 5, 'Dipicu otomatis dari n8n...', ?, ?)
        """,
        (
            str(body.get("title") or "n8n Auto Video"),
            str(body.get("prompt") or "Buat video pendek retensi tinggi"),
            str(body.get("style_preset") or "clipper_fast_hook"),
            str(body.get("reference_url") or ""),
            str(body.get("music_mood") or "Energik"),
            int(body.get("beat_bpm") or 120),
            "1080p" if body.get("resolution") == "1080p" else "720p",
            ts,
            ts,
        ),
    )
    job_id = cur.lastrowid
    conn.commit()
finally:
    conn.close()

await job_queue.put(job_id)
return {"ok": True, "job_id": job_id, "status": "queued"}
