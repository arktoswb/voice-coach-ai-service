"""DB models. Importing this package registers every table on Base.metadata,
which the migrations compare against."""

from app.models.user import User

__all__ = ["User"]
