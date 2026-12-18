# media-archive Specification

## Purpose

Keeps a permanent copy of every recording on storage of the operator's choice, so that transcription and playback don't depend on trunk-recorder's temporary files.

## Requirements

### Requirement: Archive location is configurable
The archive's storage type, location and mount options SHALL be configurable through environment variables, without editing a tracked file.

#### Scenario: SMB share
- **WHEN** the operator enables the archive with the variables for an SMB share and its credentials, and starts the transcriber and the API
- **THEN** both use that share as the archive

#### Scenario: Local directory
- **WHEN** the operator enables the archive with the variables for an existing local directory
- **THEN** that directory is used as the archive

#### Scenario: Archive not enabled
- **WHEN** the operator doesn't enable the archive, as on the SDR machine
- **THEN** every service starts and behaves as before this change

### Requirement: Every complete recording is archived
The transcriber SHALL copy the WAV and JSON of every call on trunk-recorder's storage that has a complete WAV and a JSON object to the archive, at the same relative path, unless the archive already has its JSON and a complete WAV.

#### Scenario: New call
- **WHEN** trunk-recorder finishes writing a call
- **THEN** its WAV and JSON appear in the archive at the same relative path

#### Scenario: Calls from before startup
- **WHEN** the transcriber starts and trunk-recorder's storage holds calls the archive lacks, some already transcribed
- **THEN** all of them are archived, and the transcribed ones are not transcribed again

#### Scenario: Call that is not transcribed
- **WHEN** a call has a complete WAV but is one the transcriber skips, such as one marked encrypted
- **THEN** it is archived and not transcribed

#### Scenario: Call already archived
- **WHEN** the archive already has a call's JSON and a complete WAV
- **THEN** they are left unchanged

#### Scenario: Incomplete copy made by hand
- **WHEN** the archive has a call's JSON and a truncated WAV, and trunk-recorder's storage has the complete WAV
- **THEN** the archived WAV is replaced with the complete one

#### Scenario: JSON that isn't a call
- **WHEN** a call's JSON can't be parsed, or isn't a JSON object
- **THEN** a warning is logged, nothing of the call is written to the archive, and it is considered again at the next start

### Requirement: An archived JSON means a complete copy
The transcriber SHALL make a call's JSON visible in the archive only after the complete WAV is in place, and SHALL NOT expose a partly written file under its final name.

#### Scenario: Interrupted copy
- **WHEN** the transcriber is killed while copying a call
- **THEN** the archive has no JSON for that call, and the next start archives it

#### Scenario: New call's WAV still being written
- **WHEN** a new call's JSON exists but its WAV is missing or incomplete
- **THEN** the call is archived once the WAV is complete, and other calls are archived meanwhile

#### Scenario: New call's WAV never completes
- **WHEN** a new call's WAV is still missing or incomplete two minutes after its JSON was found
- **THEN** a warning is logged, the call is not archived, and it is considered again at the next start

#### Scenario: Old call without a complete WAV
- **WHEN** a call found at startup, recorded more than ten minutes earlier, has a missing or incomplete WAV
- **THEN** a warning is logged at once and the call is not archived

#### Scenario: Call in flight at startup
- **WHEN** the transcriber starts just after trunk-recorder wrote a call's JSON and before it finished the WAV
- **THEN** the call is archived once the WAV is complete, in the same run

### Requirement: Trunk-recorder's storage is never modified
The transcriber and the API SHALL NOT create, change or delete files on trunk-recorder's storage when an archive is configured.

#### Scenario: Read-only storage
- **WHEN** trunk-recorder's storage is mounted read-only
- **THEN** archiving, transcription and playback all work

### Requirement: New calls go first
The transcriber SHALL archive and transcribe calls recorded after it started before calls found at startup, independently of each other.

#### Scenario: Copying during a transcription backlog
- **WHEN** thousands of calls are waiting to be transcribed and a new call is recorded
- **THEN** the new call is archived without waiting for the backlog

#### Scenario: Transcribing during a transcription backlog
- **WHEN** thousands of calls from before startup have been archived and are waiting to be transcribed, and a new call is archived
- **THEN** the new call is the next one transcribed after the one in progress

### Requirement: Transcription uses the archived copy
With an archive configured, the transcriber SHALL transcribe each call from its archived copy, and SHALL store paths relative to the archive.

#### Scenario: Original removed after archiving
- **WHEN** a call has been archived and its original is deleted before it is transcribed
- **THEN** the call is transcribed

#### Scenario: Restart with archived calls waiting
- **WHEN** archived calls are waiting to be transcribed, their originals are deleted, and the transcriber restarts with backfill on
- **THEN** those calls are transcribed

#### Scenario: Backfill off
- **WHEN** the transcriber starts with backfill off, and calls from before startup are archived or already waiting
- **THEN** they are not transcribed in that run, and a later start with backfill on transcribes them

### Requirement: Archive outages lose no calls
When the archive can't be read or written while the transcriber runs, the transcriber SHALL keep running, log the problem, and retry until it works, without dropping a call.

#### Scenario: Share goes away and returns
- **WHEN** the archive becomes unreachable, calls are recorded, and it becomes reachable again
- **THEN** those calls are archived and transcribed without a restart

#### Scenario: Archive full
- **WHEN** a copy fails because the archive is full, and space is later freed
- **THEN** the call is archived without a restart

#### Scenario: Outage while a call is being transcribed
- **WHEN** the archive becomes unreachable after a waiting call's JSON has been read and before its WAV is
- **THEN** the call stays waiting and is transcribed once the archive is back

#### Scenario: Long outage
- **WHEN** the archive stays unreachable for an hour
- **THEN** the log records the outage and the recovery, not every retry

#### Scenario: Outage during a one-off run
- **WHEN** the archive becomes unreachable during a run with `--once`
- **THEN** the run waits for it, and exits once everything has been archived and transcribed

#### Scenario: Archive answers but its files are gone
- **WHEN** the archive is reachable but the files of waiting calls can't be found, and they reappear before the next start
- **THEN** those calls are transcribed after the next start

#### Scenario: One unreadable file
- **WHEN** one waiting call's archived file can't be read while the archive is otherwise fine
- **THEN** the other calls are transcribed, and that call is tried again at the next start

#### Scenario: Stopping during an outage
- **WHEN** the transcriber is asked to stop while waiting for the archive
- **THEN** it exits within a few seconds

#### Scenario: Archive unreachable at startup
- **WHEN** the archive can't be mounted when the transcriber or the API is started
- **THEN** that container doesn't start, and starting it again once the archive is back works

### Requirement: Archiving failures are not silent
If archiving stops working for a reason other than the archive being unreachable or a problem with one call, the transcriber SHALL exit with an error so that Docker restarts it.

#### Scenario: Archiving fails for good
- **WHEN** archiving stops working while the archive is reachable, for a reason unrelated to any one call
- **THEN** the transcriber logs the error and exits non-zero, and once restarted it archives the calls it missed

#### Scenario: One call keeps failing
- **WHEN** archiving one call fails the same way every time
- **THEN** the transcriber keeps running and archives the other calls, and retries that call with growing delays

### Requirement: API serves recordings from the archive
With an archive configured, the API SHALL serve call audio from the archive.

#### Scenario: Original pruned
- **WHEN** a user plays a call whose original is gone and whose archived copy exists
- **THEN** the audio plays, including from a transmission in the middle of the call

#### Scenario: Not in the archive
- **WHEN** a user requests audio that the archive doesn't have
- **THEN** the API responds 404 and the transcript stays available

### Requirement: Archive is optional
Without an archive configured, the transcriber SHALL transcribe calls directly from trunk-recorder's storage.

#### Scenario: No archive configured
- **WHEN** the transcriber runs without an archive directory
- **THEN** it copies nothing and transcribes calls from the media directory
