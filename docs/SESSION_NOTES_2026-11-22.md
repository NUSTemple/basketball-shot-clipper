# Session notes, 22 Nov 2026: accuracy plan, catalog, who-came-today

Handover for other Claude sessions. Read this, then `.claude/skills/make-highlights/SKILL.md`
(weekly run) and `docs/PLAYER_IDENTIFICATION.md`. The repo is PUBLIC: no friends'
names/accounts, no `data/prelabel/`, no real `data/dataset/labels.json` in tests
(use `SHOT_CLIPPER_DATASET_DIR=<tmp>`). Pushing to master auto-deploys: ask first.

## What the owner wants (the real pain)

After each weekly run the owner still goes through the website clip by clip to
(1) confirm goal / miss and (2) say who scored. Everything below serves cutting
that time. Copying and run time are NOT a problem for them.

## Domain rules (given by the owner, use them)

- A game is played to 11 points, no win-by-2, no 2-vs-3-point distinction, ~15 min.
  So **a game has 11 to 21 goals**. More than 21 in one game = some are wrong
  (flag the lowest-scored first); fewer than 11 = missed goals or a bad split.
- A recording often holds several games (a 38-min video had 67 goals); some short
  videos (1-3 min, 3-11 goals) are warm-ups. Warm-ups don't obey the 21 cap.
- **Fewer than 6 people in frame = practice**, rarely worth a clip. Plan: median
  head-count over ~1 min around the goal (a single frame is wrong on fast breaks),
  threshold 6 to be calibrated on labeled weeks. Practice clips: not in reels, not in
  the review queue, kept and filterable. (The VLM's `game_context` field called all
  152 goals of 21 Nov "live_game", so it adds nothing.)

## Measured accuracy (owner's hosted labels, 4 weeks; scripts were in a scratchpad)

Make/miss (AI make score vs the owner's goal/no_goal):

| week | videos' res | false goals at >=0.8 | missed goals at >=0.8 | clips in 0.4-0.8 |
|---|---|---|---|---|
| 17 Oct | 1080p | 4 | 4 | 8 |
| 24 Oct | 1080p | 4 | 2 | 7 |
| 8 Nov | 1080p | 2 | 22 | 33 |
| 14 Nov | 4K | 11 | 26 | 45 |

Almost all errors sit in 0.4-0.8; the AI was confidently wrong only 2 times in 4
weeks. Quality drops on 4K / new venues: the model was trained on early 1080p
footage. 21 Nov was 2.7K in a new gym (not yet reviewed).

Shooter ID: groups are 67-91% pure, but one person is split into ~4 groups on
average, so the owner confirms 30+ cards a week. Cross-week name suggestions are
weak (clothes change): 6 of 88 goals got a name on 14 Nov.

"Who came today" simulation (14/8 Nov, 24 Oct; one or two example goals per player):

- nearest example by OSNet re-ID: ~50% (1 example), ~58% (2 examples)
- Qwen3-VL-30B shown a numbered roster sheet + one crop: 43% (multi-person crop),
  55% (tight single-person crop). Slow-ish (~1 s/goal) but runs.
- correct name inside the AI's **top 3** for each AI group: 73-80%.
So: full auto-naming is not reliable yet; **name pills ranked by look-alike + one click** is.

## Built today (all LOCAL, uncommitted; tests pass except the known `test_job_cancel`)

- `highlights.py`
  - `pick_effects`: at least `SLOW_GAP=4` normal clips between slow-motion clips;
    top_plays weights lowered (a 48-clip reel gets ~4-6 slow-mo, was 12).
  - `--by-player`: top_plays plays each player's goals back to back
    (`order_by_player`, uses `group_players`'s new second return value `shooters`;
    a person's scorer label beats the AI group).
  - end of run calls `catalog.update_after_run` (never fails the run).
- `src/shot_clipper/catalog.py` + `shot-clipper-db` command: SQLite catalog of
  sessions / videos / clips / shooters (with embeddings) / labels (history kept,
  view `current_labels`) / reels / `attendance`. DB at `~/.shot-clipper/catalog.db`
  (or `$SHOT_CLIPPER_DB`), outside the repo, backed up to `<NAS root>/_catalog/`.
  Paths are stored relative to the NAS root. Commands: `config --nas-root`, `import`,
  `import-labels`, `sync-hosted`, `check-nas`, `backup`, `stats`. Already imported:
  22 sessions, 132 videos, 3685 clips, ~3560 labels, all verified on the NAS.
  Known gaps: 2 Aug labels (clips not on NAS), 26 Sep hosted labels (clips expired),
  17 Oct players data lives in `auto_highlights/`. JSON files stay as the pipeline's
  output and what the hosted app reads; the catalog is the single query point.
  `attendance` table exists but nothing writes it yet.
- Players tab (`label_ui/app.py`, `templates/index.html`): `/api/players` now returns
  per session `today` (names already given, most goals first) and per group `likely`
  (3 names whose confirmed goals look most like the group, `rank_names_today`).
  UI: look-alike names shown first with "≈", **one click on a name confirms the whole
  group**, Enter in the name box confirms, focus jumps to the next unnamed group.
  Verified in headless Chromium: click-to-name, Enter-to-name, no page errors.
- Tests: `tests/test_catalog.py`, new cases in `test_highlights.py`, `test_players.py`.
- **Home tab** (default landing page): the weekly steps with a how-to each, live
  "what's left" counts (clips to review, tiles/groups to name) and a jump button;
  EN/中文. Review's keyboard shortcuts now only fire while Review is the open tab.
- **Who came tab** (before Players): built live from `_players.json`, no pipeline
  step or upload. One tile per AI group with >=3 goals, its 3 biggest shooter crops
  (`area` = box size, new field in `/api/players`). Naming a tile names ONLY the
  goals shown (tap a crop to drop it), which seeds `today` + the ≈ pills in Players.
  "Mixed / skip" is kept in localStorage. Supersedes the attendance.jpg plan below
  (the `attendance` catalog table is still unwritten).
- **Players = cards by name** (replaces item 4 below): `/api/players` returns per
  session `groups` (raw AI groups, used by Who came) and `cards` (`build_cards`):
  one card per name given this session + the unnamed rest of each AI group, with
  `hint` = the name its siblings got (Who came → one Confirm). Each clip has its own
  `likely` (`rank_names_per_clip`). Tapping any photo opens a menu: ≈ names, type a
  name (moves it to that card), Not a goal, Remove name, Leave out, Open in Review.
  Named cards have a Rename box.

## v2 UI at /v2 (built 22 Nov evening, LOCAL, uncommitted)

Owner agreed (grill session): session-first, v2 alongside v1 (v1 links to it,
"Classic view" links back), visible review queues instead of hidden settings.
Files: `templates/v2.html` (CSS+shell), `v2_i18n.js` (EN/中文), `v2_app.js`
(logic), Jinja-included, so JS must never contain Jinja openers.
- Areas: This week (1 Check shots: queues Needs you / AI sure goal / AI sure
  miss / Done with bulk accept; 2 Name players: Who came + cards; 3 Summary: day
  leaderboard vs previous session, top play, "Copy summary" text for the group
  chat) · Players (directory + per-person page, best first, select, export:
  hosted zip / local copy to folder, numbered 01_, 02_) · Library · Add videos
  (one row per video: mark hoop inline → find shots → progress → Check shots).
- Backend: `GET /v2`, `GET /api/v2/videos` (hosted: own uploads; local: ?folder=),
  `label-bulk` optional `stars` map, export `numbered` + `name` (zip filename,
  RFC 5987 for Chinese).
- Per-player shooting % is impossible: misses have no shooter. Team % only.

## Not built yet (agreed order)

1. **Attendance sheet in the pipeline.** Prototype (scratchpad, easy to recreate):
   one tile per AI group with >=3 goals, 3 sharpest single-person crops each,
   numbered, written as `attendance.jpg` + `attendance_sets.json` in the session
   folder (21 Nov: 16 tiles covering 126 of 152 goals). Merging groups by clustering
   mixed people, so use the AI's own groups and let one person appear in two tiles.
   The owner names the tiles (during copy/detection if possible), the names go into
   `attendance` and seed `today` + the example crops for every other group.
2. Per-game split + 11-21 goal check + practice by head-count (see rules above);
   Review shown per game ("game 3: 19 goals"), reel picks per game, last goal of a
   game as a fixed highlight.
3. Retrain the make model on the new labels (hold out a whole week for testing;
   needs 4K/2.7K/new-venue weeks). Only ship if the held-out numbers improve.
4. Same-name groups merged into one card in Players.
5. Catalog writes: attendance, the hosted-label sync before each run, and generating
   the per-folder JSON for upload from the catalog.

## Friends on the hosted site

- The Players improvements run on the hosted app too once deployed: `/api/players`
  is the same code and reads the uploaded `_players.json` (embeddings included) and
  the shared labels/roster, so a friend sees the ranked name pills and one-click
  naming for any session that has `_players.json` + `_player_crops/`.
- `today` comes from names already given in that session by anyone (labels and
  roster are shared across accounts), so the first person to name 2-3 groups seeds
  the suggestions for the rest.
- The attendance sheet needs a web home: a "Who came" panel on top of Players that
  shows `attendance.jpg` tiles with a name box each (needs the two files uploaded
  with the clips, a roster-per-session store, and one new endpoint).
- The catalog is local (it has names and accounts); friends never touch it. The
  local pipeline writes the JSON they read.
- Open question to verify: the hosted worker pipeline (`label_ui/pipeline.py`) does
  not appear to run player grouping (no `person_id` use found), so videos a friend
  uploads for hosted processing may arrive without `_players.json`.

## Gotchas learned this week

- Commands started from Claude Code on this Mac inherit macOS background priority
  (efficiency cores only): lift with `taskpolicy -B -p <pid>` right after starting
  (`top -l 2 | grep 'CPU usage'` should stop showing mostly idle). Cost a 10 h run.
- Poetry broke after a Homebrew Python upgrade; fixed by recreating its venv's
  python as a symlink to Homebrew's python3.13. If it breaks again, run tools from
  `.venv/bin/` directly.
- The vision model runs in `~/.venvs/mlx-vlm/bin/python`, not the project venv.
- Chromium refuses some ports as unsafe (5061 gave `ERR_UNSAFE_PORT`); use 5077-ish.
  Playwright isn't installed in the project venv: use a scratch venv and the cached
  browser at `~/Library/Caches/ms-playwright/chromium_headless_shell-1243/`.
- Detection time scales with resolution: 1080p ~3 h/session, 2.7K ~6.5 h, 4K ~10 h
  (before the priority fix). Scaling frames to 1080p for detection is a candidate.
- All 18 session folders are on the NAS and verified; local copies of old weeks were
  deleted by the owner, so read AI files from the NAS or the catalog.
- `data/dataset/labels.json` and `roster.json` show as modified: the owner's own
  labeling in the local UI (21 Nov). Don't commit them without checking for names.

## Uncommitted files right now

`highlights.py`, `label_ui/app.py`, `label_ui/templates/index.html`, `pyproject.toml`
(the `shot-clipper-db` entry), `catalog.py`, the three test files, the skill's
SKILL.md, this note. Commit message trailer: the owner's rule is
`Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
