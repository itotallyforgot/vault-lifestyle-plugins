import json
from pathlib import Path

from vault_yt import intake


def _page(items, token=None):
    page = {
        "items": [
            {
                "snippet": {
                    "title": t,
                    "position": i,
                    "publishedAt": f"2026-12-{10 + i:02d}T00:00:00Z",
                    "videoOwnerChannelTitle": "Chan",
                },
                "contentDetails": {"videoId": v},
            }
            for i, (v, t) in enumerate(items)
        ]
    }
    if token:
        page["nextPageToken"] = token
    return page


def test_list_playlist_paginates_and_drops_unavailable():
    pages = iter(
        [
            _page([("aaaaaaaaaaa", "One"), ("bbbbbbbbbbb", "Private video")], token="t2"),
            _page([("ccccccccccc", "Three")]),
        ]
    )
    urls = []

    def fetch(url):
        urls.append(url)
        return next(pages)

    items = intake.list_playlist("PL1", "Infosec", "KEY", fetch=fetch)
    assert [i.video_id for i in items] == ["aaaaaaaaaaa", "ccccccccccc"]
    assert "pageToken=t2" in urls[1]


def test_known_ids_read_names_and_frontmatter(tmp_path: Path):
    (tmp_path / "raw").mkdir()
    (tmp_path / "wiki/sources").mkdir(parents=True)
    (tmp_path / "raw/2026-06-01-some-title.md").write_text(
        "---\nsource_url: https://youtu.be/aaaaaaaaaaa\n---\n", encoding="utf-8"
    )
    (tmp_path / "wiki/sources/x.md").write_text(
        "url: https://www.youtube.com/watch?v=bbbbbbbbbbb&t=3\n", encoding="utf-8"
    )
    assert intake.known_video_ids(tmp_path) == {"aaaaaaaaaaa", "bbbbbbbbbbb"}


def _items(*vids):
    return [
        intake.PlaylistItem(v, v, "C", "PL1", "Infosec", i, f"2026-12-{10 + i:02d}T00:00:00Z")
        for i, v in enumerate(vids)
    ]


def test_first_run_is_backlog_later_runs_are_new():
    state = {"bootstrapped": False, "videos": {}}
    intake.update_state(state, _items("aaaaaaaaaaa", "bbbbbbbbbbb"), {"bbbbbbbbbbb"}, "2027-01-01")
    assert state["videos"]["aaaaaaaaaaa"]["status"] == "backlog"
    assert state["videos"]["bbbbbbbbbbb"]["status"] == "known"
    intake.update_state(state, _items("aaaaaaaaaaa", "ccccccccccc"), set(), "2027-01-02")
    assert state["videos"]["ccccccccccc"]["status"] == "new"


def test_plan_takes_new_then_newest_backlog_and_retries_queued():
    state = {"bootstrapped": False, "videos": {}}
    vids = [f"{c * 11}" for c in "abcdef"]
    intake.update_state(state, _items(*vids), set(), "2027-01-01")
    intake.update_state(state, _items(*vids, "ggggggggggg"), set(), "2027-01-02")
    state["videos"]["aaaaaaaaaaa"]["status"] = "queued"
    plan = intake.plan_today(state, new_cap=5, backlog_cap=2)
    assert plan.new == ["aaaaaaaaaaa", "ggggggggggg"]
    assert plan.backlog == ["fffffffffff", "eeeeeeeeeee"]


def test_dedupes_across_playlists():
    state = {"bootstrapped": True, "videos": {}}
    a = intake.PlaylistItem("aaaaaaaaaaa", "A", "C", "PL1", "Infosec", 0, None)
    b = intake.PlaylistItem("aaaaaaaaaaa", "A", "C", "PL2", "Engineering - AI", 3, None)
    intake.update_state(state, [a, b], set(), "2027-01-02")
    rec = state["videos"]["aaaaaaaaaaa"]
    assert rec["playlists"] == ["Infosec", "Engineering - AI"]
    assert intake.plan_today(state, 5, 0).new == ["aaaaaaaaaaa"]


def test_write_handoff_is_valid(tmp_path: Path):
    from vault_yt.handoff import validate_handoff

    state = {"bootstrapped": True, "videos": {}}
    items = _items("aaaaaaaaaaa")
    intake.update_state(state, items, set(), "2027-01-02")
    path = tmp_path / "h.jsonl"
    intake.write_handoff(path, ["aaaaaaaaaaa"], items)
    assert validate_handoff(path).valid
    assert json.loads(path.read_text())["source_provider"] == "youtube-data-api"
