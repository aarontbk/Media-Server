import uuid
from datetime import datetime, timezone
from sqlalchemy import String, DateTime, Text, Integer, Boolean, ForeignKey, text
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.database import Base

# Columns added after the first release need a server_default when NOT NULL, because
# database.migrate_schema() adds them to tables that already hold rows.

def generate_uuid() -> str:
    return str(uuid.uuid4())

def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)

class ScheduledJob(Base):
    __tablename__ = "scheduled_jobs"
    
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    target_type: Mapped[str] = mapped_column(String(32), default="media", server_default="media")  # "media" | "playlist"
    jellyfin_item_id: Mapped[str] = mapped_column(String(64), nullable=False)  # item ID or playlist ID
    item_ids: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON list, when "play now" was given several items
    item_type: Mapped[str] = mapped_column(String(32), nullable=False)  # Movie, Episode, Series, Playlist
    image_tag: Mapped[str | None] = mapped_column(String(64), nullable=True)
    media_provider: Mapped[str | None] = mapped_column(String(16), nullable=True)  # Library the item IDs belong to
    scheduled_time: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="pending")  # pending, running, completed, failed, cancelled, missed
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    warning: Mapped[str | None] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("1"))
    skip_next: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    
    # Recurring schedule configuration
    schedule_type: Mapped[str] = mapped_column(String(32), default="once", server_default="once")  # once, daily, weekly, custom_days
    days_of_week: Mapped[str | None] = mapped_column(String(64), nullable=True)  # e.g. "fri,sat" or "mon"
    time_of_day: Mapped[str | None] = mapped_column(String(16), nullable=True)  # e.g. "20:30"
    auto_turn_off: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("1"))

    # Runtime & Turn-off Tracking
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    turn_off_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    runtime_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))

    # Outcome of the most recent run
    last_run_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_run_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_run_ts: Mapped[int | None] = mapped_column(Integer, nullable=True)  # Epoch seconds

    # Track Preferences
    audio_language: Mapped[str | None] = mapped_column(String(32), nullable=True)
    subtitle_enabled: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    subtitle_language: Mapped[str | None] = mapped_column(String(32), nullable=True)
    
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)

    @property
    def is_recurring(self) -> bool:
        return self.schedule_type != "once"

class JobRun(Base):
    """
    One playback attempt, kept as history after its job is gone.

    Times are epoch seconds rather than local wall clock, so history stays correct when
    the configured time zone changes or a clock change repeats an hour.
    """
    __tablename__ = "job_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    job_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)  # NULL once the job is deleted
    job_name: Mapped[str] = mapped_column(String(255), nullable=False)
    trigger: Mapped[str] = mapped_column(String(16), nullable=False)  # schedule, manual, retry
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # running, completed, failed, stopped, missed, skipped
    stage: Mapped[str | None] = mapped_column(String(32), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_provider: Mapped[str | None] = mapped_column(String(16), nullable=True)
    scheduled_ts: Mapped[int | None] = mapped_column(Integer, nullable=True)
    started_ts: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    finished_ts: Mapped[int | None] = mapped_column(Integer, nullable=True)
    resume_state: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON, lets a restarted app resume the run

class Playlist(Base):
    __tablename__ = "playlists"
    
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    
    items: Mapped[list["PlaylistItem"]] = relationship(
        "PlaylistItem", back_populates="playlist", cascade="all, delete-orphan", order_by="PlaylistItem.order"
    )

class PlaylistItem(Base):
    __tablename__ = "playlist_items"
    
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    playlist_id: Mapped[str] = mapped_column(String(36), ForeignKey("playlists.id", ondelete="CASCADE"), nullable=False)
    jellyfin_item_id: Mapped[str] = mapped_column(String(64), nullable=False)
    media_provider: Mapped[str | None] = mapped_column(String(16), nullable=True)  # Library the item ID belongs to
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    item_type: Mapped[str] = mapped_column(String(32), default="Movie")  # Movie, Episode
    image_tag: Mapped[str | None] = mapped_column(String(64), nullable=True)
    runtime_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    order: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    
    playlist: Mapped["Playlist"] = relationship("Playlist", back_populates="items")

class SystemSetting(Base):
    __tablename__ = "system_settings"
    
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
