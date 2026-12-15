"""The HTTP endpoints over the database: health, talkgroups, transmissions, calls and their audio."""
import os
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from sqlalchemy import func, select, text
from sqlalchemy.orm import selectinload

from tacn_scanner.api.dependencies import DB
from tacn_scanner.api.filters import MAX_LIST, Filters, where_talkgroup
from tacn_scanner.api.schemas import CallOut, CallPage, TalkgroupOut, TransmissionPage, call_out, iso, tx_out
from tacn_scanner.db.models import Call, Talkgroup, Transmission

HEALTH_SCAN = 20000   # /api/health looks for the latest transcription among this many newest calls

router = APIRouter()


@router.get("/api/health")
def health(s: DB):
    """`latest_transcription`: when the transcriber last stored a call (null if not among the newest
    HEALTH_SCAN, e.g. right after importing transcripts.jsonl, whose calls have no transcribed_at)."""
    s.execute(text("SELECT 1"))
    # transcribed_at has no index, and max() over it reads the whole table. Ids follow insertion, so
    # walk back from the newest id instead, over a bounded range: imported calls have it NULL.
    top = select(func.max(Call.id)).scalar_subquery()
    latest = s.scalar(select(Call.transcribed_at).where(Call.id > top - HEALTH_SCAN, Call.transcribed_at.is_not(None))
                      .order_by(Call.id.desc()).limit(1))
    return {"status": "ok", "latest_transcription": iso(latest)}


@router.get("/api/talkgroups", response_model=list[TalkgroupOut])
def talkgroups(
    s: DB,
    category: Annotated[list[str] | None, Query(max_length=MAX_LIST)] = None,
    agency: Annotated[list[str] | None, Query(max_length=MAX_LIST)] = None,
):
    """Talkgroups, with their agency and category (from config/talkgroups.tsv)."""
    stmt = where_talkgroup(select(Talkgroup).order_by(Talkgroup.tgid), category, agency)
    return [TalkgroupOut(tgid=t.tgid, name=t.name, agency=t.agency, category=t.category) for t in s.scalars(stmt)]


@router.get("/api/transmissions", response_model=TransmissionPage)
def list_transmissions(
    s: DB, f: Annotated[Filters, Depends()],
    empty: Annotated[bool, Query(description="include transmissions with no text")] = False,
    words: Annotated[bool, Query(description="include per-word probabilities")] = False,
):
    """Transcribed transmissions (one radio keying up), newest first by default."""
    last_id = s.scalar(select(func.max(Transmission.id))) or 0  # before the page: the feed replays what follows
    stmt = select(Transmission, Talkgroup).join(Talkgroup, Talkgroup.tgid == Transmission.tgid)
    if not empty:
        stmt = stmt.where(Transmission.text != "")
    rows, nxt = f.page(s.execute(f.apply(stmt, Transmission)).all())
    return TransmissionPage(items=[tx_out(t, tg, words) for t, tg in rows], next_offset=nxt, last_id=last_id)


@router.get("/api/calls", response_model=CallPage)
def list_calls(
    s: DB, f: Annotated[Filters, Depends()],
    transmissions: Annotated[bool, Query(description="include each call's transmissions")] = False,
    words: Annotated[bool, Query(description="include per-word probabilities (with transmissions)")] = False,
    emergency: Annotated[bool | None, Query()] = None,
):
    """Transcribed calls, newest first by default."""
    stmt = select(Call)
    if transmissions:
        stmt = stmt.options(selectinload(Call.transmissions))
    if emergency is not None:
        stmt = stmt.where(Call.emergency == emergency)
    rows, nxt = f.page(s.scalars(f.apply(stmt, Call)).unique().all())
    return CallPage(items=[call_out(c, transmissions, words) for c in rows], next_offset=nxt)


def get_call(s, call_id):
    c = s.get(Call, call_id)
    if c is None:
        raise HTTPException(404, "no such call")
    return c


@router.get("/api/calls/{call_id}", response_model=CallOut)
def call_detail(s: DB, call_id: int,
                meta: Annotated[bool, Query(description="include trunk-recorder's call JSON")] = False):
    """One call with its transmissions and word probabilities."""
    return call_out(get_call(s, call_id), transmissions=True, words=True, meta=meta)


@router.get("/api/calls/{call_id}/audio", name="call_audio")
def call_audio(request: Request, s: DB, call_id: int):
    """The call's recording. Supports Range requests, so players can seek to a transmission's offset."""
    c, media_dir = get_call(s, call_id), request.app.state.media_dir
    path = os.path.normpath(os.path.join(media_dir, c.audio_path))  # not realpath: media/ may hold symlinks
    if os.path.commonpath([path, media_dir]) != media_dir or not os.path.isfile(path):
        raise HTTPException(404, "recording not available")
    return FileResponse(path, media_type="audio/wav" if c.audio_type == "wav" else None,
                        filename=os.path.basename(path), content_disposition_type="inline")
