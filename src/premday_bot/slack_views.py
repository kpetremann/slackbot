from __future__ import annotations

import json
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from premday_bot.models import Meeting
from premday_bot.templates import format_meeting_time

SCHEDULE_CALLBACK_ID = "schedule_premday_meeting"
RECEIVE_INVITATION_ACTION_ID = "receive_invitation"
SHOW_RSVPS_ACTION_ID = "show_rsvps"
MEETING_MENU_ACTION_ID = "meeting_menu"
RESCHEDULE_CALLBACK_ID = "reschedule_premday_meeting"
CANCEL_CALLBACK_ID = "cancel_premday_meeting"
RESCHEDULE_OPTION = "reschedule"
CANCEL_OPTION = "cancel"


def schedule_modal(
    *,
    channel_id: str,
    default_start: datetime,
    default_duration_minutes: int,
    timezone_name: str,
) -> dict[str, object]:
    return {
        "type": "modal",
        "callback_id": SCHEDULE_CALLBACK_ID,
        "title": {"type": "plain_text", "text": "Premday meeting"},
        "submit": {"type": "plain_text", "text": "Schedule"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "private_metadata": json.dumps({"channel_id": channel_id, "timezone": timezone_name}),
        "blocks": [
            {
                "type": "input",
                "block_id": "title",
                "label": {"type": "plain_text", "text": "Title"},
                "element": {
                    "type": "plain_text_input",
                    "action_id": "value",
                    "initial_value": "Premday usergroup meeting",
                },
            },
            *_when_blocks(
                start=default_start,
                duration_minutes=default_duration_minutes,
                timezone_name=timezone_name,
            ),
            {
                "type": "input",
                "block_id": "proton_url",
                "label": {"type": "plain_text", "text": "Proton Meet link"},
                "element": {
                    "type": "plain_text_input",
                    "action_id": "value",
                    "placeholder": {
                        "type": "plain_text",
                        "text": "https://meet.proton.me/...",
                    },
                },
            },
        ],
    }


def reschedule_modal(*, meeting: Meeting, timezone_name: str) -> dict[str, object]:
    return {
        "type": "modal",
        "callback_id": RESCHEDULE_CALLBACK_ID,
        "title": {"type": "plain_text", "text": "Change date"},
        "submit": {"type": "plain_text", "text": "Save and notify"},
        "close": {"type": "plain_text", "text": "Back"},
        "private_metadata": json.dumps({"meeting_id": meeting.id, "timezone": timezone_name}),
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"*{_escape_mrkdwn(meeting.title)}*\n"
                        f"Currently {format_meeting_time(meeting)}"
                    ),
                },
            },
            *_when_blocks(
                start=meeting.starts_at.astimezone(ZoneInfo(timezone_name)),
                duration_minutes=meeting.duration_minutes,
                timezone_name=timezone_name,
            ),
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": (
                            "Everyone invited gets an updated calendar invitation, "
                            "and RSVP counts restart from zero."
                        ),
                    }
                ],
            },
        ],
    }


def cancel_modal(*, meeting: Meeting) -> dict[str, object]:
    return {
        "type": "modal",
        "callback_id": CANCEL_CALLBACK_ID,
        "title": {"type": "plain_text", "text": "Cancel meeting"},
        "submit": {"type": "plain_text", "text": "Cancel meeting"},
        "close": {"type": "plain_text", "text": "Keep meeting"},
        "private_metadata": json.dumps({"meeting_id": meeting.id}),
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"Cancel *{_escape_mrkdwn(meeting.title)}* on "
                        f"{format_meeting_time(meeting)}?\n\n"
                        "Everyone invited gets a calendar cancellation. This can't be undone."
                    ),
                },
            }
        ],
    }


def meeting_message(
    meeting: Meeting,
    *,
    invitation_count: int,
    rsvp_counts: dict[str, int] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    canvas_fields: list[dict[str, str]] = []
    if meeting.canvas_url:
        canvas_fields.append(
            {"type": "mrkdwn", "text": f"*Canvas:*\n<{meeting.canvas_url}|Open notes>"}
        )
    elif meeting.canvas_id:
        canvas_fields.append({"type": "mrkdwn", "text": f"*Canvas:*\n`{meeting.canvas_id}`"})

    fields = [
        {"type": "mrkdwn", "text": f"*When:*\n{format_meeting_time(meeting)}"},
        {"type": "mrkdwn", "text": f"*Duration:*\n{meeting.duration_minutes} minutes"},
        {"type": "mrkdwn", "text": f"*Meet:*\n<{meeting.proton_meet_url}|Join Proton Meet>"},
        *canvas_fields,
    ]

    if meeting.cancelled:
        return _cancelled_meeting_message(meeting)

    text = f"{meeting.title} is scheduled for {format_meeting_time(meeting)}."
    elements: list[dict[str, object]] = [
        {
            "type": "button",
            "text": {"type": "plain_text", "text": "Join Proton Meet"},
            "url": meeting.proton_meet_url,
            "action_id": "open_proton_meet",
        },
        {
            "type": "button",
            "text": {"type": "plain_text", "text": "View RSVPs"},
            "action_id": SHOW_RSVPS_ACTION_ID,
            "value": meeting.id,
        },
        {
            "type": "button",
            "text": {"type": "plain_text", "text": "Resend invitation"},
            "action_id": RECEIVE_INVITATION_ACTION_ID,
            "value": meeting.id,
            "style": "primary",
        },
        {
            "type": "overflow",
            "action_id": MEETING_MENU_ACTION_ID,
            "options": [
                {
                    "text": {"type": "plain_text", "text": "Change date"},
                    "value": f"{RESCHEDULE_OPTION}:{meeting.id}",
                },
                {
                    "text": {"type": "plain_text", "text": "Cancel meeting"},
                    "value": f"{CANCEL_OPTION}:{meeting.id}",
                },
            ],
        },
    ]
    if meeting.canvas_url:
        elements.insert(
            1,
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Open Canvas"},
                "url": meeting.canvas_url,
                "action_id": "open_canvas",
            },
        )

    blocks: list[dict[str, Any]] = [
        {"type": "header", "text": {"type": "plain_text", "text": meeting.title}},
        {"type": "section", "fields": fields},
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": (
                        f"Invitations sent to {invitation_count} channel member(s).  "
                        f"RSVP: Going {((rsvp_counts or {}).get('accepted', 0))} · "
                        f"Maybe {((rsvp_counts or {}).get('tentative', 0))} · "
                        f"Can't go {((rsvp_counts or {}).get('declined', 0))}"
                    ),
                }
            ],
        },
        {
            "type": "actions",
            "elements": elements,
        },
    ]
    return text, blocks


def _cancelled_meeting_message(meeting: Meeting) -> tuple[str, list[dict[str, Any]]]:
    when = format_meeting_time(meeting)
    text = f"{meeting.title} on {when} is cancelled."
    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": f"Cancelled: {meeting.title}"},
        },
        {"type": "section", "text": {"type": "mrkdwn", "text": f"~{when}~"}},
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": "This meeting is cancelled. Invitees received a calendar cancellation.",
                }
            ],
        },
    ]
    return text, blocks


def _when_blocks(
    *, start: datetime, duration_minutes: int, timezone_name: str
) -> list[dict[str, Any]]:
    return [
        {
            "type": "input",
            "block_id": "date",
            "label": {"type": "plain_text", "text": "Date (your local date)"},
            "element": {
                "type": "datepicker",
                "action_id": "value",
                "initial_date": start.date().isoformat(),
            },
        },
        {
            "type": "input",
            "block_id": "time",
            "label": {
                "type": "plain_text",
                "text": f"Time (your local time, {timezone_name})",
            },
            "element": {
                "type": "timepicker",
                "action_id": "value",
                "initial_time": start.strftime("%H:%M"),
            },
        },
        {
            "type": "input",
            "block_id": "duration",
            "label": {"type": "plain_text", "text": "Duration in minutes"},
            "element": {
                "type": "number_input",
                "action_id": "value",
                "is_decimal_allowed": False,
                "initial_value": str(duration_minutes),
                "min_value": "15",
                "max_value": "480",
            },
        },
    ]


def _escape_mrkdwn(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
