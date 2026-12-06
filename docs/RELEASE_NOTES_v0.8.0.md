# Activity Images v0.8.0

Feature release: independent automatic generation authorization per calendar (#13).

## Changes

- Healthy, verified and explicitly auto-enabled calendars can authorize missing-image generation even when another monitored calendar is unavailable, times out, returns invalid data or cancels its read.
- Calendar Coverage distinguishes display freshness, automatic generation authorization and global deletion completeness. Refresh Coverage remains resolve-only and never initiates a paid request.
- Preserve exact ignored-title handling, normalized-title deduplication, persisted job provenance and explicit retry boundaries. Revalidate authorization immediately before provider calls and permitted 429 retries.
- Keep permanent deletion fail-closed. Recheck global live demand and exact/fuzzy image consumers before replacement generation and mapping commit; refuse stale retry confirmation without consuming the retry token.
- Preserve existing library files, associations, configuration entries and entity IDs. Stale or invalid sources cannot occupy all 64 display slots ahead of valid live sources; the existing bounds on demand remain in effect.

Existing automatic-generation selections are preserved. This release does not grant new paid authorization. The installer minimum remains Home Assistant 2026.11.0; the native test target is Core 2026.12.0 with Python 3.14.10.

## Verification and upgrade

The accepted implementation passed an independent review, 418 Python tests, nine native HA smoke tests, 27 coverage thresholds, strict typing and lint, and 87 frontend tests. Tests use synthetic calendars and a fake image provider; they do not establish live provider compatibility or authorize real charges.

Use the stable Marketplace release and retain the existing configuration entry. Let active generation and deletion operations settle before updating. Keep the previous release and a verified recovery point. Restart Home Assistant as required, then check the loaded version, entity identities, queue, library, Repairs and read-only Coverage without starting paid work. Review live calendar selections before enabling automatic generation.
