"""Daily playlist intake: list, diff, select, capture, reconcile.

One run:
  1. List every configured playlist through the YouTube Data API
     (playlistItems.list; public or unlisted playlists, API key only).
  2. Drop videos the vault already holds (raw/ and wiki/sources, by video ID).
  3. Record first-seen state. On the first run every unknown video is
     backlog; on later runs a video first seen today is new.
  4. Select today's work: every new video (capped), then the backlog drip.
  5. Write a handoff JSONL and capture transcripts with the existing
     `vault-yt --handoff` batch path, then reconcile statuses from its
     manifest and write `captured.json` for the integration step.

Config and state live in the vault at `.vault-lifestyle/youtube/`:
  intake.json        {"playlists": [{"id", "label"}], "new_per_day", "backlog_per_day"}
  intake-state.json  per-video status, written by this module only

The API key is read from $YOUTUBE_API_KEY or ~/.config/vault-yt/youtube-api-key.
It is never written to the vault or printed.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

API_URL = "https://www.googleapis.com/youtube/v3/playlistItems"
KEY_FILE = Path.home() / ".config" / "vault-yt" / "youtube-api-key"
STATE_DIR = Path(".vault-lifestyle") / "youtube"
MAX_ATTEMPTS = 3
_ID = r"[A-Za-z0-9_-]{11}"
_ID_PATTERNS = [
    re.compile(rf"youtu\.be/({_ID})"),
    re.compile(rf"[?&]v=({_ID})"),
    re.compile(rf"youtube\.com/(?:shorts|live|embed)/({_ID})"),
    re.compile(rf"youtube_video_id:\s*[\"']?({_ID})"),
]
_UNAVAILABLE = {"Private video", "Deleted video"}


@dataclass
class PlaylistItem:
    video_id: str
    title: str
    channel: str | None
    playlist_id: str
    playlist_label: str
    position: int
    added_at: str | None


@dataclass
class Plan:
    new: list[str] = field(default_factory=list)
    backlog: list[str] = field(default_factory=list)


# --- config / state -------------------------------------------------------


def load_config(vault: Path) -> dict[str, Any]:
    path = vault / STATE_DIR / "intake.json"
    cfg = json.loads(path.read_text(encoding="utf-8"))
    cfg.setdefault("new_per_day", 20)
    cfg.setdefault("backlog_per_day", 10)
    if not cfg.get("playlists"):
        raise ValueError(f"{path}: no playlists configured")
    return cfg


def load_state(vault: Path) -> dict[str, Any]:
    path = vault / STATE_DIR / "intake-state.json"
    if not path.exists():
        return {"bootstrapped": False, "videos": {}}
    return json.loads(path.read_text(encoding="utf-8"))


def save_state(vault: Path, state: dict[str, Any]) -> None:
    path = vault / STATE_DIR / "intake-state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def api_key() -> str:
    key = os.environ.get("YOUTUBE_API_KEY", "").strip()
    if not key and KEY_FILE.exists():
        key = KEY_FILE.read_text(encoding="utf-8").strip()
    if not key:
        raise RuntimeError(f"no YouTube API key: set YOUTUBE_API_KEY or write {KEY_FILE}")
    return key


# --- listing --------------------------------------------------------------


def _get_json(url: str) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 (fixed https host)
        return json.loads(resp.read().decode("utf-8"))


def list_playlist(playlist_id: str, label: str, key: str, fetch=_get_json) -> list[PlaylistItem]:
    items: list[PlaylistItem] = []
    token = None
    while True:
        params = {
            "part": "snippet,contentDetails",
            "maxResults": "50",
            "playlistId": playlist_id,
            "key": key,
        }
        if token:
            params["pageToken"] = token
        page = fetch(f"{API_URL}?{urllib.parse.urlencode(params)}")
        for it in page.get("items", []):
            sn = it.get("snippet", {})
            vid = it.get("contentDetails", {}).get("videoId") or sn.get("resourceId", {}).get(
                "videoId"
            )
            title = sn.get("title", "")
            if not vid or title in _UNAVAILABLE:
                continue
            items.append(
                PlaylistItem(
                    video_id=vid,
                    title=title,
                    channel=sn.get("videoOwnerChannelTitle"),
                    playlist_id=playlist_id,
                    playlist_label=label,
                    position=int(sn.get("position", len(items))),
                    added_at=sn.get("publishedAt"),
                )
            )
        token = page.get("nextPageToken")
        if not token:
            return items


# --- known IDs ------------------------------------------------------------


def known_video_ids(vault: Path) -> set[str]:
    """Video IDs the vault already holds, from raw/ and wiki/sources.

    Scans file names and contents, not just `youtube-<id>` names: a June diff
    missed a video whose raw file was named by title.
    """
    found: set[str] = set()
    for sub in ("raw", "wiki/sources"):
        for p in (vault / sub).glob("*.md"):
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            head = p.name + "\n" + text[:4000]
            for rx in _ID_PATTERNS:
                found.update(rx.findall(head))
    return found


# --- planning -------------------------------------------------------------


def update_state(
    state: dict[str, Any], items: list[PlaylistItem], known: set[str], today: str
) -> None:
    videos = state["videos"]
    first_run = not state.get("bootstrapped")
    for it in items:
        rec = videos.get(it.video_id)
        if rec is None:
            rec = videos[it.video_id] = {
                "title": it.title,
                "channel": it.channel,
                "first_seen": today,
                "added_at": it.added_at,
                "playlists": [],
                "status": "known" if it.video_id in known else ("backlog" if first_run else "new"),
                "attempts": 0,
            }
        if it.playlist_label not in rec["playlists"]:
            rec["playlists"].append(it.playlist_label)
        if it.video_id in known and rec["status"] in {"new", "backlog", "failed"}:
            rec["status"] = "known"
    state["bootstrapped"] = True


def plan_today(state: dict[str, Any], new_cap: int, backlog_cap: int) -> Plan:
    videos = state["videos"]

    def by_added(vid: str) -> str:
        return videos[vid].get("added_at") or ""

    # queued = a previous run died mid-capture; failed = retryable error last time
    retry = [
        v
        for v, r in videos.items()
        if r["status"] == "queued" or (r["status"] == "failed" and r["attempts"] < MAX_ATTEMPTS)
    ]
    new = sorted((v for v, r in videos.items() if r["status"] == "new"), key=by_added)
    backlog = sorted(
        (v for v, r in videos.items() if r["status"] == "backlog"), key=by_added, reverse=True
    )
    plan = Plan(new=(retry + new)[:new_cap])
    plan.backlog = backlog[:backlog_cap]
    return plan


def write_handoff(path: Path, vids: list[str], items: list[PlaylistItem]) -> None:
    first = {}
    for it in items:
        first.setdefault(it.video_id, it)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as f:
        for vid in vids:
            it = first[vid]
            rec = {
                "video_id": vid,
                "url": f"https://www.youtube.com/watch?v={vid}",
                "title": it.title,
                "source_provider": "youtube-data-api",
                "playlist_id": it.playlist_id,
                "playlist_title": it.playlist_label,
                "playlist_url": f"https://www.youtube.com/playlist?list={it.playlist_id}",
                "playlist_index": it.position + 1,  # API is 0-based, handoff 1-based
            }
            if it.channel:
                rec["channel"] = it.channel
            f.write(json.dumps(rec) + "\n")


# --- capture + reconcile ----------------------------------------------------


def capture(vault: Path, handoff: Path, run_id: str) -> int:
    cmd = [
        sys.executable, "-c", "from vault_yt.cli import main; main()",
        "--handoff", str(handoff), "--run-id", run_id, "--resume", "--vault", str(vault),
    ]  # fmt: skip
    return subprocess.run(cmd, check=False).returncode


def reconcile(
    vault: Path, run_id: str, plan: Plan, state: dict[str, Any], out_dir: Path, today: str
) -> dict[str, Any]:
    from vault_yt.manifest import default_manifest_path, load_manifest

    videos = state["videos"]
    manifest = load_manifest(default_manifest_path(vault, run_id))
    by_id = {item.video_id: item for item in manifest.items}
    captured = []
    for vid in plan.new + plan.backlog:
        rec = videos[vid]
        item = by_id.get(vid)
        lane = "new" if vid in plan.new else "backlog"
        if item is None or item.status in {"pending", "processing"}:
            continue
        if item.status in {"raw_written", "skipped_existing"}:
            rec["status"] = "captured"
            rec["captured_on"] = today
            rec["raw_path"] = Path(item.raw_path).as_posix() if item.raw_path else None
            if item.status == "raw_written":
                captured.append(
                    {
                        "video_id": vid,
                        "raw_path": rec["raw_path"],
                        "title": rec["title"],
                        "channel": rec.get("channel"),
                        "playlists": rec["playlists"],
                        "lane": lane,
                    }
                )
        else:
            rec["attempts"] = rec.get("attempts", 0) + 1
            retryable = bool(item.error and item.error.retryable)
            rec["status"] = "failed" if retryable and rec["attempts"] < MAX_ATTEMPTS else "skipped"
            rec["last_error"] = item.error.kind if item.error else item.status
    summary = {
        "date": today,
        "run_id": run_id,
        "captured": captured,
        "counts": _counts(videos),
    }
    (out_dir / "captured.json").write_text(json.dumps(summary, indent=1) + "\n", encoding="utf-8")
    return summary


def _counts(videos: dict[str, Any]) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in videos.values():
        out[r["status"]] = out.get(r["status"], 0) + 1
    return out


# --- entry point ------------------------------------------------------------


def run(vault: Path, dry_run: bool = False, today: str | None = None) -> dict[str, Any]:
    today = today or datetime.now(UTC).strftime("%Y-%m-%d")
    cfg = load_config(vault)
    state = load_state(vault)
    key = api_key()
    items: list[PlaylistItem] = []
    for pl in cfg["playlists"]:
        items.extend(list_playlist(pl["id"], pl["label"], key))
    update_state(state, items, known_video_ids(vault), today)
    plan = plan_today(state, cfg["new_per_day"], cfg["backlog_per_day"])
    out_dir = vault / "_ops" / "yt-intake" / today
    result = {
        "date": today,
        "listed": len(items),
        "new": plan.new,
        "backlog": plan.backlog,
        "counts": _counts(state["videos"]),
    }
    if dry_run:
        return result
    save_state(vault, state)
    vids = plan.new + plan.backlog
    if not vids:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "captured.json").write_text(
            json.dumps({"date": today, "captured": [], "counts": result["counts"]}) + "\n",
            encoding="utf-8",
        )
        return result
    run_id = f"yt-intake-{today}"
    handoff = out_dir / "handoff.jsonl"
    write_handoff(handoff, vids, items)
    for rec_id in vids:
        state["videos"][rec_id]["status"] = "queued"
    save_state(vault, state)
    capture(vault, handoff, run_id)
    summary = reconcile(vault, run_id, plan, state, out_dir, today)
    save_state(vault, state)
    result["counts"] = summary["counts"]
    result["captured"] = len(summary["captured"])
    return result


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(
        prog="vault-yt-intake", description="Daily playlist intake into the vault."
    )
    ap.add_argument("--vault", type=Path, required=True)
    ap.add_argument("--dry-run", action="store_true", help="List and plan; write nothing.")
    args = ap.parse_args(argv)
    result = run(args.vault.resolve(), dry_run=args.dry_run)
    print(json.dumps(result, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
