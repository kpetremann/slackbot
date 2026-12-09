from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from uuid import uuid4

from premday_bot.mailer import InvitationMailer, SendSummary
from premday_bot.models import Meeting
from premday_bot.slack_services import SlackCanvasClient, SlackDirectory, SlackPublisher
from premday_bot.storage import MeetingStore
from premday_bot.templates import canvas_heading, format_meeting_time

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class ScheduleResult:
    meeting: Meeting
    email_summary: SendSummary


class MeetingOrganizer:
    def __init__(
        self,
        *,
        store: MeetingStore,
        directory: SlackDirectory,
        canvas_client: SlackCanvasClient,
        canvas_lock: asyncio.Lock,
        publisher: SlackPublisher,
        mailer: InvitationMailer,
    ) -> None:
        self._store = store
        self._directory = directory
        self._canvas_client = canvas_client
        self._canvas_lock = canvas_lock
        self._publisher = publisher
        self._mailer = mailer

    async def schedule(self, meeting: Meeting) -> ScheduleResult:
        async with self._canvas_lock:
            previous = self._store.latest_with_canvas(
                meeting.channel_id, meeting.starts_at.year
            )
            if previous and previous.canvas_id:
                canvas = await self._canvas_client.append_for_meeting(
                    meeting, canvas_id=previous.canvas_id, canvas_url=previous.canvas_url
                )
            else:
                canvas = await self._canvas_client.create_for_meeting(meeting)
            meeting = meeting.with_canvas(canvas.canvas_id, canvas.canvas_url)
            self._store.save(meeting)

        recipients = await self._directory.channel_member_emails(meeting.channel_id)
        email_summary = await asyncio.to_thread(self._mailer.send_many, recipients, meeting)
        self._store.add_invited_attendees(meeting.id, email_summary.sent_recipients)
        meeting = meeting.with_invitation_count(email_summary.sent)
        self._store.save(meeting)

        message_ts = await self._publisher.post_meeting(
            meeting,
            invitation_count=email_summary.sent,
            rsvp_counts=self._store.rsvp_counts(meeting.id),
        )
        meeting = self._store.set_message_ts(meeting.id, message_ts)
        return ScheduleResult(meeting=meeting, email_summary=email_summary)

    async def record_rsvp(
        self, *, meeting_id: str, attendee_email: str, response: str, sequence: int = 0
    ) -> Meeting:
        meeting = self._store.get(meeting_id)
        if meeting is None:
            raise KeyError(meeting_id)
        if meeting.cancelled or sequence < meeting.sequence:
            raise StaleReplyError(meeting_id)
        if not self._store.set_rsvp(meeting_id, attendee_email, response):
            raise KeyError(meeting_id)
        if meeting.message_ts:
            await self._publisher.update_meeting(
                meeting,
                rsvp_counts=self._store.rsvp_counts(meeting_id),
            )
        return meeting

    async def reschedule(
        self,
        *,
        meeting_id: str,
        starts_at: datetime,
        duration_minutes: int,
        timezone: str,
    ) -> ScheduleResult:
        previous = self._active_meeting(meeting_id)
        meeting = previous.rescheduled(
            starts_at=starts_at, duration_minutes=duration_minutes, timezone=timezone
        )
        self._store.save(meeting)
        # Calendar clients reset attendance when the time changes, so the counts restart too.
        self._store.clear_rsvps(meeting_id)

        email_summary = await asyncio.to_thread(
            self._mailer.send_many, self._store.invited_attendees(meeting_id), meeting
        )
        await self._publisher.update_meeting(
            meeting, rsvp_counts=self._store.rsvp_counts(meeting_id)
        )
        await self._publisher.post_thread_reply(
            meeting,
            text=(
                f"*{meeting.title}* moved from {format_meeting_time(previous)} "
                f"to *{format_meeting_time(meeting)}*. Updated invitations were sent; "
                "please answer again."
            ),
        )
        await self._update_canvas_heading(previous, meeting)
        return ScheduleResult(meeting=meeting, email_summary=email_summary)

    async def cancel(self, *, meeting_id: str) -> ScheduleResult:
        previous = self._active_meeting(meeting_id)
        meeting = previous.as_cancelled()
        self._store.save(meeting)

        email_summary = await asyncio.to_thread(
            self._mailer.send_cancellations, self._store.invited_attendees(meeting_id), meeting
        )
        await self._publisher.update_meeting(
            meeting, rsvp_counts=self._store.rsvp_counts(meeting_id)
        )
        await self._publisher.post_thread_reply(
            meeting,
            text=f"*{meeting.title}* on {format_meeting_time(meeting)} is cancelled.",
        )
        await self._update_canvas_heading(previous, meeting)
        return ScheduleResult(meeting=meeting, email_summary=email_summary)

    def _active_meeting(self, meeting_id: str) -> Meeting:
        meeting = self._store.get(meeting_id)
        if meeting is None:
            raise KeyError(meeting_id)
        if meeting.cancelled:
            raise MeetingCancelledError(meeting_id)
        return meeting

    async def _update_canvas_heading(self, previous: Meeting, meeting: Meeting) -> None:
        if not meeting.canvas_id:
            return
        try:
            async with self._canvas_lock:
                found = await self._canvas_client.replace_heading(
                    canvas_id=meeting.canvas_id,
                    old_heading=canvas_heading(previous),
                    new_heading=canvas_heading(meeting),
                )
        except Exception:
            LOGGER.exception("Could not update the Canvas heading for meeting %s", meeting.id)
            return
        if not found:
            LOGGER.warning("Canvas heading for meeting %s was not found", meeting.id)

    async def refresh_recent_messages(
        self, *, since: datetime, delay_seconds: float = 1.2
    ) -> int:
        """Re-render the bot's own meeting messages posted since `since` with the current layout.

        Returns the number of messages updated. One failing message never stops the rest.
        """
        updated = 0
        for meeting in self._store.posted_since(since.timestamp()):
            if meeting.invitation_count == 0:
                # Rows saved before the count was tracked: fall back to recorded attendees.
                known = len(self._store.invited_attendees(meeting.id))
                meeting = meeting.with_invitation_count(known)
            try:
                await self._publisher.update_meeting(
                    meeting, rsvp_counts=self._store.rsvp_counts(meeting.id)
                )
            except Exception:
                LOGGER.exception("Could not refresh Slack message for meeting %s", meeting.id)
            else:
                updated += 1
            await asyncio.sleep(delay_seconds)  # stay under chat.update rate limits
        return updated

    async def send_invitation_to_user(self, *, meeting_id: str, user_id: str) -> None:
        meeting = self._active_meeting(meeting_id)
        email = await self._directory.user_email(user_id)
        if not email:
            raise RuntimeError("No email address is available for this Slack user")
        await asyncio.to_thread(self._mailer.send_one, email, meeting)
        self._store.add_invited_attendees(meeting_id, [email])


class MeetingCancelledError(Exception):
    """The meeting was cancelled and can no longer change."""


class StaleReplyError(Exception):
    """A calendar reply targets a cancelled meeting or an outdated version of it."""


def new_meeting_id() -> str:
    return str(uuid4())
