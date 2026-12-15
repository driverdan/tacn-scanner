# live-listening Specification

## Purpose

Lets a user hear new radio transmissions in the web UI as they arrive, one after another, with each part of a recording heard once.

## Requirements

### Requirement: Consecutive transmissions of a call play continuously
While listening live, when the next queued transmission directly follows the one playing in the same call, the web UI SHALL continue the recording into it without pausing, seeking or repeating audio.

#### Scenario: Two transmissions of one call
- **WHEN** a call with two back-to-back transmissions arrives while the user is listening live and nothing else is playing
- **THEN** the call's recording plays once from the start of the first transmission to the end of the second, with no pause and no audio repeated

#### Scenario: Very short transmission in the middle of a call
- **WHEN** a call with three back-to-back transmissions arrives and the second is 0.2 s long
- **THEN** each of the three is heard once, and none is played again afterwards

#### Scenario: Very short transmission at the end of a call
- **WHEN** a call whose last transmission is 0.2 s long arrives, followed by another call
- **THEN** the first call's recording plays once to its end, and then the other call plays from its start

#### Scenario: Row played by hand runs into the queue
- **WHEN** the user is listening live, plays by hand the first transmission of a call whose transmissions are all still queued, and nothing is queued before them
- **THEN** playback continues into the call's second transmission without repeating audio

### Requirement: Playback never goes back over audio just heard
While listening live, when the transmission playing ends and playback has already reached the start of the next queued transmission of the same call, the web UI SHALL continue into it instead of seeking back, even if transmissions that are not queued lie between the two.

#### Scenario: Short transmission without text in between
- **WHEN** a call arrives whose first and third transmissions have text and whose second has none and is 0.1 s long
- **THEN** playback goes from the first to the third without any part of the recording being heard twice

#### Scenario: Long transmission without text in between
- **WHEN** a call arrives whose first and third transmissions have text and whose second has none and is 3 s long
- **THEN** playback stops within half a second of the first's end, and the third plays from its start

### Requirement: Display follows continuous playback
When playback continues from one transmission into the next, the web UI SHALL show the new transmission as the one playing and remove it from the queue count.

#### Scenario: Moving on within a call
- **WHEN** playback runs from the first transmission of a call into the second
- **THEN** within half a second the bar shows the second transmission's talkgroup, time, radio ID and text, its row in the list (if shown) is highlighted instead of the first's, and the queue count no longer includes it

#### Scenario: Skipping after moving on
- **WHEN** playback has run on into the second transmission of a call, a third is queued, and the user presses skip
- **THEN** the rest of the second is skipped and the third plays from its start

### Requirement: Playback stops at the end of a transmission
When playback does not continue into a following transmission, the web UI SHALL stop within half a second of the end of the transmission, and SHALL then play the next queued transmission, if any, from its start.

#### Scenario: Next queued transmission is from another call
- **WHEN** the transmission playing ends and the next queued one belongs to another call
- **THEN** playback stops and the other call's transmission plays from its start

#### Scenario: Following transmission is filtered out
- **WHEN** the live filters select one radio ID and the transmission after the one playing is by another radio
- **THEN** playback stops within half a second of the end of the selected radio's transmission, and the other radio's transmission is not played

#### Scenario: Row played while not listening live
- **WHEN** the user plays a row by hand without listening live
- **THEN** only that transmission plays, and playback stops within half a second of its end

#### Scenario: Last transmission of a queued call played by hand
- **WHEN** the user is listening live and plays by hand the last transmission of a call whose other transmissions are still queued
- **THEN** that transmission plays to its end, and then the call's other transmissions play from the first, none of them lost

#### Scenario: Stopping live listening
- **WHEN** the user stops live listening while a call is playing continuously
- **THEN** playback stops at once and no further transmission of the call plays

### Requirement: A row played by hand leaves the live queue
When the user plays by hand a transmission that is waiting in the live queue, the web UI SHALL remove it from the queue.

#### Scenario: Playing a queued transmission early
- **WHEN** the user is listening live and plays by hand a row whose transmission is still queued
- **THEN** the queue count drops by one, and that transmission does not play again when the queue goes on
