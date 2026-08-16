from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterable, Literal

import imageio_ffmpeg
from rich.console import Console
from rich.table import Table
from slugify import slugify
from yt_dlp import YoutubeDL

from montage import sequence_badge_filter
from scoring import score_window
from video_resolution import OutputAspect, OutputResolution, build_output_filter


console = Console()


@dataclass
class TranscriptWord:
    start: float
    end: float
    text: str


@dataclass
class TranscriptSegment:
    start: float
    end: float
    text: str
    words: list[TranscriptWord] = field(default_factory=list)


@dataclass
class ClipCandidate:
    index: int
    start: float
    end: float
    duration: float
    score: int
    title: str
    reason: str
    text: str
    score_breakdown: dict[str, int]
    hook_suggestions: list[str] = field(default_factory=list)
    visual_notes: list[str] = field(default_factory=list)
    social_copy: dict[str, dict[str, str]] = field(default_factory=dict)

CropMode = Literal["center", "person", "clip"]
Platform = Literal["youtube_shorts", "tiktok", "instagram_reels"]
PLATFORM_SAFE_MARGINS = {"youtube_shorts": 250, "tiktok": 310, "instagram_reels": 360}
MAX_MONTAGE_SEGMENTS = 5
MIN_MONTAGE_SEGMENT_SECONDS = 5.0
YUNET_MODEL_PATH = Path(__file__).resolve().parent / "models" / "face_detection_yunet_2023mar.onnx"

TRANSCRIPT_REPLACEMENTS = {
    r"\binkam\b": "income",
    r"\bin kam\b": "income",
    r"\bcoin mass\b": "coin emas",
    r"\bkoin mass\b": "koin emas",
    r"\bfiat namis\b": "Vietnamese",
    r"\bfilipin\b": "Filipina",
    r"\bsilvernya\b": "silver-nya",
    r"\bdolarnya\b": "dolar-nya",
    r"\bsoftware- and wealth\b": "sovereign wealth",
    r"\bsoftware and wealth\b": "sovereign wealth",
    r"\bterperakap\b": "terperangkap",
    r"\bhana kan\b": "menggunakan",
    r"\bpengatahuan\b": "pengetahuan",
    r"\bbarang-barang\b": "bareng-bareng",
    r"\bdimasa\b": "di masa",
    r"\bribuk\b": "ribu",
    r"\bseraksud\b": "seratus",
    r"\bseris\b": "series",
    r"\bmelawangkan\b": "meluangkan",
    r"\bmenyerahanakan\b": "menyederhanakan",
}


def run(command: list[str], cwd: Path | None = None) -> None:
    process = subprocess.run(command, cwd=cwd, text=True)
    if process.returncode != 0:
        raise RuntimeError(f"Command failed with exit code {process.returncode}: {' '.join(command)}")


def ffmpeg_path() -> str:
    return imageio_ffmpeg.get_ffmpeg_exe()


def make_even(value: float, minimum: int) -> int:
    rounded = max(minimum, int(round(value)))
    return rounded if rounded % 2 == 0 else rounded + 1


def clamp_even(value: float, minimum: int, maximum: int) -> int:
    bounded = max(minimum, min(maximum, int(round(value))))
    if bounded % 2:
        bounded -= 1
    return max(minimum, min(maximum, bounded))


def detect_person_focus_x(video_path: Path, clip: ClipCandidate) -> tuple[float, tuple[int, int]] | None:
    try:
        import cv2
    except Exception as exc:
        console.print(f"[yellow]Person crop unavailable:[/yellow] {exc}")
        return None

    capture = cv2.VideoCapture(str(video_path.resolve()))
    if not capture.isOpened():
        return None

    width = int(capture.get(cv2.CAP_PROP_FRAME_WIDTH))
    height = int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT))
    if width <= 0 or height <= 0:
        capture.release()
        return None

    duration = max(0.1, clip.end - clip.start)
    sample_count = min(12, max(4, int(duration // 8)))
    if sample_count == 1:
        offsets = [duration / 2]
    else:
        step = duration / (sample_count + 1)
        offsets = [step * (index + 1) for index in range(sample_count)]

    hog = cv2.HOGDescriptor()
    hog.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())
    face_cascade = cv2.CascadeClassifier(str(Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml"))
    profile_cascade = cv2.CascadeClassifier(str(Path(cv2.data.haarcascades) / "haarcascade_profileface.xml"))
    yunet = None
    if YUNET_MODEL_PATH.exists() and hasattr(cv2, "FaceDetectorYN_create"):
        yunet = cv2.FaceDetectorYN_create(
            str(YUNET_MODEL_PATH),
            "",
            (320, 320),
            0.35,
            0.3,
            5000,
        )

    face_weighted_sum = 0.0
    face_total_weight = 0.0
    person_weighted_sum = 0.0
    person_total_weight = 0.0

    for offset in offsets:
        capture.set(cv2.CAP_PROP_POS_MSEC, (clip.start + offset) * 1000)
        ok, frame = capture.read()
        if not ok:
            continue

        resize_scale = min(1.0, 720 / max(frame.shape[:2]))
        if resize_scale < 1:
            resized = cv2.resize(frame, None, fx=resize_scale, fy=resize_scale, interpolation=cv2.INTER_AREA)
        else:
            resized = frame

        gray = cv2.cvtColor(resized, cv2.COLOR_BGR2GRAY)
        face_detections: list[tuple[float, float, float]] = []
        person_detections: list[tuple[float, float, float]] = []

        if yunet is not None:
            resized_height, resized_width = resized.shape[:2]
            yunet.setInputSize((resized_width, resized_height))
            _, faces = yunet.detect(resized)
            if faces is not None:
                for face in faces:
                    x, _, w, h = face[:4]
                    confidence = float(face[-1])
                    center_x = (x + w / 2) / resize_scale
                    face_detections.append((center_x, max(w, h) / resize_scale, confidence * 3.0))

        faces = face_cascade.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=5, minSize=(36, 36))
        for x, y, w, h in faces:
            center_x = (x + w / 2) / resize_scale
            face_detections.append((center_x, max(w, h) / resize_scale, 2.0))

        profiles = profile_cascade.detectMultiScale(gray, scaleFactor=1.08, minNeighbors=4, minSize=(34, 34))
        for x, y, w, h in profiles:
            center_x = (x + w / 2) / resize_scale
            face_detections.append((center_x, max(w, h) / resize_scale, 1.8))

        flipped_gray = cv2.flip(gray, 1)
        flipped_profiles = profile_cascade.detectMultiScale(
            flipped_gray,
            scaleFactor=1.08,
            minNeighbors=4,
            minSize=(34, 34),
        )
        resized_width = resized.shape[1]
        for x, y, w, h in flipped_profiles:
            original_x = resized_width - x - w
            center_x = (original_x + w / 2) / resize_scale
            face_detections.append((center_x, max(w, h) / resize_scale, 1.8))

        people, weights = hog.detectMultiScale(
            resized,
            winStride=(8, 8),
            padding=(16, 16),
            scale=1.05,
        )
        for index, (x, _, w, _) in enumerate(people):
            confidence = float(weights[index]) if len(weights) > index else 1.0
            center_x = (x + w / 2) / resize_scale
            person_detections.append((center_x, w / resize_scale, max(0.25, confidence)))

        if face_detections:
            center_x, box_width, confidence = max(face_detections, key=lambda item: item[1] * item[2])
            weight = box_width * confidence
            face_weighted_sum += (center_x / width) * weight
            face_total_weight += weight
        elif person_detections:
            center_x, box_width, confidence = max(person_detections, key=lambda item: item[1] * item[2])
            weight = box_width * confidence
            person_weighted_sum += (center_x / width) * weight
            person_total_weight += weight

    capture.release()
    if face_total_weight > 0:
        return face_weighted_sum / face_total_weight, (width, height)
    if person_total_weight > 0:
        return person_weighted_sum / person_total_weight, (width, height)
    if face_total_weight <= 0 and person_total_weight <= 0:
        return None


def detect_face_focus_track(video_path: Path, clip: ClipCandidate) -> list[tuple[float, float]]:
    """Return stable face positions over time for FFmpeg frame-by-frame reframe."""
    try:
        import cv2
    except Exception:
        return []
    capture = cv2.VideoCapture(str(video_path.resolve()))
    if not capture.isOpened():
        return []
    cascade = cv2.CascadeClassifier(str(Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml"))
    duration = max(0.1, clip.end - clip.start)
    sample_count = min(8, max(3, int(duration // 6)))
    track: list[tuple[float, float]] = []
    try:
        for index in range(sample_count):
            relative_time = duration * (index + 0.5) / sample_count
            capture.set(cv2.CAP_PROP_POS_MSEC, (clip.start + relative_time) * 1000)
            ok, frame = capture.read()
            if not ok:
                continue
            height, width = frame.shape[:2]
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            faces = cascade.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=5, minSize=(36, 36))
            if len(faces):
                x, _, face_width, face_height = max(faces, key=lambda face: face[2] * face[3])
                track.append((relative_time, (x + face_width / 2) / width))
    finally:
        capture.release()
    # Ignore minor detector jitter; retain meaningful scene/subject changes.
    stable: list[tuple[float, float]] = []
    for timestamp, focus_x in track:
        if not stable or abs(focus_x - stable[-1][1]) >= 0.08:
            stable.append((timestamp, focus_x))
    return stable


def crop_x_expression(track: list[tuple[float, float]], scaled_width: int) -> str | None:
    if len(track) < 2:
        return None
    positions = [clamp_even((focus_x * scaled_width) - 540, 0, scaled_width - 1080) for _, focus_x in track]
    expression = str(positions[-1])
    for index in range(len(track) - 2, -1, -1):
        switch_time = track[index + 1][0]
        expression = f"if(lt(t\\,{switch_time:.3f})\\,{positions[index]}\\,{expression})"
    return expression


def vertical_crop_filter(video_path: Path, clip: ClipCandidate, crop_mode: CropMode) -> str:
    # Keep foreground complete. Background fills portrait canvas, so landscape
    # footage never loses important details merely to satisfy 9:16.
    center_filter = (
        "split[background][foreground];"
        "[background]scale=1080:1920:force_original_aspect_ratio=increase,"
        "crop=1080:1920,boxblur=20:10[background];"
        "[foreground]scale=1080:1920:force_original_aspect_ratio=decrease[foreground];"
        "[background][foreground]overlay=(W-w)/2:(H-h)/2,setsar=1"
    )
    if crop_mode != "person":
        return center_filter

    focus = detect_person_focus_x(video_path, clip)
    if focus is None:
        console.print(f"[yellow]No person detected for clip {clip.index}; using center crop.[/yellow]")
        return center_filter

    focus_x, (source_width, source_height) = focus
    if source_width / source_height < 1.2:
        console.print(f"[yellow]Safe portrait[/yellow] clip {clip.index}: source is not wide enough to crop reliably.")
        return center_filter

    scale = max(1080 / source_width, 1920 / source_height)
    scaled_width = make_even(source_width * scale, 1080)
    scaled_height = make_even(source_height * scale, 1920)
    crop_x = clamp_even((focus_x * scaled_width) - 540, 0, scaled_width - 1080)
    crop_y = clamp_even((scaled_height - 1920) / 2, 0, scaled_height - 1920)
    expression = crop_x_expression(detect_face_focus_track(video_path, clip), scaled_width)
    if expression:
        console.print(f"[green]Auto reframe[/green] clip {clip.index}: tracking {expression.count('if(') + 1} visual positions")
        return f"scale={scaled_width}:{scaled_height},crop=1080:1920:x='{expression}':y={crop_y}:eval=frame,setsar=1"
    console.print(f"[green]Person crop[/green] clip {clip.index}: focus x={focus_x:.2f}, crop x={crop_x}")
    return f"scale={scaled_width}:{scaled_height},crop=1080:1920:{crop_x}:{crop_y},setsar=1"


def output_video_filter(
    video_path: Path,
    clip: ClipCandidate,
    crop_mode: CropMode,
    output_aspect: OutputAspect,
    output_resolution: OutputResolution,
) -> str:
    portrait_filter = vertical_crop_filter(video_path, clip, crop_mode) if output_aspect == 'portrait' else ''
    return build_output_filter(portrait_filter, output_aspect, output_resolution)


def seconds_to_stamp(seconds: float, srt: bool = False) -> str:
    seconds = max(0, seconds)
    millis = int(round((seconds - math.floor(seconds)) * 1000))
    whole = int(math.floor(seconds))
    h = whole // 3600
    m = (whole % 3600) // 60
    s = whole % 60
    sep = "," if srt else "."
    return f"{h:02}:{m:02}:{s:02}{sep}{millis:03}"


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def clean_transcript_text(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", text).strip()
    cleaned = cleaned.replace(" ,", ",").replace(" .", ".").replace(" ?", "?").replace(" !", "!")
    cleaned = re.sub(r"^(?:(?:eh|em|emm|hmm|anu|nah|oke(?:y)?)\s*[,.-]?\s*)+", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b([\w'-]+)(?:\s+\1\b)+", r"\1", cleaned, flags=re.IGNORECASE)
    for pattern, replacement in TRANSCRIPT_REPLACEMENTS.items():
        cleaned = re.sub(pattern, replacement, cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.strip()
    return cleaned[:1].upper() + cleaned[1:] if cleaned else ""


def build_social_copy(clip: ClipCandidate) -> dict[str, dict[str, str]]:
    """Local copy pack. Templates keep output useful without sending transcript off-device."""
    hook = (clip.hook_suggestions or [clip.title])[0]
    summary = first_sentence(clip.text, max_words=22).rstrip(".")
    topic_tags = "#konten #belajar #tips"
    return {
        "youtube_shorts": {
            "title": (hook[:78]).rstrip(" .") + " #Shorts",
            "caption": f"{summary}. Tonton sampai akhir untuk poin pentingnya.\n\n{topic_tags} #shorts",
            "cta": "Subscribe untuk potongan insight berikutnya.",
        },
        "tiktok": {
            "title": hook[:90].rstrip(" ."),
            "caption": f"{summary}. Setuju atau punya pengalaman lain? Tulis di komentar.\n\n{topic_tags} #fyp #tiktokindonesia",
            "cta": "Komentar pendapatmu.",
        },
        "instagram_reels": {
            "title": hook[:90].rstrip(" ."),
            "caption": f"{summary}. Simpan dulu supaya tidak lupa.\n\n{topic_tags} #reels #instagramreels",
            "cta": "Simpan dan bagikan ke teman yang butuh.",
        },
    }


def enrich_candidates_with_visual_score(video_path: Path, candidates: list[ClipCandidate]) -> None:
    """Score visible hook signals locally: face presence, movement, scene energy, exposure."""
    for clip in candidates:
        clip.social_copy = build_social_copy(clip)
    try:
        import cv2
    except Exception as exc:
        console.print(f"[yellow]Visual scoring unavailable:[/yellow] {exc}")
        return

    capture = cv2.VideoCapture(str(video_path.resolve()))
    if not capture.isOpened():
        return
    cascade = cv2.CascadeClassifier(str(Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml"))
    try:
        for clip in candidates:
            sample_count = 5
            sample_window = min(8.0, max(1.0, clip.duration))
            offsets = [clip.start + sample_window * (index + 0.5) / sample_count for index in range(sample_count)]
            previous_gray = None
            face_frames = 0
            motion_values: list[float] = []
            scene_changes = 0
            exposed_frames = 0
            for timestamp in offsets:
                capture.set(cv2.CAP_PROP_POS_MSEC, timestamp * 1000)
                ok, frame = capture.read()
                if not ok:
                    continue
                frame = cv2.resize(frame, (320, 180), interpolation=cv2.INTER_AREA)
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                brightness = float(gray.mean())
                if 28 <= brightness <= 225:
                    exposed_frames += 1
                if not cascade.empty() and len(cascade.detectMultiScale(gray, 1.12, 5, minSize=(28, 28))):
                    face_frames += 1
                if previous_gray is not None:
                    delta = float(cv2.absdiff(gray, previous_gray).mean())
                    motion_values.append(delta)
                    if delta >= 28:
                        scene_changes += 1
                previous_gray = gray

            score = 0
            notes: list[str] = []
            if face_frames >= 3:
                score += 8
                notes.append("wajah terlihat di pembuka")
            elif face_frames:
                score += 3
                notes.append("wajah terdeteksi")
            average_motion = sum(motion_values) / len(motion_values) if motion_values else 0
            if 4 <= average_motion <= 24:
                score += 6
                notes.append("gerakan visual stabil")
            elif average_motion > 24:
                score += 3
                notes.append("pembuka visual dinamis")
            if scene_changes:
                score += min(4, scene_changes * 2)
                notes.append(f"{scene_changes} pergantian visual awal")
            if exposed_frames >= 4:
                score += 2
                notes.append("pencahayaan cukup")
            if score:
                clip.score = min(100, clip.score + score)
                clip.score_breakdown["visual"] = score
                clip.visual_notes = notes
                clip.reason = ", ".join([clip.reason, *notes])
    finally:
        capture.release()


def fetch_metadata(url: str) -> dict:
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
    }
    with YoutubeDL(ydl_opts) as ydl:
        return sanitize_metadata(ydl.extract_info(url, download=False))


def video_download_options(work_dir: Path) -> dict:
    return {
        "format": (
            "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/"
            "bestvideo[height<=1080]+bestaudio/"
            "best[height<=1080]/best"
        ),
        "outtmpl": str(work_dir / "source.%(ext)s"),
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "noprogress": True,
        "no_warnings": True,
        "ffmpeg_location": ffmpeg_path(),
        "socket_timeout": 60,
        "retries": 20,
        "fragment_retries": 20,
        "continuedl": True,
    }


def download_video(url: str, work_dir: Path, force: bool = False) -> tuple[Path, dict]:
    info_path = work_dir / "metadata.json"
    existing = sorted(work_dir.glob("source.*"))
    if existing and info_path.exists() and not force:
        return existing[0], load_json(info_path)

    work_dir.mkdir(parents=True, exist_ok=True)
    with YoutubeDL(video_download_options(work_dir)) as ydl:
        info = ydl.extract_info(url, download=True)
        file_path = Path(ydl.prepare_filename(info))

    if not file_path.exists():
        downloaded = sorted(work_dir.glob("source.*"))
        if not downloaded:
            raise FileNotFoundError("Downloaded video was not found.")
        file_path = downloaded[0]

    save_json(info_path, sanitize_metadata(info))
    return file_path, sanitize_metadata(info)


def sanitize_metadata(info: dict) -> dict:
    keys = ["id", "title", "uploader", "duration", "webpage_url", "ext"]
    return {key: info.get(key) for key in keys}


def extract_audio(video_path: Path, audio_path: Path, force: bool = False, limit_seconds: float | None = None) -> Path:
    if audio_path.exists() and not force:
        return audio_path

    audio_path.parent.mkdir(parents=True, exist_ok=True)
    command = [
        ffmpeg_path(),
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(video_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
    ]
    if limit_seconds:
        command.extend(["-t", f"{limit_seconds:.3f}"])
    command.append(str(audio_path))
    run(command)
    return audio_path


def transcribe(audio_path: Path, transcript_path: Path, model_name: str, language: str, force: bool = False) -> list[TranscriptSegment]:
    if transcript_path.exists() and not force:
        cached = [
            TranscriptSegment(
                start=float(item["start"]),
                end=float(item["end"]),
                text=clean_transcript_text(item["text"]),
                words=[
                    TranscriptWord(float(word["start"]), float(word["end"]), clean_transcript_text(word["text"]))
                    for word in item.get("words", [])
                    if word.get("text", "").strip()
                ],
            )
            for item in load_json(transcript_path)
        ]
        if all(item.words for item in cached):
            return cached
        console.print("[yellow]Refreshing transcript for word-level subtitles...[/yellow]")

    from faster_whisper import WhisperModel

    console.print(f"[bold]Loading model:[/bold] {model_name}")
    model = WhisperModel(model_name, device="cpu", compute_type="int8")
    segments, info = model.transcribe(
        str(audio_path),
        language=language,
        vad_filter=True,
        beam_size=1,
        best_of=1,
        word_timestamps=True,
    )

    rows: list[TranscriptSegment] = []
    for segment in segments:
        text = clean_transcript_text(segment.text)
        if text:
            words = [
                TranscriptWord(float(word.start), float(word.end), clean_transcript_text(word.word))
                for word in (segment.words or [])
                if word.word.strip()
            ]
            rows.append(TranscriptSegment(float(segment.start), float(segment.end), text, words))

    save_json(transcript_path, [asdict(item) for item in rows])
    console.print(f"[green]Transcribed[/green] {len(rows)} segments. Detected language: {getattr(info, 'language', language)}")
    return rows


def first_sentence(text: str, max_words: int = 8) -> str:
    cleaned = re.sub(r"\s+", " ", text).strip(" .,!?:;-")
    words = cleaned.split()
    return " ".join(words[:max_words]).capitalize() or "Auto clip"


def build_candidates(
    segments: list[TranscriptSegment],
    min_duration: float,
    max_duration: float,
    limit: int,
) -> list[ClipCandidate]:
    candidates: list[ClipCandidate] = []
    if not segments:
        return candidates

    for start_idx, first in enumerate(segments):
        window: list[TranscriptSegment] = []
        for item in segments[start_idx:]:
            window.append(item)
            duration = window[-1].end - first.start
            if duration < min_duration:
                continue
            if duration > max_duration:
                break

            text = " ".join(part.text for part in window)
            score_result = score_window(window, duration)
            candidates.append(
                ClipCandidate(
                    index=0,
                    start=max(0, first.start - 0.35),
                    end=window[-1].end + 0.25,
                    duration=duration,
                    score=score_result.score,
                    title=first_sentence(text),
                    reason=", ".join(score_result.reasons) or "segmen stabil",
                    text=text,
                    score_breakdown=score_result.breakdown,
                    hook_suggestions=score_result.hook_suggestions,
                    social_copy={},
                )
            )

    candidates.sort(key=lambda item: (item.score - abs(item.duration - 85) * 0.04), reverse=True)
    picked: list[ClipCandidate] = []
    remaining = candidates[:]
    while remaining and len(picked) < limit:
        best: ClipCandidate | None = None
        best_adjusted = -1_000.0
        for candidate in remaining:
            overlaps = any(not (candidate.end < item.start or candidate.start > item.end) for item in picked)
            if overlaps:
                continue
            duration_similarity = min((abs(candidate.duration - item.duration) for item in picked), default=999)
            diversity_bonus = 8 if duration_similarity > 18 else 0
            adjusted = candidate.score - abs(candidate.duration - 85) * 0.04 + diversity_bonus
            if adjusted > best_adjusted:
                best = candidate
                best_adjusted = adjusted

        if best is None:
            break
        best.index = len(picked) + 1
        picked.append(best)
        remaining.remove(best)

    picked.sort(key=lambda item: item.start)
    for idx, candidate in enumerate(picked, start=1):
        candidate.index = idx
    return picked


def build_timeline_candidates(
    video_duration: float | None,
    min_duration: float,
    max_duration: float,
    limit: int,
) -> list[ClipCandidate]:
    """Create evenly spaced, unscored clips when no speech is available."""
    if not video_duration or video_duration < min_duration or limit <= 0:
        return []

    clip_duration = min(video_duration, max_duration, max(min_duration, 85.0))
    candidate_count = min(limit, max(1, int(video_duration // clip_duration)))
    max_start = max(0.0, video_duration - clip_duration)
    starts = [
        0.0 if candidate_count == 1 else max_start * index / (candidate_count - 1)
        for index in range(candidate_count)
    ]

    return [
        ClipCandidate(
            index=index,
            start=round(start, 3),
            end=round(min(video_duration, start + clip_duration), 3),
            duration=round(min(clip_duration, video_duration - start), 3),
            score=0,
            title=f"Visual clip {index}",
            reason="fallback timeline; tidak dinilai dari dialog",
            text="",
            score_breakdown={},
            hook_suggestions=[],
            social_copy={},
        )
        for index, start in enumerate(starts, start=1)
    ]


def segments_for_clip(segments: Iterable[TranscriptSegment], clip: ClipCandidate) -> list[TranscriptSegment]:
    return [item for item in segments if item.end > clip.start and item.start < clip.end]


def build_manual_candidates(payload: list[dict], video_duration: float | None) -> list[ClipCandidate]:
    candidates: list[ClipCandidate] = []
    for position, item in enumerate(payload, start=1):
        start = float(item['start'])
        end = float(item['end'])
        duration = end - start
        if start < 0 or duration <= 0 or (video_duration and end > video_duration):
            raise ValueError(f'Invalid manual range at position {position}')
        candidates.append(
            ClipCandidate(
                index=position,
                start=start,
                end=end,
                duration=duration,
                score=0,
                title=str(item.get('title') or f'Pilihan {position}'),
                reason='Dipilih manual',
                text='',
                score_breakdown={},
                hook_suggestions=[],
                social_copy={},
            )
        )
    return candidates


def build_montage_segments(candidates: list[ClipCandidate], max_duration: float) -> list[ClipCandidate]:
    max_count = min(MAX_MONTAGE_SEGMENTS, int(max_duration // MIN_MONTAGE_SEGMENT_SECONDS), len(candidates))
    if max_count <= 0:
        return []

    selected = sorted(candidates, key=lambda item: item.score, reverse=True)[:max_count]
    segment_budget = max_duration / len(selected)
    montage_segments = [
        ClipCandidate(
            index=index,
            start=candidate.start,
            end=min(candidate.end, candidate.start + segment_budget),
            duration=min(candidate.duration, segment_budget),
            score=candidate.score,
            title=candidate.title,
            reason=candidate.reason,
            text=candidate.text,
            score_breakdown=candidate.score_breakdown,
            hook_suggestions=candidate.hook_suggestions,
            visual_notes=candidate.visual_notes,
            social_copy=candidate.social_copy,
        )
        for index, candidate in enumerate(sorted(selected, key=lambda item: item.start), start=1)
    ]
    return montage_segments


def wrap_subtitle(text: str, max_chars: int = 32, max_lines: int = 2) -> str:
    chunks = split_subtitle_text(text, max_chars=max_chars, max_lines=max_lines)
    return chunks[0] if chunks else ""


def split_subtitle_text(text: str, max_chars: int = 32, max_lines: int = 2) -> list[str]:
    words = text.split()
    chunks: list[str] = []
    lines: list[str] = []
    current: list[str] = []

    for word in words:
        candidate = " ".join([*current, word]).strip()
        if current and len(candidate) > max_chars:
            lines.append(" ".join(current))
            current = [word]
            if len(lines) == max_lines:
                chunks.append("\n".join(lines))
                lines = []
        else:
            current.append(word)

    if current and len(lines) < max_lines:
        lines.append(" ".join(current))
    if lines:
        chunks.append("\n".join(lines))

    return chunks


def write_srt(path: Path, segments: list[TranscriptSegment], offset: float, clip_duration: float) -> None:
    lines: list[str] = []
    cue_index = 1
    for item in segments:
        start = max(0, item.start - offset)
        end = min(clip_duration, max(start + 0.2, item.end - offset))
        if start >= clip_duration or end - start < 0.45:
            continue

        chunks = split_subtitle_text(item.text)
        chunk_duration = (end - start) / max(1, len(chunks))
        for chunk_idx, chunk in enumerate(chunks):
            chunk_start = start + chunk_duration * chunk_idx
            chunk_end = end if chunk_idx == len(chunks) - 1 else start + chunk_duration * (chunk_idx + 1)
            lines.extend(
                [
                    str(cue_index),
                    f"{seconds_to_stamp(chunk_start, srt=True)} --> {seconds_to_stamp(chunk_end, srt=True)}",
                    chunk,
                    "",
                ]
            )
            cue_index += 1
    path.write_text("\n".join(lines), encoding="utf-8")


def _ass_stamp(seconds: float) -> str:
    seconds = max(0, seconds)
    whole = int(seconds)
    return f"{whole // 3600}:{(whole % 3600) // 60:02}:{whole % 60:02}.{int((seconds - whole) * 100):02}"


def _ass_escape(text: str) -> str:
    return text.replace("\\", r"\\").replace("{", r"\{").replace("}", r"\}")


def write_karaoke_ass(path: Path, segments: list[TranscriptSegment], offset: float, clip_duration: float, margin_v: int) -> bool:
    """Write word-highlight subtitles when Whisper word timestamps are available."""
    events: list[str] = []
    for segment in segments:
        words = [word for word in segment.words if word.end > offset and word.start < offset + clip_duration]
        if not words:
            continue
        start = max(0, words[0].start - offset)
        end = min(clip_duration, words[-1].end - offset)
        if end - start < 0.3:
            continue
        karaoke = "".join(
            f"{{\\kf{max(4, round((word.end - word.start) * 100))}}}{_ass_escape(word.text)} "
            for word in words
        ).strip()
        events.append(f"Dialogue: 0,{_ass_stamp(start)},{_ass_stamp(end)},Karaoke,,0,0,0,,{karaoke}")
    if not events:
        return False
    header = [
        "[Script Info]", "ScriptType: v4.00+", "PlayResX: 1080", "PlayResY: 1920", "",
        "[V4+ Styles]",
        "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding",
        f"Style: Karaoke,Arial,62,&H0000D7FF,&H00FFFFFF,&H00111111,&H80000000,-1,0,0,0,100,100,0,0,1,2.4,0.8,2,80,80,{margin_v},1",
        "", "[Events]", "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text",
    ]
    path.write_text("\n".join([*header, *events]), encoding="utf-8")
    return True


def export_cover(
    video_path: Path,
    clip: ClipCandidate,
    cover_path: Path,
    output_aspect: OutputAspect,
    output_resolution: OutputResolution,
) -> None:
    """Extract a representative local cover frame without fonts or cloud image generation."""
    timestamp = clip.start + min(max(0.8, clip.duration * 0.18), max(0.8, clip.duration - 0.2))
    vf = output_video_filter(video_path, clip, "center", output_aspect, output_resolution)
    run(
        [
            ffmpeg_path(), "-hide_banner", "-loglevel", "error", "-y",
            "-ss", f"{timestamp:.3f}", "-i", str(video_path.resolve()),
            "-frames:v", "1", "-vf", vf, "-q:v", "2", str(cover_path.name),
        ],
        cwd=cover_path.parent,
    )


def export_clip(
    video_path: Path,
    clip: ClipCandidate,
    clip_segments: list[TranscriptSegment],
    clips_dir: Path,
    burn_subtitles: bool,
    crop_mode: CropMode,
    output_aspect: OutputAspect = 'portrait',
    output_resolution: OutputResolution = '1080p',
    platform: Platform = 'youtube_shorts',
    sequence_number: int | None = None,
) -> Path:
    clips_dir.mkdir(parents=True, exist_ok=True)
    base_name = f"clip_{clip.index:02}_{slugify(clip.title)[:42] or 'auto'}"
    srt_path = clips_dir / f"{base_name}.srt"
    ass_path = clips_dir / f"{base_name}.ass"
    json_path = clips_dir / f"{base_name}.json"
    out_path = clips_dir / f"{base_name}.mp4"
    cover_path = clips_dir / f"{base_name}.jpg"
    temp_video_path = clips_dir / f"{base_name}.video_tmp.mp4"
    temp_audio_path = clips_dir / f"{base_name}.audio_tmp.wav"

    duration = clip.end - clip.start
    write_srt(srt_path, clip_segments, clip.start, duration)
    save_json(json_path, asdict(clip))

    vf = output_video_filter(video_path, clip, crop_mode, output_aspect, output_resolution)
    if sequence_number is not None:
        vf = f"{vf},{sequence_badge_filter(sequence_number)}"
    if burn_subtitles and clip_segments:
        if write_karaoke_ass(ass_path, clip_segments, clip.start, duration, margin_v=PLATFORM_SAFE_MARGINS[platform]):
            vf = f"{vf},ass='{ass_path.name}'"
        else:
            style = (
                "FontName=Arial,FontSize=20,Bold=-1,PrimaryColour=&H00FFFFFF,"
                "OutlineColour=&H00111111,BackColour=&H80000000,BorderStyle=1,Outline=1.8,Shadow=0.8,"
                "Alignment=2,MarginV=150"
            )
            vf = f"{vf},subtitles='{srt_path.name}':force_style='{style}'"

    common_input = [
        ffmpeg_path(),
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-ss",
        f"{clip.start:.3f}",
        "-t",
        f"{duration:.3f}",
        "-i",
        str(video_path.resolve()),
    ]

    run(
        [
            *common_input,
            "-map",
            "0:v:0",
            "-an",
            "-vf",
            vf,
            "-c:v",
            "libx264",
            "-profile:v",
            "baseline",
            "-level",
            "4.0",
            "-preset",
            "veryfast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            str(temp_video_path.name),
        ],
        cwd=clips_dir,
    )
    run(
        [
            *common_input,
            "-map",
            "0:a:0?",
            "-vn",
            "-af",
            "loudnorm=I=-16:TP=-1.5:LRA=11,aresample=48000",
            "-ac",
            "2",
            "-ar",
            "48000",
            "-c:a",
            "pcm_s16le",
            str(temp_audio_path.name),
        ],
        cwd=clips_dir,
    )
    run(
        [
            ffmpeg_path(),
            "-hide_banner",
            "-loglevel",
            "error",
            "-fflags",
            "+genpts",
            "-y",
            "-i",
            str(temp_video_path.name),
            "-i",
            str(temp_audio_path.name),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-profile:a",
            "aac_low",
            "-b:a",
            "160k",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-disposition:a:0",
            "default",
            "-shortest",
            "-brand",
            "mp42",
            "-tag:v",
            "avc1",
            "-tag:a",
            "mp4a",
            "-movflags",
            "+faststart",
            str(out_path.name),
        ],
        cwd=clips_dir,
    )
    temp_video_path.unlink(missing_ok=True)
    export_cover(video_path, clip, cover_path, output_aspect, output_resolution)
    return out_path


def export_montage(
    video_path: Path,
    candidates: list[ClipCandidate],
    transcript: list[TranscriptSegment],
    clips_dir: Path,
    burn_subtitles: bool,
    crop_mode: CropMode = 'center',
    output_aspect: OutputAspect = 'portrait',
    output_resolution: OutputResolution = '1080p',
    platform: Platform = 'youtube_shorts',
    sequence_badges: bool = True,
    output_name: str = 'clip_hook_01-05.mp4',
) -> Path:
    clips_dir.mkdir(parents=True, exist_ok=True)
    output_path = clips_dir / output_name
    with tempfile.TemporaryDirectory(prefix="clipforge-montage-", dir=clips_dir.parent) as temp_name:
        temp_dir = Path(temp_name)
        part_paths = [
            export_clip(
                video_path,
                candidate,
                segments_for_clip(transcript, candidate),
                temp_dir,
                burn_subtitles,
                crop_mode,
                output_aspect,
                output_resolution,
                platform,
                sequence_number=candidate.index if sequence_badges else None,
            )
            for candidate in candidates
        ]
        concat_path = temp_dir / "concat.txt"
        concat_path.write_text(
            "\n".join(f"file '{path.name}'" for path in part_paths),
            encoding="utf-8",
        )
        run(
            [
                ffmpeg_path(),
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                concat_path.name,
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(output_path.resolve()),
            ],
            cwd=temp_dir,
        )
    return output_path


def print_candidates(candidates: list[ClipCandidate]) -> None:
    table = Table(title="Clip candidates")
    table.add_column("#", justify="right")
    table.add_column("Start")
    table.add_column("End")
    table.add_column("Score", justify="right")
    table.add_column("Title")
    table.add_column("Reason")

    for item in candidates:
        table.add_row(
            str(item.index),
            seconds_to_stamp(item.start),
            seconds_to_stamp(item.end),
            str(item.score),
            item.title,
            item.reason,
        )
    console.print(table)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Local YouTube auto clipper for short vertical videos.")
    parser.add_argument("url", help="YouTube URL")
    parser.add_argument("--top", type=int, default=5, help="Number of clips to export")
    parser.add_argument("--min", type=float, default=35, help="Minimum clip duration in seconds")
    parser.add_argument("--max", type=float, default=180, help="Maximum clip duration in seconds")
    parser.add_argument("--model", default="Systran/faster-whisper-small", help="faster-whisper model name")
    parser.add_argument("--language", default="id", help="Transcription language code")
    parser.add_argument("--output", default="outputs", help="Output directory")
    parser.add_argument("--analyze-seconds", type=float, help="Only transcribe the first N seconds; useful for quick tests")
    parser.add_argument("--review-only", action="store_true", help="Stop after generating clip candidates")
    parser.add_argument("--export-indexes", help="Comma-separated candidate indexes to export, e.g. 1,3,5")
    parser.add_argument("--no-burn-subtitles", action="store_true", help="Create SRT files but do not burn subtitles into MP4")
    parser.add_argument(
        "--crop-mode",
        choices=["center", "person", "clip"],
        default="center",
        help="Fit landscape, follow a detected person, or combine up to five numbered hooks",
    )
    parser.add_argument("--force", action="store_true", help="Redo download, audio extraction, and transcription")
    parser.add_argument('--manual-ranges-json', help='JSON array of manually selected start/end ranges')
    parser.add_argument('--combine-manual-ranges', action='store_true', help='Join manual ranges into one video')
    parser.add_argument('--output-aspect', choices=['portrait', 'landscape'], default='portrait')
    parser.add_argument('--output-resolution', choices=['720p', '1080p', '1440p'], default='1080p')
    parser.add_argument('--platform', choices=['youtube_shorts', 'tiktok', 'instagram_reels'], default='youtube_shorts')
    return parser.parse_args()


def main() -> int:
    args = parse_args()

    if args.min <= 0 or args.max <= args.min:
        console.print("[red]Invalid duration range.[/red]")
        return 2

    root = Path(args.output)
    root.mkdir(parents=True, exist_ok=True)

    console.print("[bold]Fetching metadata...[/bold]")
    metadata = fetch_metadata(args.url)
    title = metadata.get("title") or metadata.get("id") or "youtube-video"
    work_dir = root / slugify(title)[:80]
    work_dir.mkdir(parents=True, exist_ok=True)

    console.print("[bold]Fetching video...[/bold]")
    final_video_path, metadata = download_video(args.url, work_dir, force=args.force)
    save_json(work_dir / "metadata.json", metadata)

    cache_suffix = f"_{int(args.analyze_seconds)}s" if args.analyze_seconds else ""
    audio_path = extract_audio(
        final_video_path,
        work_dir / f"audio{cache_suffix}.wav",
        force=args.force,
        limit_seconds=args.analyze_seconds,
    )
    transcript = transcribe(
        audio_path,
        work_dir / f"transcript{cache_suffix}.json",
        args.model,
        args.language,
        force=args.force,
    )

    console.print("[bold]Scoring candidate clips...[/bold]")
    if args.manual_ranges_json:
        try:
            candidates = build_manual_candidates(json.loads(args.manual_ranges_json), metadata.get('duration'))
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            console.print(f'[red]Invalid manual ranges:[/red] {exc}')
            return 2
    else:
        candidates = build_candidates(transcript, args.min, args.max, args.top)
    if not transcript and not args.manual_ranges_json:
        console.print("[yellow]No dialogue detected. Using evenly spaced timeline candidates.[/yellow]")
        candidates = build_timeline_candidates(metadata.get("duration"), args.min, args.max, args.top)
    if not candidates:
        console.print("[red]No clip candidates found. Video may be shorter than --min or metadata duration is unavailable.[/red]")
        return 1
    if args.crop_mode == 'clip':
        if not args.manual_ranges_json:
            candidates = build_montage_segments(candidates, args.max)

    console.print("[bold]Analyzing visual hook signals...[/bold]")
    enrich_candidates_with_visual_score(final_video_path, candidates)

    save_json(work_dir / f"candidates{cache_suffix}.json", [asdict(item) for item in candidates])
    print_candidates(candidates)

    if args.review_only:
        console.print("[green]Review candidates ready.[/green]")
        return 0

    if args.export_indexes:
        selected_indexes = {
            int(part.strip())
            for part in args.export_indexes.split(",")
            if part.strip().isdigit()
        }
        candidates = [item for item in candidates if item.index in selected_indexes]
        if not candidates:
            console.print("[red]No matching candidate indexes to export.[/red]")
            return 1

    console.print("[bold]Exporting vertical clips...[/bold]")
    clips_dir = work_dir / "clips"
    if args.combine_manual_ranges:
        exported = [
            export_montage(
                final_video_path,
                candidates,
                transcript,
                clips_dir,
                not args.no_burn_subtitles,
                crop_mode=args.crop_mode,
                output_aspect=args.output_aspect,
                output_resolution=args.output_resolution,
                platform=args.platform,
                sequence_badges=False,
                output_name='clip_pilihan_gabungan.mp4',
            )
        ]
    elif args.crop_mode == 'clip' and not args.manual_ranges_json:
        exported = [
            export_montage(
                final_video_path,
                candidates,
                transcript,
                clips_dir,
                not args.no_burn_subtitles,
                output_aspect=args.output_aspect,
                output_resolution=args.output_resolution,
                platform=args.platform,
            )
        ]
    else:
        exported = [
            export_clip(
                final_video_path,
                candidate,
                segments_for_clip(transcript, candidate),
                clips_dir,
                not args.no_burn_subtitles,
                args.crop_mode,
                args.output_aspect,
                args.output_resolution,
                args.platform,
            )
            for candidate in candidates
        ]

    console.print("[green]Done.[/green] Exported:")
    for path in exported:
        console.print(f"  {path}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        console.print("\n[yellow]Cancelled.[/yellow]")
        raise SystemExit(130)
    except Exception as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise SystemExit(1)
