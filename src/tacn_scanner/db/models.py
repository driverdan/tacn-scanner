"""The transcript database's tables, shared by the transcriber (writes) and the API (reads).

  talkgroups     one row per talkgroup: name, agency and category (law, fire, ems, ...), from
                 config/talkgroups.tsv; talkgroups heard but not listed there get a row named by
                 trunk-recorder's tag
  calls          one row per transcribed call: talkgroup, times, frequency, the call's audio and
                 JSON (paths relative to trunk-recorder's media dir), transcription model and time,
                 and trunk-recorder's whole call JSON (`meta`)
  transmissions  one row per transmission in a call: radio ID, offset into the call's audio,
                 duration, text and per-word probabilities
  pending_calls  calls copied to the media archive and not yet finished by the transcriber: its queue
                 when an archive is configured (transcriber/archive.py)

Times are Unix epoch seconds (float).
"""
from sqlalchemy import JSON, Boolean, Float, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Talkgroup(Base):
    __tablename__ = "talkgroups"
    tgid: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    name: Mapped[str] = mapped_column(String(128), default="")
    agency: Mapped[str | None] = mapped_column(String(128), index=True)
    category: Mapped[str | None] = mapped_column(String(32), index=True)


class Call(Base):
    __tablename__ = "calls"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    json_path: Mapped[str] = mapped_column(String(512), unique=True)  # relative to the media dir
    audio_path: Mapped[str] = mapped_column(String(512))              # relative to the media dir
    audio_type: Mapped[str] = mapped_column(String(16), default="wav")
    system: Mapped[str | None] = mapped_column(String(64))            # trunk-recorder's short_name
    tgid: Mapped[int] = mapped_column(ForeignKey("talkgroups.tgid"))
    talkgroup_tag: Mapped[str] = mapped_column(String(128), default="")  # as trunk-recorder recorded it
    start_time: Mapped[float] = mapped_column(Float, index=True)
    stop_time: Mapped[float | None] = mapped_column(Float)
    duration: Mapped[float | None] = mapped_column(Float)            # of the audio file, seconds
    freq: Mapped[int | None] = mapped_column(Integer)
    emergency: Mapped[bool] = mapped_column(Boolean, default=False)
    text: Mapped[str] = mapped_column(Text, default="")              # the call's transmissions, joined
    model: Mapped[str | None] = mapped_column(String(64))
    device: Mapped[str | None] = mapped_column(String(16))           # where Whisper ran: cpu or cuda
    proc_s: Mapped[float | None] = mapped_column(Float)              # transcription time
    transcribed_at: Mapped[float | None] = mapped_column(Float)
    meta: Mapped[dict | None] = mapped_column(JSON)                  # trunk-recorder's call JSON

    talkgroup: Mapped[Talkgroup] = relationship(lazy="joined")
    transmissions: Mapped[list["Transmission"]] = relationship(
        back_populates="call", order_by="Transmission.idx", cascade="all, delete-orphan")

    # AUTOINCREMENT: ids are never reused, even after the newest rows are deleted (the API's live feed
    # follows ids). migrate_autoincrement() converts tables created before it.
    __table_args__ = (Index("ix_calls_tgid_start", "tgid", "start_time"), {"sqlite_autoincrement": True})


class Transmission(Base):
    __tablename__ = "transmissions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    call_id: Mapped[int] = mapped_column(ForeignKey("calls.id", ondelete="CASCADE"), index=True)
    idx: Mapped[int] = mapped_column(Integer)                        # position in the call, from 0
    tgid: Mapped[int] = mapped_column(Integer)                       # the call's, copied for fast filtering
    start_time: Mapped[float] = mapped_column(Float, index=True)     # call start + offset
    offset: Mapped[float] = mapped_column(Float)                     # seconds into the call's audio
    duration: Mapped[float | None] = mapped_column(Float)
    rid: Mapped[int | None] = mapped_column(Integer, index=True)     # radio ID, if known
    freq: Mapped[int | None] = mapped_column(Integer)
    error_count: Mapped[int | None] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text, default="")
    words: Mapped[list | None] = mapped_column(JSON)                 # [[word, probability], ...]

    call: Mapped[Call] = relationship(back_populates="transmissions")

    __table_args__ = (Index("ix_transmissions_tgid_start", "tgid", "start_time"), {"sqlite_autoincrement": True})


class PendingCall(Base):
    """A call in the media archive that the transcriber hasn't finished. The archiver inserts it before
    the call's JSON is written to the archive and sets `ready` after, so a JSON in the archive always has
    a row, and the transcriber takes only rows whose files are all there. The row goes when the call is
    stored or skipped for its content; never because a file is missing."""
    __tablename__ = "pending_calls"
    json_path: Mapped[str] = mapped_column(String(512), primary_key=True)  # relative to the archive
    start_time: Mapped[float] = mapped_column(Float)   # from the file name (else the JSON's mtime): the order
    old: Mapped[bool] = mapped_column(Boolean, default=False)    # found before this start: transcribed only with --backfill
    ready: Mapped[bool] = mapped_column(Boolean, default=False)  # the archived JSON and WAV are both in place
    aside_run: Mapped[float | None] = mapped_column(Float)      # the transcriber run that set it aside, if any

    __table_args__ = (Index("ix_pending_calls_ready_old_start", "ready", "old", "start_time"),)
