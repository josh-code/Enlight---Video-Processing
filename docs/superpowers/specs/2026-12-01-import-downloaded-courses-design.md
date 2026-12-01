# Import Downloaded Courses — Design

**Date:** 2026-12-01
**Branch:** feature/auto-folder-batch-processing

## Goal

Automate moving downloaded course videos into the Auto/Folder upload structure.
Today the user manually moves videos from a downloads folder laid out as
`<source>/<LanguageName>/<CourseName>/<video>` into
`<auto_root>/<courseId>/<langCode>/<video>`. This feature does that in one click.

## Source vs target layout

- **Source** (default `C:\Users\BLUEH\Downloads\LanguagesToUpload`, user-settable):
  `<source>/<LanguageName>/<CourseName>/[<subfolder>/]*.{mp4,mov,mkv}`
  - `<LanguageName>` is an English display name, sometimes with a parenthetical
    or misspelling (e.g. `Georgian (Georgia)`, `Slovinian ( Slovinia)`).
  - `<CourseName>` is a prefixed folder (e.g. `A-Church Planting`,
    `C-Values and Spiritual Disciplines-S2`).
  - Videos may be nested one level deeper (e.g. `.../B-.../Step 1 - Intro/x.mp4`).
- **Target**: `<auto_root>/<courseId>/<langCode>/<video>` (flat — the Auto scanner
  requires exactly `courseId/lang/file`). Importing flattens any subfolders into
  the language dir (which also avoids the known depth>3 scan-invalid problem).

## Decisions (self-made; user delegated)

- **Destination** = the Auto/Folder root (`self.auto_root`). Import is blocked if
  the root isn't set or a render/auto run is active.
- **Source folder** is user-chosen, defaults to the given path, persisted in
  `s3_config.json` as `import_source` (same pattern as `auto_root`).
- **File operation** = MOVE (matches the manual workflow and keeps the pipeline
  clean; Auto deletes sources on upload, so leaving copies behind would clutter).
  Never overwrite: if the destination file already exists, skip it and report.
- **Language resolution** = normalize the language folder name (lowercase, strip
  parentheticals and extra whitespace) and look it up in a comprehensive
  name→ISO-code map (covering every language in `transcription_config.json` plus
  common variants/misspellings). Unknown language → skip that folder, report.
- **Course resolution** = resolve `courseId` with two layers: first the normalized
  course-folder name via `COURSE_NAME_TO_ID`; if unrecognized, fall back to the
  video **filename prefix** (`CPT`/`DFS1`..`DFS5`) via `COURSE_PREFIX_TO_ID`.
  Unknown course → skip that file, report. Both maps are evidence-derived:

  | Folder | Prefix | courseId |
  |---|---|---|
  | A-Church Planting | CPT | 69999fdfe8021e540b7ad59b |
  | B-Fundamental Teachings of Christ-S1 | DFS1 | 699d44a90692dfb70e5c7ec5 |
  | C-Values and Spiritual Disciplines-S2 | DFS2 | 69958efb8cd6c24194741719 |
  | D-Developing Gifts and Skills-S3 | DFS3 | 6996bc94e8021e540b7ad21b |
  | E-Fruitfullness-S4 | DFS4 | 699c35db0692dfb70e5c7d4e |
  | F-Multiplication-S5 | DFS5 | 699d28a50692dfb70e5c7e65 |

- **Safety / reporting**: a plan is computed first; the user gets a count-based
  confirm ("Move N videos into the structure? M skipped: unknown language/course
  or already present"); unresolved items are never guessed into a wrong place.

## Architecture

### New module `course_import.py` (pure/IO, no tkinter — mirrors auto_scanner)

Constants:
- `LANG_NAME_TO_CODE: dict[str, str]` — normalized English language name → ISO code.
- `COURSE_NAME_TO_ID: dict[str, str]` — normalized course folder name → courseId.
- `COURSE_PREFIX_TO_ID: dict[str, str]` — filename prefix (`cpt`,`dfs1`..`dfs5`) → courseId.
- Reuse `VIDEO_EXTENSIONS` from `auto_scanner`.

Functions:
```
normalize_name(name: str) -> str
```
Lowercase, drop any `(...)` parenthetical, collapse/trim whitespace.

```
resolve_language(language_folder: str) -> str | None
```
`LANG_NAME_TO_CODE.get(normalize_name(language_folder))`.

```
resolve_course(course_folder: str, filename: str) -> str | None
```
`COURSE_NAME_TO_ID.get(normalize_name(course_folder))` else match a
`COURSE_PREFIX_TO_ID` key as a prefix of the normalized filename; else None.

```
plan_import(source_root: str, dest_root: str) -> list[ImportItem]
```
Walk `<source>/<lang>/<course>/**.{video}`. For each video build an `ImportItem`
with `src`, `dst` (`<dest_root>/<courseId>/<langCode>/<filename>`), `status`
(`move` | `skip`) and `reason`. `skip` reasons: `unknown-language`,
`unknown-course`, `dest-exists`, `dup-in-batch` (two sources map to same dst).
Pure computation — no disk writes. Requires `dest_root` be an existing dir.

```
apply_import(plan: list[ImportItem]) -> dict
```
For each `status == "move"` item: `os.makedirs(dirname, exist_ok=True)` then
`shutil.move`. Returns `{"moved": [...], "skipped": [...], "errors": [...]}`;
per-file `OSError` captured without aborting the batch.

### GUI (`hls_converter.py`) — in the Auto/Folder tab

- New "IMPORT DOWNLOADED COURSES" section under the existing structure controls:
  - "Choose Source Folder" button + path label (default the given path).
  - "Import to Structure" button.
  - A count label and status line.
- State: `self.import_source` (str), persisted via `_load_s3_config`/`_save_s3_config`
  (add `import_source` to the saved dict and the loader).
- `on_import_choose_source` — pick folder, store, persist, refresh count.
- `on_import_run`:
  - Busy guard (`is_running`/`auto_is_running`) and require `auto_root` set+exists
    and `import_source` set+exists (else warning dialogs).
  - `plan = plan_import(self.import_source, self.auto_root)`.
  - Partition move vs skip; if nothing to move → info dialog and stop.
  - Count-based `askyesno` confirm (moves + skip breakdown).
  - `apply_import`, then `self._log` a summary + per-error lines, refresh count,
    result dialog. Also log skip reasons grouped (unknown-language/course counts)
    so misnamed folders are visible.

## Error handling

- Missing/invalid source or dest, or both affixes empty-equivalent → warning, no-op.
- Unknown language/course, dest-exists, dup-in-batch → skipped, never moved.
- Per-file `OSError` during move → captured in `errors`, batch continues.
- Running during a render/auto job → "Busy" dialog, no-op.

## Out of scope (YAGNI)

- Copy mode / undo (move + skip-on-exists is the workflow; re-import is idempotent
  because moved files leave the source).
- Auto-creating backend courses or editing `course_ids.py`.
- A fully dynamic language-map editor UI ("can be set dynamically later") — the
  map lives in `course_import.py` and is trivially extendable now; a UI can come later.
- Fixing nested-subfolder scanning in Auto mode (separate concern; import flattens).

## Testing

`tests/test_course_import.py` (use `tmp_path`):
- `normalize_name`: lowercasing, parenthetical/whitespace stripping.
- `resolve_language`: known names incl. a parenthetical/misspelled variant; unknown → None.
- `resolve_course`: by folder name; by filename prefix fallback; unknown → None.
- `plan_import`: builds correct dst for a known lang+course; flattens a nested
  subfolder; marks `unknown-language` / `unknown-course`; marks `dest-exists`;
  marks `dup-in-batch`; ignores non-video files.
- `apply_import`: moves a planned file and creates dirs; skips non-move items;
  leaves a dest-exists file untouched; captures `OSError` without aborting.

GUI wiring: import smoke test + full suite; no automated GUI test.
