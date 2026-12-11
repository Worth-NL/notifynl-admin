import decimal
import re
import urllib
from datetime import UTC, datetime, timedelta
from numbers import Number
from zoneinfo import ZoneInfo

import ago
import dateutil
import humanize
from flask import url_for
from markupsafe import Markup
from notifications_utils.field import Field
from notifications_utils.formatters import make_quotes_smart
from notifications_utils.formatters import nl2br as utils_nl2br
from notifications_utils.recipient_validation.notifynl.phone_number import PhoneNumber
from notifications_utils.recipient_validation.phone_number import InvalidPhoneError
from notifications_utils.take import Take
from notifications_utils.timezones import utc_string_to_aware_gmt_datetime

from app.utils.time import is_less_than_days_ago

AMSTERDAM = ZoneInfo("Europe/Amsterdam")

# notifynl-api's detailed status code for a letter marked delivered when its print provider accepted it
LETTER_DELIVERED_ON_ACCEPTANCE = "delivered-on-acceptance"

DUTCH_WEEKDAYS = {
    "Monday": "maandag",
    "Tuesday": "dinsdag",
    "Wednesday": "woensdag",
    "Thursday": "donderdag",
    "Friday": "vrijdag",
    "Saturday": "zaterdag",
    "Sunday": "zondag",
}

DUTCH_MONTHS = {
    "January": "januari",
    "February": "februari",
    "March": "maart",
    "April": "april",
    "May": "mei",
    "June": "juni",
    "July": "juli",
    "August": "augustus",
    "September": "september",
    "October": "oktober",
    "November": "november",
    "December": "december",
}


def _translate_weekday_and_month(formatted):
    for english, dutch in {**DUTCH_WEEKDAYS, **DUTCH_MONTHS}.items():
        formatted = formatted.replace(english, dutch)
    return formatted


def convert_to_boolean(value):
    if isinstance(value, str):
        if value.lower() in ["t", "true", "on", "yes", "1"]:
            return True
        elif value.lower() in ["f", "false", "off", "no", "0"]:
            return False

    return value


def format_datetime_normal(date):
    return f"{format_date_normal(date)} om {format_time(date)}"


def format_datetime_short(date):
    return f"{format_date_short(date)} om {format_time(date)}"


def format_datetime_relative(date):
    return f"{get_human_day(date)} om {format_time(date)}"


def format_datetime_numeric(date):
    return f"{format_date_numeric(date)} {format_time_24h(date)}"


def format_datetime_amsterdam(date):
    """
    The API's UTC time as Dutch clock time. notifications_utils' utc_string_to_aware_gmt_datetime, behind the other
    filters, still converts to Europe/London.
    """
    return utc_string_to_aware_gmt_datetime(date).astimezone(AMSTERDAM).strftime("%Y-%m-%d %H:%M")


def format_date_numeric(date):
    return utc_string_to_aware_gmt_datetime(date).strftime("%Y-%m-%d")


def format_time_24h(date):
    return utc_string_to_aware_gmt_datetime(date).strftime("%H:%M")


def get_human_day(time, date_prefix="", include_day_of_week=False):
    #  Add 1 minute to transform 00:00 into ‘midnight today’ instead of ‘midnight tomorrow’
    date = (utc_string_to_aware_gmt_datetime(time) - timedelta(minutes=1)).date()
    now = datetime.now(UTC)

    if date == (now + timedelta(days=1)).date():
        return "morgen"
    if date == now.date():
        return "vandaag"
    if date == (now - timedelta(days=1)).date():
        return "gisteren"

    date_prefix = f"{date_prefix} " if date_prefix else ""
    day_of_week = DUTCH_WEEKDAYS[date.strftime("%A")] + " " if include_day_of_week else ""
    year = date.strftime(" %Y") if date.strftime("%Y") != now.strftime("%Y") else ""

    return f"{date_prefix}{day_of_week}{_format_datetime_short(date)}{year}"


def format_time(date):
    return {"0:00": "Middernacht", "12:00": "Middag"}.get(
        utc_string_to_aware_gmt_datetime(date).strftime("%H:%M"),
        utc_string_to_aware_gmt_datetime(date).strftime("%H:%M"),
    ).lower()


def format_date(date):
    return _translate_weekday_and_month(utc_string_to_aware_gmt_datetime(date).strftime("%A %d %B %Y"))


def format_date_normal(date):
    return _translate_weekday_and_month(utc_string_to_aware_gmt_datetime(date).strftime("%d %B %Y").lstrip("0"))


def format_date_short(date):
    return _format_datetime_short(utc_string_to_aware_gmt_datetime(date))


def format_date_human(date):
    return get_human_day(date)


def format_datetime_human(date, date_prefix="op", separator="om"):
    return f"{get_human_day(date, date_prefix=date_prefix)} {separator} {format_time(date)}"


def format_day_of_week(date):
    return DUTCH_WEEKDAYS[utc_string_to_aware_gmt_datetime(date).strftime("%A")]


def _format_datetime_short(datetime):
    return _translate_weekday_and_month(datetime.strftime("%d %B").lstrip("0"))


def naturaltime_without_indefinite_article(delta):
    if 14 <= delta.days < 30:
        return f"{round(delta.days / 7)} weken geleden"
    humanize.i18n.activate("nl_NL")
    return re.sub(
        "^een (.*) geleden$",
        lambda match: f"1 {match.group(1)} geleden",
        humanize.naturaltime(delta),
    )


def naturaltime_without_indefinite_article_no_ago(delta):
    if 14 <= delta.days < 30:
        return f"{round(delta.days / 7)} weken"
    humanize.i18n.activate("nl_NL")
    return re.sub("^een ", "1 ", humanize.naturaldelta(delta))


def format_delta(date):
    delta = (datetime.now(UTC)) - (utc_string_to_aware_gmt_datetime(date))
    if delta < timedelta(seconds=30):
        return "zojuist"
    if delta < timedelta(seconds=60):
        return "in de afgelopen minuut"
    return naturaltime_without_indefinite_article(delta)


def format_delta_days(date, numeric_prefix=""):
    now = datetime.now(UTC)
    date = utc_string_to_aware_gmt_datetime(date)
    if date.strftime("%Y-%m-%d") == now.strftime("%Y-%m-%d"):
        return "vandaag"
    if date.strftime("%Y-%m-%d") == (now - timedelta(days=1)).strftime("%Y-%m-%d"):
        return "gisteren"
    return numeric_prefix + naturaltime_without_indefinite_article(now - date)


def format_delta_days_no_ago(date):
    delta = datetime.now(UTC) - utc_string_to_aware_gmt_datetime(date)
    if delta < timedelta(days=1):
        return "1 dag"
    return naturaltime_without_indefinite_article_no_ago(delta)


def valid_phone_number(phone_number):
    try:
        PhoneNumber(phone_number)
        return True
    except InvalidPhoneError:
        return False


def format_notification_type(notification_type):
    return {"email": "E-mail", "sms": "SMS", "letter": "Brief", "messagebox": "Berichtenbox"}[notification_type]


def format_notification_status(status, template_type):
    return {
        "email": {
            "failed": "Gefaald",
            "technical-failure": "Technische fout",
            "temporary-failure": "Inbox accepteert op dit moment geen berichten",
            "permanent-failure": "E-mailadres bestaat niet",
            "delivered": "Afgeleverd",
            "sending": "Aan het afleveren",
            "created": "Aangemaakt",
            "sent": "Afgeleverd",
        },
        "sms": {
            "failed": "Gefaald",
            "technical-failure": "Technische fout",
            "temporary-failure": "Telefoon accepteert op dit moment geen berichten",
            "permanent-failure": "Niet afgeleverd",
            "delivered": "Afgeleverd",
            "sending": "Aan het afleveren",
            "created": "Aangemaakt",
            "pending": "Aan het afleveren",
            "sent": "Verzonden",
            "validation-failed": "Validatie gefaald",
        },
        "letter": {
            "failed": "",
            "technical-failure": "Technische fout",
            "temporary-failure": "",
            "permanent-failure": "Permanente fout",
            "delivered": "",
            "received": "",
            "accepted": "",
            "sending": "",
            "created": "",
            "sent": "",
            "pending-virus-check": "",
            "virus-scan-failed": "Virus gedetecteerd",
            "returned-letter": "",
            "cancelled": "",
            "validation-failed": "Validatie gefaald",
        },
        "messagebox": {
            "failed": "Gefaald",
            "technical-failure": "Technische fout",
            "delivered": "Afgeleverd",
            "sending": "Aan het afleveren",
            "created": "Aangemaakt",
            "pending-virus-check": "Wordt gecontroleerd op virussen",
            "virus-scan-failed": "Virus gedetecteerd",
        },
    }[template_type].get(status, status)


def _notification_attr(notification, name, default=None):
    # notification is a plain dict in some views (e.g. activity/uploaded-letters
    # listings, built straight from the API response) and a Notification JSONModel
    # in others (e.g. the single notification view) - unlike Jinja's `.` operator,
    # plain Python attribute access doesn't fall back to dict item access.
    if isinstance(notification, dict):
        return notification.get(name, default)
    return getattr(notification, name, default)


def format_notification_status_text(notification):
    # For a failed messagebox notification, show the actual reason Logius
    # gave (plus its raw VerwerkingsCode) instead of the generic NotifyNL
    # status -- a service admin can quote both directly to Logius, using
    # the notification's own id, which doubles as the Logius Batch ID (see
    # app/clients/messagebox/ebms_adapter.py in notifynl-api).
    if _notification_attr(notification, "notification_type") == "messagebox":
        reason = _notification_attr(notification, "messagebox_failure_reason")
        if reason:
            code = _notification_attr(notification, "detailed_status_code")
            return f"{reason} ({code})" if code else reason
    status = _notification_attr(notification, "status")
    template_type = _notification_attr(notification, "template")["template_type"]
    # a letter its print provider accepted: say which one (notifynl-api's print_provider)
    if template_type == "letter" and status == "sent":
        return f"Geaccepteerd door {format_print_provider(_notification_attr(notification, 'print_provider'))}"
    if template_type == "letter" and is_letter_delivered_on_acceptance(notification):
        provider = format_print_provider(_notification_attr(notification, "print_provider"))
        return f"Als bezorgd gemarkeerd na aanname door {provider}"
    return format_notification_status(status, template_type)


def is_letter_delivered_on_acceptance(notification):
    """
    Marked delivered because the organisation's print provider accepted it, not because the provider reported it
    delivered, as the provider never reports back (notifynl-api's mark_delivered_on_acceptance).
    """
    return (
        _notification_attr(notification, "status") == "delivered"
        and _notification_attr(notification, "detailed_status_code") == LETTER_DELIVERED_ON_ACCEPTANCE
    )


def format_print_provider(print_provider):
    return {
        "pingen": "Pingen",
        "rest-endpoint": "de printleverancier van uw organisatie",
    }.get(print_provider, "de printleverancier")


def format_notification_status_as_time(status, created, updated):
    return dict.fromkeys({"created", "pending", "sending"}, f" sinds {created}").get(status, updated)


def format_notification_status_as_field_status(status, notification_type):
    return {
        "letter": {
            "failed": "error",
            "technical-failure": "error",
            "temporary-failure": "error",
            "permanent-failure": "error",
            "delivered": None,
            "sent": None,
            "sending": None,
            "created": None,
            "accepted": None,
            "pending-virus-check": None,
            "virus-scan-failed": "error",
            "returned-letter": None,
            "cancelled": "error",
        },
        "messagebox": {
            "failed": "error",
            "technical-failure": "error",
            "delivered": None,
            "sending": "default",
            "created": "default",
            "pending-virus-check": "default",
            "virus-scan-failed": "error",
        },
    }.get(
        notification_type,
        {
            "failed": "error",
            "technical-failure": "error",
            "temporary-failure": "error",
            "permanent-failure": "error",
            "delivered": None,
            "sent": "sent-international" if notification_type == "sms" else None,
            "sending": "default",
            "created": "default",
            "pending": "default",
        },
    ).get(status, "error")


def format_notification_status_as_url(status, notification_type):
    if status not in {
        "technical-failure",
        "temporary-failure",
        "permanent-failure",
    }:
        return None

    if notification_type not in {
        "email",
        "sms",
    }:
        return None

    return url_for("main.guidance_message_status", notification_type=notification_type)


def nl2br(value):
    if value:
        return Markup(
            Take(
                Field(
                    value,
                    html="escape",
                )
            ).then(utils_nl2br)
        )
    return ""


def format_pounds_as_currency(number: float):
    return format_pennies_as_currency(round(number * 100, ndigits=0), long=False)


def format_pennies_as_currency(pennies: int | float, long: bool) -> str:
    # \/ Avoid floating point precision errors with fractional pennies, eg for SMS rates \/
    pennies = decimal.Decimal(str(pennies))
    if pennies >= 100:
        pennies = round(pennies)
        return f"€{pennies // 100:,}.{pennies % 100:02}"
    # non-fractional cents should be reported as 82 cent, not 82.0 cent
    if float(pennies) == float(int(pennies)):
        pennies = round(pennies)

    if long:
        return f"{pennies} cent"

    return f"{pennies} cent"


def format_list_items(items, format_string, *args, **kwargs):
    """
    Apply formatting to each item in an iterable. Returns a list.
    Each item is made available in the format_string as the 'item' keyword argument.
    example usage: ['png','svg','pdf']|format_list_items('{0}. {item}', [1,2,3]) -> ['1. png', '2. svg', '3. pdf']
    """
    return [format_string.format(*args, item=item, **kwargs) for item in items]


def format_thousands(value):
    if isinstance(value, Number):
        return f"{value:,.0f}"
    if value is None:
        return ""
    return value


def insert_wbr(string):
    return Markup(string.replace(",", ",<wbr />"))


def redact_mobile_number(mobile_number, spacing=""):
    indices = [-4, -5, -6, -7]
    redact_character = spacing + "•" + spacing
    mobile_number_list = list(mobile_number.replace(" ", ""))
    for i in indices:
        mobile_number_list[i] = redact_character
    return "".join(mobile_number_list)


def get_time_left(created_at, service_data_retention_days=7):
    if not isinstance(created_at, datetime):
        created_at = dateutil.parser.parse(created_at)
    return ago.human(
        (datetime.now(UTC))
        - (created_at.replace(hour=0, minute=0, second=0) + timedelta(days=service_data_retention_days + 1)),
        future_tense="Data beschikbaar voor {}",
        past_tense="Data niet langer beschikbaar",  # No-one should ever see this
        precision=1,
    )


def starts_with_initial(name):
    return bool(re.match(r"^.\.", name))


def remove_middle_initial(name):
    return re.sub(r"\s+.\s+", " ", name)


def remove_digits(name):
    return "".join(c for c in name if not c.isdigit())


def normalize_spaces(name):
    return " ".join(name.split())


def guess_name_from_email_address(email_address):
    possible_name = re.split(r"[\@\+]", email_address)[0]

    if "." not in possible_name or starts_with_initial(possible_name):
        return ""

    return (
        Take(possible_name)
        .then(str.replace, ".", " ")
        .then(remove_digits)
        .then(remove_middle_initial)
        .then(str.title)
        .then(make_quotes_smart)
        .then(normalize_spaces)
    )


def message_count_label(count, message_type, suffix="verzonden"):
    if suffix:
        return f"{message_count_noun(count, message_type)} {suffix}"
    return message_count_noun(count, message_type)


def message_count_noun(count, message_type):
    singular = count == 1

    if message_type == "sms":
        return "SMS-bericht" if singular else "SMS-berichten"

    if message_type == "international_sms":
        return "internationaal SMS-bericht" if singular else "internationale SMS-berichten"

    if message_type == "email":
        return "e-mail" if singular else "e-mails"

    if message_type == "letter":
        return "brief" if singular else "brieven"

    if message_type == "afmeldverzoek":
        return "afmeldverzoek" if singular else "afmeldverzoeken"

    return "bericht" if singular else "berichten"


def message_count(count, message_type):
    return f"{format_thousands(count)} {message_count_noun(count, message_type)}"


def recipient_count_label(count, template_type):
    singular = count == 1

    if template_type == "sms":
        return "telefoonnummer" if singular else "telefoonnummers"

    if template_type == "international_sms":
        return "internationaal telefoonnummer" if singular else "internationale telefoonnummers"

    if template_type == "email":
        return "e-mailadres" if singular else "e-mailadressen"

    if template_type == "letter":
        return "adres" if singular else "adressen"

    return "ontvanger" if singular else "ontvangers"


def recipient_count(count, template_type):
    return f"{format_thousands(count)} {recipient_count_label(count, template_type)}"


def iteration_count(count):
    if count == 1:
        return "eenmalig"
    if count == 2:
        return "tweemalig"
    return f"{count} maal"


def character_count(count):
    if count == 1:
        return "1 karakter"
    return f"{format_thousands(count)} karakters"


def format_billions(count):
    humanize.i18n.activate("nl_NL")
    return humanize.intword(count)


def format_yes_no(value, yes="Ja", no="Nee", none="Geen"):
    if value is None:
        return none
    return yes if value else no


def format_pluralise(files):
    if len(files) == 1:
        return ""
    return "s"


def format_provider(provider):
    if provider == "firetext":
        return provider.title()

    return provider.upper()


def format_retention_period(weeks):
    if weeks == 1:
        return "1 week na verzenden"
    if weeks < 9:
        return f"{weeks} weken na verzenden"
    delta = naturaltime_without_indefinite_article(timedelta(weeks=weeks)).removesuffix(" geleden")
    return Markup(f"""
        {weeks} weken na verzenden<br>
        <span class='govuk-hint'>(ongeveer {delta})</span>
    """)


def format_invite_status(user_status):
    if user_status == "pending":
        return "(uitgenodigd)"
    if user_status == "cancelled":
        return "(uitnodiging geannuleerd)"


def format_auth_type(auth_type, with_indefinite_article=False):
    indefinite_article, auth_type = {
        "email_auth": ("een", "E-maillink"),
        "sms_auth": ("een", "SMS-code"),
        "webauthn_auth": ("een", "Beveiligingssleutel"),
    }[auth_type]

    if with_indefinite_article:
        return f"{indefinite_article} {auth_type.lower()}"

    return auth_type


def extract_path_from_url(url):
    return urllib.parse.urlunsplit(urllib.parse.urlsplit(url)._replace(scheme="", netloc=""))


def sentence_case(sentence):
    first_word, rest_of_sentence = (sentence + " ").split(" ", 1)
    return f"{first_word.title()} {rest_of_sentence}"[:-1]


def message_finished_processing_notification(processing_started, data_retention_period):
    within_data_retention_message = "Geen berichten om weer te geven"
    outside_data_retention_message = (
        f"Deze berichten zijn verwijderd omdat ze meer dan {data_retention_period} dagen geleden verstuurd zijn"
    )

    return (
        within_data_retention_message
        if is_less_than_days_ago(processing_started, data_retention_period)
        else outside_data_retention_message
    )


def format_phone_number_human_readable(number):
    try:
        phone_number = PhoneNumber(number)
    except InvalidPhoneError:
        # if there was a validation error, we want to shortcut out here, but still display the number on the front end
        return number
    return phone_number.get_human_readable_format()
