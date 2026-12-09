"""The change feed's tables.

A change is one write to an analytics entity, as the change feed config
lists them: an upsert with the entity's analytics fields after the write, or a
delete with only the id. The services write them, in the transaction of the
write, with app/services/change_feed/recorder.py. Analytics reads them in
sequence order (see app/services/change_feed/service.py).

Sequence numbers are in commit order because SQLite runs one write
transaction at a time. A DB that commits writes in parallel needs another way
to keep the reader from passing a change that commits late.
"""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, UTCDateTime


class ChangeOperation(StrEnum):
    UPSERT = "upsert"
    DELETE = "delete"


class Change(Base):
    """One write to an analytics entity."""

    __tablename__ = "changes"
    # Sequence numbers are never reused after the changes are deleted, so a
    # reader's position stays valid.
    __table_args__ = {"sqlite_autoincrement": True}

    sequence: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    # The entity's name in the change feed config.
    entity: Mapped[str] = mapped_column(String)
    entity_id: Mapped[int] = mapped_column(Integer)
    # A ChangeOperation value.
    operation: Mapped[str] = mapped_column(String)
    # The entity's analytics fields after the write, as JSON. Null for a
    # delete.
    payload: Mapped[str | None] = mapped_column(Text)


class ChangeFeedState(Base):
    """The feed's state: one row, written by the migration that made the table."""

    __tablename__ = "change_feed_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # The highest sequence number deleted, or taken by rows that existed
    # before the feed. A reader whose position is below it missed changes.
    deleted_through: Mapped[int] = mapped_column(Integer)
    # The highest sequence number the reader acknowledged.
    acknowledged_through: Mapped[int] = mapped_column(Integer)


# info key of a Text column that holds JSON, which payloads hold parsed.
JSON_TEXT = "json_text"
