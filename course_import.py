"""Move downloaded course videos into the Auto/Folder upload structure.

Source layouts (both supported):
  structured:  <source>/<LanguageName>/<CourseName>/[<subfolder>/]*.video
  loose:       <source>/<LanguageName>/*.video        (no course folder)
Target layout:  <dest_root>/<courseId>/<langCode>/<video>   (flat)

Pure stdlib (no GUI / optional deps), mirroring auto_scanner.py. Language names
map to ISO codes. The courseId comes from the course folder name when present,
otherwise from the video filename prefix (CPT/DFS1..DFS5) — so a video dropped
directly in a language folder is still routed to the right course by its name.
Unknown language/course are skipped, never guessed.
"""
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

from auto_scanner import VIDEO_EXTENSIONS

# Normalized English language name -> ISO code (covers transcription_config.json
# languages plus common variants/misspellings).
LANG_NAME_TO_CODE: Dict[str, str] = {
    "dutch": "nl", "english": "en", "french": "fr", "german": "de",
    "hindi": "hi", "marathi": "mr", "polish": "pl", "portuguese": "pt",
    "spanish": "es", "ukrainian": "uk", "vietnamese": "vi", "urdu": "ur",
    "afrikaans": "af", "zulu": "zu", "swahili": "sw",
    "swati": "ss", "swazi": "ss", "siswati": "ss",
    "amharic": "am", "arabic": "ar", "estonian": "et", "gujarati": "gu",
    "indonesian": "id", "khmer": "km", "korean": "ko", "latvian": "lv",
    "russian": "ru", "sinhala": "si", "sinhalese": "si",
    "chinese": "zh", "mandarin": "zh", "japanese": "ja", "kannada": "kn",
    "danish": "da", "tagalog": "tl", "filipino": "tl",
    "lithuanian": "lt", "turkish": "tr", "telugu": "te", "tamil": "ta",
    "thai": "th",
    "persian": "fa", "farsi": "fa", "nepali": "ne", "malayalam": "ml",
    "malay": "ms", "lao": "lo", "javanese": "jv", "greek": "el",
    "georgian": "ka", "kazakh": "kk",
    "slovenian": "sl", "slovene": "sl", "slovinian": "sl",
    "galician": "gl", "azerbaijani": "az",
}

# Normalized course folder name -> courseId (evidence-derived).
COURSE_NAME_TO_ID: Dict[str, str] = {
    "a-church planting": "69999fdfe8021e540b7ad59b",
    "b-fundamental teachings of christ-s1": "699d44a90692dfb70e5c7ec5",
    "c-values and spiritual disciplines-s2": "69958efb8cd6c24194741719",
    "d-developing gifts and skills-s3": "6996bc94e8021e540b7ad21b",
    "e-fruitfullness-s4": "699c35db0692dfb70e5c7d4e",
    "f-multiplication-s5": "699d28a50692dfb70e5c7e65",
}

# Video filename prefix -> courseId (fallback when the folder name is unknown).
# Order matters: check "dfs1".."dfs5" before the bare family, and longest first.
COURSE_PREFIX_TO_ID = [
    ("dfs1", "699d44a90692dfb70e5c7ec5"),
    ("dfs2", "69958efb8cd6c24194741719"),
    ("dfs3", "6996bc94e8021e540b7ad21b"),
    ("dfs4", "699c35db0692dfb70e5c7d4e"),
    ("dfs5", "699d28a50692dfb70e5c7e65"),
    ("cpt", "69999fdfe8021e540b7ad59b"),
]


@dataclass
class ImportItem:
    src: str
    dst: str
    status: str   # "move" | "skip"
    reason: str


def normalize_name(name: str) -> str:
    """Lowercase, drop any (...) parenthetical, collapse/trim whitespace."""
    s = re.sub(r"\(.*?\)", " ", name or "")
    s = re.sub(r"\s+", " ", s)
    return s.strip().lower()


def resolve_language(language_folder: str) -> Optional[str]:
    return LANG_NAME_TO_CODE.get(normalize_name(language_folder))


def resolve_course(course_folder: str, filename: str) -> Optional[str]:
    cid = COURSE_NAME_TO_ID.get(normalize_name(course_folder))
    if cid:
        return cid
    fn = (filename or "").strip().lower()
    for prefix, cid in COURSE_PREFIX_TO_ID:
        if fn.startswith(prefix):
            return cid
    return None


def plan_import(source_root: str, dest_root: str) -> List[ImportItem]:
    """Build a move plan from <source>/<lang>/<course>/**.video (no disk writes)."""
    src_path = Path(source_root)
    plan: List[ImportItem] = []
    if not src_path.is_dir():
        return plan
    planned_dst = {}  # normcase(dst) -> src, to catch dup-in-batch
    for p in sorted(src_path.rglob("*"), key=lambda x: str(x)):
        if not p.is_file() or p.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        rel = p.relative_to(src_path)
        if len(rel.parts) < 2:
            # No language folder (video loose in the source root) -> can't place it.
            plan.append(ImportItem(str(p), "", "skip", "unexpected-layout"))
            continue
        language_folder = rel.parts[0]
        # Two supported layouts:
        #   <lang>/<course>/[subfolder/]file  -> course from the folder name (prefix fallback)
        #   <lang>/file                        -> loose video, course from the filename prefix only
        course_folder = rel.parts[1] if len(rel.parts) >= 3 else ""
        lang = resolve_language(language_folder)
        if not lang:
            plan.append(ImportItem(str(p), "", "skip", "unknown-language"))
            continue
        cid = resolve_course(course_folder, p.name)
        if not cid:
            plan.append(ImportItem(str(p), "", "skip", "unknown-course"))
            continue
        dst = os.path.join(dest_root, cid, lang, p.name)
        key = os.path.normcase(os.path.abspath(dst))
        if os.path.exists(dst):
            plan.append(ImportItem(str(p), dst, "skip", "dest-exists"))
        elif key in planned_dst:
            plan.append(ImportItem(str(p), dst, "skip", "dup-in-batch"))
        else:
            planned_dst[key] = str(p)
            plan.append(ImportItem(str(p), dst, "move", ""))
    return plan


def apply_import(plan: List[ImportItem]) -> Dict:
    """Execute a move plan. Returns moved/skipped/errors; per-file OSError captured."""
    moved: List[tuple] = []
    skipped: List[tuple] = []
    errors: List[tuple] = []
    for it in plan:
        if it.status != "move":
            skipped.append((it.src, it.reason))
            continue
        try:
            os.makedirs(os.path.dirname(it.dst), exist_ok=True)
            shutil.move(it.src, it.dst)
            moved.append((it.src, it.dst))
        except OSError as e:
            errors.append((it.src, str(e)))
    return {"moved": moved, "skipped": skipped, "errors": errors}
