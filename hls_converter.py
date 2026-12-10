import os
import json
import shutil
import subprocess
import threading
import tkinter as tk
from tkinter import filedialog, messagebox
from tkinter import ttk
import queue
import time
import re
from datetime import datetime
from pathlib import Path
from typing import Tuple

try:
    from config import Config as S3Config
    from config import fetch_supported_languages, fetch_supported_languages_status
    from s3_uploader import S3UploadManager
    from transcription_config import load_transcription_config, TRANSCRIPTION_CONFIG_FILE, union_supported_codes
    from tracking_csv import create_tracking_csv, append_tracking_row, build_tracking_row
    from auto_scanner import scan_root, move_to_failed
    from auto_orchestrator import run_auto_loop
    _S3_AVAILABLE = True
except ImportError:
    S3Config = None
    S3UploadManager = None
    _S3_AVAILABLE = False

    def fetch_supported_languages():
        """Fallback when config is not available."""
        return ([{"code": "en", "name": "English (English)"}], "en")

    def fetch_supported_languages_status():
        """Fallback when config is not available (ok=False)."""
        return ([{"code": "en", "name": "English (English)"}], "en", False)

    def union_supported_codes(fetched_codes, config_codes):
        """Fallback union when transcription_config is not importable."""
        out, seen = [], set()
        for c in list(fetched_codes or []) + list(config_codes or []):
            k = str(c).strip().lower()
            if k and k not in seen:
                seen.add(k)
                out.append(k)
        return out

# Pure helpers (no optional deps) for the Auto / Folder structure builder.
from folder_builder import ensure_folder_structure
from bulk_rename import plan_renames, apply_renames
from update_languages import load_existing, merge_languages, save_config
from failed_retry import find_failed_videos, restore_failed_video
from course_import import plan_import as plan_course_import, apply_import as apply_course_import
from hls_output import has_required_qualities, auto_output_dirname
from course_ids import COURSE_IDS

S3_CONFIG_FILE = "s3_config.json"

# ----------------------------
# Retro theme
# ----------------------------
RETRO_BG = "#111111"
RETRO_PANEL = "#151515"
RETRO_FG = "#33ff66"
RETRO_ACCENT = "#ffcc66"
RETRO_MUTED = "#6fe89a"
FONT_TITLE = ("Courier New", 14, "bold")
FONT_MAIN = ("Courier New", 10)
FONT_SMALL = ("Courier New", 9)

# Parse: time=00:00:12.34 (from ffmpeg -stats output)
_FFMPEG_TIME_RE = re.compile(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)")
HISTORY_FILE = "output_history.json"

# ----------------------------
# Helpers
# ----------------------------
def run_cmd(cmd):
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

def check_ffmpeg_available() -> Tuple[bool, str]:
    """
    Check if ffmpeg and ffprobe are available in PATH.
    Returns (is_available, error_message)
    """
    try:
        result = run_cmd(["ffmpeg", "-version"])
        if result.returncode != 0:
            return False, "ffmpeg command failed"
    except FileNotFoundError:
        return False, "ffmpeg not found in PATH"
    except Exception as e:
        return False, f"Error checking ffmpeg: {e}"

    try:
        result = run_cmd(["ffprobe", "-version"])
        if result.returncode != 0:
            return False, "ffprobe command failed"
    except FileNotFoundError:
        return False, "ffprobe not found in PATH"
    except Exception as e:
        return False, f"Error checking ffprobe: {e}"

    return True, ""

def get_available_ffmpeg_encoders() -> set:
    """
    Run ffmpeg -encoders and return a set of available H.264 encoder names
    (e.g. "h264_amf", "h264_nvenc", "h264_qsv"). libx264 is assumed available if ffmpeg runs.
    """
    result = set()
    try:
        proc = subprocess.run(
            ["ffmpeg", "-encoders"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        for name in ("h264_amf", "h264_nvenc", "h264_qsv"):
            if name in out:
                result.add(name)
    except Exception:
        pass
    return result

def build_video_encode_args(encoder_key: str, prof: dict) -> list:
    """
    Build FFmpeg video encoding args for the given encoder and quality profile.
    Returns a list of args (e.g. -c:v, encoder name, -b:v, ...). Does not include -i, -vf, audio, or HLS args.
    encoder_key: "cpu" | "amd" | "nvidia" | "intel"
    prof: dict with "b", "maxrate", "buf" from QUALITY_PROFILES.
    """
    b, maxrate, buf = prof["b"], prof["maxrate"], prof["buf"]
    if encoder_key == "cpu":
        return [
            "-c:v", "libx264", "-profile:v", "main", "-crf", "20",
            "-g", "48", "-keyint_min", "48", "-sc_threshold", "0",
            "-b:v", b, "-maxrate", maxrate, "-bufsize", buf,
        ]
    if encoder_key == "amd":
        return [
            "-c:v", "h264_amf", "-rc", "vbr_peak", "-quality", "balanced",
            "-b:v", b, "-maxrate", maxrate, "-bufsize", buf,
            "-g", "48",
        ]
    if encoder_key == "nvidia":
        return [
            "-c:v", "h264_nvenc", "-rc", "vbr",
            "-b:v", b, "-maxrate", maxrate, "-bufsize", buf,
            "-g", "48",
        ]
    if encoder_key == "intel":
        return [
            "-c:v", "h264_qsv",
            "-b:v", b, "-maxrate", maxrate, "-bufsize", buf,
            "-g", "48",
        ]
    # Fallback to CPU
    return [
        "-c:v", "libx264", "-profile:v", "main", "-crf", "20",
        "-g", "48", "-keyint_min", "48", "-sc_threshold", "0",
        "-b:v", b, "-maxrate", maxrate, "-bufsize", buf,
    ]

def has_audio_stream(file_path: str) -> bool:
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "a",
        "-show_entries", "stream=index",
        "-of", "csv=p=0",
        file_path
    ]
    r = run_cmd(cmd)
    return r.returncode == 0 and bool(r.stdout.strip())

def get_video_info(file_path: str):
    dur_cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        file_path
    ]
    dur_res = run_cmd(dur_cmd)
    duration_s = 0.0
    if dur_res.returncode == 0 and dur_res.stdout.strip():
        try:
            duration_s = float(dur_res.stdout.strip())
        except Exception:
            duration_s = 0.0

    wh_cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height",
        "-of", "csv=p=0",
        file_path
    ]
    wh_res = run_cmd(wh_cmd)
    width, height = 0, 0
    if wh_res.returncode == 0 and wh_res.stdout.strip():
        try:
            parts = wh_res.stdout.strip().split(",")
            width = int(parts[0])
            height = int(parts[1])
        except Exception:
            width, height = 0, 0

    return {"duration_s": duration_s, "width": width, "height": height}

def format_seconds(s: float) -> str:
    if s <= 0:
        return "unknown"
    m = int(s // 60)
    sec = int(round(s - m * 60))
    return f"{sec}s" if m <= 0 else f"{m}m {sec}s"

def safe_mkdir(path: str):
    os.makedirs(path, exist_ok=True)

def sanitize_folder_name(name: str) -> str:
    """
    Sanitize a string for use as a folder or file name: replace spaces with underscores,
    remove or replace characters that are problematic on common filesystems.
    """
    if not name:
        return name
    # Replace spaces with underscores and strip leading/trailing
    s = name.strip().replace(" ", "_")
    # Collapse multiple underscores
    while "__" in s:
        s = s.replace("__", "_")
    # Remove chars that are invalid in folder names on Windows: \ / : * ? " < > |
    for ch in ('\\', '/', ':', '*', '?', '"', '<', '>', '|'):
        s = s.replace(ch, "_")
    return s.strip("_") or name.strip()

def extract_audio_from_video(video_path: str, output_audio_path: str) -> Tuple[bool, str]:
    """
    Extract audio from video file using ffmpeg.
    Converts to 16kHz mono WAV format required by Whisper.
    
    Args:
        video_path: Path to input video file
        output_audio_path: Path where extracted audio will be saved
    
    Returns:
        Tuple of (success: bool, error_message: str)
    """
    cmd = [
        "ffmpeg", "-y", "-i", video_path,
        "-vn",  # No video
        "-acodec", "pcm_s16le",  # 16-bit PCM
        "-ar", "16000",  # 16kHz sample rate
        "-ac", "1",  # Mono
        output_audio_path
    ]
    creationflags, startupinfo = windows_no_window_flags()
    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            creationflags=creationflags,
            startupinfo=startupinfo
        )
        if result.returncode != 0:
            return False, f"FFmpeg error: {result.stderr[:200]}"
        return True, ""
    except Exception as e:
        return False, f"Failed to extract audio: {e}"

def format_srt_time(seconds: float) -> str:
    """
    Convert seconds to SRT time format: HH:MM:SS,mmm
    
    Args:
        seconds: Time in seconds (float)
    
    Returns:
        Formatted time string (e.g., "00:01:23,456")
    """
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    # Use round() instead of int() to prevent duplicate timestamps when fractional milliseconds
    # truncate to the same value. Clamp to 999 since SRT format only supports 0-999 milliseconds.
    millis = min(round((seconds % 1) * 1000), 999)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"

def format_vtt_time(seconds: float) -> str:
    """
    Convert seconds to WebVTT time format: HH:MM:SS.mmm
    (Same as SRT but with dot for milliseconds; HLS/browsers expect WebVTT.)
    """
    srt_fmt = format_srt_time(seconds)
    return srt_fmt.replace(",", ".")

def transcribe_audio_with_whisper(audio_path: str, language: str = "auto", output_dir: str = None) -> Tuple[bool, dict, str]:
    """
    Transcribe audio using OpenAI Whisper (model configurable via config.WHISPER_MODEL).
    Model options: tiny, base, small, medium, large, large-v2, large-v3 (see Docs/whisper.md).
    For Hindi/Indic languages, use large-v3 to get correct script (Devanagari); base can output Urdu script.
    
    Args:
        audio_path: Path to audio file (WAV format, 16kHz mono)
        language: Language code ("auto" for auto-detect, or "en", "es", "hi", etc.)
        output_dir: Directory to save transcript files (optional)
    
    Returns:
        Tuple of (success: bool, result_dict: dict, error_message: str)
        If success=True, result_dict contains:
        - "transcript_text": str - Plain text transcript
        - "srt_path": str - Path to SRT file (if output_dir provided)
        - "txt_path": str - Path to TXT file (if output_dir provided)
        - "json_path": str - Path to JSON file (if output_dir provided)
        - "detected_language": str - Language code detected by Whisper
        If success=False, result_dict will be empty dict
    """

    try:
        import whisper
        import json
    except ImportError:
        return False, {}, "Whisper not installed. Run: pip install openai-whisper"
    
    try:
        # Use certifi's CA bundle for Whisper model download (fixes SSL_CERTIFICATE_VERIFY_FAILED on macOS)
        try:
            import certifi
            os.environ["SSL_CERT_FILE"] = certifi.where()
            os.environ["REQUESTS_CA_BUNDLE"] = certifi.where()
        except ImportError:
            pass
        # Model from config: tiny, base, small, medium, large, large-v2, large-v3 (default small for better quality than base)
        model_name = getattr(S3Config, "WHISPER_MODEL", "small") if S3Config else "small"
        if not model_name:
            model_name = "small"
        model = whisper.load_model(model_name)
        
        # Transcribe
        if language == "auto":
            result = model.transcribe(audio_path)
        else:
            result = model.transcribe(audio_path, language=language)
        
        transcript_text = result["text"]
        detected_language = result.get("language", language if language != "auto" else "unknown")
        
        result_dict = {
            "transcript_text": transcript_text,
            "detected_language": detected_language
        }
        
        # Save transcript files if output_dir provided
        if output_dir:
            base_name = os.path.splitext(os.path.basename(audio_path))[0]
            # Remove "_temp_audio" suffix if present
            if base_name.endswith("_temp_audio"):
                base_name = base_name[:-11]
            
            # Save as .txt (plain text transcript)
            txt_path = os.path.join(output_dir, f"{base_name}_transcript.txt")
            with open(txt_path, "w", encoding="utf-8") as f:
                f.write(transcript_text)
            result_dict["txt_path"] = txt_path
            
            # Save as .srt (subtitle format with timestamps)
            srt_path = os.path.join(output_dir, f"{base_name}_transcript.srt")
            with open(srt_path, "w", encoding="utf-8") as f:
                segments = result.get("segments", [])
                for i, segment in enumerate(segments, 1):
                    start = segment["start"]
                    end = segment["end"]
                    text = segment["text"].strip()
                    
                    # Convert seconds to SRT time format
                    start_time = format_srt_time(start)
                    end_time = format_srt_time(end)
                    
                    f.write(f"{i}\n")
                    f.write(f"{start_time} --> {end_time}\n")
                    f.write(f"{text}\n\n")
            result_dict["srt_path"] = srt_path

            # Save as .vtt (WebVTT – required by HLS for subtitle tracks; browsers don't render SRT from HLS)
            vtt_path = os.path.join(output_dir, f"{base_name}_transcript.vtt")
            with open(vtt_path, "w", encoding="utf-8") as f:
                f.write("WEBVTT\n\n")
                for segment in segments:
                    start = segment["start"]
                    end = segment["end"]
                    text = segment["text"].strip()
                    start_time = format_vtt_time(start)
                    end_time = format_vtt_time(end)
                    f.write(f"{start_time} --> {end_time}\n")
                    f.write(f"{text}\n\n")
            result_dict["vtt_path"] = vtt_path
            
            # Save as .json (full transcription data with segments, words, etc.)
            json_path = os.path.join(output_dir, f"{base_name}_transcript.json")
            with open(json_path, "w", encoding="utf-8") as f:
                json.dump(result, f, indent=2, ensure_ascii=False)
            result_dict["json_path"] = json_path
            
            return True, result_dict, ""
        else:
            return True, result_dict, ""
            
    except Exception as e:
        return False, {}, f"Transcription error: {str(e)}"

def load_history():
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def save_history(history):
    try:
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(history, f, indent=2)
    except Exception:
        pass

def normalize_path_for_history(path: str) -> str:
    """Normalize path for history lookup (handles different path formats/slashes)."""
    if not path:
        return path
    return os.path.normpath(os.path.abspath(path)).replace("\\", "/")

def find_history_entry_for_path(history: dict, file_path: str):
    """
    Find history entry for a file path using normalized comparison.
    Returns (history_key, entry_dict) or (None, None) if not found.
    """
    norm = normalize_path_for_history(file_path)
    for key, entry in history.items():
        if normalize_path_for_history(key) == norm:
            return key, entry
    return None, None

def is_hls_output_valid(output_dir: str) -> bool:
    """Check that output_dir exists and contains valid HLS output (master.m3u8 + at least one quality)."""
    if not output_dir or not os.path.isdir(output_dir):
        return False
    master_path = os.path.join(output_dir, "master.m3u8")
    if not os.path.isfile(master_path):
        return False
    for q in QUALITY_ORDER:
        if os.path.isfile(os.path.join(output_dir, q, "index.m3u8")):
            return True
    return False

def infer_qualities_from_output_dir(output_dir: str):
    """Return list of quality strings present in output_dir (e.g. ['720p', '480p'])."""
    if not output_dir or not os.path.isdir(output_dir):
        return []
    return [
        q for q in QUALITY_ORDER
        if os.path.isfile(os.path.join(output_dir, q, "index.m3u8"))
    ]

def write_log(output_dir: str, name: str, text: str):
    log_path = os.path.join(output_dir, name)
    with open(log_path, "w", encoding="utf-8") as f:
        f.write(text or "")
    return log_path

def windows_no_window_flags():
    """
    Prevents ffmpeg from popping a console window when packaged as a GUI exe.
    """
    creationflags = 0
    startupinfo = None
    if os.name == "nt":
        creationflags = subprocess.CREATE_NO_WINDOW
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    return creationflags, startupinfo

def _drain_stream_to_queue(stream, q: "queue.Queue[str]"):
    try:
        for line in iter(stream.readline, ""):
            if not line:
                break
            q.put(line)
    except Exception:
        pass

def parse_hhmmss_to_us(ts: str) -> int:
    """
    Parses "HH:MM:SS.microseconds" into microseconds.
    Example: "00:01:23.456789"
    """
    try:
        parts = ts.strip().split(".", 1)
        hms = parts[0]
        frac = parts[1] if len(parts) > 1 else "0"
        h, m, s = [int(x) for x in hms.split(":")]
        frac = (frac + "000000")[:6]  # pad/truncate to 6 digits
        us = int(frac)
        return ((h * 3600 + m * 60 + s) * 1_000_000) + us
    except Exception:
        return 0

def parse_stats_time_to_seconds(line: str) -> float:
    """
    Parses ffmpeg -stats stderr lines and extracts time=HH:MM:SS.xx
    Returns seconds, or None.
    """
    m = _FFMPEG_TIME_RE.search(line)
    if not m:
        return None
    try:
        hh = int(m.group(1))
        mm = int(m.group(2))
        ss = float(m.group(3))
        return hh * 3600 + mm * 60 + ss
    except Exception:
        return None

# ----------------------------
# ABR settings
# ----------------------------
QUALITY_PROFILES = {
    "1080p": {"w": 1920, "h": 1080, "b": "5000k", "maxrate": "5350k", "buf": "7500k", "bandwidth": 5200000},
    "720p":  {"w": 1280, "h": 720,  "b": "2800k", "maxrate": "3000k", "buf": "4200k", "bandwidth": 3000000},
    "480p":  {"w": 854,  "h": 480,  "b": "1400k", "maxrate": "1500k", "buf": "2100k", "bandwidth": 1500000},
    "360p":  {"w": 640,  "h": 360,  "b": "800k",  "maxrate": "900k",  "buf": "1200k", "bandwidth": 900000},
}
QUALITY_ORDER = ["1080p", "720p", "480p", "360p"]

def build_filter_complex(selected):
    n = len(selected)
    split_labels = [f"v{i}" for i in range(n)]
    out_labels = [f"v{i}out" for i in range(n)]

    fc = [f"[0:v]split={n}" + "".join([f"[{x}]" for x in split_labels]) + ";"]
    for i, q in enumerate(selected):
        prof = QUALITY_PROFILES[q]
        w, h = prof["w"], prof["h"]
        fc.append(
            f"[{split_labels[i]}]"
            f"scale=w={w}:h={h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2"
            f"[{out_labels[i]}];"
        )
    return "".join(fc).rstrip(";"), out_labels

def add_master_playlist(output_dir: str, selected, audio_exists: bool):
    lines = ["#EXTM3U", "#EXT-X-VERSION:3"]
    for q in selected:
        prof = QUALITY_PROFILES[q]
        bw = prof["bandwidth"]
        codecs = 'CODECS="avc1.4d401f,mp4a.40.2"' if audio_exists else 'CODECS="avc1.4d401f"'
        lines.append(f'#EXT-X-STREAM-INF:BANDWIDTH={bw},RESOLUTION={prof["w"]}x{prof["h"]},{codecs}')
        lines.append(f"{q}/index.m3u8")
    master_path = os.path.join(output_dir, "master.m3u8")
    with open(master_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return master_path

def create_subtitle_playlist(output_dir: str, subtitle_path: str, language_code: str = "en") -> str:
    """
    Create an HLS subtitle playlist (.m3u8) that references a subtitle file.
    Prefer WebVTT (.vtt): HLS expects WebVTT for subtitles; SRT in the playlist often won't render in players.
    
    Args:
        output_dir: Directory where playlist will be saved
        subtitle_path: Path to the subtitle file – use .vtt (WebVTT) for HLS compatibility
        language_code: Language code (e.g., "en", "es", "fr")
    
    Returns:
        Path to the created subtitle playlist file
    
    Raises:
        FileNotFoundError: If subtitle file doesn't exist
        IOError: If playlist file cannot be written
    """
    # Validate subtitle file exists
    if not os.path.exists(subtitle_path):
        raise FileNotFoundError(f"Subtitle file not found: {subtitle_path}")
    
    # Get relative path from output_dir to subtitle_path
    if os.path.isabs(subtitle_path):
        rel_subtitle_path = os.path.relpath(subtitle_path, output_dir)
    else:
        rel_subtitle_path = subtitle_path
    
    # Normalize path separators for HLS (use forward slashes)
    rel_subtitle_path = rel_subtitle_path.replace("\\", "/")
    
    # Normalize language code (lowercase, max 3 chars for ISO 639)
    language_code = language_code.lower()[:3] if language_code else "en"
    
    playlist_lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        f"#EXT-X-TARGETDURATION:10",
        f"#EXTINF:10.0,",
        rel_subtitle_path
    ]
    
    playlist_path = os.path.join(output_dir, f"subtitle_{language_code}.m3u8")
    try:
        with open(playlist_path, "w", encoding="utf-8") as f:
            f.write("\n".join(playlist_lines) + "\n")
    except IOError as e:
        raise IOError(f"Failed to write subtitle playlist: {e}")
    
    return playlist_path

def add_master_playlist_with_subtitles(output_dir: str, selected, audio_exists: bool, subtitle_paths: dict = None) -> str:
    """
    Create master HLS playlist with optional subtitle tracks.
    
    Args:
        output_dir: Output directory
        selected: List of quality strings (e.g., ["1080p", "720p"])
        audio_exists: Whether video has audio track
        subtitle_paths: Optional dict mapping language codes to subtitle playlist paths
                       Format: {"en": "subtitle_en.m3u8", "es": "subtitle_es.m3u8"}
                       If None or empty, no subtitles added
    
    Returns:
        Path to master playlist file
    """
    lines = ["#EXTM3U", "#EXT-X-VERSION:3"]
    
    # Add subtitle tracks (EXT-X-MEDIA) if provided
    if subtitle_paths and len(subtitle_paths) > 0:
        subtitle_group_id = "subtitles"
        for lang_code, subtitle_playlist_path in subtitle_paths.items():
            # Get relative path for subtitle playlist
            if os.path.isabs(subtitle_playlist_path):
                rel_subtitle_path = os.path.relpath(subtitle_playlist_path, output_dir)
            else:
                rel_subtitle_path = subtitle_playlist_path
            
            # Normalize path separators
            rel_subtitle_path = rel_subtitle_path.replace("\\", "/")
            
            # Language name mapping (optional, for display)
            lang_names = {
                "en": "English", "es": "Spanish", "fr": "French", "de": "German",
                "it": "Italian", "pt": "Portuguese", "ru": "Russian", "ja": "Japanese",
                "ko": "Korean", "zh": "Chinese", "ar": "Arabic", "hi": "Hindi",
                "mr": "Marathi"
            }
            lang_name = lang_names.get(lang_code, lang_code.upper())
            
            # Add EXT-X-MEDIA entry for subtitle track
            # First subtitle is DEFAULT=YES, AUTOSELECT=YES
            is_first = list(subtitle_paths.keys()).index(lang_code) == 0
            media_line = (
                f'#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="{subtitle_group_id}",'
                f'NAME="{lang_name}",LANGUAGE="{lang_code}",'
                f'DEFAULT={"YES" if is_first else "NO"},'
                f'AUTOSELECT={"YES" if is_first else "NO"},'
                f'FORCED=NO,URI="{rel_subtitle_path}"'
            )
            lines.append(media_line)
    
    # Add video stream entries with subtitle reference
    for q in selected:
        prof = QUALITY_PROFILES[q]
        bw = prof["bandwidth"]
        codecs = 'CODECS="avc1.4d401f,mp4a.40.2"' if audio_exists else 'CODECS="avc1.4d401f"'
        
        # Add SUBTITLES reference if subtitles exist
        stream_line = f'#EXT-X-STREAM-INF:BANDWIDTH={bw},RESOLUTION={prof["w"]}x{prof["h"]},{codecs}'
        if subtitle_paths and len(subtitle_paths) > 0:
            stream_line += f',SUBTITLES="subtitles"'
        stream_line += f'\n{q}/index.m3u8'
        
        lines.append(stream_line)
    
    master_path = os.path.join(output_dir, "master.m3u8")
    with open(master_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return master_path

# ----------------------------
# UI App
# ----------------------------
class RetroHlsApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("Enlight — Retro HLS Renderer")
        self.root.configure(bg=RETRO_BG)
        self.root.resizable(True, True)

        self.file_path = None
        self.output_dir = None
        self.duration_s = 0.0
        self.audio_exists = False
        self.is_running = False
        self.per_quality_progress = {}
        self.current_selected = []
        self.render_queue = []
        self.output_base_dir = os.path.join(os.getcwd(), "hls_outputs")
        self.history = load_history()
        self.current_job_percent = 0.0
        self.jobs_total = 0
        self.jobs_done = 0
        self.last_output_dir = None
        self.history_order = []

        # Queue processing tracking
        self.queue_results = []  # List of dicts: {"file": str, "status": "success"|"failed", "output_dir": str|None, "error": str|None, "master_path": str|None}
        self.render_mode = "all"  # "all" or "selected"

        # Transcription settings
        self.transcribe_enabled = tk.BooleanVar(value=False)
        self.transcription_language = tk.StringVar(value="Auto-detect")

        self.quality_vars = {
            "1080p": tk.BooleanVar(value=False),
            "720p": tk.BooleanVar(value=True),
            "480p": tk.BooleanVar(value=True),
            "360p": tk.BooleanVar(value=False),
        }

        self.encoder_var = tk.StringVar()
        self.available_encoders = get_available_ffmpeg_encoders()

        # Simulated transcript progress (Whisper has no callback; we tick the bar during transcription)
        self._transcript_progress_after_id = None
        self._transcript_simulated_pct = 0.0

        # S3 upload
        self.s3_enabled = tk.BooleanVar(value=False)
        self.s3_course_id = tk.StringVar(value="")
        self.s3_delete_local = tk.BooleanVar(value=False)
        self.s3_upload_cancel = False  # set True to cancel upload
        self.upload_queue = queue.Queue(maxsize=4)  # pipeline: encoder puts jobs, uploader consumes
        self.upload_failures = []  # list of {"base_name", "error", "failed_keys"?}
        self._upload_failures_lock = threading.Lock()
        self._uploader_thread = None

        # Auto / Folder mode
        self.auto_root = ""
        self.import_source = r"C:\Users\BLUEH\Downloads\LanguagesToUpload"
        self.auto_is_running = False
        self.auto_stop_flag = False
        self.auto_tracking_csv = None
        self._auto_config = None
        self._auto_thread = None
        self.AUTO_QUALITIES = ["1080p", "720p", "480p"]

        # Bulk rename (prefix/suffix) — transient, not persisted
        self.bulk_folder = ""
        self.bulk_prefix = tk.StringVar(value="")
        self.bulk_suffix = tk.StringVar(value="")

        # Languages tab (edit transcription_config.json)
        self.lang_default_var = tk.BooleanVar(value=False)
        self.lang_vars = {}       # code -> tk.BooleanVar
        self.lang_order = []      # display order of codes
        self.lang_fetching = False

        # Supported languages from server (display name in UI, code in logic)
        self._supported_languages, self._default_language_code, self._backend_langs_ok = fetch_supported_languages_status()
        self._code_to_name = {x["code"]: x["name"] for x in self._supported_languages}
        self._name_to_code = {x["name"]: x["code"] for x in self._supported_languages}
        # Scan validity whitelist = live fetch UNION persisted transcription_config
        # languages. The backend fetch above silently falls back to ~11 languages
        # when the server is unreachable at startup; without this union, videos in
        # any other (configured) language would be mis-scanned and the run would
        # report "no videos". Unioning with the persisted config can only widen
        # the set, never shrink it.
        try:
            from transcription_config import (
                load_transcription_config as _ltc,
                TRANSCRIPTION_CONFIG_FILE as _tcf,
            )
            _config_codes = list(_ltc(_tcf).languages.keys())
        except Exception:
            _config_codes = []
        fetched_codes = [x["code"] for x in self._supported_languages]
        self._supported_codes = union_supported_codes(fetched_codes, _config_codes)
        default_display = self._code_to_name.get(
            self._default_language_code,
            (self._supported_languages[0]["name"] if self._supported_languages else "English (English)"),
        )
        self.s3_language = tk.StringVar(value=default_display)

        self._load_s3_config()

        self._build_ui()

        if not self._backend_langs_ok:
            self._log(
                f"[STARTUP] Backend language list unreachable — using persisted "
                f"transcription_config.json languages ({len(self._supported_codes)} codes). "
                f"Scanning will still accept all configured languages.",
                is_error=True,
            )

    def _build_ui(self):
        header = tk.Frame(self.root, bg=RETRO_BG)
        header.pack(fill="x", padx=12, pady=(12, 6))

        tk.Label(header, text="ENLIGHT RETRO HLS RENDERER", fg=RETRO_ACCENT, bg=RETRO_BG, font=FONT_TITLE).pack(anchor="w")
        tk.Label(header, text="MP4 Adaptive HLS (Retro mode)", fg=RETRO_MUTED, bg=RETRO_BG, font=FONT_SMALL).pack(anchor="w", pady=(2, 0))

        main = tk.Frame(self.root, bg=RETRO_BG)
        main.pack(fill="both", expand=True, padx=12, pady=(0, 6))

        left_col = tk.Frame(main, bg=RETRO_BG)
        left_col.pack(side="left", fill="both", expand=True, padx=(0, 6))

        right_col = tk.Frame(main, bg=RETRO_BG)
        right_col.pack(side="right", fill="both", expand=True, padx=(6, 0))

        # Scrollable left column: canvas + scrollbar + inner frame
        left_scrollbar = ttk.Scrollbar(left_col)
        left_canvas = tk.Canvas(left_col, bg=RETRO_BG, highlightthickness=0, yscrollcommand=left_scrollbar.set)
        left_scrollbar.config(command=left_canvas.yview)
        left_col_inner = tk.Frame(left_canvas, bg=RETRO_BG)
        left_canvas_window = left_canvas.create_window((0, 0), window=left_col_inner, anchor="nw")

        def _on_left_frame_configure(event):
            left_canvas.configure(scrollregion=left_canvas.bbox("all"))

        def _on_left_canvas_configure(event):
            left_canvas.itemconfig(left_canvas_window, width=event.width)

        def _on_mousewheel(event):
            left_canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

        left_col_inner.bind("<Configure>", _on_left_frame_configure)
        left_canvas.bind("<Configure>", _on_left_canvas_configure)
        # Scroll when mouse is over the left side (canvas or inner content)
        for w in (left_canvas, left_col_inner):
            w.bind("<MouseWheel>", _on_mousewheel)
            w.bind("<Button-4>", lambda e: left_canvas.yview_scroll(-1, "units"))
            w.bind("<Button-5>", lambda e: left_canvas.yview_scroll(1, "units"))

        left_scrollbar.pack(side="right", fill="y")
        left_canvas.pack(side="left", fill="both", expand=True)

        # Left: info, output, qualities, progress (inside scrollable inner frame)
        info_panel = tk.Frame(left_col_inner, bg=RETRO_PANEL, bd=1, relief="solid")
        info_panel.pack(fill="x", pady=(0, 8))

        tk.Label(info_panel, text="CURRENT SELECTION", fg=RETRO_FG, bg=RETRO_PANEL, font=FONT_MAIN).pack(anchor="w", padx=10, pady=(8, 2))
        self.file_label = tk.Label(info_panel, text="Selected: (none)", fg=RETRO_ACCENT, bg=RETRO_PANEL, font=FONT_SMALL, wraplength=420, justify="left")
        self.file_label.pack(anchor="w", padx=10)
        self.meta_label = tk.Label(info_panel, text="Duration: - | Resolution: - | Audio: -", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL)
        self.meta_label.pack(anchor="w", padx=10, pady=(2, 2))
        self.history_label = tk.Label(info_panel, text="History: none", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL, wraplength=420, justify="left")
        self.history_label.pack(anchor="w", padx=10, pady=(0, 6))

        out_row = tk.Frame(info_panel, bg=RETRO_PANEL)
        out_row.pack(fill="x", padx=10, pady=(0, 10))
        tk.Label(out_row, text="OUTPUT BASE", fg=RETRO_FG, bg=RETRO_PANEL, font=FONT_MAIN).pack(side="left")
        self.output_label = tk.Label(out_row, text=self.output_base_dir, fg=RETRO_ACCENT, bg=RETRO_PANEL, font=FONT_SMALL, wraplength=260, justify="left")
        self.output_label.pack(side="left", padx=(8, 8))
        tk.Button(out_row, text="CHANGE", command=self.on_choose_output_dir,
                  bg=RETRO_ACCENT, fg="black", font=FONT_SMALL, bd=0, padx=10, pady=4).pack(side="left")

        q_panel = tk.Frame(left_col_inner, bg=RETRO_PANEL, bd=1, relief="solid")
        q_panel.pack(fill="x", pady=(0, 8))
        tk.Label(q_panel, text="RENDER QUALITIES", fg=RETRO_FG, bg=RETRO_PANEL, font=FONT_MAIN).pack(anchor="w", padx=10, pady=(8, 4))
        q_grid = tk.Frame(q_panel, bg=RETRO_PANEL)
        q_grid.pack(fill="x", padx=10, pady=(0, 8))
        for i, q in enumerate(QUALITY_ORDER):
            tk.Checkbutton(
                q_grid, text=q, variable=self.quality_vars[q],
                bg=RETRO_PANEL, fg=RETRO_ACCENT, selectcolor=RETRO_BG,
                activebackground=RETRO_PANEL, activeforeground=RETRO_ACCENT,
                font=FONT_MAIN
            ).grid(row=0, column=i, padx=8, sticky="w")
        tk.Label(q_panel, text="Tip: 1080p is heavier on CPU. Start with 720p+480p.", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL)\
            .pack(anchor="w", padx=10, pady=(0, 4))

        # Encoder selection (CPU vs GPU)
        enc_row = tk.Frame(q_panel, bg=RETRO_PANEL)
        enc_row.pack(fill="x", padx=10, pady=(0, 10))
        tk.Label(enc_row, text="Encoder:", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL).pack(side="left", padx=(0, 8))
        self.encoder_display = {"cpu": "CPU (libx264)", "amd": "AMD GPU (AMF)", "nvidia": "NVIDIA GPU (NVENC)", "intel": "Intel GPU (QSV)"}
        encoder_values = list(self.encoder_display.values())
        self.encoder_var.set(self.encoder_display["cpu"])
        self.encoder_combo = ttk.Combobox(
            enc_row,
            textvariable=self.encoder_var,
            values=encoder_values,
            state="readonly",
            width=22,
            font=FONT_SMALL,
        )
        self.encoder_combo.pack(side="left")

        # Transcription panel
        trans_panel = tk.Frame(left_col_inner, bg=RETRO_PANEL, bd=1, relief="solid")
        trans_panel.pack(fill="x", pady=(0, 8))

        tk.Label(trans_panel, text="TRANSCRIPTION", fg=RETRO_FG, bg=RETRO_PANEL, font=FONT_MAIN).pack(anchor="w", padx=10, pady=(8, 4))

        # Enable checkbox row
        trans_row1 = tk.Frame(trans_panel, bg=RETRO_PANEL)
        trans_row1.pack(fill="x", padx=10, pady=(0, 4))
        tk.Checkbutton(
            trans_row1, text="Enable Transcription", variable=self.transcribe_enabled,
            bg=RETRO_PANEL, fg=RETRO_ACCENT, selectcolor=RETRO_BG,
            activebackground=RETRO_PANEL, activeforeground=RETRO_ACCENT,
            font=FONT_MAIN, command=self._on_transcribe_toggle
        ).pack(side="left")

        # Language selection row (disabled until transcription enabled)
        trans_row2 = tk.Frame(trans_panel, bg=RETRO_PANEL)
        trans_row2.pack(fill="x", padx=10, pady=(0, 10))

        tk.Label(trans_row2, text="Language:", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL).pack(side="left", padx=(0, 8))

        trans_values = ["Auto-detect"] + [x["name"] for x in self._supported_languages]
        self.language_combo = ttk.Combobox(
            trans_row2, textvariable=self.transcription_language,
            values=trans_values,
            state="readonly", width=28, font=FONT_SMALL
        )
        self.language_combo.pack(side="left")
        self.language_combo.set("Auto-detect")
        self.language_combo.config(state="disabled")  # Disabled until transcription enabled

        tk.Label(trans_panel, text="Tip: Transcription runs after video rendering. Requires audio track.", 
                 fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL).pack(anchor="w", padx=10, pady=(0, 10))

        # S3 Upload panel
        s3_panel = tk.Frame(left_col_inner, bg=RETRO_PANEL, bd=1, relief="solid")
        s3_panel.pack(fill="x", pady=(0, 8))
        tk.Label(s3_panel, text="S3 UPLOAD", fg=RETRO_FG, bg=RETRO_PANEL, font=FONT_MAIN).pack(anchor="w", padx=10, pady=(8, 4))
        s3_row1 = tk.Frame(s3_panel, bg=RETRO_PANEL)
        s3_row1.pack(fill="x", padx=10, pady=(0, 4))
        tk.Checkbutton(
            s3_row1, text="Enable S3 Upload", variable=self.s3_enabled,
            bg=RETRO_PANEL, fg=RETRO_ACCENT, selectcolor=RETRO_BG,
            activebackground=RETRO_PANEL, activeforeground=RETRO_ACCENT,
            font=FONT_MAIN, command=self._on_s3_toggle
        ).pack(side="left")
        self.s3_backend_label = tk.Label(s3_panel, text="Backend: not configured", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL)
        self.s3_backend_label.pack(anchor="w", padx=10, pady=(0, 2))
        s3_row2 = tk.Frame(s3_panel, bg=RETRO_PANEL)
        s3_row2.pack(fill="x", padx=10, pady=(0, 4))
        tk.Label(s3_row2, text="Course ID", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL, width=12, anchor="w").pack(side="left", padx=(0, 4))
        self.s3_course_entry = tk.Entry(s3_row2, textvariable=self.s3_course_id, width=28, font=FONT_SMALL, bg=RETRO_BG, fg=RETRO_ACCENT, insertbackground=RETRO_ACCENT)
        self.s3_course_entry.pack(side="left")
        s3_row4 = tk.Frame(s3_panel, bg=RETRO_PANEL)
        s3_row4.pack(fill="x", padx=10, pady=(0, 4))
        tk.Label(s3_row4, text="Language", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL, width=12, anchor="w").pack(side="left", padx=(0, 4))
        s3_lang_values = [x["name"] for x in self._supported_languages]
        self.s3_lang_combo = ttk.Combobox(s3_row4, textvariable=self.s3_language, values=s3_lang_values, state="readonly", width=28, font=FONT_SMALL)
        self.s3_lang_combo.pack(side="left")
        self.s3_prefix_label = tk.Label(s3_panel, text="S3 Prefix: (set Course ID)", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL, wraplength=400, justify="left")
        self.s3_prefix_label.pack(anchor="w", padx=10, pady=(4, 2))
        s3_row5 = tk.Frame(s3_panel, bg=RETRO_PANEL)
        s3_row5.pack(fill="x", padx=10, pady=(0, 4))
        tk.Checkbutton(
            s3_row5, text="Delete local files after upload", variable=self.s3_delete_local,
            bg=RETRO_PANEL, fg=RETRO_ACCENT, selectcolor=RETRO_BG,
            activebackground=RETRO_PANEL, activeforeground=RETRO_ACCENT,
            font=FONT_SMALL
        ).pack(side="left")
        s3_btn_row = tk.Frame(s3_panel, bg=RETRO_PANEL)
        s3_btn_row.pack(fill="x", padx=10, pady=(6, 10))
        self.s3_test_btn = tk.Button(s3_btn_row, text="Test Connection", command=self._on_s3_test, bg=RETRO_ACCENT, fg="black", font=FONT_SMALL, bd=0, padx=10, pady=4)
        self.s3_test_btn.pack(side="left")
        self.s3_cancel_btn = tk.Button(s3_btn_row, text="Cancel Upload", command=self._on_s3_cancel, bg="#333333", fg=RETRO_ACCENT, font=FONT_SMALL, bd=0, padx=10, pady=4, state="disabled")
        self.s3_cancel_btn.pack(side="left", padx=(8, 0))
        self.s3_course_id.trace_add("write", lambda *a: self._update_s3_prefix_label())
        self.s3_language.trace_add("write", lambda *a: self._update_s3_prefix_label())
        self._on_s3_toggle()

        p_panel = tk.Frame(left_col_inner, bg=RETRO_PANEL, bd=1, relief="solid")
        p_panel.pack(fill="x", pady=(0, 8))
        tk.Label(p_panel, text="PROGRESS", fg=RETRO_FG, bg=RETRO_PANEL, font=FONT_MAIN).pack(anchor="w", padx=10, pady=(8, 4))
        self.status_label = tk.Label(p_panel, text="Status: idle", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL)
        self.status_label.pack(anchor="w", padx=10, pady=(0, 6))

        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("Retro.Horizontal.TProgressbar", troughcolor=RETRO_BG, background=RETRO_FG)

        tk.Label(p_panel, text="Overall", fg=RETRO_ACCENT, bg=RETRO_PANEL, font=FONT_SMALL).pack(anchor="w", padx=10)
        self.overall_bar = ttk.Progressbar(p_panel, length=420, mode="determinate", style="Retro.Horizontal.TProgressbar")
        self.overall_bar.pack(anchor="w", padx=10, pady=(0, 10))

        self.per_quality_bars = {}
        self.per_quality_labels = {}
        for q in QUALITY_ORDER:
            row = tk.Frame(p_panel, bg=RETRO_PANEL)
            row.pack(fill="x", padx=10, pady=(0, 6))
            tk.Label(row, text=q, fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL, width=8, anchor="w").pack(side="left")
            bar = ttk.Progressbar(row, length=340, mode="determinate", style="Retro.Horizontal.TProgressbar")
            bar.pack(side="left", padx=(6, 0))
            pct = tk.Label(row, text="0%", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL, width=6, anchor="e")
            pct.pack(side="right")
            self.per_quality_bars[q] = bar
            self.per_quality_labels[q] = pct

        # Transcript progress row (encoding + transcript)
        trans_row = tk.Frame(p_panel, bg=RETRO_PANEL)
        trans_row.pack(fill="x", padx=10, pady=(0, 6))
        tk.Label(trans_row, text="Transcript", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL, width=8, anchor="w").pack(side="left")
        self.transcript_bar = ttk.Progressbar(trans_row, length=340, mode="determinate", style="Retro.Horizontal.TProgressbar")
        self.transcript_bar.pack(side="left", padx=(6, 0))
        self.transcript_label = tk.Label(trans_row, text="0%", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL, width=6, anchor="e")
        self.transcript_label.pack(side="right")

        # Upload progress row (S3)
        upload_row = tk.Frame(p_panel, bg=RETRO_PANEL)
        upload_row.pack(fill="x", padx=10, pady=(0, 6))
        tk.Label(upload_row, text="Upload", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL, width=8, anchor="w").pack(side="left")
        self.upload_bar = ttk.Progressbar(upload_row, length=340, mode="determinate", style="Retro.Horizontal.TProgressbar")
        self.upload_bar.pack(side="left", padx=(6, 0))
        self.upload_label = tk.Label(upload_row, text="-", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL, width=6, anchor="e")
        self.upload_label.pack(side="right")
        self.upload_status_label = tk.Label(p_panel, text="", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL)
        self.upload_status_label.pack(anchor="w", padx=10, pady=(0, 4))

        a_panel = tk.Frame(left_col_inner, bg=RETRO_BG)
        a_panel.pack(fill="x", pady=(6, 0))
        self.start_btn = tk.Button(a_panel, text="START RENDER", command=self.on_start,
                                   bg=RETRO_FG, fg="black", font=FONT_MAIN, bd=0, padx=16, pady=8)
        self.start_btn.pack(side="left")
        self.open_btn = tk.Button(a_panel, text="OPEN LAST OUTPUT", command=self.on_open_folder,
                                  bg=RETRO_ACCENT, fg="black", font=FONT_MAIN, bd=0, padx=12, pady=8, state="disabled")
        self.open_btn.pack(side="left", padx=(10, 0))
        tk.Button(a_panel, text="QUIT", command=self.root.destroy,
                  bg="#333333", fg=RETRO_ACCENT, font=FONT_MAIN, bd=0, padx=12, pady=8).pack(side="right")

        # Right: tabs (queue/history)
        tabs_panel = tk.Frame(right_col, bg=RETRO_BG)
        tabs_panel.pack(fill="both", expand=True)
        self.notebook = ttk.Notebook(tabs_panel)
        self.notebook.pack(fill="both", expand=True)

        queue_tab = tk.Frame(self.notebook, bg=RETRO_PANEL)
        history_tab = tk.Frame(self.notebook, bg=RETRO_PANEL)
        logs_tab = tk.Frame(self.notebook, bg=RETRO_PANEL)
        self.notebook.add(queue_tab, text="Queue")
        self.notebook.add(history_tab, text="History")
        self.notebook.add(logs_tab, text="Logs")
        auto_tab = tk.Frame(self.notebook, bg=RETRO_PANEL)
        self.notebook.add(auto_tab, text="Auto / Folder")
        self._build_auto_tab(auto_tab)

        bulk_tab = tk.Frame(self.notebook, bg=RETRO_PANEL)
        self.notebook.add(bulk_tab, text="Bulk Rename")
        self._build_bulk_rename_tab(bulk_tab)

        lang_tab = tk.Frame(self.notebook, bg=RETRO_PANEL)
        self.notebook.add(lang_tab, text="Languages")
        self._build_languages_tab(lang_tab)

        tk.Label(queue_tab, text="RENDER QUEUE", fg=RETRO_FG, bg=RETRO_PANEL, font=FONT_MAIN).pack(anchor="w", padx=10, pady=(8, 2))
        list_frame = tk.Frame(queue_tab, bg=RETRO_PANEL)
        list_frame.pack(fill="both", expand=True, padx=10, pady=(0, 6))
        self.queue_list = tk.Listbox(list_frame, bg=RETRO_BG, fg=RETRO_ACCENT, selectmode=tk.BROWSE)
        self.queue_list.pack(side="left", fill="both", expand=True)
        sbq = tk.Scrollbar(list_frame, orient="vertical", command=self.queue_list.yview)
        sbq.pack(side="right", fill="y")
        self.queue_list.config(yscrollcommand=sbq.set)
        self.queue_list.bind("<<ListboxSelect>>", self.on_select_queue)

        btn_row = tk.Frame(queue_tab, bg=RETRO_PANEL)
        btn_row.pack(fill="x", padx=10, pady=(0, 10))
        self.pick_btn = tk.Button(btn_row, text="ADD VIDEOS", command=self.on_add_files,
                                  bg=RETRO_ACCENT, fg="black", font=FONT_MAIN, bd=0, padx=12, pady=6)
        self.pick_btn.pack(side="left")
        self.remove_btn = tk.Button(btn_row, text="REMOVE SELECTED", command=self.on_remove_selected,
                                    bg="#333333", fg=RETRO_ACCENT, font=FONT_MAIN, bd=0, padx=12, pady=6)
        self.remove_btn.pack(side="left", padx=(8, 0))
        self.clear_btn = tk.Button(btn_row, text="CLEAR LIST", command=self.on_clear_list,
                                   bg="#333333", fg=RETRO_ACCENT, font=FONT_MAIN, bd=0, padx=12, pady=6)
        self.clear_btn.pack(side="left", padx=(8, 0))

        tk.Label(history_tab, text="OUTPUT HISTORY", fg=RETRO_FG, bg=RETRO_PANEL, font=FONT_MAIN).pack(anchor="w", padx=10, pady=(8, 2))
        hist_frame = tk.Frame(history_tab, bg=RETRO_PANEL)
        hist_frame.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        self.history_list = tk.Listbox(hist_frame, bg=RETRO_BG, fg=RETRO_ACCENT, selectmode=tk.BROWSE)
        self.history_list.pack(side="left", fill="both", expand=True)
        sbh = tk.Scrollbar(hist_frame, orient="vertical", command=self.history_list.yview)
        sbh.pack(side="right", fill="y")
        self.history_list.config(yscrollcommand=sbh.set)
        self.history_list.bind("<<ListboxSelect>>", self.on_select_history)

        tk.Label(logs_tab, text="LOGS", fg=RETRO_FG, bg=RETRO_PANEL, font=FONT_MAIN).pack(anchor="w", padx=10, pady=(8, 2))
        log_frame = tk.Frame(logs_tab, bg=RETRO_PANEL)
        log_frame.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        self.log_text = tk.Text(log_frame, bg=RETRO_BG, fg=RETRO_ACCENT, font=("Courier New", 9), wrap=tk.WORD, state="disabled")
        self.log_text.pack(side="left", fill="both", expand=True)
        self.log_text.tag_configure("error", foreground="#ff6666")
        self.log_text.tag_configure("success", foreground=RETRO_FG)
        slog = tk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview)
        slog.pack(side="right", fill="y")
        self.log_text.config(yscrollcommand=slog.set)

        self._refresh_history_ui()

    def _build_auto_tab(self, parent):
        tk.Label(parent, text="AUTO / FOLDER MODE", fg=RETRO_ACCENT, bg=RETRO_PANEL, font=FONT_TITLE).pack(anchor="w", padx=10, pady=(10, 2))
        tk.Label(parent, text="Structure: <root>/<courseId>/<langCode>/video.mp4", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL).pack(anchor="w", padx=10)

        row = tk.Frame(parent, bg=RETRO_PANEL); row.pack(fill="x", padx=10, pady=6)
        tk.Button(row, text="Choose Root Folder", command=self.on_auto_choose_root, font=FONT_SMALL, bg=RETRO_BG, fg=RETRO_FG).pack(side="left")
        self.auto_root_label = tk.Label(row, text=self.auto_root or "(none)", fg=RETRO_ACCENT, bg=RETRO_PANEL, font=FONT_SMALL, wraplength=360, justify="left")
        self.auto_root_label.pack(side="left", padx=8)

        srow = tk.Frame(parent, bg=RETRO_PANEL); srow.pack(fill="x", padx=10, pady=(0, 4))
        tk.Button(srow, text="Create Folder Structure", command=self.on_auto_build_structure, font=FONT_SMALL, bg=RETRO_BG, fg=RETRO_ACCENT).pack(side="left")
        tk.Label(srow, text="(makes <courseId>/<langCode> folders for ALL languages in transcription_config)", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL).pack(side="left", padx=8)

        irow = tk.Frame(parent, bg=RETRO_PANEL); irow.pack(fill="x", padx=10, pady=(6, 2))
        tk.Label(irow, text="IMPORT DOWNLOADED COURSES", fg=RETRO_ACCENT, bg=RETRO_PANEL, font=FONT_SMALL).pack(anchor="w")
        irow2 = tk.Frame(parent, bg=RETRO_PANEL); irow2.pack(fill="x", padx=10, pady=2)
        tk.Button(irow2, text="Choose Source Folder", command=self.on_import_choose_source, font=FONT_SMALL, bg=RETRO_BG, fg=RETRO_FG).pack(side="left")
        self.import_source_label = tk.Label(irow2, text=self.import_source or "(none)", fg=RETRO_ACCENT, bg=RETRO_PANEL, font=FONT_SMALL, wraplength=320, justify="left")
        self.import_source_label.pack(side="left", padx=8)
        irow3 = tk.Frame(parent, bg=RETRO_PANEL); irow3.pack(fill="x", padx=10, pady=(0, 4))
        tk.Button(irow3, text="Import to Structure", command=self.on_import_run, font=FONT_SMALL, bg=RETRO_BG, fg=RETRO_ACCENT).pack(side="left")
        self.import_count_label = tk.Label(irow3, text="", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL)
        self.import_count_label.pack(side="left", padx=8)
        tk.Label(parent, text="(moves <source>/<Language>/<Course>/video OR <source>/<Language>/video into <root>/<courseId>/<langCode>/; loose videos are routed to a course by filename prefix)", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL, wraplength=420, justify="left").pack(anchor="w", padx=10)

        erow = tk.Frame(parent, bg=RETRO_PANEL); erow.pack(fill="x", padx=10, pady=2)
        tk.Label(erow, text="Encoder:", fg=RETRO_FG, bg=RETRO_PANEL, font=FONT_SMALL).pack(side="left")
        ttk.Combobox(erow, textvariable=self.encoder_var, values=list(self.encoder_display.values()), state="readonly", width=22).pack(side="left", padx=6)
        tk.Label(erow, text="Qualities: 1080p, 720p, 480p (fixed)", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL).pack(side="left", padx=12)

        self.auto_transcribe_label = tk.Label(parent, text="Transcribe: (load on start)", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL)
        self.auto_transcribe_label.pack(anchor="w", padx=10, pady=(2, 6))

        brow = tk.Frame(parent, bg=RETRO_PANEL); brow.pack(fill="x", padx=10, pady=4)
        self.auto_start_btn = tk.Button(brow, text="START AUTO", command=self.on_auto_start, font=FONT_MAIN, bg=RETRO_BG, fg=RETRO_FG)
        self.auto_start_btn.pack(side="left")
        self.auto_stop_btn = tk.Button(brow, text="STOP", command=self.on_auto_stop, font=FONT_MAIN, bg=RETRO_BG, fg=RETRO_ACCENT, state="disabled")
        self.auto_stop_btn.pack(side="left", padx=8)

        self.auto_status_label = tk.Label(parent, text="Status: idle", fg=RETRO_FG, bg=RETRO_PANEL, font=FONT_SMALL)
        self.auto_status_label.pack(anchor="w", padx=10, pady=(6, 2))
        self.auto_counts_label = tk.Label(parent, text="Encoded: 0 | Failed: 0 | Passes: 0", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL)
        self.auto_counts_label.pack(anchor="w", padx=10)

    def on_auto_choose_root(self):
        if self.auto_is_running:
            messagebox.showinfo("Busy", "Auto mode is running.")
            return
        folder = filedialog.askdirectory(title="Select root folder", initialdir=self.auto_root or os.getcwd())
        if folder:
            self.auto_root = folder
            self.auto_root_label.config(text=folder)
            self._save_s3_config()

    def on_auto_build_structure(self):
        if self.auto_is_running:
            messagebox.showinfo("Busy", "Auto mode is running.")
            return
        if not self.auto_root or not os.path.isdir(self.auto_root):
            messagebox.showwarning("No folder", "Choose a valid root folder first.")
            return
        # Local import keeps the button working even if S3 deps are unavailable.
        from transcription_config import load_transcription_config, TRANSCRIPTION_CONFIG_FILE
        cfg = load_transcription_config(TRANSCRIPTION_CONFIG_FILE)
        # Use every language listed in transcription_config.json, regardless of on/off.
        languages = list(cfg.languages.keys())
        try:
            result = ensure_folder_structure(self.auto_root, COURSE_IDS, languages)
        except OSError as e:
            messagebox.showerror("Folder Structure", f"Failed to create folders: {e}")
            return
        created = result["created"]
        existing = result["existing"]
        lang_note = ", ".join(languages) if languages else "(no languages listed — created course folders only)"
        self._log(f"[AUTO] Folder structure under {self.auto_root}: {len(created)} created, {len(existing)} already present. Languages: {lang_note}")
        messagebox.showinfo(
            "Folder Structure",
            f"Root: {self.auto_root}\n\n"
            f"Created: {len(created)}\n"
            f"Already present: {len(existing)}\n\n"
            f"Courses: {len(COURSE_IDS)} | Languages: {lang_note}",
        )

    def _refresh_import_count(self):
        n = 0
        src = self.import_source
        if src and os.path.isdir(src):
            from auto_scanner import VIDEO_EXTENSIONS as _VX
            for p in Path(src).rglob("*"):
                if p.is_file() and p.suffix.lower() in _VX:
                    n += 1
        if hasattr(self, "import_count_label"):
            self.import_count_label.config(text=f"{n} video(s) in source")

    def on_import_choose_source(self):
        if self.is_running or self.auto_is_running:
            messagebox.showinfo("Busy", "A render or auto run is in progress.")
            return
        folder = filedialog.askdirectory(title="Select downloaded-courses source folder", initialdir=self.import_source or os.getcwd())
        if folder:
            self.import_source = folder
            self.import_source_label.config(text=folder)
            self._save_s3_config()
            self._refresh_import_count()

    def on_import_run(self):
        if self.is_running or self.auto_is_running:
            messagebox.showinfo("Busy", "A render or auto run is in progress.")
            return
        if not self.auto_root or not os.path.isdir(self.auto_root):
            messagebox.showwarning("No destination", "Choose a valid Root Folder (destination) first.")
            return
        if not self.import_source or not os.path.isdir(self.import_source):
            messagebox.showwarning("No source", "Choose a valid source folder first.")
            return
        plan = plan_course_import(self.import_source, self.auto_root)
        to_move = [it for it in plan if it.status == "move"]
        skipped = [it for it in plan if it.status != "move"]
        if not to_move:
            reasons = {}
            for it in skipped:
                reasons[it.reason] = reasons.get(it.reason, 0) + 1
            detail = ", ".join(f"{k} x{v}" for k, v in reasons.items()) or "nothing found"
            messagebox.showinfo("Import", f"No videos to move.\nSkipped: {detail}")
            return
        reasons = {}
        for it in skipped:
            reasons[it.reason] = reasons.get(it.reason, 0) + 1
        skip_detail = ", ".join(f"{k} x{v}" for k, v in reasons.items()) or "none"
        if not messagebox.askyesno(
            "Confirm Import",
            f"Move {len(to_move)} video(s) into:\n{self.auto_root}\n\n"
            f"Skipped: {len(skipped)} ({skip_detail}).\n\nProceed?",
        ):
            return
        result = apply_course_import(plan)
        self._log(
            f"[IMPORT] {len(result['moved'])} moved, {len(result['skipped'])} skipped, "
            f"{len(result['errors'])} error(s). Source: {self.import_source}"
        )
        if reasons:
            self._log(f"[IMPORT] Skip reasons: {skip_detail}", is_error=True)
        for src, msg in result["errors"]:
            self._log(f"[IMPORT] ERROR {os.path.basename(src)}: {msg}", is_error=True)
        self._refresh_import_count()
        messagebox.showinfo(
            "Import",
            f"Moved: {len(result['moved'])}\nSkipped: {len(result['skipped'])}\nErrors: {len(result['errors'])}",
        )

    def _set_auto_status(self, text: str):
        self.root.after(0, lambda: self.auto_status_label.config(text=f"Status: {text}"))

    def _set_auto_counts(self, processed: int, failed: int, passes: int):
        self.root.after(0, lambda: self.auto_counts_label.config(text=f"Encoded: {processed} | Failed: {failed} | Passes: {passes}"))

    def _build_bulk_rename_tab(self, parent):
        tk.Label(parent, text="BULK RENAME", fg=RETRO_ACCENT, bg=RETRO_PANEL, font=FONT_TITLE).pack(anchor="w", padx=10, pady=(10, 2))
        tk.Label(parent, text="Add a prefix and/or suffix to ALL top-level files in a folder. Suffix goes before the extension.", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL, wraplength=420, justify="left").pack(anchor="w", padx=10)

        row = tk.Frame(parent, bg=RETRO_PANEL); row.pack(fill="x", padx=10, pady=6)
        tk.Button(row, text="Choose Folder", command=self.on_bulk_choose_folder, font=FONT_SMALL, bg=RETRO_BG, fg=RETRO_FG).pack(side="left")
        self.bulk_folder_label = tk.Label(row, text=self.bulk_folder or "(none)", fg=RETRO_ACCENT, bg=RETRO_PANEL, font=FONT_SMALL, wraplength=360, justify="left")
        self.bulk_folder_label.pack(side="left", padx=8)

        prow = tk.Frame(parent, bg=RETRO_PANEL); prow.pack(fill="x", padx=10, pady=2)
        tk.Label(prow, text="Prefix:", fg=RETRO_FG, bg=RETRO_PANEL, font=FONT_SMALL).pack(side="left")
        tk.Entry(prow, textvariable=self.bulk_prefix, width=18, bg=RETRO_BG, fg=RETRO_FG, insertbackground=RETRO_FG, font=FONT_SMALL).pack(side="left", padx=6)
        tk.Label(prow, text="Suffix:", fg=RETRO_FG, bg=RETRO_PANEL, font=FONT_SMALL).pack(side="left", padx=(12, 0))
        tk.Entry(prow, textvariable=self.bulk_suffix, width=18, bg=RETRO_BG, fg=RETRO_FG, insertbackground=RETRO_FG, font=FONT_SMALL).pack(side="left", padx=6)

        self.bulk_count_label = tk.Label(parent, text="Files in folder: 0", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL)
        self.bulk_count_label.pack(anchor="w", padx=10, pady=(4, 2))

        brow = tk.Frame(parent, bg=RETRO_PANEL); brow.pack(fill="x", padx=10, pady=6)
        tk.Button(brow, text="RENAME FILES", command=self.on_bulk_rename, font=FONT_MAIN, bg=RETRO_BG, fg=RETRO_FG).pack(side="left")

        tk.Label(parent, text="Example: video.mp4 + prefix 'intro_' + suffix '_en' -> intro_video_en.mp4", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL, wraplength=420, justify="left").pack(anchor="w", padx=10, pady=(6, 2))

    def _refresh_bulk_count(self):
        n = 0
        if self.bulk_folder and os.path.isdir(self.bulk_folder):
            n = sum(1 for e in os.scandir(self.bulk_folder) if e.is_file())
        self.bulk_count_label.config(text=f"Files in folder: {n}")

    def on_bulk_choose_folder(self):
        if self.is_running or self.auto_is_running:
            messagebox.showinfo("Busy", "A render or auto run is in progress.")
            return
        folder = filedialog.askdirectory(title="Select folder to rename files in", initialdir=self.bulk_folder or os.getcwd())
        if folder:
            self.bulk_folder = folder
            self.bulk_folder_label.config(text=folder)
            self._refresh_bulk_count()

    def on_bulk_rename(self):
        if self.is_running or self.auto_is_running:
            messagebox.showinfo("Busy", "A render or auto run is in progress.")
            return
        if not self.bulk_folder or not os.path.isdir(self.bulk_folder):
            messagebox.showwarning("No folder", "Choose a valid folder first.")
            return
        prefix = self.bulk_prefix.get()
        suffix = self.bulk_suffix.get()
        if not prefix and not suffix:
            messagebox.showwarning("Nothing to do", "Enter a prefix and/or a suffix.")
            return
        plan = plan_renames(self.bulk_folder, prefix, suffix)
        to_rename = [e for e in plan if e["status"] == "rename"]
        skipped = [e for e in plan if e["status"] != "rename"]
        if not to_rename:
            messagebox.showinfo("Bulk Rename", "No files to rename (all unchanged or in collision).")
            return
        if not messagebox.askyesno(
            "Confirm Bulk Rename",
            f"Rename {len(to_rename)} file(s) in:\n{self.bulk_folder}\n\n"
            f"{len(skipped)} file(s) will be skipped (no change or name collision).\n\nProceed?",
        ):
            return
        result = apply_renames(self.bulk_folder, plan)
        self._log(
            f"[BULK] {self.bulk_folder}: {len(result['renamed'])} renamed, "
            f"{len(result['skipped'])} skipped, {len(result['errors'])} error(s)."
        )
        for old, msg in result["errors"]:
            self._log(f"[BULK] ERROR renaming {old}: {msg}", is_error=True)
        self._refresh_bulk_count()
        messagebox.showinfo(
            "Bulk Rename",
            f"Renamed: {len(result['renamed'])}\n"
            f"Skipped: {len(result['skipped'])}\n"
            f"Errors: {len(result['errors'])}",
        )

    def _build_languages_tab(self, parent):
        tk.Label(parent, text="LANGUAGES", fg=RETRO_ACCENT, bg=RETRO_PANEL, font=FONT_TITLE).pack(anchor="w", padx=10, pady=(10, 2))
        tk.Label(parent, text="Toggle which languages get transcribed, then Save. Fetch pulls the backend list (new ones added OFF).", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL, wraplength=420, justify="left").pack(anchor="w", padx=10)

        drow = tk.Frame(parent, bg=RETRO_PANEL); drow.pack(fill="x", padx=10, pady=(6, 2))
        tk.Checkbutton(
            drow, text="default (transcribe languages not listed)", variable=self.lang_default_var,
            fg=RETRO_FG, bg=RETRO_PANEL, selectcolor=RETRO_BG, activebackground=RETRO_PANEL,
            activeforeground=RETRO_ACCENT, font=FONT_SMALL,
        ).pack(side="left")

        # Scrollable list of per-language checkboxes.
        list_wrap = tk.Frame(parent, bg=RETRO_PANEL); list_wrap.pack(fill="both", expand=True, padx=10, pady=4)
        lang_scrollbar = ttk.Scrollbar(list_wrap)
        lang_canvas = tk.Canvas(list_wrap, bg=RETRO_PANEL, highlightthickness=0, yscrollcommand=lang_scrollbar.set)
        lang_scrollbar.config(command=lang_canvas.yview)
        inner = tk.Frame(lang_canvas, bg=RETRO_PANEL)
        inner_window = lang_canvas.create_window((0, 0), window=inner, anchor="nw")

        def _on_frame_configure(event):
            lang_canvas.configure(scrollregion=lang_canvas.bbox("all"))

        def _on_canvas_configure(event):
            lang_canvas.itemconfig(inner_window, width=event.width)

        def _on_wheel(event):
            lang_canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

        inner.bind("<Configure>", _on_frame_configure)
        lang_canvas.bind("<Configure>", _on_canvas_configure)
        for w in (lang_canvas, inner):
            w.bind("<MouseWheel>", _on_wheel)
            w.bind("<Button-4>", lambda e: lang_canvas.yview_scroll(-1, "units"))
            w.bind("<Button-5>", lambda e: lang_canvas.yview_scroll(1, "units"))
        lang_scrollbar.pack(side="right", fill="y")
        lang_canvas.pack(side="left", fill="both", expand=True)
        self._lang_list_inner = inner

        brow = tk.Frame(parent, bg=RETRO_PANEL); brow.pack(fill="x", padx=10, pady=6)
        self.lang_fetch_btn = tk.Button(brow, text="Fetch from Backend", command=self.on_lang_fetch, font=FONT_SMALL, bg=RETRO_BG, fg=RETRO_FG)
        self.lang_fetch_btn.pack(side="left")
        tk.Button(brow, text="Save", command=self.on_lang_save, font=FONT_MAIN, bg=RETRO_BG, fg=RETRO_FG).pack(side="left", padx=8)
        self.lang_status_label = tk.Label(parent, text="", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL)
        self.lang_status_label.pack(anchor="w", padx=10, pady=(2, 8))

        self._lang_load_from_disk()
        self._lang_rebuild_list()

    def _lang_load_from_disk(self):
        data = load_existing()
        self.lang_default_var.set(bool(data.get("default", False)))
        self.lang_vars = {}
        self.lang_order = []
        for code, val in (data.get("languages") or {}).items():
            self.lang_vars[code] = tk.BooleanVar(value=bool(val))
            self.lang_order.append(code)

    def _lang_rebuild_list(self):
        for child in list(self._lang_list_inner.children.values()):
            child.destroy()
        for code in self.lang_order:
            name = self._code_to_name.get(code)
            label = f"{code} — {name}" if name else code
            tk.Checkbutton(
                self._lang_list_inner, text=label, variable=self.lang_vars[code],
                fg=RETRO_FG, bg=RETRO_PANEL, selectcolor=RETRO_BG, activebackground=RETRO_PANEL,
                activeforeground=RETRO_ACCENT, font=FONT_SMALL, anchor="w",
            ).pack(fill="x", anchor="w")

    def _set_lang_status(self, text):
        self.root.after(0, lambda: self.lang_status_label.config(text=text))

    def on_lang_fetch(self):
        if self.is_running or self.auto_is_running:
            messagebox.showinfo("Busy", "A render or auto run is in progress.")
            return
        if self.lang_fetching:
            return
        self.lang_fetching = True
        self.lang_fetch_btn.config(state="disabled")
        self._set_lang_status("Fetching from backend...")

        def worker():
            try:
                langs, _default = fetch_supported_languages()
            except Exception as e:
                self.root.after(0, lambda: self._lang_fetch_failed(str(e)))
                return
            self.root.after(0, lambda: self._lang_apply_fetch(langs))

        threading.Thread(target=worker, daemon=True).start()

    def _lang_fetch_failed(self, msg):
        self.lang_fetching = False
        self.lang_fetch_btn.config(state="normal")
        self._set_lang_status(f"Fetch failed: {msg}")

    def _lang_apply_fetch(self, langs):
        # Refresh friendly names from the fetched list so newly added codes
        # render as "code — name" (self._code_to_name is built once at startup).
        for l in langs:
            code = l.get("code")
            name = l.get("name")
            if code and name:
                self._code_to_name[code] = name
        current = {code: var.get() for code, var in self.lang_vars.items()}
        merged, added = merge_languages(current, langs)
        for code in added:
            self.lang_vars[code] = tk.BooleanVar(value=False)
            self.lang_order.append(code)
        self._lang_rebuild_list()
        self.lang_fetching = False
        self.lang_fetch_btn.config(state="normal")
        self._set_lang_status(f"Backend: {len(langs)} | newly added (off): {len(added)}")

    def on_lang_save(self):
        if self.is_running or self.auto_is_running:
            messagebox.showinfo("Busy", "A render or auto run is in progress.")
            return
        languages = {code: self.lang_vars[code].get() for code in self.lang_order}
        try:
            save_config(self.lang_default_var.get(), languages)
        except OSError as e:
            messagebox.showerror("Languages", f"Could not save: {e}")
            return
        on_count = sum(1 for v in languages.values() if v)
        self._log(f"[LANG] Saved {len(languages)} languages ({on_count} on), default={self.lang_default_var.get()}.")
        self._set_lang_status(f"Saved {len(languages)} languages ({on_count} on).")
        messagebox.showinfo("Languages", f"Saved {len(languages)} languages.\n{on_count} on, default={self.lang_default_var.get()}.")

    def on_auto_start(self):
        if self.is_running or self.auto_is_running:
            messagebox.showinfo("Busy", "A render or auto run is already in progress.")
            return
        if not self.auto_root or not os.path.isdir(self.auto_root):
            messagebox.showwarning("No folder", "Choose a valid root folder first.")
            return
        if not (_S3_AVAILABLE and S3Config and S3Config.is_configured()):
            messagebox.showerror("S3", "Backend not configured. Set BACKEND_URL and AUTH_TOKEN in .env")
            return
        ok, err = check_ffmpeg_available()
        if not ok:
            messagebox.showerror("FFmpeg Not Found", err)
            return
        self._auto_config = load_transcription_config(TRANSCRIPTION_CONFIG_FILE)
        self.auto_transcribe_label.config(text=self._auto_config.summary())
        ts_str = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        try:
            self.auto_tracking_csv = create_tracking_csv(self.auto_root, ts_str)
        except OSError as e:
            messagebox.showerror("Tracking", f"Could not create tracking file: {e}")
            return
        self.auto_stop_flag = False
        self.auto_is_running = True
        self.auto_start_btn.config(state="disabled")
        self.auto_stop_btn.config(state="normal")
        self._log(f"[AUTO] Started. Root: {self.auto_root}")
        self._log(f"[AUTO] Tracking: {self.auto_tracking_csv}")
        self._auto_thread = threading.Thread(target=self._auto_worker, daemon=True)
        self._auto_thread.start()

    def on_auto_stop(self):
        if self.auto_is_running:
            self.auto_stop_flag = True
            self._set_auto_status("stopping after current video...")
            self._log("[AUTO] Stop requested.")

    def _auto_finish(self, summary: dict):
        self.auto_is_running = False
        self.auto_start_btn.config(state="normal")
        self.auto_stop_btn.config(state="disabled")
        self._set_auto_status("done" if not summary.get("stopped") else "stopped")
        self._set_auto_counts(summary.get("processed", 0), summary.get("failed", 0), summary.get("passes", 0))
        with self._upload_failures_lock:
            ufails = len(self.upload_failures)
        encoded = summary.get("processed", 0)
        uploaded_ok = max(0, encoded - ufails)
        messagebox.showinfo(
            "Auto Complete",
            f"Auto run finished.\n\n"
            f"Encoded & queued: {encoded}\n"
            f"Uploaded OK: {uploaded_ok}\n"
            f"Invalid/failed (pre-upload): {summary.get('failed', 0)}\n"
            f"Upload failures: {ufails}\n\nTracking: {self.auto_tracking_csv}",
        )
        self.root.after(0, self._refresh_history_ui)

    def _auto_worker(self):
        # Start the background uploader (same worker manual mode uses).
        self.upload_failures = []
        self.s3_upload_cancel = False
        self._uploader_thread = threading.Thread(target=self._upload_worker, daemon=True)
        self._uploader_thread.start()

        counts = {"processed": 0, "failed": 0, "passes": 0}
        # Track source paths already encoded/queued (or moved to _failed) this run.
        # Uploads delete the source only on success and run asynchronously, so without
        # this guard the immediate re-scan would re-encode an in-flight video and wipe
        # its output dir out from under the uploader. Skipping seen paths lets the loop
        # reach an empty scan (and stop) once every present video has been handled.
        seen = set()

        def _seen_key(path):
            return os.path.normcase(os.path.abspath(path))

        # Snapshot _failed videos at run start; restore each at most once this run
        # (attempted on the first scan and each later pass). A video that fails
        # again lands back in _failed under a new name, is not in the snapshot,
        # and waits for the next run -> the scan loop still terminates.
        failed_snapshot = find_failed_videos(self.auto_root)
        retried = set()
        if failed_snapshot:
            self._log(f"[AUTO] Found {len(failed_snapshot)} failed video(s) to retry this run.")

        def _restore_pending():
            for fv in failed_snapshot:
                key = os.path.normcase(os.path.abspath(fv.failed_path))
                if key in retried:
                    continue
                retried.add(key)  # attempt once regardless of outcome
                try:
                    dest = restore_failed_video(fv.failed_path)
                except Exception as e:
                    self._log(f"[AUTO] Could not restore {os.path.basename(fv.failed_path)}: {e}", is_error=True)
                    continue
                if dest:
                    self._log(f"[AUTO] Restored failed video for retry: {dest}")
                else:
                    self._log(f"[AUTO] Skipped restoring {os.path.basename(fv.failed_path)} (missing or name already present).")

        self._log(
            f"[AUTO] Scan config: root={self.auto_root!r} | supported language codes={len(self._supported_codes)} "
            f"| backend reachable at startup={self._backend_langs_ok}"
        )

        def scan_fn():
            _restore_pending()
            cands = scan_root(self.auto_root, self._supported_codes, time.time())
            fresh = [c for c in cands if _seen_key(c.source_path) not in seen]
            valid = [c for c in fresh if getattr(c, "valid", False)]
            if not valid:
                # Nothing actionable found — report WHY so a misconfigured root,
                # language set, _failed-skip, or stability wait is visible instead
                # of a silent "all done".
                if cands:
                    reasons = {}
                    for c in cands:
                        if getattr(c, "valid", False):
                            continue
                        r = (c.reason or "unknown").split(":")[0].strip()
                        reasons[r] = reasons.get(r, 0) + 1
                    already = len(cands) - len(fresh)
                    detail = ", ".join(f"{k} x{v}" for k, v in reasons.items()) or "none"
                    self._log(
                        f"[AUTO] Scan found {len(cands)} video(s) but 0 to process "
                        f"(already handled this run: {already}; invalid: {detail}).",
                        is_error=True,
                    )
                else:
                    # scan_root returned nothing: files are either absent, inside
                    # _failed/, or held back by the stability wait. Count on disk.
                    from auto_scanner import VIDEO_EXTENSIONS, FAILED_DIR_NAME, is_stable
                    now = time.time()
                    on_disk = unstable = in_failed = 0
                    for p in Path(self.auto_root).rglob("*"):
                        if not p.is_file() or p.suffix.lower() not in VIDEO_EXTENSIONS:
                            continue
                        rel = p.relative_to(Path(self.auto_root))
                        if any(part == FAILED_DIR_NAME for part in rel.parts):
                            in_failed += 1
                            continue
                        on_disk += 1
                        if not is_stable(str(p), now):
                            unstable += 1
                    self._log(
                        f"[AUTO] Scan found 0 candidates. Video files on disk (outside _failed): "
                        f"{on_disk} (of which still-writing/too-new: {unstable}); inside _failed: {in_failed}.",
                        is_error=True,
                    )
            return fresh

        def process_fn(c):
            seen.add(_seen_key(c.source_path))
            # Isolate per-video failures: an unexpected exception (e.g. a path
            # issue) must fail ONLY this video and move it to _failed, not abort
            # the whole batch via the orchestrator-level handler.
            try:
                ok = self._auto_process_video(c)
            except Exception as e:
                self._log(
                    f"[AUTO] Unexpected error processing {os.path.basename(c.source_path)}: {e}",
                    is_error=True,
                )
                self._auto_move_source_to_failed(c.source_path, f"Unexpected error: {e}")
                ok = False
            if ok:
                counts["processed"] += 1
            else:
                counts["failed"] += 1
            self._set_auto_counts(counts["processed"], counts["failed"], counts["passes"])

        def move_failed_fn(c):
            seen.add(_seen_key(c.source_path))
            ts_str = datetime.now().strftime("%Y-%m-%d_%H%M%S")
            try:
                move_to_failed(c.source_path, c.reason or "Invalid", ts_str)
                self._log(f"[AUTO] Invalid -> _failed: {os.path.basename(c.source_path)} — {c.reason}", is_error=True)
            except Exception as e:
                self._log(f"[AUTO] Could not move invalid file: {e}", is_error=True)
            counts["failed"] += 1
            self._set_auto_counts(counts["processed"], counts["failed"], counts["passes"])

        def stop_fn():
            return self.auto_stop_flag

        def log_fn(msg):
            # run_auto_loop calls log_fn exactly once per scan pass, so this tracks
            # the live pass count; the authoritative total is summary["passes"].
            counts["passes"] += 1
            self._set_auto_counts(counts["processed"], counts["failed"], counts["passes"])
            self._set_auto_status(msg)
            self._log(f"[AUTO] {msg}")

        try:
            summary = run_auto_loop(scan_fn, process_fn, move_failed_fn, stop_fn, log_fn)
        except Exception as e:
            self._log(f"[AUTO] Orchestrator error: {e}", is_error=True)
            summary = {"processed": counts["processed"], "failed": counts["failed"], "passes": counts["passes"], "stopped": True}
        else:
            summary["processed"] = counts["processed"]
            summary["failed"] = counts["failed"]

        # Drain uploads: sentinel makes the uploader finish queued jobs then exit.
        self._log("[AUTO] Waiting for uploads to finish...")
        self._set_auto_status("finishing uploads...")
        try:
            self.upload_queue.put(None)
            if self._uploader_thread:
                self._uploader_thread.join()
        except Exception as e:
            self._log(f"[AUTO] Upload drain error: {e}", is_error=True)

        self.root.after(0, lambda: self._auto_finish(summary))

    def _auto_process_video(self, c):
        fp = c.source_path
        base_name = sanitize_folder_name(os.path.splitext(os.path.basename(fp))[0])
        # Safe to reuse the shared render attrs (self.file_path/output_dir/etc.):
        # the manual/auto mode mutex guarantees no concurrent manual render.
        self.file_path = fp
        safe_mkdir(self.output_base_dir)
        # Include course+language so videos that share a filename across different
        # course/lang folders don't collide on the same local output dir. The dir
        # NAME is kept short + hashed (auto_output_dirname) because the full source
        # filename can push the output path past Windows MAX_PATH (260) and break
        # encoding with WinError 206. The full base_name is still used for the S3
        # key and file record below.
        self.output_dir = os.path.join(
            self.output_base_dir, auto_output_dirname(c.course_id, c.language, base_name)
        )

        # Reuse a complete existing encode -> upload only (cheap retry after an
        # upload failure, where the local output survives but the source failed).
        if has_required_qualities(self.output_dir, self.AUTO_QUALITIES):
            selected = self.AUTO_QUALITIES
            self.current_selected = selected
            info = get_video_info(fp)
            self.duration_s = float(info.get("duration_s", 0.0) or 0.0)
            transcribed = self._auto_output_has_transcript(self.output_dir)
            self._set_auto_status(f"reusing encode: {base_name} ({c.course_id}/{c.language})")
            self._log(f"[AUTO] Reusing existing encoded output for {base_name} — upload only.")
            s3_prefix = f"courses/{c.course_id}/{c.language}/{base_name}"
            self.upload_queue.put({
                "output_dir": self.output_dir,
                "s3_prefix": s3_prefix,
                "base_name": base_name,
                "course_id": c.course_id,
                "language": c.language,
                "duration_s": self.duration_s,
                "qualities": selected,
                "delete_local": True,
                "auto_mode": True,
                "source_path": fp,
                "tracking_csv": self.auto_tracking_csv,
                "transcribed": transcribed,
            })
            self._set_auto_status(f"queued upload: {base_name}")
            self._log(f"[AUTO] Queued upload for {base_name}.")
            return True

        if os.path.isdir(self.output_dir):
            try:
                shutil.rmtree(self.output_dir)
            except OSError:
                pass
        safe_mkdir(self.output_dir)

        selected = self.AUTO_QUALITIES
        self.current_selected = selected
        info = get_video_info(fp)
        self.duration_s = float(info.get("duration_s", 0.0) or 0.0)
        self.audio_exists = has_audio_stream(fp)
        self.jobs_total = 0
        self.jobs_done = 0
        self.per_quality_progress = {q: 0.0 for q in selected}
        self.root.after(0, lambda: self._reset_progress(reset_overall=False))
        self._set_auto_status(f"encoding {base_name} ({c.course_id}/{c.language})")
        self._log(f"[AUTO] Encoding {base_name} ({c.course_id}/{c.language}) {selected}")

        total_s = max(float(self.duration_s), 0.001)
        for q in selected:
            ok, err = self._render_single_quality(q, total_s, selected)
            if not ok:
                self._auto_move_source_to_failed(fp, f"Encode failed ({q}): {err}")
                self._log(f"[AUTO] Encode failed for {base_name}: {err}", is_error=True)
                return False
            self._log(f"[AUTO]   {q} done.")

        try:
            add_master_playlist(self.output_dir, selected, self.audio_exists)
        except Exception as e:
            self._auto_move_source_to_failed(fp, f"Master playlist failed: {e}")
            self._log(f"[AUTO] Master playlist failed for {base_name}: {e}", is_error=True)
            return False

        transcribed = False
        if self.audio_exists and self._auto_config and self._auto_config.should_transcribe(c.language):
            transcribed = self._auto_transcribe(fp, base_name, selected, c.language)

        s3_prefix = f"courses/{c.course_id}/{c.language}/{base_name}"
        self.upload_queue.put({
            "output_dir": self.output_dir,
            "s3_prefix": s3_prefix,
            "base_name": base_name,
            "course_id": c.course_id,
            "language": c.language,
            "duration_s": self.duration_s,
            "qualities": selected,
            "delete_local": True,
            "auto_mode": True,
            "source_path": fp,
            "tracking_csv": self.auto_tracking_csv,
            "transcribed": transcribed,
        })
        self._set_auto_status(f"queued upload: {base_name}")
        self._log(f"[AUTO] Queued upload for {base_name}.")
        return True

    def _auto_output_has_transcript(self, output_dir: str) -> bool:
        """True if a transcript/subtitle artifact is present in an existing output dir."""
        try:
            for entry in os.scandir(output_dir):
                n = entry.name.lower()
                if n.startswith("subtitles") and n.endswith(".m3u8"):
                    return True
                if "_transcript." in n:
                    return True
        except OSError:
            return False
        return False

    def _auto_transcribe(self, fp, base_name, selected, lang_code):
        try:
            self._set_auto_status(f"transcribing {base_name}")
            self._log(f"[AUTO] Transcription started ({lang_code}).")
            temp_audio = os.path.join(self.output_dir, f"{base_name}_temp_audio.wav")
            ok, err = extract_audio_from_video(fp, temp_audio)
            if not ok:
                self._log(f"[AUTO]   Audio extraction failed: {err}", is_error=True)
                return False
            success, result, terr = transcribe_audio_with_whisper(temp_audio, lang_code, self.output_dir)
            try:
                if os.path.exists(temp_audio):
                    os.remove(temp_audio)
            except OSError:
                pass
            if not (success and result):
                self._log(f"[AUTO]   Transcription failed: {terr}", is_error=True)
                return False
            vtt = result.get("vtt_path") or result.get("srt_path")
            if not (vtt and os.path.exists(vtt)):
                self._log("[AUTO]   Subtitle file not found after transcription.", is_error=True)
                return False
            sub_playlist = create_subtitle_playlist(self.output_dir, vtt, lang_code)
            add_master_playlist_with_subtitles(self.output_dir, selected, self.audio_exists, {lang_code: sub_playlist})
            self._log("[AUTO]   Transcription + subtitle track done.")
            return True
        except Exception as e:
            self._log(f"[AUTO]   Transcription error: {e}", is_error=True)
            return False

    def _log(self, msg: str, is_error: bool = False):
        """Append a line to the Logs tab (thread-safe; schedules on main thread)."""
        tag = "error" if is_error else "success" if "success" in msg.lower() or "done" in msg.lower() or "complete" in msg.lower() else None
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {msg}\n"
        def _append():
            self.log_text.config(state="normal")
            if tag:
                self.log_text.insert(tk.END, line, tag)
            else:
                self.log_text.insert(tk.END, line)
            self.log_text.see(tk.END)
            self.log_text.config(state="disabled")
        self.root.after(0, _append)

    def _set_status(self, text: str):
        self.status_label.config(text=f"Status: {text}")

    def _load_s3_config(self):
        """Load non-sensitive S3 settings from s3_config.json."""
        if not os.path.isfile(S3_CONFIG_FILE):
            return
        try:
            with open(S3_CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("last_course_id") is not None:
                self.s3_course_id.set(data["last_course_id"])
            if data.get("language") is not None:
                code = data["language"]
                self.s3_language.set(self._code_to_name.get(code, self._code_to_name.get("en", "English (English)")))
            if data.get("delete_local_after_upload") is not None:
                self.s3_delete_local.set(data["delete_local_after_upload"])
            if data.get("auto_root") is not None:
                self.auto_root = data["auto_root"]
            if data.get("import_source") is not None:
                self.import_source = data["import_source"]
        except (json.JSONDecodeError, OSError):
            pass

    def _save_s3_config(self):
        """Save non-sensitive S3 settings to s3_config.json."""
        try:
            data = {
                "last_course_id": self.s3_course_id.get(),
                "language": self._get_s3_language_code(),
                "delete_local_after_upload": self.s3_delete_local.get(),
                "auto_root": getattr(self, "auto_root", ""),
                "import_source": getattr(self, "import_source", ""),
            }
            with open(S3_CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except OSError:
            pass

    def _get_transcription_language_code(self) -> str:
        """Return Whisper language code: 'auto' for Auto-detect, else the code for the selected display name."""
        val = (self.transcription_language.get() or "").strip()
        if val == "Auto-detect":
            return "auto"
        return self._name_to_code.get(val, "en")

    def _get_s3_language_code(self) -> str:
        """Return language code for the selected S3 language display name."""
        val = (self.s3_language.get() or "").strip()
        return self._name_to_code.get(val, self._default_language_code)

    def _update_s3_prefix_label(self):
        """Update S3 prefix display from course ID + language. Video name is derived from each file."""
        cid = (self.s3_course_id.get() or "").strip()
        lang = self._get_s3_language_code()
        if not cid:
            self.s3_prefix_label.config(text="S3 Prefix: (set Course ID)")
            return
        prefix = f"courses/{cid}/{lang}/<filename>/"
        if len(prefix) > 55:
            display = prefix[:52] + "..."
        else:
            display = prefix
        self.s3_prefix_label.config(text=f"S3 Prefix: {display} (per file)")

    def _on_s3_toggle(self):
        """Enable/disable S3 panel fields and update backend label."""
        enabled = self.s3_enabled.get()
        state = "normal" if enabled else "disabled"
        self.s3_course_entry.config(state=state)
        self.s3_lang_combo.config(state="readonly" if enabled else "disabled")
        if _S3_AVAILABLE and S3Config and S3Config.is_configured():
            self.s3_backend_label.config(text="Backend: ✓ Configured from .env", fg=RETRO_FG)
        else:
            self.s3_backend_label.config(text="Backend: not configured (set .env)", fg=RETRO_MUTED)
        self._update_s3_prefix_label()

    def _on_s3_test(self):
        """Test backend connection and token."""
        if not _S3_AVAILABLE:
            messagebox.showwarning("S3", "s3_uploader not available. Install requests and python-dotenv.")
            return
        mgr = S3UploadManager()
        ok, msg = mgr.validate_connection()
        if ok:
            messagebox.showinfo("S3", "Connection successful.")
        else:
            messagebox.showerror("S3", f"Connection failed: {msg}")

    def _on_s3_cancel(self):
        """Set flag to cancel upload (worker checks this)."""
        self.s3_upload_cancel = True

    def _update_upload_progress(self, current: int, total: int, name: str):
        """Update upload bar and status (call from main thread or via root.after)."""
        if total and total > 0:
            pct = (current / total) * 100.0
            self.upload_bar["value"] = pct
            self.upload_label.config(text=f"{current}/{total}")
        else:
            self.upload_label.config(text="-")
        if name:
            display = name[:40] + "..." if len(name) > 40 else name
            self.upload_status_label.config(text=f"Uploading {display}")
        else:
            self.upload_status_label.config(text="")

    def _auto_move_source_to_failed(self, source_path: str, reason: str):
        """Move an auto-mode source video into its sibling _failed/ folder."""
        if not source_path or not os.path.isfile(source_path):
            return
        try:
            ts_str = datetime.now().strftime("%Y-%m-%d_%H%M%S")
            dest = move_to_failed(source_path, reason, ts_str)
            self._log(f"  Moved source to _failed: {dest}", is_error=True)
        except Exception as e:
            self._log(f"  Could not move source to _failed: {e}", is_error=True)

    def _auto_record_success(self, job: dict, master_key: str):
        """On successful auto-mode upload: append tracking CSV row and update history."""
        now = datetime.now()
        if job.get("tracking_csv"):
            try:
                append_tracking_row(job["tracking_csv"], build_tracking_row(job, master_key, now))
            except Exception as e:
                self._log(f"  Tracking CSV write failed: {e}", is_error=True)
        src = job.get("source_path")
        if src:
            self.history[src] = {
                "output": job.get("output_dir"),
                "ts": now.isoformat(timespec="seconds"),
                "courseId": job.get("course_id"),
                "language": job.get("language"),
                "s3_master_key": master_key,
                "transcribed": bool(job.get("transcribed")),
            }
            save_history(self.history)
            self.root.after(0, self._refresh_history_ui)

    def _upload_worker(self):
        """Background thread: consume upload queue, parallel upload + file record."""
        while True:
            try:
                job = self.upload_queue.get()
            except Exception:
                break
            if job is None:
                break
            output_dir = job["output_dir"]
            s3_prefix = job["s3_prefix"]
            base_name = job["base_name"]
            course_id = job["course_id"]
            lang = job["language"]
            duration_s = job["duration_s"]
            qualities = job["qualities"]
            delete_local = job["delete_local"]
            auto_mode = job.get("auto_mode", False)
            source_path = job.get("source_path")

            def progress_cb(c, t, n):
                self.root.after(0, lambda: self._update_upload_progress(c, t, n))

            def cancel_check():
                return self.s3_upload_cancel

            try:
                total_files = sum(1 for _ in Path(output_dir).rglob("*") if _.is_file())
                self._log(f"Upload started for {base_name} ({total_files} files).")
                mgr = S3UploadManager()
                uploaded, failed = mgr.upload_directory(
                    output_dir,
                    s3_prefix,
                    cancel_check=cancel_check,
                    progress_callback=progress_cb,
                )
                if self.s3_upload_cancel:
                    with self._upload_failures_lock:
                        self.upload_failures.append({"base_name": base_name, "error": "Cancelled"})
                    self.root.after(0, lambda: self._log("Upload cancelled by user.", is_error=True))
                    continue
                if failed:
                    with self._upload_failures_lock:
                        self.upload_failures.append({
                            "base_name": base_name,
                            "error": f"{len(failed)} file(s) failed",
                            "failed_keys": [f[1] for f in failed],
                        })
                    self._log(f"Upload partial failure for {base_name}: {len(failed)} failed", is_error=True)
                    for (path, key, err) in failed[:5]:
                        self._log(f"  {key}: {err}", is_error=True)
                    if len(failed) > 5:
                        self._log(f"  ... and {len(failed) - 5} more", is_error=True)
                    if auto_mode:
                        self._auto_move_source_to_failed(source_path, f"Upload partial failure: {len(failed)} file(s) failed")
                    continue
                master_key = None
                for local_path, s3_key in uploaded:
                    if "master.m3u8" in s3_key:
                        master_key = s3_key
                        break
                if not master_key:
                    master_key = f"{s3_prefix}/master.m3u8"
                qualities_map = {}
                for local_path, s3_key in uploaded:
                    for q in qualities:
                        if f"/{q}/index.m3u8" in s3_key or s3_key.endswith(f"{q}/index.m3u8"):
                            qualities_map[q] = s3_key
                            break
                transcript_map = {}
                for local_path, s3_key in uploaded:
                    if "_transcript.srt" in s3_key:
                        transcript_map["srt"] = s3_key
                    if "_transcript.vtt" in s3_key:
                        transcript_map["vtt"] = s3_key
                    if "_transcript.txt" in s3_key:
                        transcript_map["txt"] = s3_key
                    if "_transcript.json" in s3_key:
                        transcript_map["json"] = s3_key
                self._log(f"  Uploaded {len(uploaded)} files to S3. Creating file record...")
                s3_keys = {"master": master_key, "qualities": qualities_map, "transcript": transcript_map}
                mgr.create_file_record(
                    name=base_name,
                    course_id=course_id,
                    language=lang,
                    s3_keys=s3_keys,
                    duration=duration_s,
                    qualities=qualities,
                    uploaded_by="python-encoder",
                )
                self._log(f"  File record created for {base_name}.")
                if auto_mode:
                    self._auto_record_success(job, master_key)
                if delete_local:
                    try:
                        shutil.rmtree(output_dir)
                        self._log(f"  Local files deleted for {base_name}.")
                    except OSError:
                        pass
                    if auto_mode and source_path and os.path.isfile(source_path):
                        try:
                            os.remove(source_path)
                            self._log(f"  Source video deleted: {os.path.basename(source_path)}")
                        except OSError as e:
                            self._log(f"  Could not delete source video {os.path.basename(source_path)}: {e}", is_error=True)
            except PermissionError as e:
                with self._upload_failures_lock:
                    self.upload_failures.append({"base_name": base_name, "error": f"Auth failed: {e}"})
                self._log(f"Upload auth failed for {base_name}: {e}", is_error=True)
                if auto_mode:
                    self._auto_move_source_to_failed(source_path, f"Upload auth failed: {e}")
            except Exception as e:
                with self._upload_failures_lock:
                    self.upload_failures.append({"base_name": base_name, "error": str(e)})
                self._log(f"Upload error for {base_name}: {e}", is_error=True)
                if auto_mode:
                    self._auto_move_source_to_failed(source_path, f"Upload error: {e}")
            finally:
                self.root.after(0, lambda: self._update_upload_progress(0, 0, ""))

    def _on_transcribe_toggle(self):
        """Enable/disable language selection based on transcription checkbox"""
        if self.transcribe_enabled.get():
            self.language_combo.config(state="readonly")
        else:
            self.language_combo.config(state="disabled")

    def _reset_progress(self, reset_overall: bool = True):
        self._cancel_transcript_progress_timer()
        self.per_quality_progress = {}
        self.current_job_percent = 0.0
        if reset_overall:
            self.overall_bar["value"] = 0
        for q in QUALITY_ORDER:
            self.per_quality_bars[q]["value"] = 0
            self.per_quality_labels[q].config(text="0%")
        self.transcript_bar["value"] = 0
        self.transcript_label.config(text="-" if not self.transcribe_enabled.get() else "0%")

    def _update_overall(self, percent: float):
        self.overall_bar["value"] = percent

    def _cancel_transcript_progress_timer(self):
        """Cancel the simulated transcript progress timer if running."""
        if self._transcript_progress_after_id is not None:
            try:
                self.root.after_cancel(self._transcript_progress_after_id)
            except Exception:
                pass
            self._transcript_progress_after_id = None

    def _tick_transcript_progress(self):
        """
        Called periodically while transcription runs. Increments simulated transcript
        progress (Whisper has no progress callback) and updates overall bar.
        """
        self._transcript_simulated_pct = min(90.0, self._transcript_simulated_pct + 4.0)
        pct = int(self._transcript_simulated_pct)
        self.transcript_bar["value"] = pct
        self.transcript_label.config(text=f"{pct}%")
        # Nudge overall bar: 85% + 15% * (simulated/100) for this file
        if self.jobs_total > 0:
            effective = 0.85 + 0.15 * (self._transcript_simulated_pct / 100.0)
            queue_percent = ((self.jobs_done + effective) / self.jobs_total) * 100.0
            self._update_overall(queue_percent)
        if self._transcript_simulated_pct < 90.0:
            self._transcript_progress_after_id = self.root.after(300, self._tick_transcript_progress)
        else:
            self._transcript_progress_after_id = None

    def _set_transcript_progress(self, state: str):
        """Update transcript row: idle (0% or -), running (incremental sim), or done (100%)."""
        self._cancel_transcript_progress_timer()
        if state == "idle":
            self.transcript_bar["value"] = 0
            self.transcript_label.config(text="-" if not self.transcribe_enabled.get() else "0%")
        elif state == "running":
            self._transcript_simulated_pct = 0.0
            self.transcript_bar["value"] = 0
            self.transcript_label.config(text="0%")
            self._transcript_progress_after_id = self.root.after(300, self._tick_transcript_progress)
        elif state == "done":
            self.transcript_bar["value"] = 100
            self.transcript_label.config(text="100%")
            # Advance overall bar to reflect completed file (encoding + transcript); worker will set jobs_done next
            if self.jobs_total > 0:
                self._update_overall(((self.jobs_done + 1) / self.jobs_total) * 100.0)

    def _update_quality_progress(self, quality: str, percent: float, selected):
        self.per_quality_progress[quality] = percent
        if quality in self.per_quality_bars:
            self.per_quality_bars[quality]["value"] = percent
        if quality in self.per_quality_labels:
            self.per_quality_labels[quality].config(text=f"{int(percent)}%")

        avg = 0.0
        if selected:
            avg = sum(self.per_quality_progress.get(q, 0.0) for q in selected) / len(selected)
            self.current_job_percent = avg

        if self.jobs_total > 0:
            # When all qualities complete and transcription is enabled for this file, reserve 15% for transcript phase
            if avg >= 100.0 and self.transcribe_enabled.get() and self.audio_exists:
                effective = 0.85
            else:
                effective = avg / 100.0
            queue_percent = ((self.jobs_done + effective) / self.jobs_total) * 100.0
            self._update_overall(queue_percent)
        else:
            self._update_overall(avg)

    def _refresh_queue_ui(self):
        self.queue_list.delete(0, tk.END)
        for fp in self.render_queue:
            self.queue_list.insert(tk.END, fp)

    def _refresh_history_ui(self):
        self.history_list.delete(0, tk.END)
        self.history_order = []
        items = list(self.history.items())
        try:
            items.sort(key=lambda x: x[1].get("ts", ""))
        except Exception:
            pass
        for fp, rec in items:
            out = rec.get("output", "?")
            ts = rec.get("ts", "?")
            self.history_order.append(fp)
            self.history_list.insert(tk.END, f"{ts} | {fp} -> {out}")

    def _show_history_for(self, fp: str):
        rec = self.history.get(fp)
        if rec:
            out = rec.get("output", "?")
            ts = rec.get("ts", "?")
            self.history_label.config(text=f"History: {out} (at {ts})")
        else:
            self.history_label.config(text="History: none")

    def _update_selected_file_info(self, fp: str):
        if not fp:
            self.file_label.config(text="Selected: (none)")
            self.meta_label.config(text="Duration: - | Resolution: - | Audio: -")
            self.history_label.config(text="History: none")
            return

        self.file_label.config(text=f"Selected: {fp}")
        info = get_video_info(fp)
        dur = float(info.get("duration_s", 0.0) or 0.0)
        width = info.get("width", 0)
        height = info.get("height", 0)
        audio_flag = has_audio_stream(fp)
        self.meta_label.config(
            text=f"Duration: {format_seconds(dur)} | Resolution: {width}x{height} | Audio: {'yes' if audio_flag else 'no'}"
        )
        self._show_history_for(fp)

    def on_add_files(self):
        if self.is_running:
            messagebox.showinfo("Busy", "Rendering is in progress.")
            return
        fps = filedialog.askopenfilenames(title="Select MP4 videos", filetypes=[("MP4 files", "*.mp4"), ("All files", "*.*")])
        if not fps:
            return
        added = False
        for fp in fps:
            if fp not in self.render_queue:
                self.render_queue.append(fp)
                added = True
        if added:
            self._refresh_queue_ui()
            self.queue_list.selection_clear(0, tk.END)
            self.queue_list.selection_set(tk.END)
            self.queue_list.see(tk.END)
            self._update_selected_file_info(self.render_queue[-1])

    def on_remove_selected(self):
        if self.is_running:
            messagebox.showinfo("Busy", "Rendering is in progress.")
            return
        sel = self.queue_list.curselection()
        if not sel:
            return
        idx = sel[0]
        if 0 <= idx < len(self.render_queue):
            del self.render_queue[idx]
            self._refresh_queue_ui()
            if self.render_queue:
                new_idx = min(idx, len(self.render_queue) - 1)
                self.queue_list.selection_set(new_idx)
                self.queue_list.see(new_idx)
                self._update_selected_file_info(self.render_queue[new_idx])
            else:
                self._update_selected_file_info(None)

    def on_clear_list(self):
        if self.is_running:
            messagebox.showinfo("Busy", "Rendering is in progress.")
            return
        self.render_queue = []
        self._refresh_queue_ui()
        self._update_selected_file_info(None)

    def on_select_queue(self, event=None):
        sel = self.queue_list.curselection()
        if not sel:
            return
        idx = sel[0]
        if 0 <= idx < len(self.render_queue):
            self._update_selected_file_info(self.render_queue[idx])

    def on_select_history(self, event=None):
        sel = self.history_list.curselection()
        if not sel:
            return
        idx = sel[0]
        if hasattr(self, "history_order") and 0 <= idx < len(self.history_order):
            fp = self.history_order[idx]
            self._update_selected_file_info(fp)
            self.notebook.select(0)

    def on_choose_output_dir(self):
        if self.is_running:
            messagebox.showinfo("Busy", "Rendering is in progress.")
            return
        folder = filedialog.askdirectory(title="Select output base folder", initialdir=self.output_base_dir)
        if folder:
            self.output_base_dir = folder
            self.output_label.config(text=self.output_base_dir)

    def on_open_folder(self):
        target = self.last_output_dir or self.output_dir
        if not target or not os.path.isdir(target):
            messagebox.showwarning("Missing", "Output folder not found.")
            return
        try:
            os.startfile(target)
        except Exception as e:
            messagebox.showerror("Error", f"Failed to open folder: {e}")

    def on_start(self):
        if self.is_running or self.auto_is_running:
            messagebox.showinfo("Busy", "A render or auto run is already in progress.")
            return
        if not self.render_queue:
            messagebox.showwarning("No files", "Please add at least one video.")
            return

        selected = [q for q in QUALITY_ORDER if self.quality_vars[q].get()]
        if not selected:
            messagebox.showwarning("No quality", "Select at least one quality.")
            return

        # S3 validation (if enabled)
        if self.s3_enabled.get():
            if not _S3_AVAILABLE or not S3Config or not S3Config.is_configured():
                messagebox.showerror("S3", "S3 upload enabled but backend not configured. Set BACKEND_URL and AUTH_TOKEN in .env")
                return
            cid = (self.s3_course_id.get() or "").strip()
            lang = self._get_s3_language_code()
            if len(cid) != 24 or not re.match(r"^[a-fA-F0-9]{24}$", cid):
                messagebox.showerror("S3", "Course ID must be 24 hex characters (MongoDB ObjectId).")
                return
            if lang not in self._supported_codes:
                messagebox.showerror("S3", f"Language must be one of the supported languages.")
                return

        # Check FFmpeg availability
        is_available, error_msg = check_ffmpeg_available()
        if not is_available:
            messagebox.showerror("FFmpeg Not Found", 
                f"FFmpeg or ffprobe is not available.\n\n{error_msg}\n\n"
                "Please install FFmpeg and ensure it's in your PATH.")
            return

        # Determine render mode and files to process
        files_to_render = []
        sel = self.queue_list.curselection()
        
        if sel and len(sel) > 0:
            # File is selected - ask user
            idx = sel[0]
            if 0 <= idx < len(self.render_queue):
                selected_file = self.render_queue[idx]
                # Validate selected file exists
                if not os.path.isfile(selected_file):
                    messagebox.showerror("Error", f"Selected file no longer exists:\n{selected_file}")
                    return
                
                # Show dialog
                response = messagebox.askyesnocancel(
                    "Render Mode",
                    f"A file is selected in the queue:\n{os.path.basename(selected_file)}\n\n"
                    "Choose render mode:\n\n"
                    "Yes = Render Selected File Only\n"
                    "No = Render All Files\n"
                    "Cancel = Don't Start"
                )
                
                if response is None:  # Cancel
                    return
                elif response is True:  # Yes - selected only
                    self.render_mode = "selected"
                    files_to_render = [selected_file]
                else:  # False - No - all files
                    self.render_mode = "all"
                    files_to_render = list(self.render_queue)
            else:
                # Invalid selection index - fallback to all
                self.render_mode = "all"
                files_to_render = list(self.render_queue)
        else:
            # No selection - render all
            self.render_mode = "all"
            files_to_render = list(self.render_queue)
        
        # Validate files exist
        valid_files = [f for f in files_to_render if os.path.isfile(f)]
        if not valid_files:
            messagebox.showerror("Error", "No valid files to render. Please check file paths.")
            return
        
        if len(valid_files) < len(files_to_render):
            missing = [f for f in files_to_render if f not in valid_files]
            messagebox.showwarning("Warning", 
                f"{len(missing)} file(s) no longer exist and will be skipped:\n" + 
                "\n".join([os.path.basename(f) for f in missing[:3]]) + 
                ("..." if len(missing) > 3 else ""))
            files_to_render = valid_files

        self.current_selected = selected
        self.jobs_total = len(files_to_render)  # Use files_to_render count, not entire queue
        self.jobs_done = 0
        self.last_output_dir = None
        self.is_running = True
        self.start_btn.config(state="disabled")
        self.pick_btn.config(state="disabled")
        self.remove_btn.config(state="disabled")
        self.clear_btn.config(state="disabled")
        self.open_btn.config(state="disabled")
        self.output_label.config(text=self.output_base_dir)
        self._set_status("starting...")

        threading.Thread(target=self._render_worker, args=(files_to_render, selected), daemon=True).start()

    def _finish_success(self, master_path: str):
        for q in self.current_selected:
            self._update_quality_progress(q, 100.0, self.current_selected)
        self._update_overall(100.0)
        self._set_status("done ✅")
        self.is_running = False
        self.start_btn.config(state="normal")
        self.pick_btn.config(state="normal")
        self.remove_btn.config(state="normal")
        self.clear_btn.config(state="normal")
        self.open_btn.config(state="normal")
        messagebox.showinfo("Success", f"HLS generated!\n\nFolder:\n{self.output_dir}\n\nMaster:\n{master_path}")

    def _finish_with_error(self, msg: str):
        self._set_status("failed ❌")
        self.is_running = False
        self.start_btn.config(state="normal")
        self.pick_btn.config(state="normal")
        self.remove_btn.config(state="normal")
        self.clear_btn.config(state="normal")
        self.open_btn.config(state="disabled")
        messagebox.showerror("Error", msg)

    def _finish_queue_complete(self, queue_results):
        """
        Handle completion of entire queue with summary.
        
        Args:
            queue_results: List of dicts with format:
                {"file": str, "status": "success"|"failed", "output_dir": str|None, 
                 "error": str|None, "master_path": str|None}
        """
        if not queue_results:
            # Edge case: no results (shouldn't happen, but handle it)
            self._set_status("completed (no files processed)")
            self.is_running = False
            self.start_btn.config(state="normal")
            self.pick_btn.config(state="normal")
            self.remove_btn.config(state="normal")
            self.clear_btn.config(state="normal")
            self.open_btn.config(state="disabled")
            messagebox.showwarning("Warning", "No files were processed.")
            return
        
        # Calculate statistics
        total = len(queue_results)
        successes = [r for r in queue_results if r["status"] == "success"]
        failures = [r for r in queue_results if r["status"] == "failed"]
        success_count = len(successes)
        failure_count = len(failures)
        
        # Update progress to 100%
        self._update_overall(100.0)
        
        # Update all quality bars to 100% for visual completion
        for q in self.current_selected:
            self._update_quality_progress(q, 100.0, self.current_selected)
        
        # Find last successful output
        last_success = None
        last_master_path = None
        for r in reversed(queue_results):  # Check in reverse to get last
            if r["status"] == "success" and r["output_dir"]:
                last_success = r["output_dir"]
                last_master_path = r.get("master_path")
                break
        
        # Update last_output_dir
        if last_success:
            self.last_output_dir = last_success
        
        # Reset state
        self.is_running = False
        self.start_btn.config(state="normal")
        self.pick_btn.config(state="normal")
        self.remove_btn.config(state="normal")
        self.clear_btn.config(state="normal")
        
        # Enable/disable open button based on success
        if last_success:
            self.open_btn.config(state="normal")
        else:
            self.open_btn.config(state="disabled")

        # Upload failures (background uploader; may have failed while encoding succeeded)
        with self._upload_failures_lock:
            upload_failures = list(self.upload_failures)
        upload_fail_msg = ""
        if upload_failures:
            upload_fail_msg = f"\n\nUpload failed for {len(upload_failures)} video(s):\n"
            for uf in upload_failures[:5]:
                upload_fail_msg += f"  • {uf.get('base_name', '?')}: {uf.get('error', '')}\n"
            if len(upload_failures) > 5:
                upload_fail_msg += f"  ... and {len(upload_failures) - 5} more (see Logs tab)\n"
        
        # Build summary message
        if failure_count == 0:
            # All succeeded
            self._set_status("done ✅ - all succeeded")
            msg = f"All {success_count} file(s) rendered successfully!\n\n"
            if last_master_path:
                msg += f"Last output:\n{last_success}\n\nMaster playlist:\n{last_master_path}"
                # Check if transcription was done
                last_result = None
                for r in reversed(queue_results):
                    if r["status"] == "success" and r.get("transcript_paths"):
                        last_result = r
                        break
                if last_result:
                    transcript_paths = last_result.get("transcript_paths", {})
                    msg += f"\n\nTranscripts:\n"
                    if transcript_paths.get("srt"):
                        msg += f"  SRT: {transcript_paths['srt']}\n"
                    if transcript_paths.get("vtt"):
                        msg += f"  VTT: {transcript_paths['vtt']}\n"
                    if transcript_paths.get("txt"):
                        msg += f"  TXT: {transcript_paths['txt']}\n"
                    if transcript_paths.get("json"):
                        msg += f"  JSON: {transcript_paths['json']}\n"
                    if last_result.get("subtitle_playlist_path"):
                        msg += f"\nSubtitle playlist (HLS):\n  {last_result['subtitle_playlist_path']}"
            else:
                msg += f"Last output:\n{last_success}"
            msg += upload_fail_msg
            messagebox.showinfo("Success", msg)
        elif success_count == 0:
            # All failed
            self._set_status("done ❌ - all failed")
            msg = f"All {failure_count} file(s) failed to render.\n\n"
            msg += "Failed files:\n"
            for r in failures[:5]:  # Show first 5
                msg += f"  • {os.path.basename(r['file'])}\n"
                if r["error"]:
                    msg += f"    Error: {r['error'][:100]}\n"
            if len(failures) > 5:
                msg += f"  ... and {len(failures) - 5} more"
            msg += upload_fail_msg
            messagebox.showerror("All Failed", msg)
        else:
            # Partial success
            self._set_status(f"done ⚠️ - {success_count} succeeded, {failure_count} failed")
            msg = f"Queue completed: {success_count} succeeded, {failure_count} failed\n\n"
            
            if success_count > 0:
                msg += f"✅ Successful ({success_count}):\n"
                for r in successes[:3]:  # Show first 3
                    msg += f"  • {os.path.basename(r['file'])}\n"
                if len(successes) > 3:
                    msg += f"  ... and {len(successes) - 3} more\n"
                msg += "\n"
            
            if failure_count > 0:
                msg += f"❌ Failed ({failure_count}):\n"
                for r in failures[:3]:  # Show first 3
                    msg += f"  • {os.path.basename(r['file'])}\n"
                    if r["error"]:
                        error_preview = r["error"][:80] + "..." if len(r["error"]) > 80 else r["error"]
                        msg += f"    {error_preview}\n"
                if len(failures) > 3:
                    msg += f"  ... and {len(failures) - 3} more\n"
            
            if last_master_path:
                msg += f"\nLast successful output:\n{last_success}"
            msg += upload_fail_msg

            messagebox.showwarning("Queue Complete", msg)
        
        # Final history refresh
        self.root.after(0, self._refresh_history_ui)

    def _render_single_quality(self, quality: str, total_s: float, selected):
        qdir = os.path.join(self.output_dir, quality)
        if os.path.isdir(qdir):
            try:
                shutil.rmtree(qdir)
            except Exception:
                pass
        os.makedirs(qdir, exist_ok=True)

        prof = QUALITY_PROFILES[quality]
        w, h = prof["w"], prof["h"]

        display = self.encoder_var.get()
        encoder_key = next((k for k, v in self.encoder_display.items() if v == display), "cpu")

        scale_pad_vf = f"scale=w={w}:h={h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2"
        video_args = build_video_encode_args(encoder_key, prof)

        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel", "warning",
            "-nostdin",
            "-stats",
            "-y", "-i", self.file_path,
            "-vf", scale_pad_vf,
        ] + video_args

        if self.audio_exists:
            cmd += ["-c:a", "aac", "-b:a", "128k", "-ac", "2"]

        cmd += [
            "-f", "hls",
            "-hls_time", "6",
            "-hls_playlist_type", "vod",
            "-hls_list_size", "0",
            "-hls_segment_filename", os.path.join(qdir, "seg_%03d.ts"),
            os.path.join(qdir, "index.m3u8"),
        ]

        creationflags, startupinfo = windows_no_window_flags()

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                universal_newlines=True,
                creationflags=creationflags,
                startupinfo=startupinfo
            )
        except Exception as e:
            err = f"Failed to start ffmpeg for {quality}: {e}"
            if encoder_key != "cpu":
                err += "\n\nTry CPU encoder or install FFmpeg with GPU support (--enable-amf / --enable-nvenc / --enable-libmfx)."
            return False, err

        out_q = queue.Queue()
        err_q = queue.Queue()

        t_out = threading.Thread(target=_drain_stream_to_queue, args=(proc.stdout, out_q), daemon=True)
        t_err = threading.Thread(target=_drain_stream_to_queue, args=(proc.stderr, err_q), daemon=True)
        t_out.start()
        t_err.start()

        last_percent = 0.0
        last_activity = time.time()
        stderr_lines = []

        while True:
            got_any = False
            try:
                while True:
                    e = err_q.get_nowait()
                    got_any = True
                    stderr_lines.append(e)
                    last_activity = time.time()

                    cur_s = parse_stats_time_to_seconds(e)
                    if cur_s is not None:
                        percent = min(max((cur_s / total_s) * 100.0, 0.0), 100.0)
                        if percent >= last_percent + 0.2:
                            last_percent = percent
                            self.root.after(0, lambda p=percent: self._update_quality_progress(quality, p, selected))
            except queue.Empty:
                pass

            try:
                while True:
                    _ = out_q.get_nowait()
                    got_any = True
                    last_activity = time.time()
            except queue.Empty:
                pass

            code = proc.poll()
            if code is not None:
                break

            if time.time() - last_activity > 30:
                log_path = write_log(self.output_dir, f"ffmpeg_error_{quality}.log", "".join(stderr_lines))
                try:
                    proc.kill()
                    # Wait a bit for process to terminate
                    try:
                        proc.wait(timeout=5)
                    except (subprocess.TimeoutExpired, AttributeError):
                        # timeout parameter not available in older Python versions
                        pass
                except Exception:
                    pass
                error_msg = (
                    f"FFmpeg appears stuck while rendering {quality} (no output for 30s).\n\n"
                    f"Partial log saved:\n{log_path}"
                )
                self.root.after(0, lambda msg=error_msg: self._finish_with_error(msg))
                return False, None

            time.sleep(0.05)

        proc.wait()

        stderr_text = "".join(stderr_lines)

        if proc.returncode != 0:
            log_path = write_log(self.output_dir, f"ffmpeg_error_{quality}.log", stderr_text)
            err = f"FFmpeg failed for {quality}.\n\nError log:\n{log_path}"
            if encoder_key != "cpu":
                err += "\n\nTry CPU encoder or install FFmpeg with GPU support (--enable-amf / --enable-nvenc / --enable-libmfx)."
            return False, err

        self.root.after(0, lambda: self._update_quality_progress(quality, 100.0, selected))
        return True, None

    def _render_worker(self, files, selected):
        self.root.after(0, lambda: self._reset_progress(reset_overall=True))
        self.root.after(0, lambda: self._set_status("rendering queue..."))
        self._log(f"Render started: {len(files)} file(s), qualities: {selected}")
        safe_mkdir(self.output_base_dir)

        queue_results = []  # Local list to track results
        master_path = None  # Track last successful master path
        skipped_encoding_files = []  # Base names of files that were already encoded (upload only)

        # Start background uploader thread if S3 enabled (pipeline: encode + upload in parallel)
        if self.s3_enabled.get() and _S3_AVAILABLE and S3Config and S3Config.is_configured():
            self.upload_failures = []
            self.s3_upload_cancel = False
            self._uploader_thread = threading.Thread(target=self._upload_worker, daemon=True)
            self._uploader_thread.start()
            self.root.after(0, lambda: self.s3_cancel_btn.config(state="normal"))

        for idx, fp in enumerate(files, 1):
            file_result = {
                "file": fp,
                "status": "failed",  # Default to failed, set to success if completes
                "output_dir": None,
                "error": None,
                "master_path": None,
                "transcript_path": None,  # Path to SRT file if transcription succeeded (backward compatibility)
                "transcript_paths": None,  # Dict with "srt", "txt", "json" paths if transcription succeeded
                "subtitle_playlist_path": None,  # Path to HLS subtitle playlist (.m3u8) if created
                "transcript_error": None  # Error message if transcription failed
            }
            
            try:
                # Validate file exists (re-check in case deleted)
                if not os.path.isfile(fp):
                    self._log(f"File missing: {fp}", is_error=True)
                    file_result["error"] = f"File missing: {fp}"
                    queue_results.append(file_result.copy())  # Append copy to avoid reference issues
                    self.root.after(0, lambda idx=idx, total=len(files), fp=fp: self._set_status(f"Failed {idx}/{total}: {os.path.basename(fp)} - file missing"))
                    self.jobs_done = idx
                    # Update overall progress for failed file
                    if self.jobs_total > 0:
                        queue_percent = (self.jobs_done / self.jobs_total) * 100.0
                        self.root.after(0, lambda p=queue_percent: self._update_overall(p))
                    continue

                # Check if already encoded (history + valid HLS output on disk) -> upload only
                hist_key, hist_entry = find_history_entry_for_path(self.history, fp)
                existing_output = hist_entry.get("output") if hist_entry else None
                if existing_output and is_hls_output_valid(existing_output):
                    base_name = sanitize_folder_name(os.path.splitext(os.path.basename(fp))[0])
                    skipped_encoding_files.append(base_name)
                    self.output_dir = existing_output
                    qualities = infer_qualities_from_output_dir(existing_output)
                    info = get_video_info(fp)
                    duration_s = float(info.get("duration_s", 0.0) or 0.0)
                    master_path = os.path.join(existing_output, "master.m3u8")
                    file_result["status"] = "success"
                    file_result["output_dir"] = existing_output
                    file_result["master_path"] = master_path
                    if hist_entry.get("transcript_paths"):
                        file_result["transcript_paths"] = hist_entry["transcript_paths"]
                        file_result["transcript_path"] = hist_entry.get("transcript")
                    if hist_entry.get("subtitle_playlist"):
                        file_result["subtitle_playlist_path"] = hist_entry["subtitle_playlist"]
                    self.root.after(0, lambda fp=fp: self._update_selected_file_info(fp))
                    self.root.after(0, lambda idx=idx, total=len(files), name=base_name: self._set_status(f"Already encoded {idx}/{total}: {name} — uploading only"))
                    self._log(f"[SKIP ENCODING] {base_name} — already has valid HLS output, uploading only.")
                    self._log(f"  Input: {fp}")
                    self._log(f"  Output: {existing_output}")
                    if self.s3_enabled.get() and _S3_AVAILABLE and S3Config and S3Config.is_configured():
                        cid = (self.s3_course_id.get() or "").strip()
                        lang = self._get_s3_language_code()
                        s3_prefix = f"courses/{cid}/{lang}/{base_name}"
                        self.upload_queue.put({
                            "output_dir": existing_output,
                            "s3_prefix": s3_prefix,
                            "base_name": base_name,
                            "course_id": cid,
                            "language": lang,
                            "duration_s": duration_s,
                            "qualities": qualities,
                            "delete_local": self.s3_delete_local.get(),
                        })
                        self._save_s3_config()
                        self._log(f"Queued upload for {base_name} (upload runs in background).")
                    self.jobs_done = idx
                    self.root.after(0, lambda idx=idx, total=len(files), name=base_name: self._set_status(f"Completed {idx}/{total}: {name} (upload only)"))
                    if self.jobs_total > 0:
                        queue_percent = (self.jobs_done / self.jobs_total) * 100.0
                        self.root.after(0, lambda p=queue_percent: self._update_overall(p))
                    queue_results.append(file_result.copy())
                    time.sleep(0.5)
                    continue

                # Set up file processing
                self.file_path = fp
                base_name = sanitize_folder_name(os.path.splitext(os.path.basename(fp))[0])
                self.output_dir = os.path.join(self.output_base_dir, base_name + "_hls")
                safe_mkdir(self.output_dir)
                
                # Get video info
                info = get_video_info(fp)
                self.duration_s = float(info.get("duration_s", 0.0) or 0.0)
                self.audio_exists = has_audio_stream(fp)
                self.current_selected = selected
                self._reset_progress(reset_overall=False)
                self.per_quality_progress = {q: 0.0 for q in selected}
                
                # Update UI
                self.root.after(0, lambda fp=fp: self._update_selected_file_info(fp))
                self.root.after(0, lambda idx=idx, total=len(files), name=base_name: self._set_status(f"rendering {idx}/{total}: {name}"))
                self._log(f"File {idx}/{len(files)}: {base_name} — encoding {selected}...")
                
                # Render each quality
                total_s = max(float(self.duration_s), 0.001)
                render_error = None
                
                for q_idx, q in enumerate(selected, 1):
                    self.root.after(0, lambda q=q, q_idx=q_idx, total_q=len(selected): self._set_status(f"rendering {q} ({q_idx}/{total_q})"))
                    self._log(f"  Encoding {q} ({q_idx}/{len(selected)})...")
                    ok, err = self._render_single_quality(q, total_s, selected)
                    if not ok:
                        if err is None:
                            # Process was killed/stuck - treat as error
                            render_error = f"Rendering {q} was interrupted"
                        else:
                            render_error = err
                        break  # Exit quality loop on error
                    self._log(f"  {q} encoding complete.")
                
                # Check if rendering succeeded
                if render_error:
                    self._log(f"Encoding failed: {render_error}", is_error=True)
                    file_result["error"] = render_error
                    queue_results.append(file_result.copy())  # Append copy to avoid reference issues
                    self.root.after(0, lambda idx=idx, total=len(files), name=base_name: self._set_status(f"Failed {idx}/{total}: {name}"))
                    self.jobs_done = idx
                    # Update overall progress for failed file
                    if self.jobs_total > 0:
                        queue_percent = (self.jobs_done / self.jobs_total) * 100.0
                        self.root.after(0, lambda p=queue_percent: self._update_overall(p))
                    continue
                
                # Create initial master playlist (without subtitles)
                try:
                    self._log("  Creating master playlist (without subtitles)...")
                    master_path = add_master_playlist(self.output_dir, selected, self.audio_exists)
                    file_result["master_path"] = master_path
                    self._log("  Master playlist created.")
                except Exception as e:
                    self._log(f"Master playlist write failed: {e}", is_error=True)
                    file_result["error"] = f"Master playlist write failed: {e}"
                    queue_results.append(file_result.copy())  # Append copy to avoid reference issues
                    self.root.after(0, lambda idx=idx, total=len(files), name=base_name: self._set_status(f"Failed {idx}/{total}: {name} - playlist error"))
                    self.jobs_done = idx
                    if self.jobs_total > 0:
                        queue_percent = (self.jobs_done / self.jobs_total) * 100.0
                        self.root.after(0, lambda p=queue_percent: self._update_overall(p))
                    continue
                
                # Transcription (if enabled and audio exists)
                transcript_paths = {}  # Dict: {"srt": path, "txt": path, "json": path}
                subtitle_playlist_path = None
                trans_success = False
                trans_result = {}
                detected_lang = None
                language = None

                if self.transcribe_enabled.get() and self.audio_exists:
                    try:
                        self.root.after(0, lambda: self._set_transcript_progress("running"))
                        self.root.after(0, lambda idx=idx, total=len(files), name=base_name: self._set_status(f"Transcribing {idx}/{total}: {name}"))
                        self._log("Transcription started.")
                        
                        # Extract audio to temporary file
                        temp_audio = os.path.join(self.output_dir, f"{base_name}_temp_audio.wav")
                        self._log("  Extracting audio from video...")
                        success, error_msg = extract_audio_from_video(fp, temp_audio)
                        if success:
                            self._log("  Audio extracted. Sending to Whisper...")
                            # Transcribe
                            language = self._get_transcription_language_code()
                            trans_success, trans_result, trans_error = transcribe_audio_with_whisper(
                                temp_audio, language, self.output_dir
                            )
                            if trans_success and trans_result:
                                self._log("  Whisper done. SRT, VTT, TXT, JSON files created.")
                                # Store transcript paths
                                transcript_paths = {
                                    "srt": trans_result.get("srt_path"),
                                    "vtt": trans_result.get("vtt_path"),
                                    "txt": trans_result.get("txt_path"),
                                    "json": trans_result.get("json_path")
                                }
                                file_result["transcript_path"] = transcript_paths.get("srt")  # Keep for backward compatibility
                                file_result["transcript_paths"] = transcript_paths
                                
                                # Get detected language (normalize to lowercase for consistency)
                                detected_lang = (trans_result.get("detected_language") or (language if language != "auto" else "en"))
                                detected_lang = (detected_lang or "en").lower()
                                
                                # Create HLS subtitle playlist: use VTT so players show captions (HLS expects WebVTT)
                                subtitle_file = transcript_paths.get("vtt") or transcript_paths.get("srt")
                                if subtitle_file and os.path.exists(subtitle_file):
                                    try:
                                        subtitle_playlist_path = create_subtitle_playlist(
                                            self.output_dir,
                                            subtitle_file,
                                            detected_lang
                                        )
                                        file_result["subtitle_playlist_path"] = subtitle_playlist_path
                                        self._log("  Subtitle playlist (HLS) created.")
                                    except Exception as e:
                                        # Subtitle playlist creation failed - log but don't fail
                                        file_result["transcript_error"] = f"Subtitle playlist creation failed: {str(e)}"
                                        self._log(f"  Subtitle playlist failed: {e}", is_error=True)
                                else:
                                    file_result["transcript_error"] = "Subtitle file (VTT/SRT) not found after transcription"
                                    self._log("  Subtitle playlist skipped (VTT/SRT not found).", is_error=True)
                                
                                self.root.after(0, lambda: self._set_transcript_progress("done"))
                                self.root.after(0, lambda idx=idx, total=len(files), name=base_name: self._set_status(f"Transcribed {idx}/{total}: {name}"))
                                self._log("Transcription done.")
                            else:
                                # Transcription failed but don't fail the whole render
                                self._log(f"  Transcription failed: {trans_error}", is_error=True)
                                self.root.after(0, lambda: self._set_transcript_progress("idle"))
                                self.root.after(0, lambda idx=idx, total=len(files), name=base_name: self._set_status(f"Transcription warning {idx}/{total}: {name}"))
                                file_result["transcript_error"] = trans_error
                            
                            # Clean up temp audio file
                            try:
                                if os.path.exists(temp_audio):
                                    os.remove(temp_audio)
                            except Exception:
                                pass
                        else:
                            self._log(f"  Audio extraction failed: {error_msg}", is_error=True)
                            self.root.after(0, lambda: self._set_transcript_progress("idle"))
                            file_result["transcript_error"] = f"Audio extraction failed: {error_msg}"
                    except Exception as e:
                        # Transcription error - don't fail the render, just log it
                        self._log(f"Transcription error: {e}", is_error=True)
                        self.root.after(0, lambda: self._set_transcript_progress("idle"))
                        file_result["transcript_error"] = f"Transcription error: {str(e)}"

                # Update master playlist to include subtitle tracks if transcription succeeded
                if subtitle_playlist_path and os.path.exists(subtitle_playlist_path) and trans_success:
                    try:
                        # Use detected_lang if available, otherwise fallback
                        lang_to_use = detected_lang if detected_lang else (language if language and language != "auto" else "en")
                        subtitle_paths_dict = {lang_to_use: subtitle_playlist_path}
                        # Replace master playlist with version that includes subtitle tracks
                        master_path = add_master_playlist_with_subtitles(
                            self.output_dir,
                            selected,
                            self.audio_exists,
                            subtitle_paths_dict
                        )
                        file_result["master_path"] = master_path
                        self._log("  Master playlist updated with subtitle track.")
                    except Exception as e:
                        # Master playlist update failed - log but don't fail render
                        # Original master playlist still exists, so render is still successful
                        if not file_result.get("transcript_error"):
                            file_result["transcript_error"] = f"Failed to add subtitles to master playlist: {str(e)}"
                
                # Success - save to history and update result
                file_result["status"] = "success"
                file_result["output_dir"] = self.output_dir
                file_result["master_path"] = master_path
                
                # Perform all operations that might fail before appending
                history_entry = {
                    "output": self.output_dir,
                    "ts": datetime.now().isoformat(timespec="seconds"),
                    "transcribed": self.transcribe_enabled.get() and self.audio_exists
                }
                if transcript_paths:
                    history_entry["transcript"] = transcript_paths.get("srt")  # Store SRT path for backward compatibility
                    history_entry["transcript_paths"] = transcript_paths  # Store all paths
                    if subtitle_playlist_path:
                        history_entry["subtitle_playlist"] = subtitle_playlist_path
                self.history[fp] = history_entry
                save_history(self.history)
                self.root.after(0, self._refresh_history_ui)
                self.last_output_dir = self.output_dir

                # Queue S3 upload for background (pipeline: encoding continues while upload runs)
                if self.s3_enabled.get() and _S3_AVAILABLE and S3Config and S3Config.is_configured():
                    cid = (self.s3_course_id.get() or "").strip()
                    lang = self._get_s3_language_code()
                    s3_prefix = f"courses/{cid}/{lang}/{base_name}"
                    self.upload_queue.put({
                        "output_dir": self.output_dir,
                        "s3_prefix": s3_prefix,
                        "base_name": base_name,
                        "course_id": cid,
                        "language": lang,
                        "duration_s": self.duration_s,
                        "qualities": selected,
                        "delete_local": self.s3_delete_local.get(),
                    })
                    self._save_s3_config()
                    self._log(f"Queued upload for {base_name} (upload runs in background).")

                self.jobs_done = idx
                self._log(f"Completed {idx}/{len(files)}: {base_name}")
                # Update status and progress
                self.root.after(0, lambda idx=idx, total=len(files), name=base_name: self._set_status(f"Completed {idx}/{total}: {name}"))
                if self.jobs_total > 0:
                    queue_percent = (self.jobs_done / self.jobs_total) * 100.0
                    self.root.after(0, lambda p=queue_percent: self._update_overall(p))
                
                # Append copy only after all operations succeed
                queue_results.append(file_result.copy())  # Append copy to avoid reference issues
                
                # Small delay to show completion status
                time.sleep(0.5)
            
            except Exception as e:
                # Catch any unexpected exceptions
                if file_result.get("status") != "success":
                    self._log(f"Unexpected error: {e}", is_error=True)
                    file_result["error"] = f"Unexpected error: {str(e)}"
                    queue_results.append(file_result.copy())  # Append copy to avoid reference issues
                    self.root.after(0, lambda idx=idx, total=len(files), fp=fp: self._set_status(f"Failed {idx}/{total}: {os.path.basename(fp)} - error"))
                else:
                    # File was successfully rendered and appended, but exception occurred in post-processing
                    # Don't add duplicate entry - the success entry is already in queue_results
                    # Just log the error but don't create a new entry
                    self.root.after(0, lambda idx=idx, total=len(files), fp=fp: self._set_status(f"Completed {idx}/{total}: {os.path.basename(fp)} (post-processing warning)"))
                
                self.jobs_done = idx
                if self.jobs_total > 0:
                    queue_percent = (self.jobs_done / self.jobs_total) * 100.0
                    self.root.after(0, lambda p=queue_percent: self._update_overall(p))
                continue

        # Log summary of files that had encoding skipped (upload only)
        if skipped_encoding_files:
            self._log(f"Encoding skipped for {len(skipped_encoding_files)} file(s) (already had valid HLS output):")
            for name in skipped_encoding_files:
                self._log(f"  • {name}")

        # Wait for background uploader to drain (pipeline: all encodes done, uploads may still run)
        if self.s3_enabled.get() and self._uploader_thread is not None:
            self._log("All encoding complete. Waiting for uploads to finish...")
            self.root.after(0, lambda: self._set_status("Waiting for uploads to finish..."))
            self.upload_queue.put(None)
            self._uploader_thread.join()
            self._uploader_thread = None
            self._log("All uploads finished.")
            self.root.after(0, lambda: self.s3_cancel_btn.config(state="disabled"))
            self.root.after(0, lambda: self._update_upload_progress(0, 0, ""))

        # After loop completes, call finish method
        self.root.after(0, lambda results=queue_results: self._finish_queue_complete(results))

# ----------------------------
# Main
# ----------------------------
def main():
    root = tk.Tk()
    RetroHlsApp(root)
    root.mainloop()

if __name__ == "__main__":
    main()
