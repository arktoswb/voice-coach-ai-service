from datetime import datetime

from sqlalchemy import ForeignKey, LargeBinary, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, UTCDateTime, utc_now


class Media(Base):
    """An image or video an agent drew. A row never changes. Steps name it by id
    in their artifact's document, which has no foreign key to it, so a row no
    document names is deleted by delete_unused() in services/media/store.py."""

    __tablename__ = "media"

    # Random, and long enough that it cannot be guessed: a browser loads an
    # image by its id alone, without the user's token.
    id: Mapped[str] = mapped_column(String, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utc_now)
    # Null for an image drawn from scripts or web tools with no user.
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    # A MediaKind value.
    kind: Mapped[str] = mapped_column(String)
    content_type: Mapped[str] = mapped_column(String)
    # The bytes are loaded only when read, not with the row.
    data: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    # A video's first frame, as WebP. Null for an image, which is its own still.
    still: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
