import asyncio
from datetime import datetime
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest

from premday_bot.mailer import InvitationMailer, SendSummary
from premday_bot.models import Meeting
from premday_bot.organizer import MeetingCancelledError, MeetingOrganizer, StaleReplyError
from premday_bot.rsvp_mail import parse_calendar_replies
from premday_bot.slack_services import SlackCanvasClient, SlackDirectory, SlackPublisher
from premday_bot.slack_views import MEETING_MENU_ACTION_ID, meeting_message
from premday_bot.storage import MeetingStore
from premday_bot.templates import build_cancellation_email, calendar_invite

PARIS = ZoneInfo("Europe/Paris")


def _meeting() -> Meeting:
    return Meeting(
        id="meeting-1",
        channel_id="C123",
        creator_user_id="U123",
        title="Premday usergroup meeting",
        starts_at=datetime(2026, 7, 26, 18, 0, tzinfo=PARIS),
        duration_minutes=90,
        proton_meet_url="https://meet.proton.me/foo",
        timezone="Europe/Paris",
        canvas_id="F123",
        message_ts="111.222",
    )


class FakeMailer:
    def __init__(self) -> None:
        self.requests: list[tuple[list[str], Meeting]] = []
        self.cancellations: list[tuple[list[str], Meeting]] = []

    def send_many(self, recipients: list[str], meeting: Meeting) -> SendSummary:
        self.requests.append((list(recipients), meeting))
        return SendSummary(sent=len(recipients), failed={})

    def send_cancellations(self, recipients: list[str], meeting: Meeting) -> SendSummary:
        self.cancellations.append((list(recipients), meeting))
        return SendSummary(sent=len(recipients), failed={})


class FakePublisher:
    def __init__(self) -> None:
        self.updates: list[Meeting] = []
        self.replies: list[str] = []

    async def update_meeting(self, meeting: Meeting, *, rsvp_counts: dict[str, int]) -> None:
        self.updates.append(meeting)

    async def post_thread_reply(self, meeting: Meeting, *, text: str) -> None:
        self.replies.append(text)


class FakeCanvas:
    def __init__(self) -> None:
        self.headings: list[tuple[str, str]] = []

    async def replace_heading(self, *, canvas_id: str, old_heading: str, new_heading: str) -> bool:
        self.headings.append((old_heading, new_heading))
        return True


def _organizer(
    tmp_path,
) -> tuple[MeetingOrganizer, MeetingStore, FakeMailer, FakePublisher, FakeCanvas]:
    store = MeetingStore(tmp_path / "meetings.sqlite3")
    store.save(_meeting())
    store.add_invited_attendees("meeting-1", ["a@example.com", "b@example.com"])
    store.set_rsvp("meeting-1", "a@example.com", "accepted")
    mailer, publisher, canvas = FakeMailer(), FakePublisher(), FakeCanvas()
    organizer = MeetingOrganizer(
        store=store,
        directory=cast(SlackDirectory, object()),
        canvas_client=cast(SlackCanvasClient, canvas),
        canvas_lock=asyncio.Lock(),
        publisher=cast(SlackPublisher, publisher),
        mailer=cast(InvitationMailer, mailer),
    )
    return organizer, store, mailer, publisher, canvas


def test_reschedule_sends_updated_request_and_resets_rsvps(tmp_path) -> None:
    organizer, store, mailer, publisher, canvas = _organizer(tmp_path)
    new_start = datetime(2026, 8, 2, 19, 0, tzinfo=PARIS)

    asyncio.run(
        organizer.reschedule(
            meeting_id="meeting-1",
            starts_at=new_start,
            duration_minutes=60,
            timezone="Europe/Paris",
        )
    )

    stored = store.get("meeting-1")
    assert stored is not None
    assert stored.starts_at == new_start
    assert stored.duration_minutes == 60
    assert stored.sequence == 1
    assert store.rsvp_counts("meeting-1")["accepted"] == 0
    [(recipients, sent_meeting)] = mailer.requests
    assert recipients == ["a@example.com", "b@example.com"]
    assert sent_meeting.sequence == 1
    assert publisher.updates[-1].starts_at == new_start
    assert canvas.headings == [
        (
            "2026-07-26 — Premday usergroup meeting",
            "2026-08-02 — Premday usergroup meeting",
        )
    ]


def test_cancel_sends_cancellation_and_blocks_further_changes(tmp_path) -> None:
    organizer, store, mailer, _, canvas = _organizer(tmp_path)

    asyncio.run(organizer.cancel(meeting_id="meeting-1"))

    stored = store.get("meeting-1")
    assert stored is not None
    assert stored.cancelled
    assert stored.sequence == 1
    assert mailer.cancellations[0][0] == ["a@example.com", "b@example.com"]
    assert canvas.headings[0][1].endswith("(cancelled)")
    with pytest.raises(MeetingCancelledError):
        asyncio.run(organizer.cancel(meeting_id="meeting-1"))
    with pytest.raises(StaleReplyError):
        asyncio.run(
            organizer.record_rsvp(
                meeting_id="meeting-1",
                attendee_email="b@example.com",
                response="accepted",
                sequence=1,
            )
        )


def test_reply_to_previous_date_is_ignored(tmp_path) -> None:
    organizer, store, _, _, _ = _organizer(tmp_path)
    asyncio.run(
        organizer.reschedule(
            meeting_id="meeting-1",
            starts_at=datetime(2026, 8, 2, 19, 0, tzinfo=PARIS),
            duration_minutes=90,
            timezone="Europe/Paris",
        )
    )

    with pytest.raises(StaleReplyError):
        asyncio.run(
            organizer.record_rsvp(
                meeting_id="meeting-1",
                attendee_email="b@example.com",
                response="accepted",
                sequence=0,
            )
        )
    assert store.rsvp_counts("meeting-1")["accepted"] == 0


def test_cancellation_email_uses_cancel_method() -> None:
    meeting = _meeting().as_cancelled()

    message = build_cancellation_email(
        meeting, sender="bot@example.com", recipient="user@example.com"
    )

    assert message["Subject"].startswith("Cancelled:")
    calendar = next(part for part in message.walk() if part.get_content_type() == "text/calendar")
    content = cast(Any, calendar).get_content()
    assert "METHOD:CANCEL" in content
    assert "STATUS:CANCELLED" in content
    assert "SEQUENCE:1" in content


def test_updated_request_carries_sequence() -> None:
    meeting = _meeting().rescheduled(
        starts_at=datetime(2026, 8, 2, 19, 0, tzinfo=PARIS),
        duration_minutes=90,
        timezone="Europe/Paris",
    )

    rendered = calendar_invite(meeting, recipient="u@example.com", organizer="bot@example.com")

    assert "METHOD:REQUEST" in rendered
    assert "SEQUENCE:1" in rendered


def test_parse_reply_reads_sequence() -> None:
    raw = (
        b"From: user@example.com\r\n"
        b"To: rsvp@example.com\r\n"
        b"Content-Type: text/calendar; method=REPLY\r\n"
        b"\r\n"
        b"BEGIN:VCALENDAR\r\nMETHOD:REPLY\r\nBEGIN:VEVENT\r\n"
        b"UID:meeting-1@premday\r\nSEQUENCE:2\r\n"
        b"ATTENDEE;PARTSTAT=ACCEPTED:mailto:user@example.com\r\n"
        b"END:VEVENT\r\nEND:VCALENDAR\r\n"
    )

    [reply] = parse_calendar_replies(raw)

    assert reply.sequence == 2
    assert reply.response == "accepted"


def _reply_email(sender: bytes, attendee: bytes) -> bytes:
    return (
        b"From: " + sender + b"\r\n"
        b"To: rsvp@example.com\r\n"
        b"Content-Type: text/calendar; method=REPLY\r\n"
        b"\r\n"
        b"BEGIN:VCALENDAR\r\nMETHOD:REPLY\r\nBEGIN:VEVENT\r\n"
        b"UID:meeting-1@premday\r\n"
        b"ATTENDEE;PARTSTAT=ACCEPTED:mailto:" + attendee + b"\r\n"
        b"END:VEVENT\r\nEND:VCALENDAR\r\n"
    )


def test_parse_reply_accepts_plus_addressed_attendee_from_base_address() -> None:
    raw = _reply_email(b"toto@gmail.com", b"toto+comment@gmail.com")

    [reply] = parse_calendar_replies(raw)

    assert reply.attendee_email == "toto+comment@gmail.com"
    assert reply.response == "accepted"


def test_parse_reply_rejects_attendee_from_other_sender() -> None:
    raw = _reply_email(b"mallory@gmail.com", b"toto+comment@gmail.com")

    assert parse_calendar_replies(raw) == []


def test_store_persists_cancelled_state(tmp_path) -> None:
    store = MeetingStore(tmp_path / "meetings.sqlite3")
    store.save(_meeting().as_cancelled())

    stored = store.get("meeting-1")

    assert stored is not None
    assert stored.cancelled
    assert stored.sequence == 1


def test_meeting_message_menu_and_cancelled_layout() -> None:
    _, active_blocks = meeting_message(_meeting(), invitation_count=2)
    _, cancelled_blocks = meeting_message(_meeting().as_cancelled(), invitation_count=2)

    active_actions = next(block for block in active_blocks if block["type"] == "actions")
    assert active_actions["elements"][-1]["action_id"] == MEETING_MENU_ACTION_ID
    assert not any(block["type"] == "actions" for block in cancelled_blocks)
    assert cancelled_blocks[0]["text"]["text"].startswith("Cancelled:")


def test_refresh_recent_messages_skips_old_and_unposted(tmp_path) -> None:
    organizer, store, _, publisher, _ = _organizer(tmp_path)
    old = Meeting(**{**_meeting().__dict__, "id": "old", "message_ts": "1000000000.000100"})
    unposted = Meeting(**{**_meeting().__dict__, "id": "unposted", "message_ts": None})
    store.save(old)
    store.save(unposted)

    updated = asyncio.run(
        organizer.refresh_recent_messages(
            since=datetime(2026, 1, 1, tzinfo=PARIS), delay_seconds=0
        )
    )
    # meeting-1 has message_ts 111.222 (1970) so nothing qualifies at this cutoff
    assert updated == 0

    updated = asyncio.run(
        organizer.refresh_recent_messages(since=datetime(1970, 1, 1, tzinfo=PARIS), delay_seconds=0)
    )
    assert updated == 2
    assert {m.id for m in publisher.updates} == {"meeting-1", "old"}
    # legacy rows with invitation_count 0 fall back to recorded attendees
    assert next(m for m in publisher.updates if m.id == "meeting-1").invitation_count == 2
