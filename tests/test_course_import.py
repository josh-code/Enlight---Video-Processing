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
    assert (str(src), moved_dst) in result["moved"]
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


def test_plan_marks_dup_in_batch(tmp_path):
    dest = tmp_path / "root"; dest.mkdir()
    # Same language/course/filename reached via two different subfolders -> same dst.
    base = tmp_path / "src" / "Greek" / "C-Values and Spiritual Disciplines-S2"
    (base / "Part1").mkdir(parents=True)
    (base / "Part2").mkdir(parents=True)
    (base / "Part1" / "DFS2S1-A.mp4").write_text("a")
    (base / "Part2" / "DFS2S1-A.mp4").write_text("b")
    plan = plan_import(str(tmp_path / "src"), str(dest))
    statuses = sorted(it.status for it in plan)
    assert statuses == ["move", "skip"]
    skip = [it for it in plan if it.status == "skip"][0]
    assert skip.reason == "dup-in-batch"


def test_plan_marks_unexpected_layout(tmp_path):
    dest = tmp_path / "root"; dest.mkdir()
    # Video loose in the source root (1 part: file) -> no language folder at all.
    src = tmp_path / "src"; src.mkdir()
    (src / "DFS2S1-A.mp4").write_text("v")
    plan = plan_import(str(src), str(dest))
    assert len(plan) == 1
    assert plan[0].status == "skip"
    assert plan[0].reason == "unexpected-layout"


def test_plan_loose_video_in_language_uses_filename_prefix(tmp_path):
    # NEW layout: video directly in the language folder, no course subfolder.
    # Course is resolved from the filename prefix (DFS2 -> C/CID_C).
    dest = tmp_path / "root"; dest.mkdir()
    d = tmp_path / "src" / "Greek"
    d.mkdir(parents=True)
    (d / "DFS2S1-A.mp4").write_text("v")
    plan = plan_import(str(tmp_path / "src"), str(dest))
    assert len(plan) == 1
    assert plan[0].status == "move"
    assert plan[0].dst == os.path.join(str(dest), CID_C, "el", "DFS2S1-A.mp4")


def test_plan_loose_video_unknown_prefix_skips(tmp_path):
    # Loose video whose filename prefix is not a known course -> unknown-course.
    dest = tmp_path / "root"; dest.mkdir()
    d = tmp_path / "src" / "Greek"
    d.mkdir(parents=True)
    (d / "random_clip.mp4").write_text("v")
    plan = plan_import(str(tmp_path / "src"), str(dest))
    assert len(plan) == 1
    assert plan[0].status == "skip"
    assert plan[0].reason == "unknown-course"
