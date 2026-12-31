from datetime import datetime

from sqlalchemy import Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, UTCDateTime, utc_now


class User(Base):
    """A person using the service: a name and their settings. No password."""

    __tablename__ = "users"
    # Ids are never reused: an id is also the login token, so a deleted user's
    # token must not log in as the next user, and telemetry holds ids after a
    # user is deleted.
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String)
    # The name casefolded, so names are unique ignoring case. SQLite's lower()
    # only folds ASCII, so the service fills this in.
    name_key: Mapped[str] = mapped_column(String, unique=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utc_now)
    theme: Mapped[str] = mapped_column(String)
    voice_id: Mapped[str] = mapped_column(String)
