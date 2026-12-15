# Tasks

## 1. Reproduce

- [x] 1.1 In the scratchpad (not the repo), write a script that fills a scratch database and media directory through `db.store.save_call()` with calls of two and three back-to-back transmissions (including a 0.2 s one in the middle, a 0.2 s one at the end, and textless ones of 0.1 s and 3 s between two with text), runs the API on it, and drives the UI with Playwright while calls are added, recording the audio element's `seeking`/`play`/`pause` events and `currentTime`. Verify that on the current code it reports a seek back to the start of the second transmission after playback had passed it

## 2. Fix playback

- [x] 2.1 In `src/tacn_scanner/api/static/app.js`, end playback at `offset + (duration ?? 5)` without the 0.3 s margin, and continue into the next queued transmission when it follows in the same call (design decisions 1-3, 7 and 8), updating the bar, queue count and highlighted row. Verify with the script that a two-transmission call plays with one `play`, no seek after the first, and the display moved on, and that a 0.1 s textless transmission in between causes no seek back
- [x] 2.2 Make `ended` return unless `player.ended`, and otherwise take the call's following items off the queue before stopping (design decisions 4 and 5). Verify with the script that a call ending in a 0.2 s transmission plays once and the next call then plays, and that playing by hand the last row of a queued call is followed by the call's other transmissions, none lost
- [x] 2.3 Make `togglePlay()` remove the row's transmission from the live queue (design decision 6). Verify with the script that the queue count drops by one and the transmission plays only once
- [x] 2.4 Update the playback notes on `static/` in `AGENTS.md` (the end of playback, the continuation, the stale `ended` guard, the queue removal, and why). Verify that no mention of `+ 0.3` is left there and that README's Listen live description still holds

## 3. Integration checks

- [x] 3.1 Run the script over the remaining scenarios in `specs/live-listening/spec.md` (0.2 s transmission in the middle, 3 s textless transmission in between, row played by hand with and without listening, radio ID filter, next item from another call, skip, stop) and verify each passes with no console errors
- [x] 3.2 Verify that `uv run pytest` and `uv run ruff check .` pass
- [x] 3.3 Rebuild the API with `docker compose up -d --build api` after the user agrees, reload the page, and have the user confirm by ear that calls with several transmissions no longer repeat, also with the tab in the background
