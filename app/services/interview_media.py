"""Private per-answer WebM recordings. Speech providers receive audio only."""
from __future__ import annotations

import asyncio
import functools
import importlib.util
import io
import os
import re
import shutil
import subprocess
import threading
import uuid
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from fastapi import HTTPException

MAX_VIDEO = 24 * 1024 * 1024
MAX_SECONDS = 180
MODEL_LOCK = threading.Lock()
MEDIA_SLOTS = asyncio.Semaphore(2)


def check_config(cfg):
    if not shutil.which("ffmpeg"):
        raise HTTPException(503, "Install FFmpeg for video answers")
    if cfg.INTERVIEW_LANGUAGE not in {"en", "hi"}:
        raise HTTPException(503, "Set interview language to en or hi")
    if cfg.INTERVIEW_SPEECH_PROVIDER == "cloud":
        if not (cfg.DEEPGRAM_API_KEY and cfg.ELEVENLABS_API_KEY and re.fullmatch(r"[a-zA-Z0-9_-]+",cfg.INTERVIEW_VOICE_ID)):
            raise HTTPException(503, "Configure the two interview speech providers")
    elif cfg.INTERVIEW_SPEECH_PROVIDER == "local":
        if (not cfg.INTERVIEW_WHISPER_DIR or not (Path(cfg.INTERVIEW_WHISPER_DIR)/"model.bin").is_file()
                or not importlib.util.find_spec("faster_whisper")):
            raise HTTPException(503, "Install faster-whisper and set INTERVIEW_WHISPER_DIR to a local model")
        if not shutil.which("espeak-ng") and not (os.name=="nt" and shutil.which("powershell.exe")):
            raise HTTPException(503, "Install espeak-ng or Windows System.Speech")
    else:
        raise HTTPException(503, "Invalid speech provider")


def extract_audio(data):
    if not 128 <= len(data) <= MAX_VIDEO or not data.startswith(b"\x1aE\xdf\xa3"):
        raise HTTPException(422, "Send one WebM video with microphone audio")
    # No URL/file input protocols. Require both a decoded video frame and an audio track.
    with TemporaryDirectory() as tmp:
        frame = Path(tmp)/"frame.rgb"
        try:
            proc = subprocess.run(["ffmpeg","-v","error","-nostdin","-threads","1","-max_alloc","67108864",
                "-protocol_whitelist","pipe","-f","matroska","-i","pipe:0",
                "-map","0:v:0","-frames:v","1","-vf","scale=2:2","-pix_fmt","rgb24","-f","rawvideo",str(frame),
                "-map","0:a:0","-t",str(MAX_SECONDS+1),"-ac","1","-ar","16000","-f","s16le","pipe:1"],
                input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=25, check=True)
        except (subprocess.SubprocessError, OSError):
            raise HTTPException(422, "Could not decode the WebM answer") from None
        pcm = proc.stdout
        if not frame.is_file() or not frame.stat().st_size or not 8000 <= len(pcm) <= MAX_SECONDS*32000:
            raise HTTPException(422, "Include video and 0.25 to 180 seconds of microphone audio")
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "NONE"))
        wav.writeframes(pcm)
    return out.getvalue(), max(1, round(len(pcm)/32000))


@functools.lru_cache(maxsize=1)
def _model(path):
    from faster_whisper import WhisperModel
    return WhisperModel(path, device="cpu", compute_type="int8", local_files_only=True)


def _local_text(cfg, audio):
    with MODEL_LOCK:
        segments, _ = _model(cfg.INTERVIEW_WHISPER_DIR).transcribe(
            io.BytesIO(audio), language=cfg.INTERVIEW_LANGUAGE, vad_filter=True, beam_size=3)
        return " ".join(s.text.strip() for s in segments if s.no_speech_prob < 0.75)


async def transcribe(cfg, video):
    check_config(cfg)
    try:
        async with MEDIA_SLOTS:
            audio, duration = await asyncio.to_thread(extract_audio, video)
            if cfg.INTERVIEW_SPEECH_PROVIDER=="local":
                text = await asyncio.to_thread(_local_text, cfg, audio)
            else:
                async with httpx.AsyncClient(timeout=60, trust_env=False) as http:
                    resp = await http.post("https://api.deepgram.com/v1/listen", content=audio,
                        headers={"Authorization":"Token "+cfg.DEEPGRAM_API_KEY, "Content-Type":"audio/wav"},
                        params={"model":"nova-2", "language":cfg.INTERVIEW_LANGUAGE, "punctuate":"true"})
                    resp.raise_for_status()
                    text = resp.json()["results"]["channels"][0]["alternatives"][0]["transcript"]
        if not isinstance(text,str) or not text.strip():
            raise HTTPException(422, "Speech not detected. Please record the answer again.")
        return text, duration
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "Transcription unavailable. The question has not advanced.") from None


def _speak(text, language):
    if shutil.which("espeak-ng"):
        return subprocess.run(["espeak-ng","--stdout","--stdin","-v",language], input=text.encode(),
                              stdout=subprocess.PIPE, timeout=20, check=True).stdout
    # Fixed script, candidate/job content only goes through stdin.
    script = """
    $ErrorActionPreference='Stop'
    [Console]::InputEncoding=[Text.Encoding]::UTF8
    Add-Type -AssemblyName System.Speech
    $s=New-Object System.Speech.Synthesis.SpeechSynthesizer
    $s.SetOutputToWaveFile($env:OFC_WAVE)
    $s.Speak([Console]::In.ReadToEnd())
    $s.Dispose()
    """
    with TemporaryDirectory() as tmp:
        wav = Path(tmp)/"question.wav"
        subprocess.run(["powershell.exe","-NoProfile","-NonInteractive","-Command",script],
                       env={**os.environ, "OFC_WAVE":str(wav)}, input=text.encode(), check=True, timeout=20)
        return wav.read_bytes()


async def speak(cfg, text):
    check_config(cfg)
    try:
        async with MEDIA_SLOTS:
            if cfg.INTERVIEW_SPEECH_PROVIDER=="local":
                data, fmt = await asyncio.to_thread(_speak, text, cfg.INTERVIEW_LANGUAGE), "wav"
            else:
                async with httpx.AsyncClient(timeout=30, trust_env=False) as http:
                    res = await http.post("https://api.elevenlabs.io/v1/text-to-speech/"+cfg.INTERVIEW_VOICE_ID,
                            headers={"xi-api-key":cfg.ELEVENLABS_API_KEY,"Accept":"audio/mpeg"},
                            json={"text":text, "model_id":"eleven_multilingual_v2"})
                    res.raise_for_status()
                    data, fmt = res.content, "mp3"
        if not 44 < len(data) <= 8*1024*1024:
            raise ValueError("Empty or oversized audio")
        return data, fmt
    except Exception:
        raise HTTPException(503, "Question audio unavailable. Retry audio or use the displayed question.") from None


def private_path(cfg, key):
    root = Path(cfg.INTERVIEW_MEDIA_DIR).expanduser().resolve()
    path = (root/key).resolve()
    if not path.is_relative_to(root) or root.is_relative_to(Path(cfg.UPLOAD_DIR).resolve()):
        raise HTTPException(503, "Configure private recording storage outside the uploads tree")
    return path


def _write(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_EXCL|os.O_WRONLY|os.O_CREAT, 0o600), "wb") as output:
        try:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        except OSError:
            output.close()
            path.unlink(missing_ok=True)
            raise


async def save_video(db, cfg, b, qid, data, duration):
    from app.models.interview_recording import InterviewRecording
    key = f"{b.run.company_id}/{b.run.id}/{uuid.uuid4()}/{qid}.webm"
    path = private_path(cfg, key)
    at = datetime.now(timezone.utc)
    obj = InterviewRecording(id=uuid.uuid4(), session_id=b.run.id, company_id=b.run.company_id,
        candidate_id=b.run.candidate_id, job_id=b.run.job_id, round_id=b.round.id, media_type="VIDEO",
        status="COMPLETED", format="webm", storage_provider="local", storage_bucket="private", storage_key=key,
        duration_seconds=duration, file_size_bytes=len(data), recording_started_at=at-timedelta(seconds=duration),
        recording_ended_at=at, consent_given=True, consent_given_at=b.inv.consent_at, consent_version="video-v1",
        retention_days=cfg.INTERVIEW_RETENTION_DAYS, expires_at=at+timedelta(days=cfg.INTERVIEW_RETENTION_DAYS))
    db.add(obj)
    await db.flush()
    try:
        await asyncio.to_thread(_write, path, data)
    except OSError:
        raise HTTPException(503, "Recording storage unavailable. No answer committed.") from None
    return path


async def expire_recordings(db, *, apply=False):
    """Claim only expired local AI clips. Concurrent workers skip locked batches."""
    from sqlalchemy import func, select
    from app.core.config import settings
    from app.models.interview_recording import InterviewRecording as Clip

    query = select(Clip).where(
        Clip.storage_provider == "local", Clip.storage_bucket == "private",
        Clip.status == "COMPLETED", Clip.consent_version == "video-v1",
        Clip.media_type == "VIDEO", Clip.expires_at <= datetime.now(timezone.utc),
    )
    if not apply:
        return await db.scalar(select(func.count()).select_from(query.subquery()))
    count = 0
    while True:
        batch = (await db.scalars(query.limit(100).with_for_update(skip_locked=True))).all()
        if not batch:
            return count
        for row in batch:
            key = Path(row.storage_key)
            qid, nonce = uuid.UUID(key.stem), uuid.UUID(key.parent.name)
            if row.storage_key != f"{row.company_id}/{row.session_id}/{nonce}/{qid}.webm":
                raise RuntimeError("Invalid recording key")
            path = private_path(settings, row.storage_key)
            await asyncio.to_thread(path.unlink, missing_ok=True)
            row.status = "EXPIRED"
        await db.commit()
        count += len(batch)
