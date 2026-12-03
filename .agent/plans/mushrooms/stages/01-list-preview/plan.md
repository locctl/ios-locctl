# Stage Plan: Chrome-authenticated mushroom list and map preview

## Outcome

On macOS, users open a mushroom dialog, load/update the community list using an
existing Google Chrome login, and select a mushroom as a map target. Selecting
never changes the device location; the existing explicit location action does.

## Why now / Covers

User approved implementation on 2026-10-27 after agreeing the flow: Chrome only
for v1, automatic profile discovery, normal Chrome login + explicit completion,
manual refresh and refresh on open, no Chrome download link.

## Inputs

- Base: `0d352f6`; fetched origin/main is identical.
- Existing uncommitted `services/sheets_sync.py` edits must be preserved.
- Dia prototype verified cookies + Keychain + httpx can read this API. Chrome
  installed but had no target session at the start; Chrome still needs proof.
- Existing `MapView.submitCoordGo` / `App.handleSelectTarget` provide selection
  and map preview independently of `sim.teleport`.

## Acceptance

- **AC-1 [A]** Backend API tests cover Chrome missing, no session, multiple
  profiles, stale-session fallback, denied/timed-out Keychain access, upstream
  network/protocol errors, valid empty lists, and old-list preservation. Run
  `.venv/bin/python -m unittest discover -s packages/backend/tests` with backend
  on PYTHONPATH; exit 0. Cookies/CSRF/passwords must never reach API responses.
- **AC-2 [B]** Browser observations show mushroom entry opens a dialog; missing
  Chrome shows installation text without links; unauthenticated state offers
  Chrome login and an explicit completed-login retry; updates show counts/time
  and failures preserve old rows. Search/category filtering and empty results
  work; no background polling. API fixtures may prove deterministic UI cases.
- **AC-3 [B]** Selecting a valid row closes the dialog, centers a target marker,
  and sends zero location-changing requests until the explicit existing action.
  Invalid coordinates cannot be selected. Test in Navigate mode as well.
- **AC-4 [B]** Real Chrome authentication via backend's httpx returns a valid
  list. Report actual result; if user login/Keychain authorization is unavailable,
  retain this as outstanding and do not claim full live integration verification.
- **AC-5 [A]** Existing backend regressions, new tests and `pnpm build:fe` exit
  0; `git diff --check` passes. Review package integration and local request
  boundaries; source state recorded beside this plan.

## Must preserve

Existing movement/device lifecycle, coordinate preview, Sheets sync, bookmarks,
and route persistence. Do not collect other-site cookies, persist credentials,
automate Turnstile, store website passwords, or modify browser/keychain records.
Only the fixed records GET and login URL are used; no website write actions.

## Technical decisions

- Support stable macOS Google Chrome and its regular profiles only for v1.
  Read matching cookie rows read-only; use the user's Keychain for decryption.
  Root dev runs must use the original sudo user's home and Keychain identity.
- Cache only session credentials in process memory. Reuse while valid; rediscover
  after expiry or explicit completed-login action. Return only normalized list
  fields; cache last successful normalized list in memory, not bookmarks.
- New browser credential endpoints require an explicit request header and permit
  only local frontend/Electron origins. Do not expand existing global CORS.

## Out of scope

Other browsers/OSes, download links, background polling, writing to the mushroom
website, automatic device movement, and changes to existing bookmark storage.

## Re-plan triggers

Chrome cookies cannot be reused by httpx after normal authorization; upstream
coordinates require a materially different user workflow; or authentication
requires circumventing a security boundary. Repeated/unexplained failures route
to systematic debugging; default limit is 3 consecutive failed attempts.

## Amendments

None.
