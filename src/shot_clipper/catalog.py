"""One SQLite catalog of every session: raw videos, clips, AI scores, player
groups, reels and every label a person made - each with its path on the NAS.

The per-folder JSON files (_prelabel_scores.json, _players.json, ...) stay as
what the pipeline writes and what the hosted app reads; this catalog is the
one place to query across weeks. It lives outside the repo (it holds players'
names and sign-in accounts, and the repo is public): $SHOT_CLIPPER_DB or
~/.shot-clipper/catalog.db.

    shot-clipper-db config --nas-root "/Volumes/<share>/video_editing"
    shot-clipper-db import                  # every session folder on the NAS
    shot-clipper-db import "<session>"      # one folder (local or NAS)
    shot-clipper-db import-labels <labels.json> [--account local]
    shot-clipper-db sync-hosted             # the hosted app's labels
    shot-clipper-db check-nas               # is every file really on the NAS?
    shot-clipper-db backup                  # copy the catalog to the NAS
    shot-clipper-db stats
"""
from __future__ import annotations

import argparse
import array
import csv
import datetime as dt
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

VIDEO_EXTS = {".mp4", ".mov"}
RAW_DIR_PREFIXES = ("DJI_", "Camera")  # camera card folders inside a session
HOSTED_LABELS = "gs://shot-clipper-data/shared/data/labels.json"
BACKUP_DIRNAME = "_catalog"
KEEP_BACKUPS = 14

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY, folder TEXT UNIQUE NOT NULL, date TEXT, imported_at TEXT);
CREATE TABLE IF NOT EXISTS videos (
    id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL REFERENCES sessions(id),
    stem TEXT NOT NULL, nas_path TEXT, size_bytes INTEGER, started_at TEXT,
    duration_s REAL, width INTEGER, height INTEGER, fps REAL, skipped TEXT, nas_verified_at TEXT,
    UNIQUE (session_id, stem));  -- other cameras restart at C0001 every card
CREATE TABLE IF NOT EXISTS clips (
    id INTEGER PRIMARY KEY, video_id INTEGER NOT NULL REFERENCES videos(id),
    key TEXT UNIQUE NOT NULL, name TEXT NOT NULL, nas_path TEXT, size_bytes INTEGER,
    make_score REAL, make_sec REAL, ai_rank INTEGER, ai_score REAL, ai_stars INTEGER,
    vlm TEXT, nas_verified_at TEXT);
CREATE TABLE IF NOT EXISTS shooters (
    clip_key TEXT PRIMARY KEY, grp TEXT, suggested TEXT, confidence REAL, method TEXT,
    t REAL, box TEXT, emb BLOB, crop_path TEXT);
CREATE TABLE IF NOT EXISTS labels (
    id INTEGER PRIMARY KEY, account TEXT NOT NULL, clip_key TEXT NOT NULL,
    label TEXT, stars INTEGER, scorer TEXT, assist TEXT, source TEXT,
    labeled_at TEXT, rated_at TEXT, origin TEXT, imported_at TEXT, fingerprint TEXT NOT NULL,
    UNIQUE (account, clip_key, fingerprint));
CREATE TABLE IF NOT EXISTS reels (
    id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL REFERENCES sessions(id),
    name TEXT NOT NULL, nas_path TEXT, UNIQUE (session_id, name));
CREATE TABLE IF NOT EXISTS reel_clips (
    reel_id INTEGER NOT NULL REFERENCES reels(id), position INTEGER NOT NULL,
    clip_key TEXT NOT NULL, effect TEXT, PRIMARY KEY (reel_id, position));
-- who came to a session (told by the owner), for grouping goals by player
CREATE TABLE IF NOT EXISTS attendance (
    session_id INTEGER NOT NULL REFERENCES sessions(id), player TEXT NOT NULL,
    example_clip TEXT, added_at TEXT, PRIMARY KEY (session_id, player));
CREATE INDEX IF NOT EXISTS labels_clip ON labels (clip_key);
CREATE INDEX IF NOT EXISTS clips_video ON clips (video_id);
-- the newest label per account and clip; a person's labels only ("ai" = the
-- AI's bulk-marked misses)
CREATE VIEW IF NOT EXISTS current_labels AS
    SELECT * FROM labels l WHERE l.id = (
        SELECT l2.id FROM labels l2 WHERE l2.account = l.account AND l2.clip_key = l.clip_key
        ORDER BY COALESCE(l2.rated_at, l2.labeled_at, '') DESC, l2.id DESC LIMIT 1);
"""


def now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def db_path() -> Path:
    return Path(os.environ.get("SHOT_CLIPPER_DB") or Path.home() / ".shot-clipper" / "catalog.db")


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = Path(path or db_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


def get_setting(conn, key: str) -> str | None:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_setting(conn, key: str, value: str) -> None:
    conn.execute("INSERT INTO settings VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                 (key, value))


def nas_root(conn) -> Path | None:
    value = os.environ.get("SHOT_CLIPPER_NAS_ROOT") or get_setting(conn, "nas_root")
    return Path(value) if value else None


# --------------------------------------------------------------------------
# sessions
# --------------------------------------------------------------------------

def started_at(stem: str) -> str | None:
    """Recording start from the file name (DJI_YYYYMMDDHHMMSS..., video_/VID_YYYYMMDD_HHMMSS)."""
    m = re.search(r"(20\d{6})[_-]?(\d{6})", stem)
    if not m:
        return None
    try:
        return dt.datetime.strptime("".join(m.groups()), "%Y%m%d%H%M%S").isoformat()
    except ValueError:
        return None


def probe(path: Path) -> dict:
    """Duration, size and frame rate of a video (ffprobe reads only the header)."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height,avg_frame_rate:format=duration", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=60).stdout
        info = json.loads(out or "{}")
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}
    stream = (info.get("streams") or [{}])[0]
    num, _, den = str(stream.get("avg_frame_rate", "0/1")).partition("/")
    fps = float(num) / float(den) if den and float(den) else None
    duration = (info.get("format") or {}).get("duration")
    return {"width": stream.get("width"), "height": stream.get("height"),
            "fps": round(fps, 3) if fps else None, "duration_s": float(duration) if duration else None}


def _rel(path: Path, session_root: Path) -> str | None:
    """The file's path on the NAS: '<session folder>/<path inside it>'."""
    try:
        return f"{session_root.name}/{path.relative_to(session_root).as_posix()}"
    except ValueError:
        return None


def _video_id(conn, session_id: int, stem: str) -> int:
    conn.execute("INSERT INTO videos (session_id, stem) VALUES (?, ?) ON CONFLICT(session_id, stem) DO NOTHING",
                 (session_id, stem))
    return conn.execute("SELECT id FROM videos WHERE session_id = ? AND stem = ?", (session_id, stem)).fetchone()[0]


def _read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def import_session(conn, session_root: Path, results_dir: Path | None = None,
                   use_probe: bool = True) -> dict:
    """Catalog one session folder. `session_root` is the folder that is copied
    to the NAS as a whole (raw videos in DJI_*/Camera* inside it);
    `results_dir` holds clips/, reels/, summary.json, ai_stars.csv, vlm.jsonl
    (default: the session folder itself). Safe to re-run: rows are updated,
    never duplicated."""
    session_root = Path(session_root)
    results_dir = Path(results_dir or session_root)
    m = re.match(r"(\d{4})(\d{2})(\d{2})", session_root.name)
    date = f"{m[1]}-{m[2]}-{m[3]}" if m else None
    conn.execute("INSERT INTO sessions (folder, date, imported_at) VALUES (?, ?, ?) "
                 "ON CONFLICT(folder) DO UPDATE SET imported_at = excluded.imported_at",
                 (session_root.name, date, now()))
    sid = conn.execute("SELECT id FROM sessions WHERE folder = ?", (session_root.name,)).fetchone()[0]
    counts = {"videos": 0, "clips": 0, "shooters": 0, "reels": 0}

    # raw videos
    for sub in sorted(p for p in session_root.iterdir() if p.is_dir() and p.name.startswith(RAW_DIR_PREFIXES)):
        for f in sorted(sub.rglob("*")):
            if f.suffix.lower() not in VIDEO_EXTS or f.name.startswith("."):
                continue
            vid = _video_id(conn, sid, f.stem)
            meta = probe(f) if use_probe else {}
            conn.execute("UPDATE videos SET nas_path = ?, size_bytes = ?, started_at = COALESCE(?, started_at), "
                         "duration_s = COALESCE(?, duration_s), width = COALESCE(?, width), "
                         "height = COALESCE(?, height), fps = COALESCE(?, fps) WHERE id = ?",
                         (_rel(f, session_root), f.stat().st_size, started_at(f.stem), meta.get("duration_s"),
                          meta.get("width"), meta.get("height"), meta.get("fps"), vid))
            counts["videos"] += 1

    summary = _read_json(results_dir / "summary.json") or {}
    for stem, info in (summary.get("videos") or {}).items():
        if (info or {}).get("skipped"):
            conn.execute("UPDATE videos SET skipped = ? WHERE session_id = ? AND stem = ?", (info["skipped"], sid, stem))

    # clips and what the pipeline wrote next to them
    clips_dir = results_dir / "clips"
    for folder in sorted(p for p in clips_dir.iterdir() if p.is_dir()) if clips_dir.is_dir() else []:
        vid = _video_id(conn, sid, folder.name)
        for f in sorted(folder.glob("*.mp4")):
            if f.name.startswith("."):
                continue
            conn.execute("INSERT INTO clips (video_id, key, name, nas_path, size_bytes) VALUES (?, ?, ?, ?, ?) "
                         "ON CONFLICT(key) DO UPDATE SET nas_path = excluded.nas_path, "
                         "size_bytes = excluded.size_bytes",
                         (vid, f"{folder.name}/{f.name}", f.name, _rel(f, session_root), f.stat().st_size))
            counts["clips"] += 1
        for name, score in (_read_json(folder / "_prelabel_scores.json") or {}).items():
            conn.execute("UPDATE clips SET make_score = ? WHERE key = ?", (score, f"{folder.name}/{name}"))
        for name, info in ((_read_json(folder / "_players.json") or {}).get("clips") or {}).items():
            emb = info.get("emb")
            crop = folder / "_player_crops" / f"{Path(name).stem}.jpg"
            conn.execute(
                "INSERT INTO shooters VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(clip_key) DO UPDATE SET "
                "grp = excluded.grp, suggested = excluded.suggested, confidence = excluded.confidence, "
                "method = excluded.method, t = excluded.t, box = excluded.box, emb = excluded.emb, "
                "crop_path = excluded.crop_path",
                (f"{folder.name}/{name}", info.get("group"), info.get("suggested"), info.get("confidence"),
                 info.get("how"), info.get("t"), json.dumps(info.get("box")) if info.get("box") else None,
                 array.array("f", emb).tobytes() if emb else None,
                 _rel(crop, session_root) if crop.exists() else None))
            counts["shooters"] += 1

    # the AI's ranking and the vision model's notes
    if (results_dir / "ai_stars.csv").exists():
        with (results_dir / "ai_stars.csv").open(newline="") as f:
            for row in csv.DictReader(f):
                conn.execute("UPDATE clips SET ai_rank = ?, ai_score = ?, ai_stars = ?, make_sec = ? WHERE key = ?",
                             (int(row["rank"]), float(row["ai_score"]), int(row["ai_stars"]),
                              float(row["make_sec"]) if row.get("make_sec") else None, row["clip"]))
    if (results_dir / "vlm.jsonl").exists():
        for line in (results_dir / "vlm.jsonl").read_text().splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("vlm"):
                conn.execute("UPDATE clips SET vlm = ? WHERE key = ?",
                             (json.dumps(row["vlm"], ensure_ascii=False), row["clip"]))

    # reels: which clips, in what order, with which effect
    for props_file in sorted((results_dir / "reels").glob("*.props.json")) if (results_dir / "reels").is_dir() else []:
        props = _read_json(props_file) or {}
        name = props_file.name[: -len(".props.json")]
        mp4 = props_file.with_name(f"{name}.mp4")
        conn.execute("INSERT INTO reels (session_id, name, nas_path) VALUES (?, ?, ?) "
                     "ON CONFLICT(session_id, name) DO UPDATE SET nas_path = excluded.nas_path",
                     (sid, name, _rel(mp4, session_root) if mp4.exists() else None))
        rid = conn.execute("SELECT id FROM reels WHERE session_id = ? AND name = ?", (sid, name)).fetchone()[0]
        conn.execute("DELETE FROM reel_clips WHERE reel_id = ?", (rid,))
        for pos, clip in enumerate(props.get("clips") or []):
            key = clip["file"].split("/", 1)[1]  # "reels/<video>/<clip>"
            conn.execute("INSERT INTO reel_clips VALUES (?, ?, ?, ?)", (rid, pos, key, clip.get("effect")))
        counts["reels"] += 1
    conn.commit()
    return counts


def session_folders(root: Path) -> list[Path]:
    """Basketball session folders under the NAS root ('YYYYMMDD ... Basketball ...')."""
    return sorted(p for p in root.iterdir()
                  if p.is_dir() and re.match(r"\d{8} ", p.name) and "basketball" in p.name.lower())


# --------------------------------------------------------------------------
# labels
# --------------------------------------------------------------------------

LABEL_FIELDS = ("label", "stars", "scorer", "assist", "source", "labeled_at", "rated_at")


def import_labels(conn, labels: dict, account: str = "local", origin: str = "") -> int:
    """Add every label not seen before. Keys are '<video>/<clip>' (a local
    labels.json - `account`) or '<account>/<video>/<clip>' (the hosted app).
    A changed label adds a row, so the history is kept; current_labels shows
    the newest."""
    added = 0
    for key, entry in labels.items():
        if not isinstance(entry, dict):
            continue
        parts = key.split("/")
        acct, clip_key = (parts[0], "/".join(parts[1:])) if len(parts) >= 3 else (account, key)
        values = [entry.get(f) for f in LABEL_FIELDS]
        if isinstance(values[3], list):  # assist may be a list of names
            values[3] = json.dumps(values[3], ensure_ascii=False)
        fingerprint = json.dumps(values, ensure_ascii=False, sort_keys=True)
        cur = conn.execute(
            "INSERT INTO labels (account, clip_key, label, stars, scorer, assist, source, labeled_at, rated_at, "
            "origin, imported_at, fingerprint) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(account, clip_key, fingerprint) DO NOTHING",
            (acct, clip_key, *values, origin, now(), fingerprint))
        added += cur.rowcount
    conn.commit()
    return added


def sync_hosted(conn) -> int:
    """Download the hosted app's labels (needs gcloud and bucket access) and import them."""
    env = dict(os.environ)
    if "CLOUDSDK_PYTHON" not in env and Path("/opt/homebrew/bin/python3.12").exists():
        env["CLOUDSDK_PYTHON"] = "/opt/homebrew/bin/python3.12"  # gcloud breaks on Homebrew's newest Python
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "labels.json"
        subprocess.run(["gcloud", "storage", "cp", HOSTED_LABELS, str(dest)], check=True,
                       capture_output=True, env=env, timeout=300)
        return import_labels(conn, json.loads(dest.read_text()), origin="hosted")


# --------------------------------------------------------------------------
# NAS checks, backup, stats
# --------------------------------------------------------------------------

def check_nas(conn, root: Path) -> dict:
    """Mark each video and clip whose file is on the NAS with the same size."""
    out = {}
    for table in ("videos", "clips"):
        ok = missing = 0
        rows = conn.execute(f"SELECT id, nas_path, size_bytes FROM {table} WHERE nas_path IS NOT NULL").fetchall()
        for row in rows:
            p = root / row["nas_path"]
            good = p.is_file() and (row["size_bytes"] is None or p.stat().st_size == row["size_bytes"])
            conn.execute(f"UPDATE {table} SET nas_verified_at = ? WHERE id = ?", (now() if good else None, row["id"]))
            ok, missing = ok + good, missing + (not good)
        out[table] = {"on_nas": ok, "missing": missing}
    conn.commit()
    return out


def backup(conn, dest_dir: Path, keep: int = KEEP_BACKUPS) -> Path:
    """A consistent copy of the catalog (SQLite's backup API), keeping the newest `keep`."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"catalog-{dt.datetime.now():%Y%m%d-%H%M%S}.db"
    with sqlite3.connect(dest) as target:
        conn.backup(target)
    target.close()
    for old in sorted(dest_dir.glob("catalog-*.db"))[:-keep]:
        old.unlink()
    return dest


def stats(conn) -> list[dict]:
    return [dict(r) for r in conn.execute("""
        SELECT s.folder,
          (SELECT COUNT(*) FROM videos v WHERE v.session_id = s.id) AS videos,
          (SELECT COUNT(*) FROM clips c JOIN videos v ON v.id = c.video_id WHERE v.session_id = s.id) AS clips,
          (SELECT COUNT(*) FROM clips c JOIN videos v ON v.id = c.video_id
             WHERE v.session_id = s.id AND c.make_score >= 0.6) AS ai_goals,
          (SELECT COUNT(DISTINCT l.clip_key) FROM current_labels l JOIN clips c ON c.key = l.clip_key
             JOIN videos v ON v.id = c.video_id WHERE v.session_id = s.id AND COALESCE(l.source, '') != 'ai')
             AS labeled,
          (SELECT COUNT(*) FROM clips c JOIN videos v ON v.id = c.video_id
             WHERE v.session_id = s.id AND c.nas_verified_at IS NULL) AS clips_not_on_nas
        FROM sessions s ORDER BY s.folder""")]


def update_after_run(session_root: Path, results_dir: Path, log=print) -> None:
    """Called at the end of shot-clipper-highlights: catalog this session and
    back the catalog up to the NAS if it's mounted. Never fails the run."""
    try:
        conn = connect()
        counts = import_session(conn, session_root, results_dir)
        root = nas_root(conn)
        msg = f"catalog: {counts['clips']} clips, {counts['shooters']} shooters, {counts['reels']} reels"
        if root and root.is_dir():
            msg += f", backup {backup(conn, root / BACKUP_DIRNAME).name}"
        log(msg)
        conn.close()
    except Exception as e:  # noqa: BLE001
        log(f"catalog update failed ({type(e).__name__}: {e}) - the clips and reels are fine")


# --------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(description="The session catalog (SQLite): " + __doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("config", help="remember settings in the catalog")
    c.add_argument("--nas-root", help="the NAS folder holding the session folders")
    i = sub.add_parser("import", help="catalog session folders (default: every one under the NAS root)")
    i.add_argument("folders", nargs="*", type=Path)
    i.add_argument("--no-probe", action="store_true", help="skip reading video length/size with ffprobe")
    lab = sub.add_parser("import-labels", help="import a labels.json")
    lab.add_argument("file", type=Path)
    lab.add_argument("--account", default="local", help="who made labels keyed '<video>/<clip>' (default: local)")
    sub.add_parser("sync-hosted", help="download and import the hosted app's labels")
    sub.add_parser("check-nas", help="check every cataloged file is on the NAS")
    sub.add_parser("backup", help="copy the catalog to <NAS root>/" + BACKUP_DIRNAME)
    sub.add_parser("stats", help="per-session counts")
    args = ap.parse_args()

    conn = connect()
    root = nas_root(conn)
    if args.cmd == "config":
        if args.nas_root:
            set_setting(conn, "nas_root", args.nas_root)
            conn.commit()
        print(f"catalog: {db_path()}\nnas_root: {nas_root(conn)}")
    elif args.cmd == "import":
        folders = args.folders or (session_folders(root) if root and root.is_dir() else [])
        if not folders:
            sys.exit("no folders given and no NAS root (shot-clipper-db config --nas-root ...) mounted")
        for folder in folders:
            print(f"{folder.name}: {import_session(conn, folder, use_probe=not args.no_probe)}", flush=True)
    elif args.cmd == "import-labels":
        print(f"{import_labels(conn, json.loads(args.file.read_text()), args.account, origin=args.file.name)} "
              "new labels")
    elif args.cmd == "sync-hosted":
        print(f"{sync_hosted(conn)} new labels from the hosted app")
    elif args.cmd in ("check-nas", "backup"):
        if not (root and root.is_dir()):
            sys.exit(f"NAS root not mounted: {root}")
        print(check_nas(conn, root) if args.cmd == "check-nas" else backup(conn, root / BACKUP_DIRNAME))
    else:
        rows = stats(conn)
        cols = ["folder", "videos", "clips", "ai_goals", "labeled", "clips_not_on_nas"]
        print(" | ".join(cols))
        for r in rows:
            print(" | ".join(str(r[k]) for k in cols))


if __name__ == "__main__":
    main()
