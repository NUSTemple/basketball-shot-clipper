"""The session catalog: one SQLite file with every session's videos, clips,
AI scores, shooters, reels and labels, each with its NAS path."""
import json
import shutil

import pytest

from shot_clipper import catalog

VIDEO = "DJI_20261121180550_0018_D"


@pytest.fixture
def session(tmp_path):
    root = tmp_path / "20261121 Basketball Video"
    (root / "DJI_001").mkdir(parents=True)
    (root / "DJI_001" / f"{VIDEO}.MP4").write_bytes(b"raw" * 10)
    clips = root / "clips" / VIDEO
    (clips / "_player_crops").mkdir(parents=True)
    for i in (1, 2):
        (clips / f"shot_00{i}.mp4").write_bytes(b"c" * i)
    (clips / "_player_crops" / "shot_001.jpg").write_bytes(b"j")
    (clips / "._shot_001.mp4").write_bytes(b"mac junk")
    (clips / "_prelabel_scores.json").write_text(json.dumps({"shot_001.mp4": 0.93, "shot_002.mp4": 0.12}))
    (clips / "_players.json").write_text(json.dumps({"clips": {"shot_001.mp4": {
        "emb": [0.5, 0.25], "t": 3.9, "box": [1, 2, 3, 4], "how": "scorer+ball", "group": "20261121-10",
        "suggested": "Allen", "confidence": 0.4}}}))
    (root / "ai_stars.csv").write_text(
        "rank,clip,ai_stars,ai_score,make_score,make_sec,vlm_highlight,description\n"
        f"1,{VIDEO}/shot_001.mp4,5,0.97,0.93,4.1,7,nice\n")
    (root / "vlm.jsonl").write_text(json.dumps({"clip": f"{VIDEO}/shot_001.mp4", "vlm": {"shot_type": "layup"}}) + "\n")
    (root / "summary.json").write_text(json.dumps({"videos": {VIDEO: {"n_clips": 2, "skipped": None}}}))
    (root / "reels").mkdir()
    (root / "reels" / "top_plays.mp4").write_bytes(b"reel")
    (root / "reels" / "top_plays.props.json").write_text(json.dumps({"clips": [
        {"file": f"reels/{VIDEO}/shot_001.mp4", "effect": "freeze"}]}))
    return root


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("SHOT_CLIPPER_DB", str(tmp_path / "cat" / "catalog.db"))
    c = catalog.connect()
    yield c
    c.close()


def test_import_session_records_everything_with_nas_paths(conn, session):
    counts = catalog.import_session(conn, session, use_probe=False)
    assert counts == {"videos": 1, "clips": 2, "shooters": 1, "reels": 1}  # macOS ._ files ignored
    video = conn.execute("SELECT * FROM videos").fetchone()
    assert video["nas_path"] == f"20261121 Basketball Video/DJI_001/{VIDEO}.MP4"
    assert video["started_at"] == "2026-11-21T18:05:50" and video["size_bytes"] == 30
    clip = conn.execute("SELECT * FROM clips WHERE name = 'shot_001.mp4'").fetchone()
    assert clip["nas_path"] == f"20261121 Basketball Video/clips/{VIDEO}/shot_001.mp4"
    assert (clip["make_score"], clip["ai_rank"], clip["ai_stars"], clip["make_sec"]) == (0.93, 1, 5, 4.1)
    assert json.loads(clip["vlm"]) == {"shot_type": "layup"}
    shooter = conn.execute("SELECT * FROM shooters").fetchone()
    assert (shooter["grp"], shooter["suggested"]) == ("20261121-10", "Allen")
    assert shooter["crop_path"].endswith("_player_crops/shot_001.jpg") and len(shooter["emb"]) == 8
    reel = conn.execute("SELECT * FROM reel_clips").fetchone()
    assert (reel["clip_key"], reel["effect"]) == (f"{VIDEO}/shot_001.mp4", "freeze")
    # re-running updates, never duplicates
    catalog.import_session(conn, session, use_probe=False)
    assert conn.execute("SELECT COUNT(*) FROM clips").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM reel_clips").fetchone()[0] == 1


def test_results_in_another_folder_still_get_session_nas_paths(conn, session):
    out = session / "auto_highlights"
    shutil.move(str(session / "clips"), str(out / "clips"))
    catalog.import_session(conn, session, out, use_probe=False)
    path = conn.execute("SELECT nas_path FROM clips WHERE name = 'shot_001.mp4'").fetchone()[0]
    assert path == f"20261121 Basketball Video/auto_highlights/clips/{VIDEO}/shot_001.mp4"


def test_labels_keep_their_history_and_current_shows_the_newest(conn):
    key = f"{VIDEO}/shot_001.mp4"
    first = {key: {"label": "goal", "stars": 3, "labeled_at": "2026-11-22T10:00:00"}}
    assert catalog.import_labels(conn, first) == 1
    assert catalog.import_labels(conn, first) == 0  # same label again: nothing new
    changed = {f"someone_gmail.com/{key}": {"label": "goal", "stars": 4, "scorer": "Allen", "assist": ["Eddie"],
                                            "labeled_at": "2026-11-22T10:00:00", "rated_at": "2026-11-22T11:00:00"},
               key: {"label": "no_goal", "stars": None, "labeled_at": "2026-11-22T12:00:00"}}
    assert catalog.import_labels(conn, changed) == 2
    rows = {r["account"]: dict(r) for r in conn.execute("SELECT * FROM current_labels")}
    assert rows["local"]["label"] == "no_goal"
    assert rows["someone_gmail.com"]["scorer"] == "Allen" and json.loads(rows["someone_gmail.com"]["assist"]) == ["Eddie"]
    assert conn.execute("SELECT COUNT(*) FROM labels").fetchone()[0] == 3


def test_check_nas_and_backup(conn, session, tmp_path):
    catalog.import_session(conn, session, use_probe=False)
    nas = tmp_path / "nas"
    shutil.copytree(session, nas / session.name)
    (nas / session.name / "clips" / VIDEO / "shot_002.mp4").write_bytes(b"truncated? no - longer")
    result = catalog.check_nas(conn, nas)
    assert result == {"videos": {"on_nas": 1, "missing": 0}, "clips": {"on_nas": 1, "missing": 1}}
    assert catalog.stats(conn)[0]["clips_not_on_nas"] == 1
    for _ in range(3):
        catalog.backup(conn, nas / "_catalog", keep=2)
    backups = sorted((nas / "_catalog").glob("catalog-*.db"))
    assert 1 <= len(backups) <= 2  # same-second names overwrite; never more than `keep`


def test_update_after_run_never_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("SHOT_CLIPPER_DB", str(tmp_path / "catalog.db"))
    messages = []
    catalog.update_after_run(tmp_path / "missing", tmp_path / "missing", log=messages.append)
    assert "catalog update failed" in messages[0]


def test_same_video_name_in_two_sessions_stays_apart(conn, tmp_path):
    for day in ("20230819", "20230909"):
        root = tmp_path / f"{day} MGS Basketball"
        (root / "Camera01").mkdir(parents=True)
        (root / "Camera01" / "C0001.MP4").write_bytes(day.encode())
        catalog.import_session(conn, root, use_probe=False)
    rows = conn.execute("SELECT s.folder, v.nas_path FROM videos v JOIN sessions s ON s.id = v.session_id").fetchall()
    assert sorted(tuple(r) for r in rows) == [
        ("20230819 MGS Basketball", "20230819 MGS Basketball/Camera01/C0001.MP4"),
        ("20230909 MGS Basketball", "20230909 MGS Basketball/Camera01/C0001.MP4")]
