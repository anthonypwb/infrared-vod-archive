# Operations

## Inventory-driven operation

GitHub checks the current Kick inventory every four hours, at minute 17 UTC.
Any start time is valid. A delayed or manual check has the same eligibility rules.
No second clock, date lock, weekly upload count or monthly project allowance applies.
Manual discovery is read-only. Other modes require `ARCHIVE_CONNECTED=true` on main.

| Mode | Behavior |
| --- | --- |
| `discover` | Inspect index and playlist metadata only |
| `pilot` | One initial transfer, newest or specified exact UUID, until verified |
| `verify` | Reconcile prior uploads only |
| `auto` | Reconcile, identify current eligible originals, then work through them oldest first |

One worker owns the shared queue at a time. Each transfer has a conditional
state write before upload. `last_check` records the run, listed and eligible
counts, handled IDs and deferred source IDs where available. A handled ID can
also mean a prior upload was found. Confirm `archived` before counting a public
success. State lives on `archive-state`. The previous `last_daily_check` is historical.

## Direct Kick discovery

Both discovery and media retrieval use Kick directly. The worker validates the
`infrared` channel's ID (`129849`) and reads its recent public recordings via
`https://kick.com/api/v2/channels/infrared/videos`. No transcript-site request is
required. Live, private, deleted and pruned entries are excluded. A VOD must also
have a completed, settled HLS playlist before any transfer starts.

The user authorized oldest-first archival of the currently available backlog on
October 20, 2026. `backfill_available_vods=true` includes older unarchived recordings
from Kick's current public completed index, sorted by exact UTC start time. A null
`max_source_age_days` removes the former 21-day cutoff; it does not imply that media
is still available. Valid non-future dates, fresh playback URLs and complete,
accessible playlists remain required. UUIDs, attempts, YouTube IDs, pilot results and
budget history are preserved. Previously recorded transcript links are
retained as optional provenance, not used to discover or retrieve the source.
Playback URLs are kept only in memory and refreshed from each run's current index.
An in-flight pilot continues using the commit it started with.

A poll uses the current public inventory once. Verified previous uploads and
local source failures do not consume a slot. Each transfer uses its own temporary
directory. The worker stops admitting new items when the remaining runner time
drops below five minutes or 1.5 times the longest attempt this run. Unstarted
recordings remain available to the next poll. Platform file, duration, disk,
retry and runner constraints still protect complete recordings.

The default `monthly_runtime_minutes` is null. Keep approximate usage records
for visibility. Historical account data stays intact. The worker skips the
monthly Actions sweep under this setting. A numeric cap can restore that code
path if needed. An existing pause is never cleared automatically. The reset
workflow is manual only. Account-wide billing settings are independent.

## Stop and resume

Set repository Actions variable `ARCHIVE_CONNECTED=false` to skip future scheduled
jobs. Disable or cancel a running workflow in GitHub Actions when an immediate stop
is needed. Reset the variable to `true` to resume the already-configured schedule.
Do not delete `state.json` to resume; that loses duplicate prevention and the ledger.

## Failure handling

- **HTTP 403/404 at source:** preserve state, retry at most three source attempts;
  no alternate accounts, proxy bypasses, or invented source URLs. If expired, an
  accessible authorized copy is needed.
- **Live/changing playlist:** wait for completion; no partial archive is published.
- **Unknown date or changed Kick index layout:** discovery stops before acquisition.
  Correct the parser using a verified current Kick response. Do not fabricate a date,
  use stale saved playback URLs or silently switch back to delayed transcript discovery.
- **Output too large:** stop. Moving to a larger worker or storage service is a
  separate infrastructure decision; the code does not silently lower quality.
- **`upload_unknown`:** inspect YouTube Studio and recent source-ID mappings before
  any retry. If a matching video exists, record its ID and use `uploaded_pending`.
  If the operator verifies that no upload exists (including processing/private
  uploads), reset to `retry` and remove `upload_started_at` to permit another attempt.
  A lost response is not proof of failure.
- **YouTube `blocked`:** inspect rejection, privacy, processing or duration problems.
  Do not publish a replacement automatically. Once corrected, set `uploaded_pending`
  to recheck that same video.
- **Expired OAuth token:** run the connection helper again after resolving the
  consent/token issue. A new token is stored as an Actions secret.

Failure notification comes from GitHub Actions according to the account's notification
settings. There is no configured email, Slack, or separate ChatGPT notification service.

## Scope and provenance

The user authorized full public republication of Infrared livestreams and selected
@archiveinfrared as the destination on October 20, 2026, then authorized the
available Kick backlog. No unrelated channel,
thumbnails, paid storage or Talonsight production changes
are included. General rights permission is not represented as a provider OAuth grant.

Each successful record includes the original source UUID, Kick recording URL, title/date,
source byte hash, segment count, duration, codec/dimension checks and YouTube ID.
This is a lookup map for later integration, not proof that YouTube supplies a recoverable
original file. A full restore-to-edit workflow remains to be validated separately.

## Basic upload metadata

The fixed channel tags in `archive/core.py` are included with every new upload.
Descriptions use the clean stream template without permission wording. The creator
cancelled transcript-based enrichment and post-upload editing on October 21, 2026.
The daily metadata task is disabled. See `docs/METADATA.md` for the current policy.

## Creator edits after upload

On October 21, 2026 the creator confirmed that the roughly 51-second difference
on War (BWGvzMeL9CY) was an intentional YouTube edit removing copyrighted intro
material, and requested that small duration changes not trigger archive warnings.
Post-upload duration verification now flags only differences greater than the
larger of five minutes or five percent of source duration. The measured difference
and threshold are saved in duration_check. Source download and pre-upload file
checks remain strict. Archived videos are not periodically rechecked or reuploaded
because of subsequent edits. This policy does not change source download retries.
