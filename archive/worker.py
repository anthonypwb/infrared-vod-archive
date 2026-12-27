"""Reconcile pending uploads and drain eligible complete recordings oldest first."""
import argparse
import json
import os
import signal
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from .core import ArchiveError, read_config, reserve, settle, timestamp, upload_metadata, utcnow
from .source import (acquire, discover_kick, eligible_date, ensure_media_tools, fetch_playlist,
                     parse_playlist, read_kick_source, resolve)
from .state import StateStore
from .budget import admit, has_room, pause
from .youtube import YouTube


RECOVERY_ID = "01a2ab3e-8d08-78a3-a320-e17477a48050"


def recovery_run():
    # One operator-requested recovery of the failed preflight, never a new poll.
    return (os.environ.get("GITHUB_RUN_ID") == "51813690015"
            and os.environ.get("GITHUB_RUN_ATTEMPT") == "2")


def recovery_candidate(vod):
    return (recovery_run() and vod.get("id") == RECOVERY_ID
            and vod.get("public_vod_id") == RECOVERY_ID
            and vod.get("started_at") == "2026-12-25T03:28:53+00:00"
            and vod.get("title") == "COMMUNIST CHRISTMAS"
            and vod.get("status") == "retry" and vod.get("attempts") == 3
            and vod.get("note") == "Unsupported HLS #EXT-X-DISCONTINUITY before segment 18"
            and not any(vod.get(k) for k in ("youtube_id", "upload_started_at", "media")))


def discover(config):
    return discover_kick(config)


def merge_inventory(state, rows):
    # A feed migration establishes a baseline, not a historical bulk backfill.
    # A same-day recording remains eligible under monitoring_started_at below.
    already_monitoring_kick = bool(state.get("kick_monitoring_started_at"))
    for row in rows:
        metadata = {key: value for key, value in row.items() if key != "master_url"}
        if row["id"] not in state["vods"]:
            state["vods"][row["id"]] = {**metadata, "status": "discovered", "attempts": 0,
                "first_seen": timestamp(), "new_since_monitoring": already_monitoring_kick}
        else:
            existing = state["vods"][row["id"]]
            old_source = existing.get("source_url", "")
            if old_source.startswith("https://infrared-transcripts.pages.dev/"):
                existing.setdefault("transcript_url", old_source)
            existing.update(metadata)
    state.setdefault("kick_monitoring_started_at", timestamp())


def automatic_candidates(state, eligible, config=None):
    if config and config.get("backfill_available_vods"):
        return sorted(eligible, key=lambda v: (v["started_at"], v["id"]))
    start_date = datetime.fromisoformat(state["monitoring_started_at"]).date().isoformat()
    return [v for v in eligible if v["date"] >= start_date
            or v.get("new_since_monitoring") or v.get("attempts", 0)]


def can_attempt(vod, config, now=None):
    now = now or utcnow()
    if vod["status"] not in ("discovered", "retry", "downloading"):
        return False
    if vod.get("attempts", 0) >= config["max_transfer_attempts"] and not recovery_candidate(vod):
        return False
    if not eligible_date(vod.get("date"), config["max_source_age_days"], now.date()):
        return False
    return not vod.get("retry_after") or datetime.fromisoformat(vod["retry_after"]) <= now


def weekly_count(state, now=None):
    cutoff = (now or utcnow()) - timedelta(days=7)
    return sum(bool(v.get("upload_started_at")) and datetime.fromisoformat(v["upload_started_at"]) >= cutoff
               for v in state["vods"].values())


def reconcile(state, youtube, store):
    for vod in state["vods"].values():
        if vod["status"] in ("uploading", "upload_unknown") and not vod.get("youtube_id"):
            match = youtube.recent_match(vod["id"])
            if match:
                vod["youtube_id"] = match
                vod["status"] = "uploaded_pending"
                store.save(state)
            else:
                # No match is not proof that YouTube did not receive the upload.
                vod["status"] = "upload_unknown"
                vod["note"] = "Upload outcome unknown; automatic duplicate upload suppressed"
        if vod["status"] == "uploaded_pending":
            status, message = youtube.verify_video(vod)
            vod["status"] = "uploaded_pending" if status == "pending" else status
            vod["note"] = message
            if status == "archived":
                vod["archived_at"] = timestamp()
                if vod.get("is_pilot"):
                    state["pilot_verified"] = True
                    state["pilot_video_id"] = vod["youtube_id"]
            store.save(state)


def run(mode, vod_id=None):
    config = read_config()
    if recovery_run():
        if mode != "auto" or vod_id:
            raise ArchiveError("Unexpected recovery invocation")
        vod_id = RECOVERY_ID
    if mode == "discover":
        rows = discover(config)
        recent = [v for v in rows if eligible_date(v["date"], config["max_source_age_days"])]
        report = {"discovery_source": "kick", "entries": len(rows),
                  "dated_entries": sum(bool(v["date"]) for v in rows),
                  "recent_entries": len(recent),
                  "examples": [{k: v for k, v in row.items() if k != "master_url"} for row in rows[:5]],
                  "media_downloaded": False}
        if vod_id:
            recent = [v for v in recent if vod_id in (v["id"], v.get("public_vod_id"))]
            if len(recent) != 1:
                raise ArchiveError("Requested recording absent or ambiguous in the current source index")
        if recent:
            latest = max(recent, key=lambda v: (v["started_at"], v["id"]))
            try:
                variant, playlist = resolve(read_kick_source(latest, rows))
                layout, segment_count = {}, 0
                for line in playlist.splitlines():
                    tag = line.strip().partition(":")[0]
                    if tag == "#EXTINF":
                        segment_count += 1
                    elif tag in {"#EXT-X-MAP", "#EXT-X-DISCONTINUITY", "#EXT-X-GAP", "#EXT-X-BYTERANGE", "#EXT-X-KEY"}:
                        detail = layout.setdefault(tag, {"count": 0, "first_after_segments": segment_count})
                        detail["count"] += 1
                report["playlist_layout"] = {"segments": segment_count, "tags": layout}
                segments = parse_playlist(playlist, variant)
                report["source_preflight"] = {"id": latest["id"], "status": "accessible_complete_playlist",
                    "segments": len(segments), "duration_seconds": sum(s["duration"] for s in segments)}
            except Exception as exc:
                report["source_preflight"] = {"id": latest["id"], "status": "blocked",
                    "reason": str(exc) if isinstance(exc, ArchiveError) else type(exc).__name__}
        print(json.dumps(report, indent=2))
        return
    # Accept old manual calls without treating a calendar date as a lock.
    if mode == "daily":
        mode = "auto"
    store = StateStore()
    state = store.load()
    if state.get("budget_pause"):
        print("Existing pause retained. Inspect the ledger before resuming.")
        return
    started = time.monotonic()
    if config["monthly_runtime_minutes"] is not None:
        def budget_timeout(signum, frame):
            raise ArchiveError("Budget preflight exceeded two minutes")
        signal.signal(signal.SIGALRM, budget_timeout)
        signal.alarm(120)
        try:
            if not admit(store, state, config):
                return
        finally:
            signal.alarm(0)
    key = os.environ.get("GITHUB_RUN_ID", "local") + "-" + os.environ.get("GITHUB_RUN_ATTEMPT", "1")
    month = reserve(state, key, config["run_reservation_minutes"], config["monthly_runtime_minutes"])
    state["last_check"] = {"started_at": timestamp(), "run": key, "mode": mode}
    store.save(state)

    def gate():
        if time.monotonic() - started > (config["run_reservation_minutes"] - 5) * 60:
            raise ArchiveError("Run time allowance reached")

    def alarm_handler(signum, frame):
        raise ArchiveError("Run time allowance reached")

    signal.signal(signal.SIGALRM, alarm_handler)
    signal.alarm((config["run_reservation_minutes"] - 5) * 60)
    try:
        # Idle polls only need the public Kick index. Authenticate the
        # destination before reconciliation or any transfer.
        youtube = None
        if mode == "verify" or any(v["status"] in ("uploading", "upload_unknown", "uploaded_pending")
                                   for v in state["vods"].values()):
            youtube = YouTube()
            youtube.verify_channel(os.environ.get("YOUTUBE_CHANNEL_ID"), config["destination_handle"])
            reconcile(state, youtube, store)
            if mode == "verify":
                return
        if mode == "auto" and not state["pilot_verified"]:
            retry_pilots = [v for v in state["vods"].values() if v.get("is_pilot") and can_attempt(v, config)]
            if retry_pilots:
                mode, vod_id = "pilot", retry_pilots[0]["id"]
            else:
                print("Waiting for a successful pilot upload; automatic transfers have not started.")
                return
        if mode == "pilot" and state["pilot_verified"]:
            print("Pilot already verified; use the recurring workflow.")
            return
        if any(v.get("is_pilot") and v["status"] in ("uploading", "upload_unknown", "uploaded_pending", "blocked")
               for v in state["vods"].values()) and not state["pilot_verified"]:
            print("Existing pilot requires verification or reconciliation; another pilot was not uploaded.")
            return
        rows = discover(config)
        merge_inventory(state, rows)
        if recovery_run() and not recovery_candidate(state["vods"].get(RECOVERY_ID, {})):
            raise ArchiveError("Recording is no longer awaiting playlist recovery")
        if "monitoring_started_at" not in state:
            state["monitoring_started_at"] = timestamp()
        current_ids = {row["id"] for row in rows}
        state["last_check"]["listed"] = len(current_ids)
        eligible = [v for v in state["vods"].values() if v["id"] in current_ids and can_attempt(v, config)]
        if vod_id:
            eligible = [v for v in eligible if v["id"] == vod_id]
            if not eligible:
                raise ArchiveError("Requested VOD is absent, stale, undated, or already processed")
        elif mode == "auto":
            eligible = automatic_candidates(state, eligible, config)
        state["last_check"]["eligible"] = len(eligible)
        if not eligible:
            print("No eligible available VOD; no media transferred.")
            return
        if youtube is None:
            youtube = YouTube()
            youtube.verify_channel(os.environ.get("YOUTUBE_CHANNEL_ID"), config["destination_handle"])
        ordered = sorted(eligible, key=lambda v: (v["started_at"], v["id"]), reverse=mode == "pilot")
        if mode == "pilot" or vod_id:
            ordered = ordered[:1]
        drain(ordered, rows, mode, config, state, store, youtube, gate,
              started + (config["run_reservation_minutes"] - 5) * 60)
    finally:
        signal.alarm(0)
        settle(state, month, key, time.monotonic() - started)
        state["last_run_at"] = timestamp()
        store.save(state)
        summary = {"check": state["last_check"], "pilot_verified": state["pilot_verified"],
                   "monthly_recorded_minutes": sum(state["budget"][month].values()),
                   "statuses": {v["id"]: {"status": v["status"], "youtube_id": v.get("youtube_id"),
                                          "note": v.get("note"), "diagnostic": v.get("diagnostic")} for v in state["vods"].values()
                                if v["status"] != "discovered"}}
        Path("report.json").write_text(json.dumps(summary, indent=2) + "\n")
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
                out.write("## Infrared archive run\n\n```json\n" + json.dumps(summary, indent=2) + "\n```\n")
        if not has_room(sum(state["budget"][month].values()), config):
            pause(store, state, "Remaining monthly budget is reserved for safe shutdown")


class SourceDeferred(ArchiveError):
    """Only raised after a pre-upload failure was checkpointed."""


def drain(ordered, rows, mode, config, state, store, youtube, gate, deadline):
    """One snapshot, one transfer at a time. Recheck eligibility after each item."""
    longest = 0
    failures = []
    completed = state["last_check"]["processed"] = []
    for vod in ordered:
        if not can_attempt(vod, config):
            continue
        if config["max_new_uploads_per_week"] is not None and weekly_count(state) >= config["max_new_uploads_per_week"]:
            break
        # Use observed transfer cost to avoid spending a retry on a nearly
        # exhausted runner. All unstarted recordings stay eligible next wake.
        start = time.monotonic()
        if deadline - start < max(300, longest * 1.5):
            break
        gate()
        try:
            transfer(vod, rows, mode, config, state, store, youtube, gate)
        except SourceDeferred:
            # A verified source failure is local. An uncertain write, token
            # failure or unknown upload must end this run for reconciliation.
            if mode != "auto" or vod["status"] != "retry":
                raise
            failures.append(vod["id"])
        else:
            completed.append(vod["id"])
        longest = max(longest, time.monotonic() - start)
    state["last_check"]["source_failures"] = failures
    if failures:
        raise ArchiveError(f"{len(failures)} source attempt(s) deferred. See the archive report.")


def transfer(vod, rows, mode, config, state, store, youtube, gate):
    existing = youtube.recent_match(vod["id"])
    if existing:
        vod.update(status="existing_archive", youtube_id=existing,
                   note="Matching source ID already exists on the archive channel; no duplicate uploaded")
        store.save(state)
        return
    vod["attempts"] += 1
    vod["status"] = "downloading"
    vod["is_pilot"] = mode == "pilot"
    store.save(state)
    try:
        master = read_kick_source(vod, rows)
        if not eligible_date(vod.get("date"), config["max_source_age_days"]):
            raise ArchiveError("Source date is missing or outside the allowed age")
        variant, playlist = resolve(master)
        if recovery_run() and vod["id"] == RECOVERY_ID:
            from .source import parse_restarted_recording
            segments = parse_restarted_recording(playlist, variant)
        else:
            segments = parse_playlist(playlist, variant)
        if sum(s["duration"] for s in segments) > config["max_source_duration_seconds"]:
            raise ArchiveError("Source exceeds the full-upload duration limit")
        # Completed source must remain unchanged across a short settling period.
        time.sleep(config["source_settle_seconds"])
        gate()
        if fetch_playlist(variant) != playlist:
            raise ArchiveError("Source is still changing; retry later")
        ensure_media_tools()
        gate()
        with tempfile.TemporaryDirectory(prefix="infrared-archive-") as tmp:
            output = Path(tmp) / "vod.mp4"
            vod["media"] = acquire(segments, output, config, gate)
            gate()
            vod["status"] = "uploading"
            vod["upload_started_at"] = timestamp()
            store.save(state)  # Durable barrier before a non-idempotent YouTube request.
            vod["youtube_id"] = youtube.upload(output, upload_metadata(vod), gate)
            vod["status"] = "uploaded_pending"
            store.save(state)
            reconcile(state, youtube, store)
            print("Uploaded:", "https://www.youtube.com/watch?v=" + vod["youtube_id"])
    except Exception as exc:
        if vod["status"] == "downloading":
            vod["status"] = "retry"
            vod["retry_after"] = (utcnow() + timedelta(minutes=15)).isoformat()
        elif vod["status"] == "uploading":
            vod["status"] = "upload_unknown"
        if hasattr(exc, 'diagnostic'):
            vod['diagnostic'] = exc.diagnostic
        vod["note"] = str(exc) if isinstance(exc, ArchiveError) else type(exc).__name__
        store.save(state)
        if vod["status"] == "retry":
            raise SourceDeferred(vod["note"]) from None
        raise


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("discover", "pilot", "verify", "auto", "daily"))
    parser.add_argument("--vod-id")
    args = parser.parse_args()
    try:
        run(args.mode, args.vod_id)
    except Exception as exc:
        # Never emit exception bodies containing source URLs, sessions, or OAuth responses.
        message = str(exc) if isinstance(exc, ArchiveError) else type(exc).__name__
        print("Archive stopped:", message)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
