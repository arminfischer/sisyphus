from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    inspect,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from agent.config import settings

engine = create_engine(
    f"sqlite:///{settings.db_path}",
    connect_args={"check_same_thread": False},
)
_SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class FeedSource(Base):
    __tablename__ = "feed_sources"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(256), nullable=False)
    url = Column(Text, nullable=False, unique=True)
    kind = Column(String(16), nullable=False, default="rss")
    enabled = Column(Boolean, nullable=False, default=True)
    last_checked = Column(DateTime, nullable=True)
    last_error = Column(Text, default="")
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    deleted_at = Column(DateTime, nullable=True)


class FeedItem(Base):
    __tablename__ = "feed_items"
    __table_args__ = (
        UniqueConstraint("source_id", "external_id", name="uq_feed_item_external"),
        Index("ix_feed_items_pending", "processed_at", "fetched_at"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    source_id = Column(Integer, ForeignKey("feed_sources.id"), nullable=False)
    external_id = Column(String(1024), nullable=False)
    title = Column(String(512), nullable=False)
    summary = Column(Text, default="")
    url = Column(Text, nullable=False)
    published_at = Column(DateTime, nullable=True)
    fetched_at = Column(DateTime, nullable=False)
    processed_at = Column(DateTime, nullable=True)


class DigestRun(Base):
    __tablename__ = "digest_runs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    trigger = Column(String(16), nullable=False)
    status = Column(String(16), nullable=False, default="queued")
    stage = Column(String(128), default="")
    error = Column(Text, default="")
    source_errors = Column(Text, default="[]")
    candidate_count = Column(Integer, default=0, nullable=False)
    deferred_count = Column(Integer, default=0, nullable=False)
    expired_count = Column(Integer, default=0, nullable=False)
    selected_count = Column(Integer, default=0, nullable=False)
    input_tokens = Column(Integer, default=0, nullable=False)
    output_tokens = Column(Integer, default=0, nullable=False)
    reserved_cost_usd = Column(Float, default=0.0, nullable=False)
    cost_usd = Column(Float, default=0.0, nullable=False)
    llm_called_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)


class Digest(Base):
    __tablename__ = "digests"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(Integer, ForeignKey("digest_runs.id"), nullable=False, unique=True)
    title = Column(String(256), nullable=False)
    intro = Column(Text, default="")
    reading_minutes = Column(Integer, default=0, nullable=False)
    word_count = Column(Integer, default=0, nullable=False)
    email_status = Column(String(16), nullable=False, default="pending")
    email_error = Column(Text, default="")
    email_sent_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class DigestDecision(Base):
    __tablename__ = "digest_decisions"
    __table_args__ = (
        UniqueConstraint("digest_id", "item_id", name="uq_digest_decision_item"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    digest_id = Column(Integer, ForeignKey("digests.id"), nullable=False)
    item_id = Column(Integer, ForeignKey("feed_items.id"), nullable=False)
    position = Column(Integer, nullable=True)
    selected = Column(Boolean, nullable=False, default=False)
    importance = Column(Integer, nullable=True)
    summary = Column(Text, default="")
    selection_reason = Column(Text, default="")
    skip_reason = Column(String(32), default="")
    source_labels = Column(Text, default="[]")


class ItemFeedback(Base):
    __tablename__ = "item_feedback"
    __table_args__ = (
        UniqueConstraint("digest_id", "item_id", name="uq_item_feedback_digest_item"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    digest_id = Column(Integer, ForeignKey("digests.id"), nullable=False)
    item_id = Column(Integer, ForeignKey("feed_items.id"), nullable=False)
    rating = Column(Integer, nullable=False)
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class DigestProfile(Base):
    __tablename__ = "digest_profile"

    id = Column(Integer, primary_key=True)
    preference_text = Column(Text, default="")
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


def init_db() -> None:
    Path(settings.db_path).parent.mkdir(parents=True, exist_ok=True)
    Base.metadata.create_all(engine)
    inspector = inspect(engine)
    if "feed_sources" in inspector.get_table_names():
        columns = {column["name"] for column in inspector.get_columns("feed_sources")}
        if "deleted_at" not in columns:
            with engine.begin() as connection:
                connection.execute(
                    text("ALTER TABLE feed_sources ADD COLUMN deleted_at DATETIME")
                )
        with engine.begin() as connection:
            connection.execute(
                text(
                    "UPDATE feed_sources "
                    "SET enabled = 0, deleted_at = COALESCE(deleted_at, CURRENT_TIMESTAMP) "
                    "WHERE kind = 'reddit' AND deleted_at IS NULL"
                )
            )
    inspector = inspect(engine)
    if "digests" in inspector.get_table_names():
        columns = {column["name"] for column in inspector.get_columns("digests")}
        email_columns = {
            "email_status": "VARCHAR(16) NOT NULL DEFAULT 'pending'",
            "email_error": "TEXT DEFAULT ''",
            "email_sent_at": "DATETIME",
        }
        with engine.begin() as connection:
            for name, definition in email_columns.items():
                if name not in columns:
                    connection.execute(
                        text(f"ALTER TABLE digests ADD COLUMN {name} {definition}")
                    )


def get_session() -> Session:
    """Return a new SQLAlchemy Session. Use as a context manager."""
    return _SessionFactory()
