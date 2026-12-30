"""Folder of raw session videos -> three highlight reels, with no human in
the loop.

    shot-clipper-highlights "/Users/me/Videos/20261017 Basketball Video/DJI_001"

Per video: find the rim with RF-DETR and write the hoop calibration from it
(no hand-drawn box), detect and cut shot clips, and score every clip with the
global AI make model (prelabel.py), which also says which shot in a merged
clip is the make. Clips scoring >= prelabel.UI_MAKE_FROM are kept as goals.
A local vision-language model (highlight_vlm.py) then rates how
highlight-worthy each goal is; goals are ranked and given 1-5 AI stars by
rank within the session, and three different reels are rendered with the
Remotion project in remotion-reel/:

  top_plays  - the best ~20 goals in the order they happened, mixed effects
  countdown  - the top 10 from #10 to #1, the best one last with a zoom replay
  fast_cut   - a shuffled pick from the top 20% of goals, short trims, quick cuts,
               no slow motion

Everything lands in <out> (default: "<folder>/../auto_highlights"):
clips/<video>/shot_NNN.mp4, ai_stars.csv, vlm.jsonl, reels/*.mp4 and
summary.json. Every stage is resumable: re-running skips videos already
scored and clips already rated, so an interrupted run picks up where it was.
"""
import argparse
import csv
import datetime as dt
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import calibrate_hoop, clip_shots, detect_shots, inference, prelabel
from .device_config import device_summary, get_device

VIDEO_EXTS = {".mp4", ".mov"}
REPO = Path(__file__).resolve().parents[2]
REMOTION_DIR = REPO / "remotion-reel"
VLM_PYTHON = Path(os.environ.get("SHOT_CLIPPER_VLM_PYTHON", Path.home() / ".venvs/mlx-vlm/bin/python"))
SHOTS_FILENAME = "_highlight_shots.json"
# AI stars by rank within the session: the top 15% get 5, the next 30% 4, ...
STAR_SHARES = [(5, 0.15), (4, 0.30), (3, 0.30), (2, 0.15), (1, 0.10)]
SLOW_EFFECTS = {"speed_ramp", "replay", "zoom_replay"}
# Reels only use goals the make model is this sure of. The VLM can't tell a
# make from a near miss (it calls most layups "swishes"), so on 24 Oct 2026
# 5 of the 20 top-ranked "goals" were misses; >= 0.8 cut that to 1 while
# keeping 78 of the owner's 80 real goals (17 Oct: no change, 0 misses).
REEL_MIN_MAKE = 0.8


def prepare_console_and_power() -> None:
    """UTF-8 output (player names are often Chinese; a Windows console or pipe
    defaults to the locale code page and would crash on them), and on
    Windows ask the OS not to sleep while this process runs - a run takes
    hours. macOS uses `caffeinate` around the command instead."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    if sys.platform == "win32":
        import ctypes

        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


# --------------------------------------------------------------------------
# per video: calibrate, detect, cut, score
# --------------------------------------------------------------------------

def auto_calibrate(video: Path, detector) -> list[float] | None:
    """Detected rim box (pixels), writing data/configs/<stem>.json from it
    unless a calibration already exists. None when no rim was found."""
    import cv2

    rim = prelabel.detect_rim(video, detector)
    if rim is None:
        return None
    config = calibrate_hoop.config_path_for(video)
    if not config.exists():
        cap = cv2.VideoCapture(str(video))
        w, h = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        cap.release()
        x1, y1, x2, y2 = prelabel.rim_hoop_box(rim, w, h)
        box = (max(0, round(x1 * w)), max(0, round(y1 * h)), min(w, round(x2 * w)), min(h, round(y2 * h)))
        calibrate_hoop.save_config(video, n // 2, w, h, box)
    return rim


def process_video(video: Path, clips_root: Path, detector, device: str, bundle: dict) -> dict:
    """Calibrate, detect, cut and score one video. Writes
    clips_root/<stem>/SHOTS_FILENAME, whose presence marks the video done."""
    outdir = clips_root / video.stem
    done = outdir / SHOTS_FILENAME
    if done.exists():
        log(f"{video.name}: already processed - reusing")
        return json.loads(done.read_text())

    rim = auto_calibrate(video, detector)
    if rim is None:
        log(f"{video.name}: SKIPPED - no rim found (calibrate it by hand, then re-run)")
        return {"video": video.name, "skipped": "no rim found"}
    config = calibrate_hoop.config_path_for(video)
    truth = Path("data/ground_truth") / f"{video.stem}_detected.json"
    if truth.exists():
        log(f"{video.name}: reusing detection {truth}")
        makes = clip_shots.load_timestamps(truth)
    else:
        log(f"{video.name}: detecting shots on {device_summary(device)} (the slow part)...")
        last = [0.0]

        def progress(t):
            if t - last[0] >= 300:
                last[0] = t
                log(f"  {video.name}: {t / 60:.0f} min of video scanned")
        makes = detect_shots.run_detection(video, config, truth, device=device, progress_cb=progress)
    log(f"{video.name}: {len(makes)} shot candidates - cutting clips")
    cut = clip_shots.cut_all(video, makes, outdir)

    log(f"{video.name}: AI make-scoring {len(cut)} clips")
    groups = clip_shots.cluster_timestamps(makes)
    rows, times = {}, {}
    for i, _, path in sorted(cut):
        name = Path(path).name
        times[name] = prelabel.event_times(groups[i - 1])
        rows[name] = prelabel.clip_shot_features(Path(path), rim, times[name], detector, device=device)
    best = prelabel.best_shots(bundle, rows)
    if not best:
        log(f"{video.name}: only {sum(map(len, rows.values()))} shots - too few to rank, clips left unscored")
    (outdir / prelabel.PRELABEL_FILENAME).write_text(
        json.dumps({c: s for c, (s, _) in best.items()}, indent=1, sort_keys=True))
    cfg = json.loads(config.read_text())
    result = {"video": video.name, "rim_px": rim, "hoop_norm": cfg["hoop_bbox_norm"],
              "frame": [cfg["frame_width"], cfg["frame_height"]], "n_clips": len(cut),
              "clips": {c: {"score": s, "make": round(times[c][i], 2)} for c, (s, i) in sorted(best.items())}}
    done.write_text(json.dumps(result, indent=1))
    n_goals = sum(v["score"] >= prelabel.UI_MAKE_FROM for v in result["clips"].values())
    log(f"{video.name}: {n_goals} likely goals of {len(cut)} clips")
    return result


# --------------------------------------------------------------------------
# highlight rating
# --------------------------------------------------------------------------

def rate_goals(goals: list[dict], out: Path, use_vlm: bool) -> dict[str, dict]:
    """VLM attributes per goal clip key ({} for clips it couldn't rate)."""
    if not use_vlm or not goals:
        return {}
    backend = vlm_backend()
    if backend is None:
        log("no vision model available (MLX venv on a Mac, or Ollama with "
            f"{os.environ.get('SHOT_CLIPPER_OLLAMA_MODEL', 'qwen3-vl:30b')} pulled) - "
            "ranking by make score only; run shot-clipper-doctor")
        return {}
    jobs = out / "vlm_jobs.json"
    jobs.write_text(json.dumps([{"clip": g["key"], "path": str(g["path"]), "hoop": g["hoop"], "make": g["make"]}
                                for g in goals]))
    results = out / "vlm.jsonl"
    log(f"rating {len(goals)} goals with the local vision model (~13s each)...")
    # -I: don't let anything in the cwd shadow a stdlib module in that venv
    python = str(VLM_PYTHON) if backend == "mlx" else sys.executable
    cmd = [python, "-I", str(Path(__file__).with_name("highlight_vlm.py")), str(jobs), str(results), backend]
    if shutil.which("caffeinate"):  # a sleeping Mac stalls the GPU for minutes at a time
        cmd = ["caffeinate", "-ims", *cmd]
    proc = subprocess.run(cmd)
    if proc.returncode != 0:
        log(f"vision model exited with {proc.returncode} - ranking what it finished, the rest by make score")
    rated = {}
    if results.exists():
        for line in results.read_text().splitlines():
            row = json.loads(line)
            if row.get("vlm"):
                rated[row["clip"]] = row["vlm"]
    return rated


def vlm_backend() -> str | None:
    """"mlx" on a Mac with the MLX-VLM venv, else "ollama" when a server with
    the model is up, else None. $SHOT_CLIPPER_VLM_BACKEND forces one."""
    from . import highlight_vlm

    forced = os.environ.get("SHOT_CLIPPER_VLM_BACKEND")
    if forced:
        return forced
    if sys.platform == "darwin" and VLM_PYTHON.exists():
        return "mlx"
    return "ollama" if highlight_vlm.ollama_has_model() else None


def _num(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def ai_score(goal: dict, vlm: dict | None) -> float:
    """Highlight score: the VLM's 1-10 rating nudged by its difficulty and
    athleticism, minus a warm-up penalty; make confidence breaks ties. Without
    a VLM rating it's the make confidence alone, on the same rough scale."""
    if not vlm:
        return 4.0 + 2.0 * goal["score"]
    s = _num(vlm.get("highlight_score"), 4.0)
    s += 0.25 * (_num(vlm.get("difficulty"), 2) + _num(vlm.get("athleticism"), 2) - 4)
    if vlm.get("game_context") == "warm_up":
        s -= 1.0
    return round(s + 0.5 * goal["score"], 3)


def assign_stars(ranked: list[dict]) -> None:
    """ranked is best-first; sets each goal's "stars" by rank share."""
    n, i = len(ranked), 0
    for stars, share in STAR_SHARES:
        take = max(1, round(share * n)) if stars == 5 else round(share * n)
        for g in ranked[i:i + take]:
            g["stars"] = stars
        i += take
    for g in ranked[i:]:
        g["stars"] = STAR_SHARES[-1][0]


# --------------------------------------------------------------------------
# reels
# --------------------------------------------------------------------------

def pick_effects(n: int, weights: dict[str, int], rnd: random.Random) -> list[str]:
    """Random effect per clip. The weights hold no slow motion: the owner
    asked for less of it on 21 Nov 2026 and again on 20 Dec 2026, so
    build_variant gives a single replay to the reel's best goal instead."""
    return rnd.choices(list(weights), weights=list(weights.values()), k=n)


VARIANTS = {
    "top_plays": dict(
        count=20, pre=2.5, post=1.5, transition=14, leak_every=5,
        presentations=["fade", "slideRight", "slideLeft", "wipe", "pushCut", "crossZoom", "zoomBlur", "filmBurn"],
        effects={"plain": 45, "freeze": 18, "punch_zoom": 18}),
    "countdown": dict(
        count=10, pre=2.5, post=1.5, transition=16, leak_every=4,
        presentations=["slideRight", "wipe", "pushCut", "zoomBlur"],
        effects={"plain": 50, "freeze": 20, "punch_zoom": 30}),
    "fast_cut": dict(
        count=16, pre=1.7, post=0.9, transition=8, leak_every=0,
        presentations=["pushCut", "zoomBlur", "slideRight", "slideLeft", "fade"],
        effects={"plain": 60, "punch_zoom": 30, "freeze": 10}),
}


def session_title(folder: Path) -> tuple[str, str]:
    """("SATURDAY RUN", "17 Oct 2026") from a DJI_YYYYMMDD... name in or
    above the folder, else the folder's name."""
    for name in [*(p.name for p in sorted(folder.iterdir())), folder.name, folder.parent.name]:
        m = re.search(r"(20\d{2})(\d{2})(\d{2})", name)
        if m:
            try:
                d = dt.date(*map(int, m.groups()))
            except ValueError:
                continue
            return f"{d.strftime('%A').upper()} RUN", f"{d.day} {d.strftime('%b %Y')}"
    return "HIGHLIGHTS", folder.parent.name if folder.name.startswith("DJI") else folder.name


def group_players(goals: list[dict], clips_root: Path, detector, device: str,
                  labels: dict) -> tuple[dict, dict]:
    """Group the goals by shooter (person_id). Returns goals per player, keyed
    by the suggested name or "Player N", and the shooter of each goal
    ({clip key: that same name}). A person's scorer label wins over the AI's
    group. A failure here never costs the reels."""
    from .person_id import PLAYERS_FILENAME, scan

    try:
        scan.scan(clips_root, labels, detector=detector, device=device, only={g["key"] for g in goals}, log=log)
    except Exception as e:  # noqa: BLE001
        log(f"player grouping failed ({type(e).__name__}: {e}) - reels go ahead without it")
        return {}, {}
    counts, unnamed, shooters = {}, {}, {}
    for folder in sorted({clips_root / g["video"] for g in goals}):
        for name, info in scan.read_json(folder / PLAYERS_FILENAME).get("clips", {}).items():
            clip_key = f"{folder.name}/{name}"
            if (labels.get(clip_key) or {}).get("scorer"):
                shooters[clip_key] = labels[clip_key]["scorer"]
            if not info.get("group"):
                continue
            if info.get("suggested"):
                key = info["suggested"]
            else:
                key = unnamed.setdefault(info["group"], f"Player {len(unnamed) + 1}")
            counts[key] = counts.get(key, 0) + 1
            shooters.setdefault(clip_key, key)
    log("goals by player: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items(), key=lambda kv: -kv[1])))
    return dict(sorted(counts.items(), key=lambda kv: -kv[1])), shooters


def order_by_player(picks: list[dict], shooters: dict) -> list[dict]:
    """Each player's goals back to back, players in the order they first
    appear in `picks`, goals keeping their order within a player. A goal with
    no known shooter stays on its own where it was."""
    who = [shooters.get(g["key"]) or f"?{i}" for i, g in enumerate(picks)]
    first: dict[str, int] = {}
    for i, w in enumerate(who):
        first.setdefault(w, i)
    order = sorted(range(len(picks)), key=lambda i: (first[who[i]], i))
    return [picks[i] for i in order]


def human_label(labels: dict, key: str) -> dict:
    """A person's label for the clip, ignoring the AI's bulk-marked ones."""
    entry = labels.get(key) or {}
    return entry if entry.get("label") and entry.get("source") != "ai" else {}


def reel_candidates(ranked: list[dict], labels: dict, minimum: int = 10) -> list[dict]:
    """Goals to build reels from, best first. A person's labels win: their
    misses are dropped, their goals count whatever the make score, and their
    stars outrank the AI's. Unlabeled goals need make score >= REEL_MIN_MAKE."""
    picked = []
    for g in ranked:
        human = human_label(labels, g["key"])
        if human.get("label") == "no_goal":
            continue
        if human.get("label") == "goal" or g["score"] >= REEL_MIN_MAKE:
            picked.append((human.get("stars") or g["stars"], g["ai_score"], g))
    picked.sort(key=lambda t: (-t[0], -t[1]))
    out = [g for _, _, g in picked]
    if len(out) < minimum:  # too strict for a small session: top up in AI order
        out += [g for g in ranked if g not in out and human_label(labels, g["key"]).get("label") != "no_goal"]
    return out


def session_times(goals: list[dict]) -> dict[str, float]:
    """Seconds from the session's first recording to each goal: the video's
    start (its DJI_YYYYMMDDHHMMSS name) plus the shot's time in the video
    (its saved detection). A video without a timestamp sits after the others."""
    starts, shots = {}, {}
    for stem in sorted({g["video"] for g in goals}):
        m = re.search(r"(20\d{6})[_-]?(\d{6})", stem)  # DJI_YYYYMMDDHHMMSS or video_YYYYMMDD_HHMMSS
        starts[stem] = dt.datetime.strptime("".join(m.groups()), "%Y%m%d%H%M%S").timestamp() if m else None
        truth = Path("data/ground_truth") / f"{stem}_detected.json"
        groups = clip_shots.cluster_timestamps(clip_shots.load_timestamps(truth)) if truth.exists() else []
        shots[stem] = [grp[0] for grp in groups]
    known = [t for t in starts.values() if t is not None]
    first, late = (min(known) if known else 0.0), (max(known) + 86400 if known else 0.0)
    out = {}
    for i, stem in enumerate(sorted(starts)):
        base = starts[stem] if starts[stem] is not None else late + i * 86400
        for g in goals:
            if g["video"] == stem:
                m = re.search(r"(\d+)", Path(g["clip"]).stem)
                n = int(m.group(1)) if m else 0
                out[g["key"]] = base - first + (shots[stem][n - 1] if 0 < n <= len(shots[stem]) else 0.0)
    return out


def spread_picks(ranked: list[dict], count: int, times: dict[str, float], window: float,
                 per_window: int = 3) -> list[dict]:
    """Up to per_window best goals from every `window` seconds of the
    session (so every game is in the reel), then the best of the rest, up
    to count. ranked is best first."""
    buckets: dict[int, list[dict]] = {}
    for g in ranked:
        buckets.setdefault(int(times.get(g["key"], 0.0) // window), []).append(g)
    picks = [b[r] for r in range(per_window) for _, b in sorted(buckets.items()) if r < len(b)]
    taken = {g["key"] for g in picks}
    picks += [g for g in ranked if g["key"] not in taken]
    return picks[:count]


def build_variant(name: str, ranked: list[dict], videos: dict, title: tuple[str, str], seed: int,
                  count: int | None = None, spread_minutes: float | None = None,
                  shooters: dict | None = None) -> dict | None:
    v = dict(VARIANTS[name], **({"count": count} if count else {}))
    rnd = random.Random(seed)
    if name == "top_plays":
        if spread_minutes:
            times = session_times(ranked)
            picks = sorted(spread_picks(ranked, v["count"], times, spread_minutes * 60), key=lambda g: times[g["key"]])
        else:
            picks = sorted(ranked[:v["count"]], key=lambda g: (g["video"], g["clip"]))
        if shooters:
            picks = order_by_player(picks, shooters)
        effects = pick_effects(len(picks), v["effects"], rnd)
        if picks:
            effects[picks.index(min(picks, key=ranked.index))] = "replay"  # the only slow motion: the best goal
        lines = [title[0], title[1]]
    elif name == "countdown":
        picks = list(reversed(ranked[:v["count"]]))
        effects = pick_effects(len(picks), v["effects"], rnd)
        if effects:
            effects[-1] = "zoom_replay"  # the #1 play gets the slow-mo replay
        lines = [f"TOP {len(picks)}", f"{title[0]} · {title[1]}"]
    else:
        # the top 20%: on 17 Oct 2026 the owner had rated none of the AI's top
        # 30 (of 149) 1-star or a miss, but 4 of the next 10
        pool = ranked[:max(v["count"] + 6, round(0.2 * len(ranked)))]
        picks = rnd.sample(pool, min(v["count"], len(pool)))
        effects = pick_effects(len(picks), v["effects"], rnd)
        lines = [title[0], title[1]]
    if not picks:
        return None
    clips = []
    for g, effect in zip(picks, effects):
        x1, y1, x2, y2 = videos[g["video"]]["rim_px"]
        fw, fh = videos[g["video"]]["frame"]
        clips.append({"file": f"reels/{g['video']}/{g['clip']}", "make": g["make"], "pre": v["pre"],
                      "post": v["post"], "effect": effect,
                      "rimX": round((x1 + x2) / 2 / fw * 100, 1), "rimY": round((y1 + y2) / 2 / fh * 100, 1)})
    return {"titleLines": lines, "clips": clips, "transitionFrames": v["transition"],
            "leakEvery": v["leak_every"], "presentations": v["presentations"], "seed": seed}


def write_ai_suggestions(ranked: list[dict], results: dict, reels: dict, clips_root: Path) -> None:
    """Per video folder, what the AI suggests for each likely goal - its
    stars, whether a reel uses it, the suggested scorer (person_id) - for
    the label UI to offer as a one-key accept and to skip the clips that
    need no person. Every processed video gets the file, even with no goals,
    so the UI knows the whole video was rated."""
    from .clip_shots import AI_SUGGESTIONS_FILENAME
    from .person_id import PLAYERS_FILENAME

    in_reel = {k for r in reels.values() for k in r.get("clips", [])}
    by_video = {stem: {} for stem, r in results.items() if not r.get("skipped")}
    for g in ranked:
        by_video.setdefault(g["video"], {})[g["clip"]] = {"stars": g["stars"], "reel": g["key"] in in_reel}
    for stem, suggestions in by_video.items():
        folder = clips_root / stem
        if not folder.is_dir():
            continue
        try:
            players = json.loads((folder / PLAYERS_FILENAME).read_text()).get("clips", {})
        except (OSError, json.JSONDecodeError):
            players = {}
        for name, s in suggestions.items():
            if (players.get(name) or {}).get("suggested"):
                s["scorer"] = players[name]["suggested"]
        (folder / AI_SUGGESTIONS_FILENAME).write_text(
            json.dumps({"method": "make-highlights-v1", "clips": suggestions}, indent=1, ensure_ascii=False))


def stage_clips(goals: list[dict], public: Path) -> None:
    """Hard-link (copy across filesystems) the goal clips into Remotion's
    public/reels, replacing whatever an earlier session left there."""
    shutil.rmtree(public, ignore_errors=True)
    for g in goals:
        dst = public / g["video"] / g["clip"]
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(g["path"], dst)
        except OSError:
            shutil.copy2(g["path"], dst)


def stage_music(path: Path, start: float, public: Path) -> dict:
    """Copy the soundtrack into Remotion's public/music and find its beats
    (as reel seconds: song time minus `start`)."""
    from .music import beat_times
    shutil.rmtree(public, ignore_errors=True)
    public.mkdir(parents=True)
    shutil.copy2(path, public / f"soundtrack{path.suffix.lower()}")
    b = beat_times(path)
    log(f"soundtrack {path.name}: {b['bpm']} BPM, {len(b['beats'])} beats")
    return {"file": f"music/soundtrack{path.suffix.lower()}", "start": start,
            "beats": [round(x - start, 3) for x in b["beats"] if x >= start]}


def render(props: dict, out_mp4: Path) -> None:
    if not (REMOTION_DIR / "node_modules").exists():
        log("installing the Remotion project's npm packages (first run only)...")
        subprocess.run([shutil.which("npm") or "npm", "ci"], cwd=REMOTION_DIR, check=True)
    props_path = out_mp4.with_suffix(".props.json")
    props_path.write_text(json.dumps(props, indent=1))
    # Remotion sizes each tab's video cache at half the free memory (up to
    # 20GB); a long reel then fills it past what a browser tab can hold
    # ("DataCloneError ... out of memory", 48 clips on a 128GB Mac). 2GB is plenty.
    subprocess.run([shutil.which("npx") or "npx", "remotion", "render", "HighlightReel", str(out_mp4), f"--props={props_path}",
                    "--log=error", f"--media-cache-size-in-bytes={2 * 1024**3}"], cwd=REMOTION_DIR, check=True)


def contact_sheet(mp4: Path) -> None:
    secs = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                 str(mp4)], capture_output=True, text=True, check=True).stdout)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(mp4), "-vf",
                    f"fps={16 / secs:.4f},scale=480:-1,tile=4x4", "-frames:v", "1",
                    str(mp4.with_suffix(".jpg"))], check=True)


def add_to_photos(files: list[Path], album: str) -> None:
    """Import files into an album in the Mac's Photos library (created if
    missing) - with iCloud Photos they then reach the phone too."""
    paths = ", ".join(f'POSIX file "{f}"' for f in files)
    script = f'''tell application "Photos"
    if not (exists album "{album}") then make new album named "{album}"
    import {{{paths}}} into album "{album}" skip check duplicates true
end tell'''
    subprocess.run(["osascript", "-e", script], check=True, capture_output=True, timeout=600)


# --------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("folder", type=Path, help="folder of raw session videos")
    ap.add_argument("--out", type=Path, default=None, help='default: "<folder>/../auto_highlights"')
    ap.add_argument("--model", type=Path, default=None,
                    help="AI make model (default: global.joblib in $SHOT_CLIPPER_PRELABEL_MODEL_DIR, "
                         "models/prelabel or data/prelabel/models)")
    ap.add_argument("--no-vlm", action="store_true", help="rank by make score only (much faster, rougher)")
    ap.add_argument("--no-players", action="store_true", help="skip grouping the goals by who scored")
    ap.add_argument("--skip", nargs="+", default=[], metavar="VIDEO",
                    help="videos in the folder to leave out (file names, stems or paths), e.g. ones "
                         "recorded after the game")
    ap.add_argument("--seed", type=int, default=None, help="randomness for effects/picks (default: from the date)")
    ap.add_argument("--labels", type=Path, default=None,
                    help="labels.json with a person's goal/miss/stars/scorer for these clips (e.g. downloaded from "
                         "the hosted app) - they override the AI when picking reel clips")
    ap.add_argument("--label-prefix", default="", help="strip this from --labels keys, e.g. '<account>/'")
    ap.add_argument("--photos-album", default="Basketball Highlights",
                    help="Photos album to import the reels into ('' to skip)")
    ap.add_argument("--variants", default=",".join(VARIANTS), help=f"comma list from {','.join(VARIANTS)}")
    ap.add_argument("--count", type=int, default=None,
                    help="clips per reel instead of each style's default (top_plays: 20 is ~90s, 40 is ~3 min)")
    ap.add_argument("--spread", type=float, default=None, metavar="MIN",
                    help="top_plays: take the best 3 goals from every MIN minutes of the session first, so "
                         "every game is in the reel (e.g. --spread 10 --count 38 for ~2.5 min)")
    ap.add_argument("--music", type=Path, default=None, metavar="MP3",
                    help="soundtrack: cuts land on its beats and the clips' own sound is muted; "
                         "the reel is saved as <variant>_music.mp4")
    ap.add_argument("--music-start", type=float, default=0.0, metavar="SEC",
                    help="start the soundtrack this many seconds in (default 0)")
    ap.add_argument("--by-player", action="store_true",
                    help="top_plays: play each player's goals back to back (from player grouping, or your "
                         "scorer labels), players in the order they first scored")
    args = ap.parse_args()

    prepare_console_and_power()
    folder = args.folder.expanduser().resolve()
    os.chdir(REPO)  # data/configs and data/ground_truth are repo-relative
    videos = sorted(p for p in folder.iterdir() if p.suffix.lower() in VIDEO_EXTS and not p.name.startswith("."))
    skip = {Path(v).stem for v in args.skip}
    unknown = skip - {v.stem for v in videos}
    if unknown:
        sys.exit(f"--skip: not in {folder}: {', '.join(sorted(unknown))}")
    videos = [v for v in videos if v.stem not in skip]
    if not videos:
        sys.exit(f"no videos in {folder}")
    out = (args.out or folder.parent / "auto_highlights").expanduser().resolve()
    clips_root = out / "clips"
    (out / "reels").mkdir(parents=True, exist_ok=True)
    candidates = [args.model] if args.model else [prelabel.MODEL_DIR / prelabel.GLOBAL_MODEL_NAME,
                                                   Path("data/prelabel/models") / prelabel.GLOBAL_MODEL_NAME]
    bundle = next((b for b in map(prelabel.load_model, candidates) if b is not None), None)
    if bundle is None:
        sys.exit(f"no AI make model at {' or '.join(map(str, candidates))} - fetch "
                 "gs://shot-clipper-data/models/prelabel/global.joblib")

    started = time.time()
    device = get_device()
    log(f"{len(videos)} videos -> {out} ({device_summary(device)})")
    detector = inference.load_detector(device=device)
    results = {}
    for video in videos:
        results[video.stem] = process_video(video, clips_root, detector, device, bundle)

    goals = []
    for stem, r in results.items():
        for clip, info in r.get("clips", {}).items():
            if info["score"] >= prelabel.UI_MAKE_FROM:
                goals.append({"key": f"{stem}/{clip}", "video": stem, "clip": clip, "path": clips_root / stem / clip,
                              "hoop": r["hoop_norm"], **info})
    n_clips = sum(r.get("n_clips", 0) for r in results.values())
    log(f"{len(goals)} likely goals of {n_clips} clips")

    rated = rate_goals(goals, out, use_vlm=not args.no_vlm)
    for g in goals:
        g["vlm"] = rated.get(g["key"])
        g["ai_score"] = ai_score(g, g["vlm"])
    ranked = sorted(goals, key=lambda g: -g["ai_score"])
    assign_stars(ranked)
    with (out / "ai_stars.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["rank", "clip", "ai_stars", "ai_score", "make_score", "make_sec", "vlm_highlight", "description"])
        for n, g in enumerate(ranked, start=1):
            vlm = g["vlm"] or {}
            w.writerow([n, g["key"], g["stars"], g["ai_score"], g["score"], g["make"],
                        vlm.get("highlight_score", ""), vlm.get("description", "")])

    from .dataset_labels import load_labels
    labels = load_labels()
    if args.labels:
        extra = json.loads(args.labels.read_text())
        labels.update({k[len(args.label_prefix):]: v for k, v in extra.items() if k.startswith(args.label_prefix)})
    players, shooters = ({}, {}) if args.no_players else group_players(ranked, clips_root, detector, device, labels)
    if args.by_player and not shooters:
        log("--by-player: no player groups - the reel stays in game order")
    candidates = reel_candidates(ranked, labels)
    n_human = sum(1 for g in ranked if human_label(labels, g["key"]))
    log(f"reels pick from {len(candidates)} goals" + (f" ({n_human} labeled by you)" if n_human else ""))

    title = session_title(folder)
    seed = args.seed if args.seed is not None else int(re.sub(r"\D", "", title[1]) or 0) or 7
    stage_clips(ranked, REMOTION_DIR / "public" / "reels")
    music = stage_music(args.music, args.music_start, REMOTION_DIR / "public" / "music") if args.music else None
    previous = out / "summary.json"  # a --variants re-run keeps the other reels listed
    reels = json.loads(previous.read_text()).get("reels", {}) if previous.exists() else {}
    rendered = []
    for i, name in enumerate(n.strip() for n in args.variants.split(",")):
        props = build_variant(name, candidates, results, title, seed + i, args.count, args.spread,
                              shooters if args.by_player else None)
        if props is None:
            log(f"{name}: no goals to use - skipped")
            continue
        if music:
            props["music"] = music
        mp4 = out / "reels" / f"{name}{'_music' if music else ''}.mp4"
        log(f"rendering {name} ({len(props['clips'])} clips)...")
        render(props, mp4)
        contact_sheet(mp4)
        reels[name] = {"file": str(mp4), "clips": [c["file"].split("/", 1)[1] for c in props["clips"]]}
        rendered.append(mp4)

    if args.photos_album and rendered and sys.platform == "darwin":
        try:
            add_to_photos(rendered, args.photos_album)
            log(f"added {len(rendered)} reels to the Photos album \"{args.photos_album}\"")
        except (subprocess.SubprocessError, OSError) as e:
            log(f"could not add the reels to Photos ({e}) - they're still in {out / 'reels'}")

    summary = {
        "folder": str(folder), "videos": {k: {kk: v.get(kk) for kk in ("n_clips", "skipped")} for k, v in results.items()},
        "n_clips": n_clips, "n_goals": len(goals), "n_vlm_rated": len(rated),
        "stars": {s: sum(g["stars"] == s for g in ranked) for s in (5, 4, 3, 2, 1)},
        "players": players, "reels": reels, "minutes": round((time.time() - started) / 60, 1)}
    (out / "summary.json").write_text(json.dumps(summary, indent=1))
    write_ai_suggestions(ranked, results, reels, clips_root)
    from .catalog import update_after_run
    update_after_run(folder.parent, out, log=log)
    log(f"done in {summary['minutes']} min: {len(rendered)} reels in {out / 'reels'}")


if __name__ == "__main__":
    main()
