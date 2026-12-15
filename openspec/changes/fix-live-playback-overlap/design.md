# Design

## Context

See `proposal.md` for the motivation. What shapes the approach:

- `play()` in `app.js` sets `endAt = offset + (duration || 5) + 0.3`, and the `timeupdate` handler stops once `currentTime` passes it. Browsers typically fire `timeupdate` about every 250 ms, so the real overrun is 0.3 to about 0.55 s. `playNext()` then runs 150 ms later and seeks back to the next item's `offset`.
- Transmissions within a call have no gap between them: all 201,938 consecutive pairs that have their call JSON in the database meet exactly. Pairs imported from the old `transcripts.jsonl` without a call JSON have approximate offsets that can overlap or leave a gap of up to about 1 s.
- `transmissions()` in `calls.py` gives the last transmission the rest of the recording: in all 272 test-set calls it ends exactly where the WAV does. So the 0.3 s margin protects no audio.
- A call's transmissions are committed in one transaction, and the feed sends them in id order, so the rest of a call is normally queued long before its first transmission ends.
- The live feed leaves out transmissions without text (`StreamFilters.match`), 20% of all. So the next queued item of a call is not always the next by index: of 155,940 transmissions with text that come after another one in their call, 7,497 have textless ones in between, and in 431 of these the gap is 0.25 s or less, within reach of the `timeupdate` overrun.
- Items already carry `call_id` and `index`, so the API needs no change.

## Goals / Non-Goals

**Goals:**
- Keep one `<audio>` element and the existing queue.

**Non-Goals:**
- Sample-accurate stops.
- Queueing whole calls instead of transmissions.
- Suppressing simulcast duplicates across talkgroups.

## Decisions

**1. Continue instead of stop and seek.** When `timeupdate` finds `currentTime >= playing.endAt`, look at `listen.queue[0]`. If listening is on and it follows `playing.t`, take it off the queue and make it `playing`, leaving the audio element alone. Otherwise stop as now.
- *Alternative: only drop the 0.3 s.* Still repeats up to about 250 ms because of `timeupdate`.
- *Alternative: stop precisely with a timer or Web Audio.* More code, and it would still put a pause and a seek in the middle of a conversation.
- *Alternative: queue calls.* Breaks filters by radio ID, the per-transmission display and `MAX_QUEUE`.

**2. "Follows" means the same `call_id` and either `index` one higher, or a higher `index` with `currentTime` already at or past its `offset`.** For direct neighbours offsets are not compared: exact ones meet anyway, and with approximate ones running on still plays the file once, where seeking could repeat audio. The second case covers items left out of the queue in between: seeking would go back, so run on.
- *Alternative: run through any gap under about 0.5 s.* It would also smooth over more textless key-ups, but with a radio ID filter it would play other radios on purpose; the client can't tell why an item is missing.

**3. Advance in a loop.** A transmission shorter than the `timeupdate` interval can be over before the event that would start it, so keep advancing while `currentTime` is past the new `endAt` and the next item follows.

**4. `ended` advances too.** Once the file has ended, everything that follows in the same call has been heard, so `ended` takes all following items (decision 2) off the queue before stopping, without looking at `endAt`. Otherwise a short last transmission could be played again. `error` and skip don't: skip must go to the next transmission, through the existing stop and `playNext()`.

**5. Ignore a stale `ended`: the handler returns unless `player.ended` is true.** Without the 0.3 s margin, `timeupdate` at the end of the file often stops the last transmission before `ended` fires. After a row played by hand, `playNext()` runs at once; if the next item is in the same file, `play()` only seeks, and the old `ended` then arrives with the new item playing. With decision 4 that would throw away the rest of the call (reproduced in Chromium with a copy of the player). After the seek, `player.ended` is already false. Live items aren't affected, because their `done` waits 150 ms.

**6. `togglePlay()` removes the row's transmission from `listen.queue` by id** before playing it. Otherwise it plays again from the queue.

**7. An item continued into is a live item.** It gets `live: true` and the live `done` callback, also when the item before it was a row played by hand, so ■ stops it and the queue goes on after it. `playNext()` and the continuation share that callback.

**8. `endAt = offset + (duration ?? 5)`.** No margin, for live items and for rows played by hand. `??` keeps the 5 s fallback for a missing duration only, so a zero duration isn't treated as missing (none is in the database today).

**9. Verify in a browser.** The project has no JavaScript test setup and the pytest suite doesn't cover the UI. Use Playwright with headless Chromium from a throwaway venv, as before, against a scratch database, recording the audio element's `seeking`, `play` and `pause` events and `currentTime`. Run the same script on the old code first, to show that it detects the repeat.

## Risks / Trade-offs

- [A following transmission that isn't queued, because of a filter, is still audible for up to about 250 ms] → Accepted: it isn't repeated, and it is shorter than today.
- [A longer transmission without text between two queued ones still makes playback stop, wait and seek forward] → Accepted, as today: nothing is repeated, and its audio has no transcript.
- [Old imported calls without a call JSON have offsets up to about 1 s off, so without the margin a row played by hand can stop up to about 1 s early] → Accepted: history only; new calls have exact offsets.
- [Browsers may throttle timers and `timeupdate` in a background tab, making stops later] → Continuation and decision 2 don't depend on the interval; check by ear with the tab in the background.
- [The display moves on up to about 250 ms late] → Accepted; not noticeable next to speech.
- [`MAX_QUEUE` drops the oldest items, so a call can lose its next transmission while playing] → The next item then doesn't follow, and playback stops and seeks forward to it as now.
- [A call split by a feed batch boundary could deliver the next transmission after the current one ended] → It plays from its start, as now, and may repeat up to about 250 ms. Feed batches hold 500 rows, so this takes a large backfill.
- [Only Chromium is tested automatically; Firefox and Safari may order media events differently] → A final check by ear on the live scanner, in the user's browser.
