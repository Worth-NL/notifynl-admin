from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from freezegun import freeze_time

from app.overrides_nl.formatters import (
    format_delta,
    format_delta_days,
    format_delta_days_no_ago,
    format_notification_status_text,
    format_notification_type,
    format_time,
    is_letter_delivered_on_acceptance,
)


@pytest.mark.parametrize(
    ("notification_type", "expected"),
    [
        ("email", "E-mail"),
        ("sms", "SMS"),
        ("letter", "Brief"),
        ("messagebox", "Berichtenbox"),
    ],
)
def test_format_notification_type(notification_type, expected):
    assert format_notification_type(notification_type) == expected


def _notification(*, template_type="messagebox", **kwargs):
    # `notification.template` is a plain dict on a real Notification model
    # (see e.g. its `content`/`redact_personalisation` properties), not a
    # nested object -- Jinja's `.` operator falls back to dict access
    # transparently, but plain Python code (like this filter) must not.
    return SimpleNamespace(template={"template_type": template_type}, **kwargs)


def test_format_notification_status_text_shows_reason_and_code_for_messagebox_failure():
    notification = _notification(
        notification_type="messagebox",
        status="permanent-failure",
        messagebox_failure_reason="OIN uit CPA komt niet overeen met OID in het bericht",
        detailed_status_code="OinInCPAKomtNietOvereenMetOinInBericht",
    )
    assert format_notification_status_text(notification) == (
        "OIN uit CPA komt niet overeen met OID in het bericht (OinInCPAKomtNietOvereenMetOinInBericht)"
    )


def test_format_notification_status_text_falls_back_without_reason():
    notification = _notification(
        notification_type="messagebox",
        status="sending",
        messagebox_failure_reason=None,
        detailed_status_code=None,
    )
    assert format_notification_status_text(notification) == "Aan het afleveren"


def test_format_notification_status_text_falls_back_when_reason_attr_missing():
    # Simulates a notification whose annotated attribute was never set because
    # the key wasn't present in the underlying API response dict at all --
    # JSONModel's __init__ is lenient, so accessing it must not raise.
    notification = SimpleNamespace(
        notification_type="messagebox",
        status="technical-failure",
        template={"template_type": "messagebox"},
    )
    assert format_notification_status_text(notification) == "Technische fout"


def test_format_notification_status_text_ignores_reason_for_non_messagebox():
    notification = _notification(
        template_type="sms",
        notification_type="sms",
        status="permanent-failure",
        messagebox_failure_reason="should be ignored",
        detailed_status_code="should-be-ignored",
    )
    assert format_notification_status_text(notification) == "Niet afgeleverd"


@pytest.mark.parametrize(
    "print_provider, expected",
    [
        ("pingen", "Geaccepteerd door Pingen"),
        ("rest-endpoint", "Geaccepteerd door de printleverancier van uw organisatie"),
        # e.g. a notification from before print_provider existed
        (None, "Geaccepteerd door de printleverancier"),
    ],
)
def test_format_notification_status_text_for_a_letter_accepted_by_its_print_provider(print_provider, expected):
    notification = {"status": "sent", "template": {"template_type": "letter"}, "print_provider": print_provider}

    assert format_notification_status_text(notification) == expected
    assert format_notification_status_text(SimpleNamespace(**notification)) == expected


def test_format_notification_status_text_for_a_letter_without_print_provider_key():
    assert format_notification_status_text({"status": "sent", "template": {"template_type": "letter"}}) == (
        "Geaccepteerd door de printleverancier"
    )


@pytest.mark.parametrize("status", ["created", "sending", "delivered"])
def test_format_notification_status_text_for_other_letter_statuses_is_unchanged(status):
    notification = {"status": status, "template": {"template_type": "letter"}, "print_provider": "pingen"}

    assert format_notification_status_text(notification) == ""


@pytest.mark.parametrize(
    "print_provider, expected",
    [
        ("rest-endpoint", "Als bezorgd gemarkeerd na aanname door de printleverancier van uw organisatie"),
        (None, "Als bezorgd gemarkeerd na aanname door de printleverancier"),
    ],
)
def test_format_notification_status_text_for_a_letter_marked_delivered_on_acceptance(print_provider, expected):
    notification = {
        "status": "delivered",
        "detailed_status_code": "delivered-on-acceptance",
        "template": {"template_type": "letter"},
        "print_provider": print_provider,
    }

    assert format_notification_status_text(notification) == expected
    assert format_notification_status_text(SimpleNamespace(**notification)) == expected


def test_format_notification_status_text_for_a_letter_that_failed_after_being_marked_delivered_on_acceptance():
    # a failure the provider reports later replaces the status and the detailed status code
    notification = {
        "status": "permanent-failure",
        "detailed_status_code": "print-provider-rejected",
        "template": {"template_type": "letter"},
        "print_provider": "rest-endpoint",
    }

    assert format_notification_status_text(notification) == "Permanente fout"


@pytest.mark.parametrize(
    "notification, expected",
    [
        ({"status": "delivered", "detailed_status_code": "delivered-on-acceptance"}, True),
        (SimpleNamespace(status="delivered", detailed_status_code="delivered-on-acceptance"), True),
        # reported delivered by the print provider itself
        ({"status": "delivered", "detailed_status_code": None}, False),
        # replaced by a failure the print provider reported later
        ({"status": "permanent-failure", "detailed_status_code": "print-provider-rejected"}, False),
        # notification JSON (or an object) without the key at all
        ({"status": "delivered"}, False),
        (SimpleNamespace(status="delivered"), False),
    ],
)
def test_is_letter_delivered_on_acceptance(notification, expected):
    assert is_letter_delivered_on_acceptance(notification) is expected


@pytest.mark.parametrize(
    "date, expected_duration, expected_duration_without_tense",
    (
        (datetime(2020, 1, 21, tzinfo=UTC), "1 maand geleden", "1 maand"),
        (datetime(2020, 1, 22, tzinfo=UTC), "4 weken geleden", "4 weken"),
        (datetime(2020, 1, 26, tzinfo=UTC), "4 weken geleden", "4 weken"),
        (datetime(2020, 1, 27, tzinfo=UTC), "3 weken geleden", "3 weken"),
        (datetime(2020, 2, 2, tzinfo=UTC), "3 weken geleden", "3 weken"),
        (datetime(2020, 2, 3, tzinfo=UTC), "2 weken geleden", "2 weken"),
        (datetime(2020, 2, 6, tzinfo=UTC), "2 weken geleden", "2 weken"),
        (datetime(2020, 2, 7, tzinfo=UTC), "13 dagen geleden", "13 dagen"),
    ),
)
@freeze_time("2020-02-20")
def test_format_delta_units(date, expected_duration, expected_duration_without_tense):
    assert format_delta(date) == expected_duration
    assert format_delta_days(date) == expected_duration
    assert format_delta_days_no_ago(date) == expected_duration_without_tense


@pytest.mark.parametrize(
    "utc_time, expected",
    (
        ("2026-01-15T11:00:00+00:00", "11:00"),
        ("2026-01-15T12:00:00+00:00", "12.00 uur"),
        ("2026-01-15T00:00:00+00:00", "00.00 uur"),
    ),
)
def test_noon_and_midnight_are_written_as_clock_times(utc_time, expected):
    assert format_time(utc_time) == expected
