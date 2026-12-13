from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import getaddresses
import json
import logging
import smtplib
import ssl

from agent.config import settings
from agent.memory.db import Digest, DigestDecision, FeedItem, FeedSource, get_session

log = logging.getLogger("sisyphus.email")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _email_error(exc: Exception) -> str:
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return "Gmail authentication failed; check GMAIL_USER and GMAIL_APP_PASSWORD."
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return "Gmail rejected NOTIFY_EMAIL; check the recipient address."
    if isinstance(exc, (smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected)):
        return "Could not connect to Gmail SMTP."
    if isinstance(exc, TimeoutError):
        return "Gmail SMTP request timed out."
    return f"SMTP delivery failed ({type(exc).__name__})."


def _source_labels(value: str | None, fallback: str) -> list[str]:
    try:
        labels = json.loads(value or "[]")
    except (TypeError, json.JSONDecodeError):
        labels = []
    return [label for label in labels if isinstance(label, str)] or [fallback]


def _format_email(
    digest: Digest,
    stories: list[dict],
    recipients: list[str],
) -> EmailMessage:
    created_at = digest.created_at
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    date = created_at.astimezone(timezone.utc).strftime("%Y-%m-%d")

    lines = [
        f"{digest.title} — {date}",
        f"Reading time: {digest.reading_minutes} min",
        "",
        digest.intro or "",
        "",
    ]
    for position, story in enumerate(stories, start=1):
        lines.extend(
            [
                f"{position}. {story['title']}",
                f"Source: {', '.join(story['sources'])}",
                "",
                story["summary"],
                "",
                f"Why it made the cut: {story['reason']}",
                f"Read: {story['url']}",
                "",
            ]
        )
    if not stories:
        lines.append("No stories were selected today.")

    message = EmailMessage()
    message["Subject"] = f"Sisyphus Daily Digest — {date}"
    message["From"] = settings.gmail_user.strip()
    message["To"] = ", ".join(recipients)
    message.set_content("\n".join(lines))
    return message


def send_digest_email(digest_id: int, *, force: bool = False) -> bool:
    recipients = [
        address
        for _name, address in getaddresses([settings.notify_email])
        if address.strip()
    ]
    user = settings.gmail_user.strip()
    password = settings.gmail_app_password.get_secret_value().strip().replace(" ", "")

    with get_session() as session:
        digest = session.get(Digest, digest_id)
        if digest is None:
            raise ValueError(f"Digest #{digest_id} does not exist.")
        if digest.email_status == "sending":
            return False
        if digest.email_status == "sent" and not force:
            return True
        if not user or not password or not recipients:
            digest.email_status = "not_configured"
            digest.email_error = (
                "Set GMAIL_USER, GMAIL_APP_PASSWORD, and NOTIFY_EMAIL in .env."
            )
            session.commit()
            return False

        rows = (
            session.query(DigestDecision, FeedItem, FeedSource)
            .join(FeedItem, FeedItem.id == DigestDecision.item_id)
            .join(FeedSource, FeedSource.id == FeedItem.source_id)
            .filter(
                DigestDecision.digest_id == digest_id,
                DigestDecision.selected.is_(True),
            )
            .order_by(DigestDecision.position)
            .all()
        )
        stories = [
            {
                "title": item.title,
                "sources": _source_labels(decision.source_labels, source.name),
                "summary": decision.summary or "",
                "reason": decision.selection_reason or "",
                "url": item.url,
            }
            for decision, item, source in rows
        ]
        message = _format_email(digest, stories, recipients)
        digest.email_status = "sending"
        digest.email_error = ""
        session.commit()

    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as smtp:
            smtp.ehlo()
            smtp.starttls(context=ssl.create_default_context())
            smtp.ehlo()
            smtp.login(user, password)
            smtp.send_message(message, from_addr=user, to_addrs=recipients)
    except (smtplib.SMTPException, OSError, TimeoutError) as exc:
        error = _email_error(exc)
        with get_session() as session:
            digest = session.get(Digest, digest_id)
            if digest is not None:
                digest.email_status = "failed"
                digest.email_error = error
                session.commit()
        log.error("Digest #%s email delivery failed: %s", digest_id, error)
        return False

    with get_session() as session:
        digest = session.get(Digest, digest_id)
        if digest is not None:
            digest.email_status = "sent"
            digest.email_error = ""
            digest.email_sent_at = _utcnow()
            session.commit()
    log.info("Digest #%s email sent.", digest_id)
    return True
