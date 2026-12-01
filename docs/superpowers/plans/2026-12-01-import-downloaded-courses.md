# Import Downloaded Courses Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One-click move of downloaded course videos from `<source>/<LanguageName>/<CourseName>/*.video` into the Auto/Folder structure `<auto_root>/<courseId>/<langCode>/<video>`.

**Architecture:** A new pure/IO module `course_import.py` (mappings + resolvers + `plan_import`/`apply_import`, no tkinter, mirrors `auto_scanner.py`) does the work; the Auto/Folder tab in `hls_converter.py` adds an "Import Downloaded Courses" section wired to it, with the source folder persisted in `s3_config.json`.

**Tech Stack:** Python 3 stdlib (`os`, `shutil`, `re`, `dataclasses`), tkinter, pytest.

## Global Constraints

- `course_import.py` MUST be pure stdlib (no tkinter / S3 / `hls_converter` import); reuse `VIDEO_EXTENSIONS` from `auto_scanner`.
- Destination is always `<dest_root>/<courseId>/<langCode>/<filename>` (flat — flatten any source subfolders into the language dir).
- Operation is MOVE; NEVER overwrite — if the destination file exists, skip it (`dest-exists`).
- Unknown language or unknown course → skip that item with a reason; never guess a courseId/langCode.
- Course IDs are fixed (evidence-derived), map exactly:
  - A-Church Planting / CPT → `69999fdfe8021e540b7ad59b`
  - B-Fundamental Teachings of Christ-S1 / DFS1 → `699d44a90692dfb70e5c7ec5`
  - C-Values and Spiritual Disciplines-S2 / DFS2 → `69958efb8cd6c24194741719`
  - D-Developing Gifts and Skills-S3 / DFS3 → `6996bc94e8021e540b7ad21b`
  - E-Fruitfullness-S4 / DFS4 → `699c35db0692dfb70e5c7d4e`
  - F-Multiplication-S5 / DFS5 → `699d28a50692dfb70e5c7e65`
- Run tests with: `C:/Users/BLUEH/Documents/Enlight---Video-Processing/.venv/Scripts/python.exe -m pytest ...` (conftest adds repo root to path).

---

## File Structure

- **Create** `course_import.py` — mappings, `normalize_name`, `resolve_language`, `resolve_course`, `plan_import`, `apply_import`, `ImportItem`.
- **Create** `tests/test_course_import.py`.
- **Modify** `hls_converter.py` — import the module; add `self.import_source` state + persistence; add the Import section to `_build_auto_tab`; add `on_import_choose_source` / `on_import_run` / `_refresh_import_count`.

---

### Task 1: `course_import.py` — mappings, planner, executor

**Files:**
- Create: `course_import.py`
- Test: `tests/test_course_import.py`

**Interfaces:**
- Consumes: `VIDEO_EXTENSIONS` from `auto_scanner`.
- Produces:
  - `normalize_name(name: str) -> str`
  - `resolve_language(language_folder: str) -> str | None`
  - `resolve_course(course_folder: str, filename: str) -> str | None`
  - `ImportItem` dataclass: `src: str, dst: str, status: str, reason: str`
  - `plan_import(source_root: str, dest_root: str) -> list[ImportItem]`
  - `apply_import(plan: list[ImportItem]) -> dict` → `{"moved": [(src,dst)], "skipped": [(src,reason)], "errors": [(src,msg)]}`

- [ ] **Step 1: Write the failing tests**

Create `tests/test_course_import.py`:

```python
import os

from course_import import (
    normalize_name,
    resolve_language,
    resolve_course,
    plan_import,
    apply_import,
)

CID_C = "69958efb8cd6c24194741719"   # C-Values / DFS2
CID_A = "69999fdfe8021e540b7ad59b"   # A-Church Planting / CPT


def test_normalize_strips_parenthetical_and_lowercases():
    assert normalize_name("Georgian (Georgia)") == "georgian"
    assert normalize_name("  Slovinian ( Slovinia) ") == "slovinian"


def test_resolve_language_known_and_variants():
    assert resolve_language("Azerbaijani") == "az"
    assert resolve_language("Georgian (Georgia)") == "ka"
    assert resolve_language("Slovinian ( Slovinia)") == "sl"  # misspelling alias
    assert resolve_language("Persian") == "fa"


def test_resolve_language_unknown():
    assert resolve_language("Klingon") is None


def test_resolve_course_by_folder_name():
    assert resolve_course("C-Values and Spiritual Disciplines-S2", "anything.mp4") == CID_C


def test_resolve_course_by_filename_prefix_fallback():
    # Unknown folder name, but filename prefix identifies the course.
    assert resolve_course("Some Random Folder", "DFS2S1-A - Week 1.mp4") == CID_C
    assert resolve_course("x", "CPT01_Introduction.mp4") == CID_A


def test_resolve_course_unknown():
    assert resolve_course("Mystery", "random_video.mp4") is None


def _tree(tmp_path, lang, course, filename, text="v"):
    d = tmp_path / lang / course
    d.mkdir(parents=True, exist_ok=True)
    f = d / filename
    f.write_text(text)
    return f


def test_plan_builds_flat_destination(tmp_path):
    dest = tmp_path / "root"; dest.mkdir()
    _tree(tmp_path / "src", "Azerbaijani", "C-Values and Spiritual Disciplines-S2", "DFS2S1-A.mp4")
    plan = plan_import(str(tmp_path / "src"), str(dest))
    assert len(plan) == 1
    it = plan[0]
    assert it.status == "move"
    assert it.dst == os.path.join(str(dest), CID_C, "az", "DFS2S1-A.mp4")


def test_plan_flattens_nested_subfolder(tmp_path):
    dest = tmp_path / "root"; dest.mkdir()
    sub = tmp_path / "src" / "Greek" / "B-Fundamental Teachings of Christ-S1" / "Step 1 - Intro"
    sub.mkdir(parents=True)
    (sub / "DFS1S1 - Intro.mp4").write_text("v")
    plan = plan_import(str(tmp_path / "src"), str(dest))
    assert len(plan) == 1
    assert plan[0].status == "move"
    assert plan[0].dst.endswith(os.path.join("el", "DFS1S1 - Intro.mp4"))


def test_plan_marks_unknown_language(tmp_path):
    dest = tmp_path / "root"; dest.mkdir()
    _tree(tmp_path / "src", "Klingon", "C-Values and Spiritual Disciplines-S2", "DFS2S1.mp4")
    plan = plan_import(str(tmp_path / "src"), str(dest))
    assert plan[0].status == "skip"
    assert plan[0].reason == "unknown-language"


def test_plan_marks_unknown_course(tmp_path):
    dest = tmp_path / "root"; dest.mkdir()
    _tree(tmp_path / "src", "Greek", "Mystery Course", "random.mp4")
    plan = plan_import(str(tmp_path / "src"), str(dest))
    assert plan[0].status == "skip"
    assert plan[0].reason == "unknown-course"


def test_plan_marks_dest_exists(tmp_path):
    dest = tmp_path / "root"; dest.mkdir()
    # Pre-create the destination file.
    existing = dest / CID_C / "az"
    existing.mkdir(parents=True)
    (existing / "DFS2S1-A.mp4").write_text("already")
    _tree(tmp_path / "src", "Azerbaijani", "C-Values and Spiritual Disciplines-S2", "DFS2S1-A.mp4")
    plan = plan_import(str(tmp_path / "src"), str(dest))
    assert plan[0].status == "skip"
    assert plan[0].reason == "dest-exists"


def test_plan_ignores_non_video(tmp_path):
    dest = tmp_path / "root"; dest.mkdir()
    _tree(tmp_path / "src", "Greek", "C-Values and Spiritual Disciplines-S2", "notes.txt")
    plan = plan_import(str(tmp_path / "src"), str(dest))
    assert plan == []


def test_apply_moves_and_creates_dirs(tmp_path):
    dest = tmp_path / "root"; dest.mkdir()
    src = _tree(tmp_path / "src", "Azerbaijani", "C-Values and Spiritual Disciplines-S2", "DFS2S1-A.mp4", text="data")
    plan = plan_import(str(tmp_path / "src"), str(dest))
    result = apply_import(plan)
    moved_dst = os.path.join(str(dest), CID_C, "az", "DFS2S1-A.mp4")
    assert (os.path.normcase(str(src)), os.path.normcase(moved_dst)) or result["moved"]
    assert os.path.isfile(moved_dst)
    assert open(moved_dst).read() == "data"
    assert not src.exists()
    assert len(result["moved"]) == 1 and result["errors"] == []


def test_apply_skips_non_move_items(tmp_path):
    dest = tmp_path / "root"; dest.mkdir()
    _tree(tmp_path / "src", "Klingon", "C-Values and Spiritual Disciplines-S2", "DFS2S1.mp4")
    plan = plan_import(str(tmp_path / "src"), str(dest))
    result = apply_import(plan)
    assert result["moved"] == []
    assert len(result["skipped"]) == 1
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `C:/Users/BLUEH/Documents/Enlight---Video-Processing/.venv/Scripts/python.exe -m pytest tests/test_course_import.py -q`
Expected: FAIL (`ModuleNotFoundError: No module named 'course_import'`).

- [ ] **Step 3: Write the implementation**

Create `course_import.py`:

```python
"""Move downloaded course videos into the Auto/Folder upload structure.

Source layout:  <source>/<LanguageName>/<CourseName>/[<subfolder>/]*.video
Target layout:  <dest_root>/<courseId>/<langCode>/<video>   (flat)

Pure stdlib (no GUI / optional deps), mirroring auto_scanner.py. Language names
map to ISO codes; course folders (or the video filename prefix) map to fixed
courseIds. Unknown language/course are skipped, never guessed.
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
        if len(rel.parts) < 3:
            # Need at least <lang>/<course>/file; shallower is unstructured.
            plan.append(ImportItem(str(p), "", "skip", "unexpected-layout"))
            continue
        language_folder = rel.parts[0]
        course_folder = rel.parts[1]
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
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `C:/Users/BLUEH/Documents/Enlight---Video-Processing/.venv/Scripts/python.exe -m pytest tests/test_course_import.py -q`
Expected: PASS (all tests).

- [ ] **Step 5: Run the full suite (no regressions)**

Run: `C:/Users/BLUEH/Documents/Enlight---Video-Processing/.venv/Scripts/python.exe -m pytest -q`
Expected: all PASS.

- [ ] **Step 6: Commit**

```bash
git add course_import.py tests/test_course_import.py
git commit -m "feat: add course_import (map + plan + apply downloaded-course moves)"
```

---

### Task 2: Wire the Import section into the Auto/Folder tab

**Files:**
- Modify: `hls_converter.py` (import near line 38; `__init__` state near the Auto/Folder block; `_build_auto_tab` ~line 1118 after the Create-Folder-Structure row; `_load_s3_config` ~1785 and `_save_s3_config` ~1797; new handler methods after `on_auto_build_structure` ~line 1148)

**Interfaces:**
- Consumes: `plan_import`, `apply_import` from `course_import`; existing `self.auto_root`, `self._log`, `self.is_running`, `self.auto_is_running`, `self._save_s3_config`, retro theme constants, `filedialog`, `messagebox`, `os`.
- Produces: `self.import_source` state (persisted); `on_import_choose_source`, `on_import_run`, `_refresh_import_count`; an Import section in the Auto tab.

- [ ] **Step 1: Add the import**

In `hls_converter.py`, find:

```python
from failed_retry import find_failed_videos, restore_failed_video
```

Add immediately after it:

```python
from course_import import plan_import as plan_course_import, apply_import as apply_course_import
```

- [ ] **Step 2: Add state in `__init__`**

Find the "Auto / Folder mode" state block (contains `self.auto_root = ""`). Immediately after `self.auto_root = ""` add:

```python
        self.import_source = r"C:\Users\BLUEH\Downloads\LanguagesToUpload"
```

- [ ] **Step 3: Persist `import_source` in s3_config**

In `_load_s3_config`, after the `auto_root` block:

```python
            if data.get("auto_root") is not None:
                self.auto_root = data["auto_root"]
```

add:

```python
            if data.get("import_source") is not None:
                self.import_source = data["import_source"]
```

In `_save_s3_config`, add `"import_source"` to the saved dict:

```python
            data = {
                "last_course_id": self.s3_course_id.get(),
                "language": self._get_s3_language_code(),
                "delete_local_after_upload": self.s3_delete_local.get(),
                "auto_root": getattr(self, "auto_root", ""),
                "import_source": getattr(self, "import_source", ""),
            }
```

- [ ] **Step 4: Add the Import section to `_build_auto_tab`**

In `_build_auto_tab`, find the Create-Folder-Structure row block (the `srow` frame ending with its `tk.Label(... "(makes <courseId>/<langCode> folders ...")`). Immediately AFTER that block (before the `erow` encoder row) insert:

```python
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
        tk.Label(parent, text="(moves <source>/<Language>/<Course>/video into <root>/<courseId>/<langCode>/)", fg=RETRO_MUTED, bg=RETRO_PANEL, font=FONT_SMALL, wraplength=420, justify="left").pack(anchor="w", padx=10)
```

- [ ] **Step 5: Add the handler methods**

In `hls_converter.py`, add these methods to `RetroHlsApp` immediately after `on_auto_build_structure` ends (before `_set_auto_status`). Use 4-space indentation:

```python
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
```

- [ ] **Step 6: Smoke-test import + full suite**

Run: `C:/Users/BLUEH/Documents/Enlight---Video-Processing/.venv/Scripts/python.exe -c "import course_import, hls_converter; print('import ok')"`
Expected: `import ok`

Run: `C:/Users/BLUEH/Documents/Enlight---Video-Processing/.venv/Scripts/python.exe -m pytest -q`
Expected: all PASS.

- [ ] **Step 7: Commit**

```bash
git add hls_converter.py
git commit -m "feat: add Import Downloaded Courses section to Auto/Folder tab"
```

---

## Self-Review

**Spec coverage:**
- Move `<source>/<lang>/<course>/video` → `<root>/<courseId>/<langCode>/video` → Task 1 `plan_import`/`apply_import`. ✓
- Language name→code with normalization/variants → Task 1 `LANG_NAME_TO_CODE` + `normalize_name` + `resolve_language`. ✓
- Course folder/filename-prefix → courseId (evidence-derived) → Task 1 `COURSE_NAME_TO_ID`/`COURSE_PREFIX_TO_ID` + `resolve_course`. ✓
- Flatten nested subfolders → Task 1 `plan_import` uses `rel.parts[0]`/`[1]` + `p.name`, test `test_plan_flattens_nested_subfolder`. ✓
- MOVE, never overwrite (dest-exists skip), dup-in-batch, unknown skip → Task 1 `plan_import` statuses + `apply_import`. ✓
- Destination = auto_root; source persisted; busy guard; count-based confirm; skip-reason logging → Task 2 handlers + persistence. ✓
- Default source path, user-settable → Task 2 state + `on_import_choose_source`. ✓

**Placeholder scan:** No TBD/TODO; all steps have concrete code/commands. ✓

**Type consistency:** `ImportItem(src,dst,status,reason)`, `plan_import(source_root,dest_root)->list[ImportItem]`, `apply_import(plan)->{moved,skipped,errors}`, `resolve_language`/`resolve_course`/`normalize_name` used identically across Task 1 tests, impl, and Task 2 GUI (imported as `plan_course_import`/`apply_course_import`). ✓

> Note: `plan_import` skips items shallower than `<lang>/<course>/file` with reason `unexpected-layout`; the GUI groups all skip reasons generically, so this needs no special UI handling.
