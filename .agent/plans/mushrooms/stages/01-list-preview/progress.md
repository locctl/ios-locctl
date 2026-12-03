# Stage Progress: Chrome-authenticated mushroom list and map preview

## State

`REPLAN_REQUIRED`

## Source state

- Base commit: `0d352f6`
- Starting worktree: only `packages/backend/services/sheets_sync.py` modified by user.

## Failure counter

- Consecutive failures: 0
- Last error class: none

## Failures

- 2026-10-27: initial new-test run exited 1 (18 passed, 1 failed). Test fixture
  assumed no system Chrome installation; mocked app resolution explicitly so
  login argument assertions are independent of the host machine.

## In-progress checkpoints

### 2026-10-27 — coordinate contract discovery

- Chrome probe after user login returned HTTP 200 / 4,695 records via httpx.
- Actual `location` values are country/city labels, not coordinates. Records have
  no lat/lng fields. Authenticated website JS reads coordinates using an ECDH
  handshake (`POST /api/coord_key`) followed by `POST /copy_click/{id}`. Its own
  comments describe daily quota consumption and separate copy/open caches.
- Only authenticated GETs were used during research; no coordinate POST was sent.
- User asked asynchronously whether to authorize on-click quota-consuming reads
  or keep v1 list-only with manual copying. Original read-only plan cannot prove
  AC-3 using real rows until this material boundary is resolved.
- List/login backend and its tests have been written independently; no movement
  integration or coordinate-handshake code has been added.

## Evidence entries

### 2026-10-27 — REPLAN_REQUIRED

**Base commit:** `0d352f6`

**Source state (SHA-256):**
- main.py: `b5d1c70f849cac9fb84671ffe2b197e09e2c0bb13920a37d3f06ad65085dca96`
- requirements.txt: `797981bcb90477ac5c9746a178e6e43dfa9fb1051e46c0c1a9da2553e50560a0`
- api/mushrooms.py: `7ef957c0692247b5390c0e890942b124bbf65d3a309d26f5dc6855d71e1c826b`
- models/mushrooms.py: `c5120afdb19e37227d991273b9141b03de73e9026a2f0dccda3b7567d893536b`
- services/chrome_session.py: `553e1dd6f83c668aada58042d03db8f68184de563b764a317fd6f351887d787d`
- services/mushrooms.py: `cac6d1f140bd39f9a021042ce08926c6e550c72fea28231dbfbc30189a004042`
- tests/test_mushrooms.py: `e882962b5e00618f76d296edfe124c11f31e07ceeb0b9f458aef527ebc09e9d8`

**Acceptance results:**
- AC-1: new API/reader suite passed (19 tests), including authentication fallback,
  denied/timed-out keychain, profile isolation, host integrity, redacted API
  output, stale-data retention, network and protocol errors.
- AC-2: outstanding; UI not implemented pending the coordinate decision.
- AC-3: cannot be fulfilled for real rows by the original read-only contract.
- AC-4: Chrome prototype returned HTTP 200 / 4,695 records; production reader
  integration not yet live-tested. User confirmed Chrome login in chat.
- AC-5: backend suite reported all 30 tests OK; diff whitespace check exit 0.
  Frontend build not run (frontend unchanged).

**Self-review:** checked that new code uses fixed upstream URLs, reads only
session/mvid for the target host and parent domain, does not persist secrets,
keeps cookies in backend process memory, and leaves user sheets_sync.py edits
untouched. New endpoints enforce an explicit header and local UI origin.

**Deviation / reason:** upstream hides coordinates behind a quota-consuming
POST flow, invalidating the read-only list-to-map premise. No coordinate POSTs
were sent. User decision needed before creating the revised stage contract.

**Failure counter:** reset at terminal boundary; one test-fixture failure was
corrected and both new and full suites subsequently passed.
