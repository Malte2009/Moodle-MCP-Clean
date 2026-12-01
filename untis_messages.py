"""Read the authenticated student's WebUntis inbox."""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from untis_client import UntisError

_INBOX_PATH = "/WebUntis/api/rest/view/v1/messages"


def _timestamp(message: dict) -> datetime | None:
    value = message.get("sentDateTime")
    if not isinstance(value, str):
        return None
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if timestamp.tzinfo is not None:
            return timestamp.astimezone(ZoneInfo("Europe/Berlin")).replace(tzinfo=None)
        return timestamp
    except ValueError:
        return None


def _inbox_messages(value) -> list[dict]:
    if not isinstance(value, dict):
        raise UntisError("webuntis_invalid_response", "WebUntis returned an invalid inbox.")
    messages = value.get("incomingMessages")
    receipts = value.get("readConfirmationMessages", [])
    if (
        not isinstance(messages, list)
        or not all(isinstance(message, dict) for message in messages)
        or not isinstance(receipts, list)
        or not all(isinstance(message, dict) for message in receipts)
    ):
        raise UntisError("webuntis_invalid_response", "WebUntis returned an invalid inbox.")
    combined = []
    seen_ids = set()
    for message in messages + receipts:
        message_id = message.get("id")
        if isinstance(message_id, bool) or not isinstance(message_id, int) or message_id <= 0:
            raise UntisError("webuntis_invalid_response", "WebUntis returned an invalid inbox message.")
        if message_id in seen_ids:
            continue
        seen_ids.add(message_id)
        combined.append(message)
    return combined


async def _inbox(client) -> list[dict]:
    async def operation():
        headers = await client._bearer_headers()
        return _inbox_messages(await client._request("GET", _INBOX_PATH, headers=headers))

    return await client._read(operation)


def _range(service, start_date: str | None, end_date: str | None) -> tuple[date, date]:
    today = datetime.now(ZoneInfo("Europe/Berlin")).date()
    if start_date is None and end_date is None:
        start = today - timedelta(days=6)
        return start, today
    if start_date is None:
        end, _ = service._range(end_date, end_date)
        start = end - timedelta(days=6)
        return service._range(start.isoformat(), end.isoformat())
    if end_date is None:
        start, _ = service._range(start_date, start_date)
        end = start + timedelta(days=6)
        return service._range(start.isoformat(), end.isoformat())
    return service._range(start_date, end_date)


def _message_label(value, fallback: str) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return fallback


def _render_message(message: dict, service) -> str:
    timestamp = _timestamp(message)
    sent = timestamp.strftime("%Y-%m-%d %H:%M") if timestamp else "Date unavailable"
    sender = message.get("sender")
    sender_name = _message_label(sender.get("displayName"), "Unknown sender") if isinstance(sender, dict) else "Unknown sender"
    read = message.get("isMessageRead")
    status = "Read" if read is True else "Unread" if read is False else "Unknown"
    subject = _message_label(message.get("subject"), "No subject")
    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        content = message.get("contentPreview")
    body = service._body(content) if isinstance(content, str) else ""
    has_full_content = isinstance(message.get("content"), str) and bool(message["content"].strip())
    body_label = "Message body" if has_full_content else "Inbox preview · full message body unavailable"
    lines = [f"# {subject}", "", f"From: {sender_name}", f"Sent: {sent} · Status: {status}", "", f"### {body_label}", ""]
    lines.extend([body or "Message content unavailable."])

    attachments = message.get("attachments")
    if not isinstance(attachments, list):
        attachments = []
    names = [
        _message_label(item.get("fileName") or item.get("filename") or item.get("name"), "")
        for item in attachments
        if isinstance(item, dict)
    ]
    names = [name for name in names if name]
    if attachments:
        lines.extend(["", f"Attachments: {len(attachments)}"])
        if names:
            lines.append(", ".join(names))

    replies = message.get("replyHistory")
    if isinstance(replies, list):
        for reply in replies:
            if not isinstance(reply, dict):
                continue
            reply_timestamp = _timestamp(reply)
            reply_date = reply_timestamp.strftime("%Y-%m-%d %H:%M") if reply_timestamp else "Date unavailable"
            reply_sender = reply.get("sender")
            reply_name = _message_label(reply_sender.get("displayName"), "Unknown sender") if isinstance(reply_sender, dict) else "Unknown sender"
            reply_content = reply.get("content") or reply.get("contentPreview") or ""
            lines.extend(["", f"## Reply from {reply_name} · {reply_date}", "", service._body(reply_content)])
    return "\n".join(lines)


async def list_messages(service, start_date: str | None = None, end_date: str | None = None) -> str:
    """List incoming WebUntis messages sent within the requested range."""
    start, end = _range(service, start_date, end_date)
    rows = [
        message for message in await _inbox(service.client)
        if (timestamp := _timestamp(message)) is not None
        and start <= timestamp.date() <= end
    ]
    rows.sort(
        key=lambda message: (
            _timestamp(message),
            message.get("id") if isinstance(message.get("id"), int) and not isinstance(message.get("id"), bool) else 0,
        ),
        reverse=True,
    )

    lines = ["# WebUntis inbox", "", f"Received {start}–{end} · Dates in Europe/Berlin", ""]
    for message in rows:
        message_id = message.get("id")
        if isinstance(message_id, bool) or not isinstance(message_id, int) or message_id <= 0:
            continue
        timestamp = _timestamp(message)
        sent = timestamp.strftime("%Y-%m-%d %H:%M") if timestamp else "Date unavailable"
        sender = message.get("sender")
        sender_name = _message_label(sender.get("displayName"), "Unknown sender") if isinstance(sender, dict) else "Unknown sender"
        subject = _message_label(message.get("subject"), "No subject")
        preview = message.get("contentPreview")
        preview = service._body(preview) if isinstance(preview, str) else ""
        status = "Read" if message.get("isMessageRead") is True else "Unread" if message.get("isMessageRead") is False else "Unknown"
        attachment_note = " · Has attachments" if message.get("hasAttachments") is True else ""
        lines.extend([
            f"## {sent} · {subject}",
            "",
            f"Message ID: {message_id} · From: {sender_name} · Status: {status}{attachment_note}",
            "",
            f"Preview: {preview}" if preview else "Preview unavailable.",
            "",
        ])
    if not rows:
        lines.append("No incoming messages were found in this date range.")
    lines.extend(["", service._source()])
    return "\n".join(lines)


async def read_message(service, message_id: int) -> str:
    """Read a message only when its ID appears in the authenticated student's inbox."""
    if isinstance(message_id, bool) or not isinstance(message_id, int) or message_id <= 0:
        raise ValueError("Message ID must be a positive integer.")

    async def operation():
        headers = await service.client._bearer_headers()
        messages = _inbox_messages(await service.client._request("GET", _INBOX_PATH, headers=headers))
        summary = next((message for message in messages if message["id"] == message_id), None)
        if summary is None:
            raise UntisError("webuntis_message_not_found", "Message was not found in your inbox.")
        detail = await service.client._request(
            "GET", f"{_INBOX_PATH}/{message_id}", headers=headers
        )
        if not isinstance(detail, dict) or detail.get("id") != message_id:
            raise UntisError("webuntis_invalid_response", "WebUntis returned an invalid message.")
        return {**summary, **detail}

    message = await service.client._read(operation)
    return _render_message(message, service)
