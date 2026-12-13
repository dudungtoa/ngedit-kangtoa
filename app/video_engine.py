import asyncio
import shutil
import subprocess
from pathlib import Path


STYLE_PRESETS = {
    "clipper_fast_hook": {
        "name": "Clipper TikTok Fast-Paced",
        "description": "Potongan cepat tiap 1.8–2.5 detik, hook tegas 3 detik pertama, zoom-in penekanan, subtitle kontras tinggi.",
        "cut_interval": 2.0,
        "font_size": 52,
    },
    "kinetic_ui_reels": {
        "name": "Kinetic Typography + UI Card Reels",
        "description": "Teks lirik/narasi besar beranimasi di tengah layar dengan kartu notifikasi/UI overlay dan ritme mengikuti beat audio.",
        "cut_interval": 1.6,
        "font_size": 58,
    },
    "story_voiceover_clean": {
        "name": "Storytelling & Edukasi Retensi Tinggi",
        "description": "Alur narasi Voicebox dominan, ducking musik latar halus, teks per frasa mudah dibaca.",
        "cut_interval": 3.0,
        "font_size": 46,
    },
}


def has_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None


def _escape_drawtext(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace("%", "\\%")
        .replace("\n", " ")
    )


def render_video_sync(
    output_path: Path,
    resolution: str,
    preset_key: str,
    hook_text: str,
    segments: list[dict],
    source_video: Path | None = None,
    voiceover_audio: Path | None = None,
    music_audio: Path | None = None,
    beat_bpm: int = 120,
) -> dict:
    if not has_ffmpeg():
        raise RuntimeError("FFmpeg belum terpasang di server/komputer. Jalankan: apt install -y ffmpeg")

    width, height = (1080, 1920) if resolution == "1080p" else (720, 1280)
    preset = STYLE_PRESETS.get(preset_key, STYLE_PRESETS["clipper_fast_hook"])
    total_duration = max(6.0, min(60.0, sum(float(s.get("duration", 2.5)) for s in segments) or 12.0))

    output_path.parent.mkdir(parents=True, exist_ok=True)

    draw_filters = []
    safe_hook = _escape_drawtext((hook_text or "TONTON SAMPAI HABIS!").upper()[:65])
    font_sz = preset["font_size"] if resolution == "1080p" else int(preset["font_size"] * 0.72)

    if preset_key == "kinetic_ui_reels":
        draw_filters.append(
            f"drawbox=x=60:y={int(height*0.36)}:w={width-120}:h={int(height*0.24)}:color=black@0.65:t=fill"
        )
        draw_filters.append(
            f"drawbox=x=60:y={int(height*0.36)}:w={width-120}:h={int(height*0.24)}:color=0x38bdf8@0.85:t=4"
        )

    draw_filters.append(
        f"drawtext=text='{safe_hook}':fontcolor=white:fontsize={font_sz}:box=1:boxcolor=black@0.55:boxborderw=14:"
        f"x=(w-text_w)/2:y={int(height*0.16)}:enable='between(t,0,3.2)'"
    )

    cursor = 0.0
    for seg in segments[:12]:
        dur = max(1.0, float(seg.get("duration", preset["cut_interval"])))
        caption_line = _escape_drawtext(str(seg.get("caption", "")).strip()[:70])
        if caption_line:
            y_pos = int(height * 0.46) if preset_key == "kinetic_ui_reels" else int(height * 0.72)
            draw_filters.append(
                f"drawtext=text='{caption_line}':fontcolor=0xfacc15:fontsize={int(font_sz*0.92)}:"
                f"box=1:boxcolor=black@0.6:boxborderw=12:x=(w-text_w)/2:y={y_pos}:"
                f"enable='between(t,{cursor:.2f},{cursor+dur:.2f})'"
            )
        cursor += dur
        if cursor >= total_duration:
            break

    vf_chain = ",".join(draw_filters)

    cmd = ["ffmpeg", "-y"]
    if source_video and source_video.exists():
        cmd += ["-stream_loop", "-1", "-i", str(source_video)]
        base_filter = f"[0:v]scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},setsar=1,{vf_chain}[vout]"
    else:
        cmd += ["-f", "lavfi", "-i", f"color=c=0x0f172a:s={width}x{height}:r=30:d={total_duration:.2f}"]
        base_filter = f"[0:v]{vf_chain}[vout]"

    audio_inputs = 0
    voice_idx = None
    music_idx = None
    if voiceover_audio and voiceover_audio.exists():
        cmd += ["-i", str(voiceover_audio)]
        audio_inputs += 1
        voice_idx = audio_inputs
    if music_audio and music_audio.exists():
        cmd += ["-stream_loop", "-1", "-i", str(music_audio)]
        audio_inputs += 1
        music_idx = audio_inputs

    filter_parts = [base_filter]
    map_args = ["-map", "[vout]"]

    if voice_idx and music_idx:
        filter_parts.append(f"[{music_idx}:a]volume=0.22[bg];[{voice_idx}:a][bg]amix=inputs=2:duration=first:dropout_transition=2[aout]")
        map_args += ["-map", "[aout]", "-c:a", "aac", "-b:a", "128k"]
    elif voice_idx:
        map_args += ["-map", f"{voice_idx}:a", "-c:a", "aac", "-b:a", "128k"]
    elif music_idx:
        filter_parts.append(f"[{music_idx}:a]volume=0.55[aout]")
        map_args += ["-map", "[aout]", "-c:a", "aac", "-b:a", "128k"]
    else:
        cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
        null_idx = audio_inputs + 1
        map_args += ["-map", f"{null_idx}:a", "-c:a", "aac", "-b:a", "96k"]

    cmd += [
        "-filter_complex",
        ";".join(filter_parts),
        *map_args,
        "-t",
        f"{total_duration:.2f}",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "23" if resolution == "1080p" else "25",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(output_path),
    ]

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg error: {proc.stderr[-350:]}")

    return {
        "output": str(output_path),
        "resolution": resolution,
        "duration": round(total_duration, 2),
        "beat_bpm": beat_bpm,
        "preset": preset_key,
    }


async def render_video_async(**kwargs) -> dict:
    return await asyncio.to_thread(render_video_sync, **kwargs)
