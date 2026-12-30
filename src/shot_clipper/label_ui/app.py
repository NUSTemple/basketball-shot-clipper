"""Local web UI for labeling shot-detection candidate clips as goal / no_goal,
and rating goal clips 1-5 stars (how good/highlight-worthy the make is).

Reads clip files from --clips-dir (default: $SHOT_CLIPPER_CLIPS_DIR, or the
folder where clip_shots.py writes candidate clips, one subfolder per source
video, shot_NNN.mp4 each) and reads/writes data/dataset/labels.json in this
repo as each clip is labeled. That labels.json file, together with the clips
it points at, is the goal/no_goal dataset - and, via stars, a ranked
shortlist of your best highlights (see shot-clipper-build-dataset --min-stars).

Usage:
    shot-clipper-label-ui [--clips-dir PATH] [--port 5050]
"""
import argparse
import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

from flask import (Flask, Response, abort, jsonify, render_template, request,
                    send_file, send_from_directory, stream_with_context)
from werkzeug.exceptions import HTTPException

try:
    from google.cloud import storage as gcs_storage
except ImportError:
    gcs_storage = None

from . import jobs
from .pipeline import CONFIGS_DIR, FILTER_MODEL_PATH, GROUND_TRUTH_DIR
from ..clip_shots import AI_SUGGESTIONS_FILENAME, PRELABEL_FILENAME, SCORES_FILENAME, load_timestamps
from ..contact_sheet import extract_thumbnail
from ..dataset_labels import VALID_LABELS, labels_path, load_labels, save_labels
from ..person_id import PLAYERS_FILENAME
from ..person_id.crops import crop_args, crop_path, cut_crop
from ..roster import add_player, load_roster, scorer_slug

DEFAULT_CLIPS_DIR = Path(os.environ.get(
    "SHOT_CLIPPER_CLIPS_DIR",
    "/Users/pengtan/Videos/20260725 Basketball Video/clips",
))
THUMBNAIL_CACHE_DIR = Path("data/thumbnails_cache")
# Local (not GCS-mounted) on purpose - it's a cache, fine to lose on
# restart, and a gcsfuse round-trip would defeat the point of caching. On
# Cloud Run that "local" filesystem is RAM-backed (the container runtime
# contract), and this cache had no eviction at all - it grew with every
# clip ever thumbnailed across the container's *entire* lifetime, not per
# request, until Library (which can show every clip ever cut, not just one
# video's batch) made that add up to real memory pressure. Capped, not
# just made bigger, since nothing bounds how many clips get thumbnailed
# over a container's lifetime.
THUMBNAIL_CACHE_MAX_BYTES = int(os.environ.get("SHOT_CLIPPER_THUMBNAIL_CACHE_MAX_MB", "300")) * 1024 * 1024
# where the in-app folder browser (/api/browse-dir) starts and stays confined
# to - both source videos and clip output normally live somewhere under here,
# so there's no reason the picker should ever wander into unrelated system
# folders (Docker's /root, /etc, /usr, ... or a native machine's full home
# directory clutter)
MEDIA_ROOT = Path(os.environ.get("SHOT_CLIPPER_MEDIA_ROOT", "/Users/pengtan/Videos"))
# per-scorer export bucket for clips with nobody tagged (see export_out_path)
NO_SCORER_FOLDER = "_no_scorer"

# Hosted multi-tenant mode: unset (the default) keeps every behavior below
# exactly as it's always been for the native/Docker single-user tool - one
# shared clips dir, one shared labels.json, no login. Set to "1" only in the
# GCP deployment, where the GCS-mounted DATA_ROOT holds every user's data
# side by side (DATA_ROOT/<user>/...) and Identity-Aware Proxy sits in front
# of Cloud Run verifying who's asking, so every path derived from a request
# has to be pinned under that caller's own subtree - nothing else stops one
# user's request from simply naming another user's files.
MULTI_USER = os.environ.get("SHOT_CLIPPER_MULTI_USER") == "1"
DATA_ROOT = Path(os.environ.get("SHOT_CLIPPER_DATA_ROOT", "/data"))
# One shared labels.json/roster.json for every account (see
# dataset_base_for_request(), _migrate_to_shared_dataset()) - not a
# per-account prefix like videos/clips, so it's exempt from their
# lifecycle delete rules (matchesPrefix: "videos/"/"clips/") and won't
# ever be swept up by either.
SHARED_DATA_DIR = DATA_ROOT / "shared" / "data"
# who can see /admin - the owner only, by default. Override with a
# comma-separated list if that ever needs to grow.
ADMIN_EMAILS = {e.strip() for e in
                os.environ.get("SHOT_CLIPPER_ADMIN_EMAILS", "tanpeng8847@gmail.com").split(",")
                if e.strip()}
# GCS bucket backing DATA_ROOT (same bucket, mounted at DATA_ROOT via
# gcsfuse) - set only in the hosted deployment. Uploads are gated on this:
# unset means there's no bucket to sign a URL against, so /upload and
# /api/uploads both just 404 rather than pretending to work.
GCS_BUCKET = os.environ.get("SHOT_CLIPPER_GCS_BUCKET", "")
# Set by cloudbuild.yaml from Cloud Build's $SHORT_SHA - shown in the
# sidebar so it's obvious at a glance which commit is actually deployed,
# after enough redeploy cycles where that stopped being obvious. Empty for
# local/native use and for a manual (non-triggered) Cloud Build run, where
# $SHORT_SHA has no git revision to report.
APP_VERSION = os.environ.get("SHOT_CLIPPER_VERSION", "")
UPLOAD_VIDEO_EXTS = {".mp4", ".mov"}
# Shared storage/cost budget across every account's raw uploaded videos
# combined (multi-user mode only - see _enforce_video_storage_cap). Once
# total usage is over this, the oldest videos are deleted automatically
# (oldest by upload time, regardless of whether they've been processed
# yet) right after each new upload, until back under the cap - a backstop
# on top of the bucket's own 14-day lifecycle rule for whoever's actually
# keeping footage around longer than that.
MAX_VIDEO_STORAGE_BYTES = int(os.environ.get("SHOT_CLIPPER_MAX_VIDEO_STORAGE_GB", "800")) * 1024 ** 3
_gcs_client = None


def _gcs():
    global _gcs_client
    if _gcs_client is None:
        _gcs_client = gcs_storage.Client()
    return _gcs_client


def _signing_credentials():
    """Cloud Run's default credentials carry a bearer token, not a private
    key, so blob.generate_signed_url() can't sign locally - it needs to be
    told explicitly to delegate to the IAM Credentials API's signBlob
    instead (which is what roles/iam.serviceAccountTokenCreator, granted to
    the runtime service account on itself, is actually for). refresh() is
    what populates service_account_email/token in the first place - an
    unrefreshed credentials object has neither."""
    import google.auth
    from google.auth.transport.requests import Request as GoogleAuthRequest
    creds, _ = google.auth.default()
    creds.refresh(GoogleAuthRequest())
    return creds

app = Flask(__name__)
app.config["CLIPS_DIR"] = DEFAULT_CLIPS_DIR


@app.errorhandler(HTTPException)
def handle_http_exception(e):
    return jsonify({"error": e.description}), e.code


def current_user() -> str | None:
    """Verified caller identity for this request, or None outside multi-user
    mode (there's only one user there: whoever's running the tool locally).
    Identity-Aware Proxy injects this header after verifying the caller
    against the allowlist configured on the Cloud Run service - IAP strips
    any such header an external caller tried to forge, so its presence here
    is trustworthy as long as ingress is actually locked to IAP-authenticated
    traffic (the deployment's job to guarantee, not this function's)."""
    if not MULTI_USER:
        return None
    email = request.headers.get("X-Goog-Authenticated-User-Email", "")
    email = email.removeprefix("accounts.google.com:")
    if not email:
        abort(401, "no verified identity - this deployment requires Identity-Aware Proxy")
    return email


def user_slug(email: str) -> str:
    """Filesystem-safe folder name for a user's data root."""
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", email)


def user_root() -> Path:
    """This request's own data root. Outside multi-user mode, everything
    lives at the process's working directory as it always has."""
    user = current_user()
    return (DATA_ROOT / user_slug(user)) if user else Path(".")


def clips_dir_for_request() -> Path:
    # Nested as clips/<user>/, not <user>/clips/ - keeps the bucket's
    # top-level "clips/" prefix stable so the lifecycle delete rule
    # (matchesPrefix: "clips/") keeps matching no matter how many users
    # exist. GCS lifecycle rules can't express a wildcard middle segment,
    # so the user segment has to nest *under* the fixed prefix the rule
    # targets, not wrap around it - same reasoning for media_root_for_request.
    #
    # This is where NEW clips get written (by /api/process-video and
    # /api/process-batch) - always the processing caller's own account,
    # regardless of whose video it was cut from. See review_clips_root()
    # for where clips get READ from, which is deliberately not this.
    return (DATA_ROOT / "clips" / user_slug(current_user())) if MULTI_USER else app.config["CLIPS_DIR"]


def review_clips_root() -> Path:
    """Every account's clips/ combined - Review and Library now show
    everyone's clips as one shared pool (see review_clips_root() callers:
    /api/clips, /api/label, /api/export-clips, /api/export-download,
    /api/clips/delete, /video/<path>, /thumbnail/<path>), not just the
    caller's own. A clip's path relative to this root is "<account_slug>/
    <video_stem>/shot_NNN.mp4" - that three-segment path is also its label
    key in the shared labels store (see dataset_base_for_request()), which
    is what keeps two different accounts' same-named clip (e.g. both
    happening to process the same source video) from colliding."""
    return (DATA_ROOT / "clips") if MULTI_USER else app.config["CLIPS_DIR"]


def configs_dir_for_request() -> Path:
    return (user_root() / "data" / "configs") if MULTI_USER else CONFIGS_DIR


def ground_truth_dir_for_request() -> Path:
    return (user_root() / "data" / "ground_truth") if MULTI_USER else GROUND_TRUTH_DIR


def media_root_for_request() -> Path:
    return (DATA_ROOT / "videos" / user_slug(current_user())) if MULTI_USER else MEDIA_ROOT


def _user_allowed_roots() -> list[Path]:
    """Every root this caller's own data can legitimately live under - videos/
    and clips/ nest the user segment under a fixed top-level prefix (see
    clips_dir_for_request/media_root_for_request), so they're not simply
    under user_root() the way configs/ground-truth/labels are."""
    slug = user_slug(current_user())
    return [user_root(), DATA_ROOT / "videos" / slug, DATA_ROOT / "clips" / slug]


def dataset_base_for_request() -> Path | None:
    """Passed straight to dataset_labels/roster's load/save functions -
    None keeps their own single-user default (data/dataset). Multi-user
    mode points every account at the same fixed SHARED_DATA_DIR, not each
    account's own user_root() - goal/no_goal labels, star ratings, scorer
    tags, and the player roster are one shared judgment per clip now that
    Review/Library pool every account's clips together (review_clips_root()),
    not a separate opinion kept per account. See _migrate_to_shared_dataset()
    for how each account's pre-existing labels/roster got folded in here."""
    return SHARED_DATA_DIR if MULTI_USER else None


def _migrate_to_shared_dataset() -> None:
    """One-time migration, run once at process startup (below, right after
    this def): before Review/Library pooled every account's clips
    together, each account had its own data/labels.json (and roster.json),
    keyed by "<video_stem>/shot_NNN.mp4" - unique within that one account's
    own clips/ folder, but not globally (two different accounts can each
    cut a same-named clip from the same source video, which had already
    happened in production by the time this shipped). Skipped entirely if
    SHARED_DATA_DIR/labels.json already exists, so this only ever runs
    once, the first time a container starts after this code lands - every
    account's existing entries are rekeyed as "<account_slug>/<video_stem>/
    shot_NNN.mp4" (their clip's actual path relative to the new shared
    review_clips_root()) and merged in, so nobody's already-reviewed labels
    silently vanish the moment clips start being pooled. Roster is a plain
    name list, so it's just unioned, no rekeying needed."""
    if not MULTI_USER:
        return
    shared_labels_path = SHARED_DATA_DIR / "labels.json"
    if shared_labels_path.exists() or not DATA_ROOT.is_dir():
        return

    merged_labels: dict = {}
    merged_players: list[str] = []
    for account_dir in DATA_ROOT.iterdir():
        if not account_dir.is_dir() or account_dir.name in {"videos", "clips", "models", "shared"}:
            continue
        slug = account_dir.name
        old_labels_path = account_dir / "data" / "labels.json"
        if old_labels_path.is_file():
            try:
                old_labels = json.loads(old_labels_path.read_text())
            except (OSError, json.JSONDecodeError):
                old_labels = {}
            for rel, entry in old_labels.items():
                merged_labels[f"{slug}/{rel}"] = entry
        old_roster_path = account_dir / "data" / "roster.json"
        if old_roster_path.is_file():
            try:
                players = json.loads(old_roster_path.read_text()).get("players", [])
            except (OSError, json.JSONDecodeError):
                players = []
            for p in players:
                if p not in merged_players:
                    merged_players.append(p)

    SHARED_DATA_DIR.mkdir(parents=True, exist_ok=True)
    shared_labels_path.write_text(json.dumps(merged_labels, indent=2, sort_keys=True))
    if merged_players:
        merged_players.sort(key=str.casefold)
        (SHARED_DATA_DIR / "roster.json").write_text(
            json.dumps({"players": merged_players}, indent=2))


_migrate_to_shared_dataset()


def require_admin() -> str:
    """Abort unless the caller is on the admin allowlist. Multi-user-only -
    the native/local tool has no concept of "other users' usage" to show."""
    if not MULTI_USER:
        abort(404)
    user = current_user()
    if user not in ADMIN_EMAILS:
        abort(403, "not authorized to view this page")
    return user


def resolve_within_user_root(path: Path) -> Path:
    """Refuse any path outside this caller's own data, in multi-user mode.
    The GCS mount holds every user's data side by side, so a request naming
    a path (a video, an export destination, a folder to browse) has to be
    checked explicitly - nothing about the filesystem layout does it for
    us. Checked against every root in _user_allowed_roots(), not just
    user_root() itself, since videos/clips deliberately nest the user
    segment the other way around (clips/<user>/, not <user>/clips/)."""
    resolved = path.resolve()
    if MULTI_USER and not any(resolved.is_relative_to(r.resolve()) for r in _user_allowed_roots()):
        abort(403, "path is outside your account's data")
    return resolved


def resolve_within_any_video_root(path: Path) -> Path:
    """Like resolve_within_user_root, but for source video paths only:
    Browse... and the Upload tab's video list now show every account's
    videos side by side (not just the caller's own), so a video someone
    picks to calibrate/process can legitimately live under any account's
    slug - not just their own. Confined to DATA_ROOT/videos/ as a whole
    (never anywhere else in the GCS mount), and everything this caller
    writes as a result - clips, configs, ground truth - still lands under
    their own root via clips_dir_for_request()/configs_dir_for_request()/
    ground_truth_dir_for_request(), never the other account's."""
    resolved = path.resolve()
    if MULTI_USER and not resolved.is_relative_to((DATA_ROOT / "videos").resolve()):
        abort(403, "path is outside the shared videos area")
    return resolved


def all_video_owners() -> list[str]:
    """Every account slug with a videos/ folder, for the account filter
    shown alongside the shared video listings."""
    videos_root = DATA_ROOT / "videos"
    if not videos_root.is_dir():
        return []
    return sorted(p.name for p in videos_root.iterdir() if p.is_dir())


def list_clips(clips_dir: Path):
    # Two recursive listings (rglob) rather than one iterdir() plus two
    # calls (is_file, glob) per video folder - on the hosted deployment
    # clips_dir is gcsfuse-mounted, where each separate call is its own GCS
    # API round-trip. Measured taking 1-3+ seconds once a real number of
    # video folders existed, directly blocking Review's first paint (that's
    # what "loading time too long" was). A prefix listing costs about the
    # same GCS-side however many subfolders it covers, so collapsing N+1
    # round-trips into 2 is the actual fix, not just caching a slow call.
    # Keyed by each video folder's path *relative to clips_dir*, not just
    # its bare name - when clips_dir is the shared review_clips_root(), that
    # relative path is "<account_slug>/<video_stem>", which is what keeps
    # two different accounts' identically-named video folders (already
    # happened in production once cross-account processing was possible)
    # from clobbering each other's scores/clip identity here.
    scores_by_video = _scores_by_video(clips_dir, SCORES_FILENAME)
    prelabels_by_video = _scores_by_video(clips_dir, PRELABEL_FILENAME)
    # {"clips": {name: {"stars", "reel", "scorer"}}} - a video that has this
    # file was fully rated by make-highlights, so Review may skip its clips
    # that need no person (ai_rated); a goal missing from it is just unrated
    ai_by_video = {k: v.get("clips", {}) for k, v in _scores_by_video(clips_dir, AI_SUGGESTIONS_FILENAME).items()}

    clips = []
    for clip_path in sorted(clips_dir.rglob("*.mp4")):
        video_key = str(clip_path.parent.relative_to(clips_dir))
        rel = f"{video_key}/{clip_path.name}"
        ai = ai_by_video.get(video_key, {}).get(clip_path.name) or {}
        clips.append({"path": rel, "video": video_key, "shot": clip_path.stem,
                      "filter_score": scores_by_video.get(video_key, {}).get(clip_path.name),
                      "prelabel_score": prelabels_by_video.get(video_key, {}).get(clip_path.name),
                      "ai_rated": video_key in ai_by_video, "ai_stars": ai.get("stars"),
                      "ai_reel": bool(ai.get("reel")), "ai_scorer": ai.get("scorer")})
    return clips


def _scores_by_video(clips_dir: Path, filename: str) -> dict[str, dict]:
    out = {}
    for scores_path in clips_dir.rglob(filename):
        video_key = str(scores_path.parent.relative_to(clips_dir))
        try:
            out[video_key] = json.loads(scores_path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
    return out


def resolve_within(clips_dir: Path, relpath: str) -> Path:
    full = (clips_dir / relpath).resolve()
    clips_dir_resolved = clips_dir.resolve()
    if not full.is_relative_to(clips_dir_resolved):
        abort(400, "invalid clip path")
    return full


def resolve_user_path(path_str: str) -> Path:
    """Users sometimes paste a file:// URL (e.g. dragged from a Finder
    window into a browser, or copied from an address bar) instead of a
    plain filesystem path - Path("file:///Users/...%20...") doesn't exist
    on disk even though the file does, which just looks like a confusing
    "not found" error. Try the literal input first (a real path can
    legitimately contain "%20" or start with "file"), and only fall back to
    stripping the file:// scheme and percent-decoding if that path doesn't
    actually exist.
    """
    literal = Path(path_str).expanduser()
    if literal.exists():
        return literal
    normalized = path_str
    if normalized.startswith("file://"):
        normalized = urlparse(normalized).path
    normalized = unquote(normalized)
    return Path(normalized).expanduser()


@app.get("/")
def index():
    return render_template("index.html", uploads_enabled=bool(GCS_BUCKET),
                            is_admin=current_user() in ADMIN_EMAILS,
                            app_version=APP_VERSION,
                            upload_exts=sorted(UPLOAD_VIDEO_EXTS),
                            multi_user=MULTI_USER)


@app.get("/v2")
def index_v2():
    """The v2 interface: the same data and APIs as /, organised around one
    week's session (This week / Add videos / Library)."""
    return render_template("v2.html", uploads_enabled=bool(GCS_BUCKET),
                           is_admin=current_user() in ADMIN_EMAILS,
                           app_version=APP_VERSION,
                           upload_exts=sorted(UPLOAD_VIDEO_EXTS),
                           multi_user=MULTI_USER)


@app.get("/api/v2/videos")
def api_v2_videos():
    """Source videos with everything the v2 "Add videos" page shows per row:
    hoop marked yet, the latest job for it (queued/running with progress, or
    how it ended) and how many clips it has. Hosted: the caller's own
    uploads. Local: the videos under ?folder= (the folder you chose)."""
    if GCS_BUCKET or MULTI_USER:
        root = media_root_for_request()
    else:
        folder = request.args.get("folder")
        if not folder:
            return jsonify({"videos": [], "folder": None})
        root = resolve_user_path(folder)
    if not root.is_dir():
        return jsonify({"videos": [], "folder": str(root)})
    latest: dict[str, dict] = {}
    all_jobs = jobs.list_jobs()
    if MULTI_USER:
        all_jobs = [j for j in all_jobs if j.get("user") == current_user()]
    for j in all_jobs:  # newest first: keep the first job seen per video
        if j.get("video"):
            latest.setdefault(Path(j["video"]).stem, j)
    clips_root = clips_dir_for_request()
    videos = []
    for f in sorted(root.rglob("*")):
        if not (f.is_file() and f.suffix.lower() in UPLOAD_VIDEO_EXTS) or f.name.startswith("."):
            continue
        job = latest.get(f.stem)
        job_view = None
        if job:
            job_view = {k: job.get(k) for k in ("id", "state", "message", "error", "n_makes", "n_kept")}
            job_view["pct"] = (job.get("scan_progress") or {}).get("pct")
            job_view["eta_s"] = (job.get("scan_progress") or {}).get("eta_s")
            if job.get("state") in ("queued", "running"):
                job_view["queue_position"] = jobs.get_queue_position(job["id"])
        clip_dir = clips_root / f.stem
        videos.append({
            "path": str(f), "name": f.name, "folder": str(f.parent.relative_to(root)) if f.parent != root else "",
            "size_display": _format_bytes(f.stat().st_size),
            "calibrated": (configs_dir_for_request() / f"{f.stem}.json").is_file(),
            "clips": len(list(clip_dir.glob("shot_*.mp4"))) if clip_dir.is_dir() else 0,
            "job": job_view,
        })
    return jsonify({"videos": videos, "folder": str(root)})


@app.get("/api/clips")
def api_clips():
    clips_dir = review_clips_root()
    if not clips_dir.is_dir():
        return jsonify({"error": f"clips dir not found: {clips_dir}"}), 404
    labels = load_labels(dataset_base_for_request())
    clips = list_clips(clips_dir)
    for c in clips:
        entry = labels.get(c["path"])
        c["label"] = entry["label"] if entry else None
        c["stars"] = entry.get("stars") if entry else None
        c["scorer"] = entry.get("scorer") if entry else None
        c["assist"] = entry.get("assist") if entry else None
        c["label_source"] = entry.get("source") if entry else None
    return jsonify({"clips_dir": str(clips_dir), "clips": clips})


@app.post("/api/label")
def api_label():
    body = request.get_json(force=True)
    clip = body.get("clip")
    label = body.get("label")
    if not clip:
        abort(400, "missing clip")
    if label is not None and label not in VALID_LABELS:
        abort(400, f"label must be one of {sorted(VALID_LABELS)} or null")

    clips_dir = review_clips_root()
    full = resolve_within(clips_dir, clip)
    if not full.is_file():
        abort(404, "clip not found")

    # Review's "accept the AI's suggestion" sends the goal, its stars and
    # scorer together - one labels.json write instead of three. The person
    # watched the clip and agreed, so it's their label (no "ai" source).
    stars, scorer = body.get("stars"), body.get("scorer")
    if (stars is not None or scorer is not None) and label != "goal":
        abort(400, "stars/scorer only go with label goal")
    if stars is not None and (not isinstance(stars, int) or not (1 <= stars <= 5)):
        abort(400, "stars must be an integer 1-5")
    if scorer is not None and (not isinstance(scorer, str) or not scorer.strip()):
        abort(400, "scorer must be a non-empty string")

    base = dataset_base_for_request()
    labels = load_labels(base)
    if label is None:
        labels.pop(clip, None)
    else:
        old = labels.get(clip, {})
        # a star rating only means something for a goal clip - dropping to
        # no_goal (or re-labeling) clears any previous rating
        entry = {"label": label, "labeled_at": datetime.now(timezone.utc).isoformat(),
                 "stars": old.get("stars") if label == "goal" else None}
        if label == "goal":
            for field in ("scorer", "assist"):  # keep a goal's tags across a re-click
                if old.get(field):
                    entry[field] = old[field]
        if stars is not None:
            entry["stars"] = stars
            entry["rated_at"] = entry["labeled_at"]
        if scorer is not None:
            entry["scorer"] = scorer.strip()
        labels[clip] = entry
    save_labels(labels, base)
    if scorer is not None:
        add_player(scorer.strip(), base)
    return jsonify({"ok": True})


# who decided a label: absent = a person in Review; "ai" = accepted in bulk
# from the AI's likely-miss suggestions. Training the AI must skip "ai"
# labels, or it would learn from its own guesses.
LABEL_SOURCES = {"ai"}


@app.post("/api/label-bulk")
def api_label_bulk():
    """Label many clips at once - Review's "mark hidden likely misses as
    Miss". One load/save of labels.json for the whole batch rather than one
    per clip: on the hosted app labels.json is a single object on the GCS
    mount, which only takes about one rewrite per second.

    A clip that already has a label is left alone - a bulk action never
    overrides a person's call. Relabeling one by hand later (/api/label)
    replaces the entry, dropping its source."""
    body = request.get_json(force=True)
    clips = body.get("clips")
    label = body.get("label")
    source = body.get("source")
    if not isinstance(clips, list) or not clips or not all(isinstance(c, str) for c in clips):
        abort(400, "clips must be a non-empty list of clip paths")
    if label not in VALID_LABELS:
        abort(400, f"label must be one of {sorted(VALID_LABELS)}")
    if source is not None and source not in LABEL_SOURCES:
        abort(400, f"source must be one of {sorted(LABEL_SOURCES)} or null")

    clips_dir = review_clips_root()
    for clip in clips:
        if not resolve_within(clips_dir, clip).is_file():
            abort(404, f"clip not found: {clip}")

    base = dataset_base_for_request()
    labels = load_labels(base)
    now = datetime.now(timezone.utc).isoformat()
    labeled = skipped = 0
    for clip in dict.fromkeys(clips):
        if labels.get(clip, {}).get("label"):
            skipped += 1
            continue
        stars = (body.get("stars") or {}).get(clip) if label == "goal" else None
        if stars is not None and not (isinstance(stars, int) and 1 <= stars <= 5):
            abort(400, "stars must map clip paths to integers 1-5")
        entry = {"label": label, "labeled_at": now, "stars": stars}
        if source:
            entry["source"] = source
        labels[clip] = entry
        labeled += 1
    if labeled:
        save_labels(labels, base)
    return jsonify({"ok": True, "labeled": labeled, "skipped": skipped})


@app.post("/api/star")
def api_star():
    """Rate a goal clip 1-5 stars (how good/highlight-worthy it is), or
    clear the rating with stars: null. Only valid on a clip already labeled
    goal - see shot-clipper-build-dataset --min-stars for using ratings to
    pick your best clips."""
    body = request.get_json(force=True)
    clip = body.get("clip")
    stars = body.get("stars")
    if not clip:
        abort(400, "missing clip")
    if stars is not None and (not isinstance(stars, int) or not (1 <= stars <= 5)):
        abort(400, "stars must be an integer 1-5, or null to clear")

    labels = load_labels(dataset_base_for_request())
    entry = labels.get(clip)
    if entry is None or entry["label"] != "goal":
        abort(400, "clip must be labeled goal before it can be rated")

    entry["stars"] = stars
    entry["rated_at"] = datetime.now(timezone.utc).isoformat()
    save_labels(labels, dataset_base_for_request())
    return jsonify({"ok": True})


def _tag_goal_clip(field: str, clip: str, value):
    """Shared validation/write for /api/scorer and /api/assist: both are a
    single string field on a goal-labeled clip, cleared with null."""
    if value is not None and not isinstance(value, str):
        abort(400, f"{field} must be a string, or null to clear")

    labels = load_labels(dataset_base_for_request())
    entry = labels.get(clip)
    if entry is None or entry["label"] != "goal":
        abort(400, f"clip must be labeled goal before it can be tagged with {field}")

    entry[field] = value.strip() or None if value else None
    save_labels(labels, dataset_base_for_request())


@app.post("/api/scorer")
def api_scorer():
    """Tag who scored a goal clip (or clear with scorer: null). Only valid
    on a clip already labeled goal - same pattern as /api/star. This is the
    manual source of truth an automated jersey/face suggester could
    eventually feed into (see docs/PLAYER_IDENTIFICATION.md), not built yet."""
    body = request.get_json(force=True)
    clip = body.get("clip")
    if not clip:
        abort(400, "missing clip")
    _tag_goal_clip("scorer", clip, body.get("scorer"))
    return jsonify({"ok": True})


@app.post("/api/assist")
def api_assist():
    """Tag who assisted a goal clip (or clear with assist: null) - same
    pattern as /api/scorer, sharing the same roster of player names."""
    body = request.get_json(force=True)
    clip = body.get("clip")
    if not clip:
        abort(400, "missing clip")
    _tag_goal_clip("assist", clip, body.get("assist"))
    return jsonify({"ok": True})


@app.get("/api/roster")
def api_roster():
    return jsonify({"players": load_roster(dataset_base_for_request())})


@app.post("/api/roster")
def api_add_player():
    body = request.get_json(force=True)
    name = body.get("name")
    if not name or not isinstance(name, str) or not name.strip():
        abort(400, "missing player name")
    return jsonify({"players": add_player(name, dataset_base_for_request())})


@app.get("/api/players")
def api_players():
    """Goals grouped by who scored, per session, from the _players.json files
    shot-clipper-players writes next to the clips (see person_id/scan.py),
    with each clip's current label/scorer. Largest groups first, newest
    session first."""
    clips_dir = review_clips_root()
    if not clips_dir.is_dir():
        return jsonify({"sessions": []})
    labels = load_labels(dataset_base_for_request())
    groups, embs = {}, {}
    for players_path in clips_dir.rglob(PLAYERS_FILENAME):
        try:
            data = json.loads(players_path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        video_key = str(players_path.parent.relative_to(clips_dir))
        for name, info in sorted(data.get("clips", {}).items()):
            gid = info.get("group")
            if not gid or not (players_path.parent / name).is_file():
                continue
            g = groups.setdefault(gid, {"id": gid, "session": gid.rsplit("-", 1)[0],
                                        "suggested": info.get("suggested"), "how": info.get("suggested_how"),
                                        "confidence": info.get("confidence"), "clips": []})
            path = f"{video_key}/{name}"
            entry = labels.get(path) or {}
            g["clips"].append({"path": path, "label": entry.get("label"), "stars": entry.get("stars"),
                               "scorer": entry.get("scorer"), "crop": bool(info.get("box")),
                               "area": _box_area(info.get("box"))})
            if info.get("emb"):
                embs[path] = info["emb"]
    sessions = {}
    for g in groups.values():
        sessions.setdefault(g["session"], []).append(g)
    out = []
    for s, gs in sorted(sessions.items(), reverse=True):
        gs = sorted(gs, key=lambda g: (-len(g["clips"]), g["id"]))
        today = rank_names_today(gs, embs)  # also sets each AI group's "likely" (Who came)
        cards = build_cards(gs)
        rank_names_today(cards, embs)
        rank_names_per_clip(cards, embs)
        out.append({"session": s, "today": today, "groups": gs, "cards": cards})
    return jsonify({"sessions": out})


def _box_area(box) -> int:
    """Pixel area of a shooter box [x1, y1, x2, y2]; 0 when missing. Who came
    shows each group's biggest crops - a bigger box is a closer, clearer
    look at the person."""
    try:
        x1, y1, x2, y2 = (float(v) for v in box)
    except (TypeError, ValueError):
        return 0
    return max(0, round((x2 - x1) * (y2 - y1)))


def build_cards(groups: list[dict]) -> list[dict]:
    """The Players tab's cards. One card per name given this session, holding
    every goal with that scorer - so a clip renamed from one person to another
    moves to the other card, and the AI splitting one player into several
    groups stops mattering once they are named. Goals nobody named stay in
    what is left of their AI group, with "hint": the name most of that group's
    named goals got (Who came names 3 goals of a group; the rest is then one
    Confirm). Named cards first by goal count, then unnamed groups - those
    with a hint first (one click each), then by size."""
    named: dict[str, dict] = {}
    rest = []
    for g in groups:
        left, given = [], {}
        for c in g["clips"]:
            if c.get("scorer") and c.get("label") == "goal":
                card = named.setdefault(c["scorer"], {"id": f"name:{c['scorer']}", "name": c["scorer"], "clips": []})
                card["clips"].append(c)
                given[c["scorer"]] = given.get(c["scorer"], 0) + 1
            else:
                left.append(c)
        if any(c.get("label") != "no_goal" for c in left):
            hint = max(given, key=given.get) if given else None
            rest.append({**g, "clips": left, "hint": hint})
    return (sorted(named.values(), key=lambda c: (-len(c["clips"]), c["name"]))
            + sorted(rest, key=lambda g: (g["hint"] is None, -sum(c.get("label") != "no_goal" for c in g["clips"]),
                                          g["id"])))


def rank_names_per_clip(cards: list[dict], embs: dict, k: int = 3) -> None:
    """Each clip's own "likely": the k names whose goals (other than this one)
    look most like it - what the tap-a-photo menu offers first when a single
    goal is in the wrong card."""
    import numpy as np

    named = [(c["path"], c["scorer"]) for card in cards for c in card["clips"]
             if c.get("scorer") and c.get("label") == "goal" and c["path"] in embs]
    if not named:
        return
    paths = [p for p, _ in named]
    who = np.array([n for _, n in named])
    vecs = np.array([embs[p] for p in paths], dtype=np.float32)
    vecs /= np.linalg.norm(vecs, axis=1, keepdims=True) + 1e-9
    for card in cards:
        for c in card["clips"]:
            if c["path"] not in embs:
                continue
            v = np.asarray(embs[c["path"]], dtype=np.float32)
            sims = vecs @ (v / (np.linalg.norm(v) + 1e-9))
            best: dict[str, float] = {}
            for i in np.argsort(-sims):
                if paths[i] == c["path"]:
                    continue
                best.setdefault(str(who[i]), float(sims[i]))
                if len(best) == k:
                    break
            c["likely"] = list(best)


def rank_names_today(groups: list[dict], embs: dict) -> list[str]:
    """Names already given in this session (most goals first), and on each
    group a "likely" list: the 3 of those names whose confirmed goals look
    most like the group (re-ID embeddings) - name one group, and the others
    by the same person float to the top. On 2026-11-22 the right name was in
    the top 3 for ~75% of groups once two goals per player were named."""
    import numpy as np

    named: dict[str, list] = {}
    for g in groups:
        for c in g["clips"]:
            if c.get("scorer") and c.get("label") == "goal" and c["path"] in embs:
                named.setdefault(c["scorer"], []).append(embs[c["path"]])
    today = sorted(named, key=lambda n: -len(named[n]))
    if not named:
        return today
    names = list(named)
    cent = np.array([np.mean(named[n], axis=0) for n in names], dtype=np.float32)
    cent /= np.linalg.norm(cent, axis=1, keepdims=True) + 1e-9
    for g in groups:
        vecs = [embs[c["path"]] for c in g["clips"] if c["path"] in embs]
        if not vecs:
            continue
        v = np.mean(vecs, axis=0).astype(np.float32)
        sims = cent @ (v / (np.linalg.norm(v) + 1e-9))
        g["likely"] = [names[i] for i in np.argsort(-sims)[:3]]
    return today


@app.post("/api/players/name")
def api_players_name():
    """Name the shooter of several goal clips at once - Players' "confirm
    this group". One write. A clip still unlabeled becomes a goal tagged
    source "ai" (the AI called it a make; training ignores AI labels); a
    clip a person marked as a miss is left alone. The name joins the roster."""
    body = request.get_json(force=True)
    clips = body.get("clips")
    name = body.get("name")
    if not isinstance(clips, list) or not clips or not all(isinstance(c, str) for c in clips):
        abort(400, "clips must be a non-empty list of clip paths")
    if not isinstance(name, str) or not name.strip():
        abort(400, "missing player name")
    name = name.strip()
    clips_dir = review_clips_root()
    for c in clips:
        if not resolve_within(clips_dir, c).is_file():
            abort(404, f"no such clip: {c}")
    base = dataset_base_for_request()
    labels = load_labels(base)
    named, skipped = 0, 0
    for c in clips:
        entry = labels.get(c)
        if entry is None:
            entry = labels[c] = {"label": "goal", "source": "ai"}
        if entry.get("label") != "goal":
            skipped += 1
            continue
        entry["scorer"] = name
        named += 1
    save_labels(labels, base)
    add_player(name, base)
    return jsonify({"ok": True, "named": named, "skipped": skipped})


def export_out_path(dest: Path, clip_rel: str, entry: dict, group_by_scorer: bool) -> Path:
    """Where one exported clip lands under `dest`.

    Flat by default: <video>__shot_NNN[_Nstar][_Scorer].mp4, matching
    shot-clipper-build-dataset, so clips from different source videos can't
    collide in one folder. With group_by_scorer, each scorer gets their own
    subfolder instead - which is how a per-player cut actually survives the
    trip into a video editor, since CapCut and friends turn an imported
    folder's subfolders into separate media bins. The scorer suffix is
    dropped in that mode: the folder already says whose clip this is, and
    repeating it in every filename just makes them harder to scan.
    """
    is_goal = entry.get("label") == "goal"
    stars = entry.get("stars") if is_goal else None
    scorer = entry.get("scorer") if is_goal else None
    base = Path(clip_rel.replace("/", "__")).stem
    suffix = f"_{stars}star" if stars else ""
    if group_by_scorer:
        # everything that isn't a tagged goal (untagged goals, no_goal,
        # unlabeled) shares one bucket rather than silently landing loose in
        # dest/, where it'd be indistinguishable from a real player folder
        return dest / (scorer_slug(scorer) if scorer else NO_SCORER_FOLDER) / f"{base}{suffix}.mp4"
    suffix += f"_{scorer_slug(scorer)}" if scorer else ""
    return dest / f"{base}{suffix}.mp4"


@app.post("/api/export-clips")
def api_export_clips():
    """Export a hand-picked list of clips (e.g. selected in the Library
    grid) into an arbitrary destination folder for further processing - for
    a specific selection rather than the whole labeled dataset. Naming and
    layout come from export_out_path(); pass "group_by_scorer": true for one
    subfolder per player. Symlinks by default (matches build_dataset.py);
    pass "copy": true to copy real files instead (needed if the destination
    will be used somewhere the clips folder isn't reachable, e.g. an
    external drive or a different machine)."""
    body = request.get_json(force=True)
    clip_paths = body.get("clips")
    dest_str = body.get("dest")
    copy = bool(body.get("copy"))
    group_by_scorer = bool(body.get("group_by_scorer"))
    if not clip_paths or not isinstance(clip_paths, list):
        abort(400, "missing clips")
    if not dest_str:
        abort(400, "missing dest")

    clips_dir = review_clips_root()
    dest = resolve_within_user_root(resolve_user_path(dest_str))
    dest.mkdir(parents=True, exist_ok=True)

    labels = load_labels(dataset_base_for_request())
    numbered = bool(body.get("numbered"))
    exported, missing, folders = [], [], set()
    copied_instead = False
    for i, clip_rel in enumerate(clip_paths, 1):
        src = resolve_within(clips_dir, clip_rel)
        if not src.is_file():
            missing.append(clip_rel)
            continue
        out_path = export_out_path(dest, clip_rel, labels.get(clip_rel, {}), group_by_scorer)
        if numbered:  # keeps the order you chose (best first) in any editor
            out_path = out_path.with_name(f"{i:02d}_{out_path.name}")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        if out_path.exists() or out_path.is_symlink():
            out_path.unlink()
        if copy:
            shutil.copy2(src, out_path)
        else:
            try:
                out_path.symlink_to(src.resolve())
            except OSError:
                # Windows only lets you create symlinks with Developer Mode
                # on or as admin - neither is something this app can grant
                # itself, and failing the whole export over it would be
                # worse than quietly falling back to real copies (reported
                # back so the UI can say the export got bigger than asked).
                shutil.copy2(src, out_path)
                copied_instead = True
        exported.append(out_path.name)
        if out_path.parent != dest:
            folders.add(out_path.parent.name)

    return jsonify({"ok": True, "exported": len(exported), "missing": missing,
                    "dest": str(dest), "folders": sorted(folders),
                    "copied_instead": copied_instead})


class _QueueWriter:
    """A minimal file-like object zipfile.ZipFile can write into that hands
    each chunk off through a bounded queue instead of accumulating
    anything - no seek() (zipfile probes for one and falls back to its
    non-seekable/streaming mode, using a trailing data descriptor per
    entry instead of a pre-computed size/CRC in the local header, which
    every mainstream unzip tool and browser already supports)."""
    def __init__(self, q):
        self._q = q
        self._pos = 0

    def write(self, data):
        data = bytes(data)
        self._q.put(data)
        self._pos += len(data)
        return len(data)

    def tell(self):
        return self._pos

    def flush(self):
        pass


def _stream_zip(resolved):
    """Generator yielding a ZIP's bytes as zipfile produces them, built in
    a background thread feeding a small bounded queue - not accumulated in
    an io.BytesIO() first. A "select all" export can now span every
    account's pooled clips (potentially hundreds of files, easily
    hundreds of MB to low GBs), and building that fully in memory before
    sending back a single byte is exactly the kind of unbounded-memory
    operation this container has already been OOM-killed by once
    (thumbnail generation) - proportionally more likely now that exports
    aren't bounded to one account's own footage. `resolved` is a list of
    (src_path, arcname) pairs, already validated/resolved by the caller -
    resolve_within()'s abort() has to happen before this generator starts
    (in the request thread), not inside the background thread here, since
    an HTTPException raised after streaming has already begun can't turn
    into a proper 400 response anymore."""
    q: queue.Queue = queue.Queue(maxsize=8)
    DONE = object()

    def produce():
        try:
            with zipfile.ZipFile(_QueueWriter(q), "w", zipfile.ZIP_STORED) as zf:
                for src, arcname in resolved:
                    zf.write(src, arcname)
        finally:
            q.put(DONE)

    threading.Thread(target=produce, daemon=True).start()
    while True:
        chunk = q.get()
        if chunk is DONE:
            break
        yield chunk


@app.post("/api/export-download")
def api_export_download():
    """Package a hand-picked selection of clips into a ZIP and hand it back
    as a browser download - the hosted deployment's answer to
    /api/export-clips's "copy into a destination folder" flow, which only
    makes sense when that folder is on the same machine as the server.
    There's nowhere useful for a folder path to point to here, so this
    skips the whole dest/copy/symlink question and just streams a file
    back. Same naming/layout as /api/export-clips (export_out_path with an
    empty dest gives the bare relative path)."""
    body = request.get_json(force=True)
    clip_paths = body.get("clips")
    group_by_scorer = bool(body.get("group_by_scorer"))
    if not clip_paths or not isinstance(clip_paths, list):
        abort(400, "missing clips")

    clips_dir = review_clips_root()
    labels = load_labels(dataset_base_for_request())
    numbered = bool(body.get("numbered"))
    resolved = []
    for i, clip_rel in enumerate(clip_paths, 1):
        src = resolve_within(clips_dir, clip_rel)
        if src.is_file():
            out = export_out_path(Path(""), clip_rel, labels.get(clip_rel, {}), group_by_scorer)
            if numbered:  # keeps the order you chose (best first) in any editor
                out = out.with_name(f"{i:02d}_{out.name}")
            resolved.append((src, str(out)))

    stamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
    name = body.get("name")
    filename = (f"{scorer_slug(name)}-highlights-{stamp}.zip" if isinstance(name, str) and name.strip()
                else f"shot-clipper-export-{stamp}.zip")
    resp = Response(stream_with_context(_stream_zip(resolved)), mimetype="application/zip")
    # a player's name can be Chinese: plain filename= must stay ASCII
    resp.headers["Content-Disposition"] = (f'attachment; filename="shot-clipper-export-{stamp}.zip"; '
                                           f"filename*=UTF-8''{quote(filename)}")
    return resp


@app.post("/api/clips/delete")
def api_delete_clips():
    """Permanently delete a hand-picked selection of clips (same selection
    mechanism the Library grid already uses for export) - removes the clip
    file itself, its label entry, and its cached thumbnail so a stale
    thumbnail can't linger under a since-reused digest."""
    body = request.get_json(force=True)
    clip_paths = body.get("clips")
    if not clip_paths or not isinstance(clip_paths, list):
        abort(400, "missing clips")

    clips_dir = review_clips_root()
    labels = load_labels(dataset_base_for_request())
    deleted, missing = [], []
    for clip_rel in clip_paths:
        clip_path = resolve_within(clips_dir, clip_rel)
        if not clip_path.is_file():
            missing.append(clip_rel)
            continue
        digest = hashlib.sha1(str(clip_path.resolve()).encode()).hexdigest()
        clip_path.unlink()
        labels.pop(clip_rel, None)
        (THUMBNAIL_CACHE_DIR / f"{digest}.jpg").unlink(missing_ok=True)
        deleted.append(clip_rel)
    save_labels(labels, dataset_base_for_request())

    return jsonify({"ok": True, "deleted": len(deleted), "missing": missing})


def _osascript_choose(kind: str, prompt: str) -> dict:
    """Run a native macOS "choose file"/"choose folder" dialog and return the
    selected path - lets the UI offer a real file picker instead of a text
    field to paste a path into (which is how a copied file:// URL or a typo
    creates a confusing "not found" error). Blocks this request's thread
    until the user responds; app.run(threaded=True) keeps the rest of the
    app responsive meanwhile. Only available when running natively on macOS
    with osascript on PATH - the plain text inputs remain a fallback
    everywhere else (Docker, other OSes)."""
    if shutil.which("osascript") is None:
        abort(400, "native file picker needs macOS (osascript not found) - type/paste the path instead")
    verb = "choose file" if kind == "file" else "choose folder"
    type_clause = ' of type {"public.movie"}' if kind == "file" else ""
    safe_prompt = prompt.replace('"', "")
    script = f'POSIX path of ({verb} with prompt "{safe_prompt}"{type_clause})'
    result = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
    if result.returncode != 0:
        if "User canceled" in result.stderr:
            return {"cancelled": True}
        abort(500, f"picker failed: {result.stderr.strip()}")
    return {"path": result.stdout.strip()}


@app.post("/api/pick-video")
def api_pick_video():
    return jsonify(_osascript_choose("file", "Select a video"))


@app.post("/api/pick-folder")
def api_pick_folder():
    body = request.get_json(silent=True) or {}
    return jsonify(_osascript_choose("folder", body.get("prompt", "Select a folder")))


@app.get("/api/browse-dir")
def api_browse_dir():
    """List one directory's contents server-side, for the in-app folder
    browser modal - a fallback for wherever the native macOS picker
    (/api/pick-video, /api/pick-folder) can't work, since osascript only
    exists on macOS and can never run inside the Docker container. Doesn't
    expose anything a user couldn't already reach by typing an arbitrary
    path into the clips-folder/video-path fields directly - this just makes
    finding that path interactive instead of requiring you to know it
    upfront. kind="video" also lists .mp4/.mov files (to browse into and
    pick one); kind="folder" (default) only lists subdirectories.

    Multi-user mode roots this at the shared videos/ folder, not just the
    caller's own slug under it - everyone's uploads are meant to be
    browsable here now, so a duplicate someone else already uploaded can
    actually be found. A fresh browse (no ?path yet) defaults to that same
    shared root - listing every account as a folder to step into - rather
    than the caller's own slug, matching the Upload tab's video list
    (which defaults to every account too); ?user=<slug> jumps straight
    into one account instead. Navigating up/into other folders is only
    ever stopped at videos/ itself, never at the caller's own subtree."""
    own_media_root = media_root_for_request()
    if MULTI_USER:
        own_media_root.mkdir(parents=True, exist_ok=True)
        root = (DATA_ROOT / "videos").resolve()
    else:
        root = own_media_root.resolve() if own_media_root.is_dir() else None

    user_filter = request.args.get("user")
    if user_filter and MULTI_USER:
        start_root = DATA_ROOT / "videos" / user_filter
    elif MULTI_USER:
        start_root = root
    else:
        start_root = own_media_root
    if start_root.is_dir():
        default_start = str(start_root)
    else:
        default_start = str(root) if root else str(Path.home())
    path_str = request.args.get("path") or default_start
    kind = request.args.get("kind", "folder")
    current = resolve_user_path(path_str)
    if current.is_file():
        current = current.parent
    if not current.is_dir():
        abort(400, f"not a folder: {current}")
    current = current.resolve()

    if root and not current.is_relative_to(root):
        current = root  # never wander outside the shared videos root

    video_exts = {".mp4", ".mov"}
    dirs, files = [], []
    try:
        children = sorted(current.iterdir(), key=lambda p: p.name.lower())
    except PermissionError:
        abort(403, f"permission denied: {current}")
    for child in children:
        if child.name.startswith("."):
            continue
        try:
            if child.is_dir():
                dirs.append(child.name)
            elif kind == "video" and child.suffix.lower() in video_exts:
                files.append(child.name)
        except OSError:
            continue

    parent = None
    if current.parent != current and (root is None or current != root):
        parent = str(current.parent)
    return jsonify({"path": str(current), "parent": parent, "dirs": dirs, "files": files,
                     "root": str(root) if root else None,
                     "owners": all_video_owners() if MULTI_USER else []})


@app.get("/upload")
def upload_page():
    """A page to get a video from the user's own machine into whichever
    storage backs this deployment - only meaningful when running against a
    real GCS bucket (SHOT_CLIPPER_GCS_BUCKET set): the native/local tool
    already has direct filesystem access via Browse.../the folder picker,
    so there's nothing for this page to do there."""
    if not GCS_BUCKET:
        abort(404, "uploads aren't configured for this deployment - "
                    "run natively/in Docker and use Browse... instead")
    return render_template("upload.html")


def _find_duplicate_video(name: str, size) -> dict | None:
    """Look for a video already sitting under the shared videos area with
    this exact filename and byte size - flagged back to the uploader as a
    heads-up, not a block, since a legitimate re-upload (retry, re-encode
    kept under the same name) is also possible. Checked across every
    account's own folder in multi-user mode - not just the uploader's -
    since the point is catching a video someone *else* already uploaded,
    which per-account listings could never surface."""
    if not isinstance(size, int):
        return None
    owners = all_video_owners() if MULTI_USER else [None]
    for owner in owners:
        search_root = (DATA_ROOT / "videos" / owner) if MULTI_USER else MEDIA_ROOT
        if not search_root.is_dir():
            continue
        for f in search_root.rglob(name):
            try:
                if f.is_file() and f.stat().st_size == size:
                    return {"owner": owner, "path": str(f.relative_to(search_root)),
                             "size_display": _format_bytes(size)}
            except OSError:
                continue
    return None


def _enforce_video_storage_cap() -> list[str]:
    """Delete the oldest raw uploaded videos - oldest by file mtime, across
    every account's videos/ folder, regardless of processing status - until
    total usage is back at or under MAX_VIDEO_STORAGE_BYTES. Multi-user
    only: native/local use has no shared bucket budget to protect, and
    MEDIA_ROOT there is often a user's own external drive, not disposable
    storage. Returns the paths (relative to videos/) of whatever got
    deleted, for the caller to report back."""
    if not MULTI_USER:
        return []
    videos_root = DATA_ROOT / "videos"
    if not videos_root.is_dir():
        return []
    files = []
    for f in videos_root.rglob("*"):
        if f.is_file() and f.suffix.lower() in UPLOAD_VIDEO_EXTS:
            try:
                files.append((f.stat().st_mtime, f.stat().st_size, f))
            except OSError:
                continue
    total = sum(size for _, size, _ in files)
    if total <= MAX_VIDEO_STORAGE_BYTES:
        return []
    files.sort(key=lambda t: t[0])  # oldest first

    deleted = []
    for _mtime, size, f in files:
        if total <= MAX_VIDEO_STORAGE_BYTES:
            break
        try:
            rel = str(f.relative_to(videos_root))
            f.unlink()
        except OSError:
            continue
        total -= size
        deleted.append(rel)
    return deleted


@app.post("/api/uploads")
def api_create_upload():
    """Mint a short-lived signed URL so the browser can PUT a video
    straight to GCS - bypassing Cloud Run's ~32MiB request body limit and
    the app's own compute time entirely, which matters for anything video-
    sized and especially for a 20GB source file. The app never sees the
    bytes; it only ever names where they should land."""
    if not GCS_BUCKET:
        abort(404, "uploads aren't configured for this deployment")
    body = request.get_json(force=True)
    filename = body.get("filename")
    content_type = body.get("content_type") or "video/mp4"
    if not filename or not isinstance(filename, str):
        abort(400, "missing filename")
    # Path(...).name strips any directory components a client might send -
    # the upload always lands under today's date, never wherever the
    # filename's own path components would put it.
    safe_name = Path(filename).name
    if Path(safe_name).suffix.lower() not in UPLOAD_VIDEO_EXTS:
        abort(400, f"only {sorted(UPLOAD_VIDEO_EXTS)} files are supported")

    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    target = media_root_for_request() / date_str / "uploads" / safe_name
    try:
        blob_name = str(target.relative_to(DATA_ROOT))
    except ValueError:
        abort(500, "upload target isn't under the GCS-mounted data root - misconfigured deployment")

    duplicate = _find_duplicate_video(safe_name, body.get("size"))

    creds = _signing_credentials()
    blob = _gcs().bucket(GCS_BUCKET).blob(blob_name)
    upload_url = blob.generate_signed_url(
        version="v4", expiration=timedelta(hours=2), method="PUT", content_type=content_type,
        service_account_email=creds.service_account_email, access_token=creds.token,
    )
    return jsonify({"upload_url": upload_url, "path": str(target), "content_type": content_type,
                     "duplicate": duplicate})


@app.post("/api/uploads/complete")
def api_upload_complete():
    """Called by the browser right after a signed-URL PUT actually
    finishes - the app never sees the upload traffic itself (see
    /api/uploads), so this is the only hook it gets for "a video just
    landed". Runs the shared storage cap check here, every time - see
    _enforce_video_storage_cap."""
    if not GCS_BUCKET:
        abort(404, "uploads aren't configured for this deployment")
    return jsonify({"deleted": _enforce_video_storage_cap()})


@app.get("/api/uploaded-videos")
def api_uploaded_videos():
    """List already-uploaded videos, grouped by date folder - so an
    unwanted or duplicate upload can be cleaned up without waiting on the
    14-day lifecycle delete. Multi-user mode lists every account's videos
    side by side (each group tagged with its owner slug), not just the
    caller's own - narrow it to one account with ?user=<slug>, same slug
    the account filter dropdown and /admin both use."""
    if not GCS_BUCKET:
        abort(404, "uploads aren't configured for this deployment")
    own_owner = user_slug(current_user()) if MULTI_USER else None
    user_filter = request.args.get("user") if MULTI_USER else None
    owners = [user_filter] if user_filter else (all_video_owners() if MULTI_USER else [None])

    groups = []
    for owner in owners:
        media_root = (DATA_ROOT / "videos" / owner) if MULTI_USER else MEDIA_ROOT
        if not media_root.is_dir():
            continue
        for date_dir in sorted((p for p in media_root.iterdir() if p.is_dir()), reverse=True):
            videos = []
            for f in sorted(date_dir.rglob("*")):
                if f.is_file() and f.suffix.lower() in UPLOAD_VIDEO_EXTS:
                    videos.append({
                        "path": str(f.relative_to(media_root)),
                        "name": f.name,
                        "size_display": _format_bytes(f.stat().st_size),
                    })
            if videos:
                groups.append({"folder": date_dir.name, "owner": owner, "videos": videos})
    groups.sort(key=lambda g: (g["folder"], g["owner"] or ""), reverse=True)
    return jsonify({"groups": groups, "owners": all_video_owners() if MULTI_USER else [],
                     "own_owner": own_owner})


@app.post("/api/uploaded-videos/delete")
def api_delete_uploaded_video():
    """Delete one uploaded video, or an entire date folder (and everything
    under it - the folder's own uploads/ subfolder included), from this
    account's own video root. resolve_within() confines the path to
    media_root_for_request() - this caller's own root - so this can never
    reach another user's videos or anything outside the videos/ area,
    regardless of what path a request names. That containment is
    deliberately *not* relaxed the way viewing/browsing videos was -
    seeing everyone's uploads to spot a duplicate is one thing, deleting
    someone else's footage from that shared list is another."""
    if not GCS_BUCKET:
        abort(404, "uploads aren't configured for this deployment")
    body = request.get_json(force=True)
    rel = body.get("path")
    if not rel:
        abort(400, "missing path")
    target = resolve_within(media_root_for_request(), rel)
    if not target.exists():
        abort(404, "not found")
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()
    return jsonify({"ok": True})


@app.post("/api/clips-dir")
def api_set_clips_dir():
    """Change which folder the app browses/labels and cuts new clips into.
    Creates the folder if it doesn't exist yet (e.g. starting a fresh
    project) - browsing just shows "no clips found" until something's cut
    there.

    Not available in multi-user mode: there, the clips dir is always
    user_root()/clips - letting a request redirect it to an arbitrary path
    would be a way to point one user's session at another user's data."""
    if MULTI_USER:
        abort(400, "clips_dir is fixed per account in this deployment")
    body = request.get_json(force=True)
    clips_dir_str = body.get("clips_dir")
    if not clips_dir_str:
        abort(400, "missing clips_dir")
    clips_dir = resolve_user_path(clips_dir_str).resolve()
    clips_dir.mkdir(parents=True, exist_ok=True)
    app.config["CLIPS_DIR"] = clips_dir
    return jsonify({"ok": True, "clips_dir": str(clips_dir)})


@app.get("/api/calibrate-frame")
def api_calibrate_frame():
    """Extract one representative frame from a video (a still, via ffmpeg -
    no `ml` extras needed, unlike shot-clipper-calibrate's OpenCV window, so
    this works in Docker too) for the in-browser hoop-calibration UI to draw
    a box on. Cached like thumbnails, keyed by video + timestamp."""
    video_path_str = request.args.get("video")
    if not video_path_str:
        abort(400, "missing video")
    video_path = resolve_within_any_video_root(resolve_user_path(video_path_str))
    if not video_path.is_file():
        abort(400, f"video not found: {video_path}")

    from .pipeline import probe_video
    meta = probe_video(video_path)
    duration = meta.get("duration_s")
    t = request.args.get("t", type=float)
    if t is None:
        t = duration / 2 if duration else 1.0

    digest = hashlib.sha1(f"{video_path.resolve()}::{t:.2f}".encode()).hexdigest()
    out_path = (THUMBNAIL_CACHE_DIR / f"calib_{digest}.jpg").resolve()
    if not out_path.is_file():
        out_path.parent.mkdir(parents=True, exist_ok=True)
        cmd = ["ffmpeg", "-y", "-ss", f"{max(0.0, t):.2f}", "-i", str(video_path),
               "-frames:v", "1", "-q:v", "2", str(out_path)]
        result = subprocess.run(cmd, capture_output=True)
        if result.returncode != 0:
            abort(500, "could not extract a frame from this video")
    return send_from_directory(out_path.parent, out_path.name, conditional=True)


@app.post("/api/save-calibration")
def api_save_calibration():
    """Save a hoop calibration drawn in the browser - the same
    data/configs/<video>.json shot-clipper-calibrate writes, minus the
    frame_index field (meaningless here since the frame came from a
    timestamp, not a frame count; detection only ever reads hoop_bbox_norm)."""
    body = request.get_json(force=True)
    video_path_str = body.get("video")
    bbox = body.get("hoop_bbox_norm")
    frame_width = body.get("frame_width")
    frame_height = body.get("frame_height")
    if not video_path_str:
        abort(400, "missing video")
    if not (isinstance(bbox, list) and len(bbox) == 4):
        abort(400, "missing or invalid hoop_bbox_norm")
    video_path = resolve_within_any_video_root(resolve_user_path(video_path_str))
    if not video_path.is_file():
        abort(400, f"video not found: {video_path}")

    config_path = configs_dir_for_request() / f"{video_path.stem}.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    cfg = {
        "video": video_path.name,
        "frame_width": frame_width,
        "frame_height": frame_height,
        "hoop_bbox_norm": bbox,
    }
    config_path.write_text(json.dumps(cfg, indent=2))
    return jsonify({"ok": True, "config_path": str(config_path)})


def _valid_detect_fps(body: dict) -> float | None:
    """Optional detection-speed override from the Detect tab's speed picker
    - None means "use run_detection's own default" (15fps, the one that's
    actually been validated; see pipeline.process_one_video)."""
    fps = body.get("fps")
    if fps is None:
        return None
    try:
        fps = float(fps)
    except (TypeError, ValueError):
        abort(400, "fps must be a number")
    if not (1 <= fps <= 30):
        abort(400, "fps must be between 1 and 30")
    return fps


@app.get("/api/existing-detection")
def api_existing_detection():
    """Check if calibration and detection results exist for a video."""
    video_path_str = request.args.get("video")
    if not video_path_str:
        abort(400, "missing video")
    video_path = resolve_within_any_video_root(resolve_user_path(video_path_str))

    # Check calibration
    config_path = configs_dir_for_request() / f"{video_path.stem}.json"
    calibration_exists = config_path.is_file()

    # Check existing detection
    ground_truth_path = ground_truth_dir_for_request() / f"{video_path.stem}_detected.json"
    detection_exists = False
    n_makes = 0
    detected_at = None

    if ground_truth_path.is_file():
        try:
            makes = load_timestamps(ground_truth_path)
            detection_exists = True
            n_makes = len(makes)
            detected_at = ground_truth_path.stat().st_mtime
        except (json.JSONDecodeError, KeyError, OSError):
            detection_exists = False

    return jsonify({
        "calibration_exists": calibration_exists,
        "exists": detection_exists,
        "n_makes": n_makes,
        "detected_at": detected_at,
    })


@app.post("/api/process-video")
def api_process_video():
    """Kick off detect+clip for a full source video in the background, so its
    candidate clips show up in /api/clips once done. Requires the `ml` extras
    (ultralytics/opencv/torch) to be installed, and a hoop calibration
    already saved for this video (see shot-clipper-calibrate, or calibrate
    it right here in Detect)."""
    body = request.get_json(force=True)
    video_path_str = body.get("video_path")
    if not video_path_str:
        abort(400, "missing video_path")
    video_path = resolve_within_any_video_root(resolve_user_path(video_path_str))
    if not video_path.is_file():
        abort(400, f"video not found: {video_path}")

    config_path = configs_dir_for_request() / f"{video_path.stem}.json"
    if not config_path.is_file():
        abort(400, "no hoop calibration found for this video yet - click "
                    "\"Calibrate hoop\" below to draw one, then try again")

    clips_dir_str = body.get("clips_dir")
    if clips_dir_str and not MULTI_USER:
        out_dir = resolve_within_user_root(resolve_user_path(clips_dir_str))
    else:
        # Multi-user mode ignores any client-supplied override, same as
        # /api/clips-dir already does - clips_dir_for_request() is the only
        # correct destination once there's a per-account clips/ location
        # to protect. A stray override here is exactly what put clips in
        # the wrong place (the uploads folder) on the very first real run.
        out_dir = clips_dir_for_request()
    out_dir.mkdir(parents=True, exist_ok=True)
    out_subdir = out_dir / video_path.stem
    use_filter = body.get("use_filter", True) and FILTER_MODEL_PATH.is_file()
    ground_truth_path = ground_truth_dir_for_request() / f"{video_path.stem}_detected.json"

    spec = {
        "kind": "single",
        "video": str(video_path),
        "clips_video_dir": str(out_subdir),
        "config_path": str(config_path),
        "ground_truth_path": str(ground_truth_path),
        "out_dir": str(out_dir),
        "use_filter": use_filter,
        "detect_fps": _valid_detect_fps(body),
        "reuse_detection": bool(body.get("reuse_detection")),
        "user": current_user(),
    }
    job_id = jobs.start_job(spec)
    queue_pos = jobs.get_queue_position(job_id)
    return jsonify({"job_id": job_id, "queue_position": queue_pos})


@app.post("/api/process-batch")
def api_process_batch():
    """Kick off detect+clip for every video in a folder, one at a time in
    the background (sequential, not parallel - YOLO inference is heavy
    enough on a personal machine that running several at once would just
    contend with itself). Each video's clips show up in /api/clips as soon
    as that video finishes - you don't have to wait for the whole batch to
    start reviewing. Videos without an existing hoop calibration are
    reported back as skipped, not queued."""
    body = request.get_json(force=True)
    folder_str = body.get("folder")
    if not folder_str:
        abort(400, "missing folder")
    folder = resolve_within_any_video_root(resolve_user_path(folder_str))
    if not folder.is_dir():
        abort(400, f"not a folder: {folder}")

    video_exts = {".mp4", ".mov"}
    all_videos = sorted(p for p in folder.iterdir() if p.suffix.lower() in video_exts)
    if not all_videos:
        abort(400, f"no video files found in {folder}")

    configs_dir = configs_dir_for_request()
    queue, skipped_uncalibrated = [], []
    for video_path in all_videos:
        if (configs_dir / f"{video_path.stem}.json").is_file():
            queue.append(video_path)
        else:
            skipped_uncalibrated.append(video_path.name)
    if not queue:
        abort(400, f"none of the {len(all_videos)} video(s) in {folder} have a hoop calibration yet - "
                    f"run shot-clipper-calibrate on at least one first")

    clips_dir_str = body.get("clips_dir")
    if clips_dir_str and not MULTI_USER:
        out_dir = resolve_within_user_root(resolve_user_path(clips_dir_str))
    else:
        out_dir = clips_dir_for_request()
    out_dir.mkdir(parents=True, exist_ok=True)
    use_filter = body.get("use_filter", True) and FILTER_MODEL_PATH.is_file()

    spec = {
        "kind": "batch",
        "folder": str(folder),
        "queue": [str(v) for v in queue],
        "skipped_uncalibrated": skipped_uncalibrated,
        "out_dir": str(out_dir),
        "use_filter": use_filter,
        "total_videos": len(queue),
        "detect_fps": _valid_detect_fps(body),
        "user": current_user(),
    }
    job_id = jobs.start_job(spec)
    queue_pos = jobs.get_queue_position(job_id)
    return jsonify({"job_id": job_id, "queue_position": queue_pos,
                     "queued": [v.name for v in queue],
                     "skipped_uncalibrated": skipped_uncalibrated})


@app.get("/api/jobs")
def api_list_jobs():
    all_jobs = jobs.list_jobs()
    if MULTI_USER:
        user = current_user()
        all_jobs = [j for j in all_jobs if j.get("user") == user]
    # The underlying queue is global/shared (see jobs.start_job), not
    # per-user - a position number doesn't reveal whose other jobs those
    # are, so it's safe to include even though the job list above is
    # privacy-filtered to the caller's own jobs. Without this, a user
    # polling Job Status would only ever see how many of *their own* jobs
    # are queued, understating the true wait once anyone else is using
    # the app too.
    for j in all_jobs:
        if j.get("state") in ("queued", "running"):
            j["queue_position"] = jobs.get_queue_position(j["id"])
    return jsonify({"jobs": all_jobs})


def _owned_job_or_404(job_id: str) -> dict:
    """A job dict, only if it exists and (in multi-user mode) belongs to the
    caller - 404 either way rather than 403 for someone else's job, so a
    guessed/enumerated job id can't even confirm it exists."""
    job = jobs.get_job(job_id)
    if job is None:
        abort(404)
    if MULTI_USER and job.get("user") != current_user():
        abort(404)
    return job


@app.get("/api/process-video/<job_id>")
def api_process_video_status(job_id):
    return jsonify(_owned_job_or_404(job_id))


@app.post("/api/process-video/<job_id>/cancel")
def api_cancel_job(job_id):
    _owned_job_or_404(job_id)
    if not jobs.cancel_job(job_id):
        abort(409, "job isn't running (already finished, or its process is gone)")
    return jsonify({"ok": True})


# Cloud Run rejects any single HTTP/1 response over 32 MiB with a 500
# ("Response size was too large"). A browser's <video> asks for "bytes=0-",
# and answering with the whole file broke every clip over 32 MiB: a 1080p
# camera recording at ~84 Mbps makes ~28 MiB per 7s clip, so any clip
# merged from nearby makes went over. A server may answer an open range
# with less than asked, and the browser just requests the next piece.
VIDEO_CHUNK_BYTES = 8 * 1024 * 1024


@app.get("/video/<path:relpath>")
def serve_video(relpath):
    clips_dir = review_clips_root()
    full = resolve_within(clips_dir, relpath)
    if not full.is_file():
        abort(404)
    size = full.stat().st_size
    rng = request.range
    if rng is None or rng.units != "bytes" or len(rng.ranges) != 1:
        if size <= VIDEO_CHUNK_BYTES:
            return send_from_directory(full.parent, full.name, conditional=True)
        return _stream_whole_file(full, size)
    bounds = rng.range_for_length(size)
    if bounds is None:
        return Response(status=416, headers={"Content-Range": f"bytes */{size}"})
    start, stop = bounds
    stop = min(stop, start + VIDEO_CHUNK_BYTES)
    with open(full, "rb") as f:
        f.seek(start)
        data = f.read(stop - start)
    resp = Response(data, status=206, mimetype="video/mp4")
    resp.headers["Content-Range"] = f"bytes {start}-{stop - 1}/{size}"
    resp.headers["Accept-Ranges"] = "bytes"
    return resp


def _stream_whole_file(path: Path, size: int) -> Response:
    """For a client that sent no usable Range: chunked transfer has no
    Content-Length, so Cloud Run's response-size cap doesn't apply."""
    def chunks():
        with open(path, "rb") as f:
            while block := f.read(VIDEO_CHUNK_BYTES):
                yield block

    resp = Response(chunks(), mimetype="video/mp4")
    resp.headers["Accept-Ranges"] = "bytes"
    return resp


_THUMBNAIL_LOCK_LIMIT = int(os.environ.get("SHOT_CLIPPER_THUMBNAIL_CONCURRENCY", "3"))
_THUMBNAIL_SEMAPHORE = threading.Semaphore(_THUMBNAIL_LOCK_LIMIT)


def _evict_thumbnail_cache_if_needed() -> None:
    """Delete the oldest cached thumbnails once the cache exceeds
    THUMBNAIL_CACHE_MAX_BYTES. Checked only when a new thumbnail is
    written, not on cache hits (cheap reads, nothing to evict for)."""
    try:
        entries = [(f, f.stat()) for f in THUMBNAIL_CACHE_DIR.glob("*.jpg")]
    except OSError:
        return
    total = sum(st.st_size for _, st in entries)
    if total <= THUMBNAIL_CACHE_MAX_BYTES:
        return
    for f, st in sorted(entries, key=lambda e: e[1].st_mtime):
        try:
            f.unlink()
        except OSError:
            continue
        total -= st.st_size
        if total <= THUMBNAIL_CACHE_MAX_BYTES:
            break


@app.get("/player-crop/<path:relpath>")
def serve_player_crop(relpath):
    """The shooter cut out of the frame shot-clipper-players found them in -
    the Players tab's thumbnails, since a whole-court frame doesn't show who
    anyone is."""
    full = resolve_within(review_clips_root(), relpath)
    if not full.is_file():
        abort(404)
    saved = crop_path(full)  # made by shot-clipper-players next to the clips
    if saved.is_file():
        return send_from_directory(saved.parent, saved.name, conditional=True, max_age=86400)
    try:
        args = crop_args(json.loads((full.parent / PLAYERS_FILENAME).read_text())["clips"][full.name])
    except (OSError, ValueError, KeyError):
        args = None
    if args is None:
        abort(404, "no shooter found for this clip")
    t, (x1, y1, w, h) = args
    digest = hashlib.sha1(f"{full.resolve()}|{t}|{x1:.0f},{y1:.0f},{w:.0f},{h:.0f}".encode()).hexdigest()
    out_path = (THUMBNAIL_CACHE_DIR / f"crop_{digest}.jpg").resolve()
    if not (out_path.is_file() and out_path.stat().st_mtime >= full.stat().st_mtime):
        with _THUMBNAIL_SEMAPHORE:
            ok = cut_crop(full, t, (x1, y1, w, h), out_path)
        if not ok:
            abort(404, "could not cut the shooter out of this clip")
        _evict_thumbnail_cache_if_needed()
    return send_from_directory(out_path.parent, out_path.name, conditional=True)


def _thumbnail_for(clip_path: Path) -> Path | None:
    """Cached thumbnail for one clip, generated on first request. Cached by
    a hash of the clip's absolute path rather than alongside the clip itself
    (like the CLI shot-clipper-contact-sheet does) - the clips folder can be
    a read-only mount (Docker), and different clips folders can share the
    same relative path (video/shot_NNN.mp4), so the cache needs its own
    identity. Returns None if ffmpeg couldn't grab a frame at all.

    A freshly-reviewed batch of clips loads dozens of these at once - the
    app.run(threaded=True) server would otherwise spawn one ffmpeg
    subprocess per concurrent request with no ceiling, which OOM'd the
    whole (memory-constrained, hosted) container the first time a real
    batch of 32 clips got reviewed. The semaphore caps how many run at
    once rather than raising the ceiling and hoping it's high enough."""
    digest = hashlib.sha1(str(clip_path.resolve()).encode()).hexdigest()
    # absolute: send_from_directory resolves a relative directory against
    # Flask's root_path (the package dir), not the process cwd, so a
    # relative path here would silently 404 even after being written fine
    out_path = (THUMBNAIL_CACHE_DIR / f"{digest}.jpg").resolve()
    if out_path.is_file() and out_path.stat().st_mtime >= clip_path.stat().st_mtime:
        return out_path
    with _THUMBNAIL_SEMAPHORE:
        # 5.0s matches the default [t-5s, t+2s] clip cut (see clip_shots.py)
        # - that's where the shot/make moment lands; short/custom-cut clips
        # fall back to a frame near the start rather than showing nothing.
        if extract_thumbnail(clip_path, out_path, at=5.0) or extract_thumbnail(clip_path, out_path, at=0.3):
            _evict_thumbnail_cache_if_needed()
            return out_path
    return None


@app.get("/thumbnail/<path:relpath>")
def serve_thumbnail(relpath):
    clips_dir = review_clips_root()
    full = resolve_within(clips_dir, relpath)
    if not full.is_file():
        abort(404)
    thumb = _thumbnail_for(full)
    if thumb is None:
        abort(404, "could not generate a thumbnail for this clip")
    return send_from_directory(thumb.parent, thumb.name, conditional=True)


def _dir_size_and_count(root: Path, suffixes: set[str] | None = None) -> tuple[int, int]:
    """Total bytes and file count under root, optionally filtered by
    extension. Walks the GCS-mounted path directly - Cloud Run already
    presents the bucket as a normal filesystem, so no separate GCS API call
    is needed just to render a usage dashboard."""
    total_bytes, count = 0, 0
    if not root.is_dir():
        return 0, 0
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        if suffixes and p.suffix.lower() not in suffixes:
            continue
        try:
            total_bytes += p.stat().st_size
        except OSError:
            continue
        count += 1
    return total_bytes, count


def _video_seconds_by_user_slug() -> dict[str, float]:
    """Total processed-video duration per user, read from job history rather
    than re-running ffprobe over every file just to render a dashboard -
    pipeline.process_one_video already records each video's duration_s the
    one time it actually runs detection on it. Videos never processed (or
    already deleted by the 14-day lifecycle rule before being processed)
    aren't counted here - only their file/storage counts are, via the
    filesystem walk in admin_usage."""
    totals: dict[str, float] = {}
    for job in jobs.list_jobs(limit=10_000):
        user = job.get("user")
        if not user:
            continue
        slug = user_slug(user)
        if job.get("kind") == "batch":
            secs = sum(v.get("duration_s") or 0 for v in job.get("completed_videos", []))
        else:
            secs = job.get("duration_s") or 0
        totals[slug] = totals.get(slug, 0) + secs
    return totals


def _format_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _format_duration(seconds: float) -> str:
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def _admin_job_row(job: dict) -> dict:
    """One job, trimmed to what the admin Jobs table shows - not the raw job
    dict, which carries server-side paths and a full traceback."""
    if job.get("kind") == "batch":
        names = [Path(v).name for v in job.get("queue", [])]
        video = (names[0] if len(names) == 1 else f"{len(names)} videos")
        done = len(job.get("completed_videos", []))
        detail = f"{done}/{len(names)} done" if len(names) > 1 else None
    else:
        video = Path(job.get("video") or "").name
        detail = None
    try:
        updated_at = jobs.job_path(job["id"]).stat().st_mtime
    except (OSError, KeyError):
        updated_at = None
    size_mb = job.get("size_mb") or (job.get("current_video_meta") or {}).get("size_mb")
    return {
        "id": job.get("id"),
        "state": job.get("state"),
        "user": job.get("user"),
        "video": video,
        "video_detail": detail,
        "size_mb": size_mb,
        "message": job.get("message"),
        "error": job.get("error"),
        "pct": (job.get("scan_progress") or {}).get("pct"),
        "created_at": job.get("created_at"),
        "updated_at": updated_at,
    }


@app.get("/api/admin/jobs")
def api_admin_jobs():
    """Every user's jobs, newest first - /api/jobs filtered to the caller's
    own is the right default for everyone else, but it left the owner with
    no way to see that someone's job had failed short of being told."""
    require_admin()
    return jsonify({"jobs": [_admin_job_row(j) for j in jobs.list_jobs(limit=200)]})


@app.get("/admin")
def admin_usage():
    """Per-user usage: storage, video count, total processed video length,
    clip count - so the app's owner can see how the $-per-month it costs to
    run this is actually being spent across everyone using it."""
    require_admin()
    video_seconds = _video_seconds_by_user_slug()
    # top-level entries under DATA_ROOT that are shared infrastructure, not
    # a user's own folder - the models/ weights and the shared job queue
    # (see jobstore.JOBS_DIR) both live alongside the per-user folders when
    # the whole bucket is mounted at DATA_ROOT. videos/ and clips/ are also
    # reserved here specifically - they're not a "user" themselves, they're
    # the fixed top-level prefixes clips_dir_for_request()/
    # media_root_for_request() nest each user's slug *under* (so the
    # lifecycle delete rules, which match "videos/"/"clips/" as literal
    # prefixes, keep working regardless of user count) - see that reasoning
    # in app.py's clips_dir_for_request().
    reserved = {"models", "videos", "clips", "shared"}
    try:
        reserved_resolved = {jobs.JOBS_DIR.resolve()}
    except OSError:
        reserved_resolved = set()

    slugs: set[str] = set()
    if (DATA_ROOT / "videos").is_dir():
        slugs |= {p.name for p in (DATA_ROOT / "videos").iterdir() if p.is_dir()}
    if (DATA_ROOT / "clips").is_dir():
        slugs |= {p.name for p in (DATA_ROOT / "clips").iterdir() if p.is_dir()}
    if DATA_ROOT.is_dir():
        for p in DATA_ROOT.iterdir():
            if p.is_dir() and p.name not in reserved and p.resolve() not in reserved_resolved:
                slugs.add(p.name)  # a user with configs/labels but no video yet

    users = []
    for slug in sorted(slugs):
        video_bytes, n_videos = _dir_size_and_count(DATA_ROOT / "videos" / slug, {".mp4", ".mov"})
        clip_bytes, n_clips = _dir_size_and_count(DATA_ROOT / "clips" / slug, {".mp4"})
        other_bytes, _ = _dir_size_and_count(DATA_ROOT / slug / "data")
        storage_bytes = video_bytes + clip_bytes + other_bytes
        users.append({
            "user": slug,
            "storage_display": _format_bytes(storage_bytes),
            "n_videos": n_videos,
            "video_length_display": _format_duration(video_seconds.get(slug, 0)),
            "n_clips": n_clips,
        })
    return render_template("admin.html", users=users)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clips-dir", type=Path, default=DEFAULT_CLIPS_DIR)
    parser.add_argument("--port", type=int, default=5050)
    parser.add_argument("--host", type=str, default="127.0.0.1")
    args = parser.parse_args()
    app.config["CLIPS_DIR"] = args.clips_dir.resolve()
    print(f"labeling clips from: {app.config['CLIPS_DIR']}")
    print(f"labels saved to:     {labels_path()}")
    resumed = jobs.kick_queue()
    if resumed:
        print(f"resuming queued job: {resumed}")
    # threaded=True: /api/pick-video and /api/pick-folder block their request
    # thread on a native OS dialog until the user responds - without this,
    # that would freeze every other request (clip loading, labeling, job
    # polling) for as long as the dialog is open.
    app.run(host=args.host, port=args.port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
