"""The API's response models, and building them from database rows."""
import datetime as dt

from pydantic import BaseModel


def iso(t):
    return None if t is None else dt.datetime.fromtimestamp(t).astimezone().isoformat(timespec="milliseconds")


class TalkgroupOut(BaseModel):
    tgid: int
    name: str
    agency: str | None
    category: str | None


class TransmissionOut(BaseModel):
    id: int
    call_id: int
    index: int
    time: str
    ts: float      # the same time, exact, in Unix seconds (for before_time)
    offset: float  # seconds into the call's audio
    duration: float | None
    tgid: int
    talkgroup: str
    agency: str | None
    category: str | None
    rid: int | None
    freq: int | None
    error_count: int | None
    text: str
    words: list | None = None
    audio_url: str


class CallOut(BaseModel):
    id: int
    time: str
    ts: float      # the same time, exact, in Unix seconds (for before_time)
    stop_time: str | None
    duration: float | None
    tgid: int
    talkgroup: str
    agency: str | None
    category: str | None
    system: str | None
    freq: int | None
    emergency: bool
    text: str
    model: str | None
    device: str | None
    proc_s: float | None
    transcribed_at: str | None
    audio_path: str
    audio_type: str
    json_path: str
    audio_url: str
    transmissions: list[TransmissionOut] | None = None
    meta: dict | None = None


class Page(BaseModel):
    next_offset: int | None  # pass as `offset` for the next page; null on the last one


class TransmissionPage(Page):
    items: list[TransmissionOut]
    last_id: int  # the newest transmission id when the page was read: subscribe to the feed after it


class CallPage(Page):
    items: list[CallOut]


def audio_url(call_id):
    return f"/api/calls/{call_id}/audio"  # not app.url_path_for(): the feed builds items with no app to hand


def tx_out(t, call_tg, words=False):
    return TransmissionOut(
        id=t.id, call_id=t.call_id, index=t.idx, time=iso(t.start_time), ts=t.start_time, offset=t.offset, duration=t.duration,
        tgid=t.tgid, talkgroup=call_tg.name, agency=call_tg.agency, category=call_tg.category, rid=t.rid,
        freq=t.freq, error_count=t.error_count, text=t.text, words=t.words if words else None,
        audio_url=audio_url(t.call_id))


def call_out(c, transmissions=False, words=False, meta=False):
    tg = c.talkgroup
    return CallOut(
        id=c.id, time=iso(c.start_time), ts=c.start_time, stop_time=iso(c.stop_time), duration=c.duration, tgid=c.tgid,
        talkgroup=tg.name, agency=tg.agency, category=tg.category, system=c.system, freq=c.freq,
        emergency=c.emergency, text=c.text, model=c.model, device=c.device, proc_s=c.proc_s,
        transcribed_at=iso(c.transcribed_at), audio_path=c.audio_path, audio_type=c.audio_type,
        json_path=c.json_path, audio_url=audio_url(c.id),
        transmissions=[tx_out(t, tg, words) for t in c.transmissions] if transmissions else None,
        meta=c.meta if meta else None)
