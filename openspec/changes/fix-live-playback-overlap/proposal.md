# Proposal

## Why

While listening live, some audio plays twice. The web UI plays each transmission of a call separately from the call's one recording, lets each run 0.3 s or more past its end, then seeks back to play the next one, so the start of the next transmission is heard twice. In the current database 45% of the transmissions that can play live (those with text) directly follow another such one in the same call, so their start repeats. About 6% of those are 0.55 s or shorter and can repeat whole.

## What Changes

- When the next transmission in the live queue directly follows the one playing in the same call, playback runs on into it without stopping, pausing or seeking. The bar, the queue count and the highlighted row move on to it. The same happens when playback has already reached the next queued transmission of the call although others lie between them (the live feed leaves out transmissions without text), so playback never goes back over audio just heard.
- Playback of a transmission ends at its end, not 0.3 s after it. This also applies to a row's ▶ button.
- Playing a row by hand takes that transmission off the live queue, so it doesn't play again when its turn comes.
- Out of scope: the same message recorded on two talkgroups (simulcast dispatches), which still plays once per talkgroup. It is rare (a search of 185,412 calls for the same longer text within 10 s found two such pairs; pairs whose transcripts differ slightly would be missed) and needs a different solution.

## Capabilities

### New Capabilities

- `live-listening`: how the web UI plays new transmissions as they arrive: order, continuity within a call, and what it shows while playing. This change specifies only the playback behavior it touches.

### Modified Capabilities

None.

## Impact

- `src/tacn_scanner/api/static/app.js`: the audio and listen-live sections.
- `AGENTS.md`: the playback notes on `static/`. `README.md` needs no change: its description of Listen live stays true.
- No change to the API, the database, the transcriber or dependencies. Only the API image is rebuilt.
