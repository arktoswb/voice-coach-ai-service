"""Feature requests and contact messages, by the feedback config. Each is
saved to its own table. Errors are raised as ApiError with the answers of the
feedback config.
"""

from sqlalchemy.orm import Session

from app.core.config import AppConfig
from app.core.errors import ApiError
from app.models import ContactMessage, FeatureRequest, User
from app.services.analytics_change_feed.recorder import record_upsert


def _message(config: AppConfig, text: str, max_length: int) -> str:
    text = text.strip()
    if not 1 <= len(text) <= max_length:
        raise ApiError(config.feedback.answers.message_invalid, max_length=max_length)
    return text


def _optional(
    config: AppConfig, field: str, text: str | None, max_length: int
) -> str | None:
    """The text stripped, or None when it is missing or empty."""
    text = (text or "").strip()
    if len(text) > max_length:
        raise ApiError(
            config.feedback.answers.field_too_long, field=field, max_length=max_length
        )
    return text or None


def submit_feature_request(
    db: Session, config: AppConfig, user: User, message: str
) -> FeatureRequest:
    limits = config.feedback.feature_request
    row = FeatureRequest(
        user_id=user.id, message=_message(config, message, limits.message_max_length)
    )
    db.add(row)
    record_upsert(db, config, row)
    db.commit()
    return row


def submit_contact_message(
    db: Session,
    config: AppConfig,
    user: User | None,
    *,
    name: str | None,
    email: str | None,
    message: str,
) -> ContactMessage:
    limits = config.feedback.contact_message
    row = ContactMessage(
        user_id=user.id if user else None,
        name=_optional(config, "name", name, limits.name_max_length),
        email=_optional(config, "email", email, limits.email_max_length),
        message=_message(config, message, limits.message_max_length),
    )
    db.add(row)
    record_upsert(db, config, row)
    db.commit()
    return row
