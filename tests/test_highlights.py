from shot_clipper import highlights


def _goals(n):
    return [{"key": f"V/shot_{i:03d}.mp4", "video": "V", "clip": f"shot_{i:03d}.mp4", "make": 5.0,
             "score": 0.9, "ai_score": float(n - i)} for i in range(n)]


def test_stars_follow_rank_shares_and_every_goal_gets_one():
    ranked = _goals(20)
    highlights.assign_stars(ranked)
    stars = [g["stars"] for g in ranked]
    assert stars == sorted(stars, reverse=True)
    assert stars.count(5) == 3 and stars.count(4) == 6
    tiny = _goals(1)
    highlights.assign_stars(tiny)
    assert tiny[0]["stars"] == 5


def test_top_plays_only_slow_motion_is_the_best_goals_replay():
    ranked = _goals(60)
    videos = {"V": {"rim_px": [960, 300, 1000, 320], "frame": [1920, 1080]}}
    shooters = {g["key"]: f"P{i % 5}" for i, g in enumerate(ranked)}
    for seed in range(30):
        reel = highlights.build_variant("top_plays", ranked, videos, ("A", "B"), seed, 38, shooters=shooters)
        slow = [(c["file"], c["effect"]) for c in reel["clips"] if c["effect"] in highlights.SLOW_EFFECTS]
        assert slow == [("reels/V/shot_000.mp4", "replay")]


def test_by_player_puts_each_players_goals_together():
    picks = [{"key": k} for k in ("a", "b", "c", "d", "e", "f")]
    shooters = {"a": "Allen", "b": "Jason", "c": "Allen", "e": "Jason", "f": "Allen"}  # d: unknown
    order = [g["key"] for g in highlights.order_by_player(picks, shooters)]
    assert order == ["a", "c", "f", "b", "e", "d"]
    assert [g["key"] for g in highlights.order_by_player(picks, {})] == list("abcdef")


def test_ai_score_prefers_the_vlm_and_penalises_warm_ups():
    goal = {"score": 0.9}
    live = {"highlight_score": 6, "difficulty": 3, "athleticism": 3, "game_context": "live_game"}
    warm = {**live, "game_context": "warm_up"}
    assert highlights.ai_score(goal, live) > highlights.ai_score(goal, warm)
    assert highlights.ai_score(goal, {"highlight_score": "n/a"}) > 0  # junk from the model doesn't crash
    assert highlights.ai_score({"score": 0.95}, None) > highlights.ai_score({"score": 0.7}, None)


def test_three_variants_differ_and_countdown_ends_on_the_best_play():
    ranked = _goals(30)
    highlights.assign_stars(ranked)
    videos = {"V": {"rim_px": [960, 300, 1000, 320], "frame": [1920, 1080]}}
    title = ("SATURDAY RUN", "17 Oct 2026")
    top = highlights.build_variant("top_plays", ranked, videos, title, 1)
    count = highlights.build_variant("countdown", ranked, videos, title, 2)
    fast = highlights.build_variant("fast_cut", ranked, videos, title, 3)
    files = lambda p: [c["file"] for c in p["clips"]]  # noqa: E731
    assert len(files(top)) == 20 and files(top) == sorted(files(top))  # in the order they happened
    assert files(count)[-1] == "reels/V/shot_000.mp4" and count["clips"][-1]["effect"] == "zoom_replay"
    assert count["titleLines"][0] == "TOP 10"
    assert not any(c["effect"] in highlights.SLOW_EFFECTS for c in fast["clips"])
    assert len({tuple(files(top)), tuple(files(count)), tuple(files(fast))}) == 3
    assert top["clips"][0]["rimX"] == 51.0
    assert highlights.build_variant("top_plays", [], videos, title, 1) is None
    # --by-player: the same 20 goals, regrouped by shooter
    shooters = {g["key"]: ("Allen" if i % 2 else "Jason") for i, g in enumerate(ranked)}
    grouped = files(highlights.build_variant("top_plays", ranked, videos, title, 1, shooters=shooters))
    assert sorted(grouped) == sorted(files(top))
    names = [shooters[f.replace("reels/", "")] for f in grouped]
    assert names == sorted(names, key=names.index)  # one run per player


def test_session_title_comes_from_the_dji_file_date(tmp_path):
    folder = tmp_path / "DJI_001"
    folder.mkdir()
    (folder / "DJI_20261017170711_0001_D.MP4").touch()
    assert highlights.session_title(folder) == ("SATURDAY RUN", "17 Oct 2026")
    other = tmp_path / "phone"
    other.mkdir()
    assert highlights.session_title(other)[0] == "HIGHLIGHTS"


def test_reel_candidates_trust_a_persons_labels_then_the_make_score():
    ranked = _goals(12)
    highlights.assign_stars(ranked)
    for g in ranked:
        g["score"] = 0.9
    ranked[0]["score"] = 0.65            # unsure make, nobody labeled it: out
    ranked[1]["score"] = 0.65            # unsure make, but a person says goal 5*: in, first
    labels = {ranked[1]["key"]: {"label": "goal", "stars": 5},
              ranked[2]["key"]: {"label": "no_goal"},                 # a person's miss: out
              ranked[3]["key"]: {"label": "no_goal", "source": "ai"}}  # AI bulk mark: ignored
    picked = highlights.reel_candidates(ranked, labels, minimum=1)
    keys = [g["key"] for g in picked]
    assert keys[0] == ranked[1]["key"]
    assert ranked[0]["key"] not in keys and ranked[2]["key"] not in keys
    assert ranked[3]["key"] in keys
    topped_up = [g["key"] for g in highlights.reel_candidates(ranked, labels, minimum=11)]
    assert ranked[0]["key"] in topped_up and ranked[2]["key"] not in topped_up


def test_spread_picks_covers_every_window_then_fills_by_rank():
    from shot_clipper.highlights import spread_picks

    # window 0 holds the 5 best goals, window 1 only weaker ones
    ranked = [{"key": f"a{i}"} for i in range(5)] + [{"key": f"b{i}"} for i in range(3)]
    times = {**{f"a{i}": 60.0 * i for i in range(5)}, **{f"b{i}": 700.0 + i for i in range(3)}}
    picks = [g["key"] for g in spread_picks(ranked, 7, times, window=600, per_window=2)]
    assert picks[:4] == ["a0", "b0", "a1", "b1"]  # 2 per window first
    assert picks[4:] == ["a2", "a3", "a4"]  # then the best of the rest
    assert len(spread_picks(ranked, 3, times, window=600, per_window=2)) == 3


def test_session_times_orders_videos_by_recording_start(tmp_path, monkeypatch):
    import json
    from shot_clipper.highlights import session_times

    monkeypatch.chdir(tmp_path)
    (tmp_path / "data/ground_truth").mkdir(parents=True)
    a, b = "DJI_20261108191814_0001_D", "DJI_20261108194709_0002_D"
    (tmp_path / f"data/ground_truth/{a}_detected.json").write_text(json.dumps([30.0, 100.0]))
    (tmp_path / f"data/ground_truth/{b}_detected.json").write_text(json.dumps([10.0]))
    goals = [{"key": f"{a}/shot_002.mp4", "video": a, "clip": "shot_002.mp4"},
             {"key": f"{b}/shot_001.mp4", "video": b, "clip": "shot_001.mp4"}]
    t = session_times(goals)
    assert t[f"{a}/shot_002.mp4"] == 100.0
    assert t[f"{b}/shot_001.mp4"] == 1735.0 + 10.0  # 19:47:09 is 28m55s after 19:18:14
