import json
import re
import weakref
from collections.abc import Callable
from contextlib import suppress
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from functools import partial
from html import escape
from io import BytesIO
from itertools import chain, repeat
from math import ceil
from numbers import Number
from urllib.parse import urlsplit
from zipfile import BadZipFile

import pytz
from flask import request
from flask_wtf import FlaskForm as Form
from flask_wtf.file import FileAllowed, FileSize
from flask_wtf.file import FileField as FileField_wtf
from markupsafe import Markup
from notifications_utils import SMS_CHAR_COUNT_LIMIT
from notifications_utils.countries_nl import Postage
from notifications_utils.field import Field as UtilsField
from notifications_utils.formatters import strip_all_whitespace
from notifications_utils.greenlet import SoftRequestHandlingTimeout
from notifications_utils.insensitive_dict import InsensitiveDict, InsensitiveSet
from notifications_utils.interruptible_io import InterruptibleIterableList, interruptible_iter
from notifications_utils.recipient_validation.email_address import format_email_address, validate_email_address
from notifications_utils.recipient_validation.errors import InvalidEmailError, InvalidPhoneError
from notifications_utils.recipient_validation.notifynl.phone_number import PhoneNumber as PhoneNumberUtils
from notifications_utils.recipient_validation.notifynl.postal_address import PostalAddress
from notifications_utils.safe_string import make_string_safe_for_email_local_part
from notifications_utils.sanitise_text import SanitiseASCII
from notifications_utils.template import LetterPreviewTemplate, SMSMessageTemplate
from notifications_utils.timezones import local_timezone, utc_string_to_aware_gmt_datetime
from ordered_set import OrderedSet
from werkzeug.utils import cached_property
from wtforms import (
    BooleanField,
    DateField,
    EmailField,
    Field,
    FieldList,
    FileField,
    HiddenField,
    PasswordField,
    SearchField,
    SelectMultipleField,
    StringField,
    TelField,
    TextAreaField,
    ValidationError,
    validators,
)
from wtforms import RadioField as WTFormsRadioField
from wtforms.validators import (
    DataRequired,
    InputRequired,
    NumberRange,
    Optional,
    Regexp,
    StopValidation,
)
from xlrd.biffh import XLRDError
from xlrd.xldate import XLDateError

from app import asset_fingerprinter, current_organisation, current_user, document_download_api_client
from app.constants import (
    SERVICE_JOIN_REQUEST_APPROVED,
    SERVICE_JOIN_REQUEST_REJECTED,
    SIGN_IN_METHOD_TEXT,
    SIGN_IN_METHOD_TEXT_OR_EMAIL,
    LetterLanguageOptions,
)
from app.main.overrides_nl.validators import (
    CanEncode,
    CannotContainURLsOrLinks,
    CharactersNotAllowed,
    CommonlyUsedPassword,
    CsvFileValidator,
    DocumentDownloadFileValidator,
    DoesNotStartWithDoubleZero,
    FileIsVirusFree,
    IsAUKMobileNumberOrShortCode,
    IsNotAGenericSenderID,
    IsNotAPotentiallyMaliciousSenderID,
    IsNotLikeNHSNoReply,
    Length,
    MustContainAlphanumericCharacters,
    NoBracketsInFileName,
    NoCommasInPlaceHolders,
    NoEmbeddedImagesInSVG,
    NoTextInSVG,
    NotifyDataRequired,
    NotifyInputRequired,
    NotifyUrlValidator,
    ValidEmail,
    ValidGovEmail,
    ValidPhoneNumber,
)
from app.models.branding import (
    GOVERNMENT_IDENTITY_SYSTEM_COLOURS,
    get_government_identity_system_crests_or_insignia,
)
from app.models.feedback import PROBLEM_TICKET_TYPE, QUESTION_TICKET_TYPE
from app.models.organisation import Organisation
from app.models.spreadsheet import Spreadsheet
from app.notify_client.document_download_api_client import DocumentDownloadError
from app.overrides_nl.formatters import (
    format_auth_type,
    format_date_human,
    format_thousands,
    get_human_day,
    guess_name_from_email_address,
    message_count_noun,
    sentence_case,
)
from app.utils import branding, unicode_truncate
from app.utils.govuk_frontend_field import (
    GovukFrontendWidgetMixin,
    render_govuk_frontend_macro,
)
from app.utils.image_processing import CorruptImage, ImageProcessor, WrongImageFormat
from app.utils_nl.user_permissions import (
    all_ui_permissions,
    organisation_user_permission_names,
    organisation_user_permission_options,
    permission_options,
)


def get_time_value_and_label(future_time):
    return (
        future_time.replace(tzinfo=None).isoformat(),
        f"{get_human_day(future_time, include_day_of_week=True).title()} om {get_human_time(future_time)}",
    )


def get_human_time(time):
    time = utc_string_to_aware_gmt_datetime(time)
    return {"0:00": "middernacht", "12:00": "middag"}.get(time.strftime("%H:%M"), time.strftime("%H:%M"))


def get_furthest_possible_scheduled_time():
    return (datetime.now(local_timezone) + timedelta(days=7)).replace(hour=0, minute=0, second=0)


def get_next_hours_until(until):
    now = datetime.now(UTC)
    hours = ceil((until - now).total_seconds() / (60 * 60))
    return [
        (now + timedelta(hours=i)).replace(minute=0, second=0, microsecond=0).replace(tzinfo=pytz.utc)
        for i in range(1, hours + 1)
    ]


def get_next_days_until(until):
    now = datetime.now(UTC)
    days = int((until - now).total_seconds() / (60 * 60 * 24))

    return [
        get_human_day((now + timedelta(days=i)).replace(tzinfo=pytz.utc), include_day_of_week=True).title()
        for i in range(days + 1)
    ]


class RadioField(WTFormsRadioField):
    def __init__(self, *args, thing="eem optie", **kwargs):
        super().__init__(*args, **kwargs)
        self.thing = thing
        self.validate_choice = False

    def pre_validate(self, form):
        super().pre_validate(form)
        if not self.choices:
            return
        if self.data not in (key for key, *_ in self.choices):
            raise ValidationError(f"Selecteer {self.thing}")


def make_email_address_field(
    label="E-mailadres",
    *,
    gov_user: bool,
    required=True,
    thing=None,
    param_extensions=None,
):
    validators: list[Callable] = []
    if thing:
        validators.append(
            ValidEmail(message=f"Voer {thing} in het juiste formaat in, zoals naam@voorbeeld.nl"),
        )
    else:
        # FIXME: being deprecated; remove this when all form fields have been transferred across to `thing`.
        validators.append(
            ValidEmail(),
        )

    if gov_user:
        validators.append(ValidGovEmail())

    if required:
        if thing:
            validators.append(NotifyDataRequired(thing=thing))
        else:
            # FIXME: being deprecated; prefer to pass in `thing`.
            validators.append(DataRequired(message="Mag niet leeg zijn"))

    return GovukEmailField(label, validators, param_extensions=param_extensions or {})


class RequiredValidatorsMixin(Field):
    """
    A mixin for use if there are ever required validators you want to always apply, regardless of what a subclass does
    or how the field is invoked.

    Normally if you pass `validators` in a Field.__init__, that list overrides any base class validators entirely.
    This isn't always desirable, for example, we might want to ensure that all our files are virus scanned regardless
    of whether they pass other validators (filesize, is the file openable, etc)

    To set these, use this mixin then specify `required_validators` as a class variable.
    Note that these validators will be run before any other validators passed in through the field constructor.

    This inherits from Field to ensure that it gets invoked before the `Field` constructor
    (which actually takes the validators and saves them)
    """

    required_validators = []

    def __init__(self, *args, validators=None, **kwargs):
        if validators is None:
            validators = []
        # make a copy of `self.required_validators` to ensure it's not shared with other instances of this field
        super().__init__(*args, validators=(self.required_validators[:] + validators), **kwargs)


class GovukTextInputFieldMixin(GovukFrontendWidgetMixin):
    input_type = "text"
    govuk_frontend_component_name = "text-input"

    def prepare_params(self, **kwargs):
        value = kwargs["value"] if "value" in kwargs else self._value()
        value = str(value) if isinstance(value, Number) else value

        error_message_format = "html" if kwargs.get("error_message_with_html") else "text"

        # convert to parameters that govuk understands
        params = {
            "classes": "govuk-!-width-two-thirds",
            "errorMessage": self.get_error_message(error_message_format),
            "id": self.id,
            "label": {"text": self.label.text},
            "name": self.name,
            "value": value if value else None,
            "type": self.input_type,
        }

        return params


class PhoneNumber(GovukTextInputFieldMixin, TelField):
    input_type = "tel"


def valid_phone_number(
    label="Mobiel telefoonnummer",
    international=False,
    sms_to_uk_landline=False,
    block_ofcom_protected_blocks=False,
    param_extensions=None,
):
    if not (sms_to_uk_landline or international or block_ofcom_protected_blocks):
        return PhoneNumber(
            label,
            validators=[
                DataRequired(message="Mag niet leeg zijn"),
                ValidPhoneNumber(allow_international_sms=international),
            ],
            param_extensions=param_extensions or {},
        )
    else:
        return PhoneNumber(
            label,
            validators=[
                NotifyDataRequired(thing="een mobiel telefoonnummer"),
                ValidPhoneNumber(
                    allow_sms_to_uk_landlines=sms_to_uk_landline,
                    allow_international_sms=international,
                    block_ofcom_protected_blocks=block_ofcom_protected_blocks,
                ),
            ],
            param_extensions=param_extensions or {},
        )


def make_password_field(label="Wachtwoord", thing="een wachtwoord", validate_length=True):
    validators = [
        NotifyDataRequired(thing=thing),
        CommonlyUsedPassword(message="Kies een wachtwoord dat moeilijker te raden is"),
    ]

    if validate_length:
        validators.insert(1, Length(min=8, max=255, thing=thing))

    return GovukPasswordField(
        label,
        validators=validators,
    )


class GovukTextInputField(GovukTextInputFieldMixin, StringField):
    pass


class GovukPasswordField(GovukTextInputFieldMixin, PasswordField):
    input_type = "password"


class GovukEmailField(GovukTextInputFieldMixin, EmailField):
    input_type = "email"
    param_extensions = {"spellcheck": False}  # email addresses don't need to be spellchecked


class GovukSearchField(GovukTextInputFieldMixin, SearchField):
    input_type = "search"
    param_extensions = {"classes": "govuk-!-width-full"}


class GovukTextareaField(GovukFrontendWidgetMixin, TextAreaField):
    govuk_frontend_component_name = "textarea"

    def prepare_params(self, **kwargs):
        params = {
            "name": self.name,
            "id": self.id,
            "rows": 8,
            "label": {"text": self.label.text, "classes": None, "isPageHeading": False},
            "hint": None,
            "errorMessage": self.get_error_message(),
            "value": self._value(),
        }

        return params


class NotifyDateField(DateField):
    """A thin wrapper around WTForm's DateField providing our own error message."""

    def __init__(self, label=None, validators=None, format="%Y-%m-%d", thing="een datum", **kwargs):
        super().__init__(label, validators, format, **kwargs)
        self.thing = thing

    def process_formdata(self, valuelist):
        try:
            super().process_formdata(valuelist)
        except ValueError as e:
            raise ValueError(f"Voer {self.thing} in het juiste formaat in") from e


class GovukDateField(GovukTextInputFieldMixin, NotifyDateField):
    pass


class SMSCode(GovukTextInputField):
    # the design system recommends against ever using `type="number"`. "tel" makes mobile browsers
    # show a phone keypad input rather than a full qwerty keyboard.
    input_type = "tel"
    param_extensions = {
        "attributes": {
            "pattern": "[0-9]*",
            "data-notify-module": "autofocus",
        },
        "classes": "govuk-input govuk-input--width-5 govuk-input--extra-letter-spacing",
    }
    validators = [
        NotifyDataRequired(thing="uw sms-code"),
        Regexp(regex=r"^\d+$", message="Alleen cijfers"),
        Length(min=5, max=5, thing="beveiligingscode", unit="cijfers"),
    ]

    def process_formdata(self, valuelist):
        if valuelist:
            self.data = InsensitiveDict.make_key(valuelist[0])


class GovukIntegerField(GovukTextInputField):
    #  Actual value is 2,147,483,647 but this is a scary looking arbitrary number
    POSTGRES_MAX_INT = 2_000_000_000

    def __init__(self, label=None, *, things, **kwargs):
        self.things = things
        super().__init__(label, **kwargs)

    def process_formdata(self, valuelist):
        if valuelist:
            value = valuelist[0].replace(",", "").replace(" ", "")

            for type_ in (int, float):
                with suppress(ValueError):
                    value = type_(value)
                    break

            if value == "":
                value = 0

            return super().process_formdata([value])

        return super().process_formdata(valuelist)

    def pre_validate(self, form):
        if self.data:
            if not isinstance(self.data, int):
                raise StopValidation(f"Voer {self.things} in getallen in")

            if self.data > self.POSTGRES_MAX_INT:
                raise ValidationError(
                    f"{sentence_case(self.things)} moet "
                    f"{format_thousands(self.POSTGRES_MAX_INT)} of minder getallen zijn"
                )

        return super().pre_validate(form)

    def __call__(self, **kwargs):
        if not hasattr(self, "get_form"):
            # If the field is unbound – not yet attached to a Form instance – then
            # it won’t have a submitted value yet so we can return early
            return super().__call__(**kwargs)

        if self.get_form().is_submitted() and self.get_form().errors:
            return super().__call__(value=(self.raw_data or [None])[0], **kwargs)

        try:
            value = int(self.data)
            value = format_thousands(value)
        except (ValueError, TypeError):
            value = self.data if self.data is not None else ""

        return super().__call__(value=value, **kwargs)


class HexColourCodeField(GovukTextInputField, RequiredValidatorsMixin):
    required_validators = [
        Regexp(regex="^$|^#?(?:[0-9a-fA-F]{3}){1,2}$", message="Vul in het juiste format een hex-waarde in"),
    ]
    param_extensions = {
        "prefix": {
            "text": "#",
        },
        "classes": "govuk-input--width-6",
        "attributes": {"data-notify-module": "colour-preview"},
    }

    def _value(self):
        return self.data[1:] if self.data and self.data.startswith("#") else self.data

    def post_validate(self, form, validation_stopped):
        if not self.errors:
            if self.data and not self.data.startswith("#"):
                self.data = "#" + self.data


class FieldWithNoneOption:
    # This is a special value that is specific to our forms. This is
    # more expicit than casting `None` to a string `'None'` which can
    # have unexpected edge cases
    NONE_OPTION_VALUE = "__NONE__"

    # When receiving Python data, eg when instantiating the form object
    # we want to convert that data to our special value, so that it gets
    # recognised as being one of the valid choices
    def process_data(self, value):
        self.data = self.NONE_OPTION_VALUE if value is None else value

    # After validation we want to convert it back to a Python `None` for
    # use elsewhere, eg posting to the API
    def post_validate(self, form, validation_stopped):
        if self.data == self.NONE_OPTION_VALUE and not validation_stopped:
            self.data = None


class RadioFieldWithNoneOption(FieldWithNoneOption, RadioField):
    pass


class NestedFieldMixin:
    CHILD_MAP_ITERATION_INTERRUPTIBLE_EVERY = 128

    @cached_property
    def children(self):
        # beginning iteration through a Field is surprisingly expensive - cache the list of options
        options = tuple(self)

        # start map with root option as a single child entry
        child_map = {None: [option for option in options if option.data == self.NONE_OPTION_VALUE]}

        # add entries for all other children
        for option in interruptible_iter(
            options,
            self.CHILD_MAP_ITERATION_INTERRUPTIBLE_EVERY,
            label="child map iteration",
        ):
            # assign all options with a NONE_OPTION_VALUE (not always None) to the None key
            if option.data == self.NONE_OPTION_VALUE:
                child_ids = [folder["id"] for folder in self.all_template_folders if folder["parent_id"] is None]
                key = self.NONE_OPTION_VALUE
            else:
                child_ids = [folder["id"] for folder in self.all_template_folders if folder["parent_id"] == option.data]
                key = option.data

            child_map[key] = [option for option in options if option.data in child_ids]

        return child_map

    def get_items_from_options(self, field):
        items = []

        for option in self.children[None]:
            item = self.get_item_from_option(option)
            if option.data in self.children:
                item["children"] = self.render_children(field.name, option.label.text, self.children[option.data])
            items.append(item)

        return items

    def render_children(self, name, label, options):
        params = {
            "name": name,
            "fieldset": {"legend": {"text": label, "classes": "govuk-visually-hidden"}},
            "formGroup": {"classes": "govuk-form-group--nested"},
            "asList": True,
            "items": [],
        }
        for option in options:
            item = self.get_item_from_option(option)

            if len(self.children[option.data]):
                item["children"] = self.render_children(name, option.label.text, self.children[option.data])

            params["items"].append(item)

        return render_govuk_frontend_macro(self.govuk_frontend_component_name, params=params)


class NestedCheckboxesField(SelectMultipleField, NestedFieldMixin):
    NONE_OPTION_VALUE = None


class HiddenFieldWithNoneOption(FieldWithNoneOption, HiddenField):
    pass


class OrderableFieldsForm(Form):
    """Can be used to force fields to be iterated in a specific order.

    WTForms will iterate over fields on a form in the order that they are instantiated at runtime (this is generally
    top-down as you read through the file). This order is sometimes different from the order that fields are displayed
    on the page. With simple forms this is easy - we can just reorder the fields in the class declaration. However,
    we have a number of forms that have inheritance chains, which makes reordering more difficult.

    Where we are using forms with inheritance and display fields in a different order than they're created for the form,
    we can use `custom_field_order` to rejig the fields. In particular this may be important to get error messages
    displaying in error summaries to match the order of forms visually on the page.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        if hasattr(self, "custom_field_order"):
            from flask import current_app

            custom_field_order = self.custom_field_order
            if current_app.config["WTF_CSRF_ENABLED"]:
                custom_field_order = ("csrf_token",) + custom_field_order

            unlisted_fields = set(self._fields).symmetric_difference(set(custom_field_order))
            if unlisted_fields:
                raise RuntimeError(
                    "Bij het instellen van `OrderableFieldsForm.custom_field_order`, "
                    "moeten alle velden ingevuld worden. "
                    f"De volgende velden ontbreken: {unlisted_fields}."
                )

            self._fields = {fieldname: self._fields[fieldname] for fieldname in custom_field_order}


class StripWhitespaceForm(OrderableFieldsForm):
    class Meta:
        def bind_field(self, form, unbound_field, options):
            # FieldList simply doesn't support filters.
            # @see: https://github.com/wtforms/wtforms/issues/148
            no_filter_fields = (FieldList, PasswordField, GovukPasswordField)
            filters = [strip_all_whitespace] if not issubclass(unbound_field.field_class, no_filter_fields) else []
            filters += unbound_field.kwargs.get("filters", [])
            bound = unbound_field.bind(form=form, filters=filters, **options)
            bound.get_form = weakref.ref(form)  # GC won't collect the form if we don't use a weakref
            return bound

        def render_field(self, field, render_kw):
            render_kw.setdefault("required", False)
            return super().render_field(field, render_kw)


class StripWhitespaceStringField(GovukTextInputField):
    def __init__(self, label=None, **kwargs):
        kwargs["filters"] = tuple(
            chain(
                kwargs.get("filters", ()),
                (strip_all_whitespace,),
            )
        )
        super(GovukTextInputField, self).__init__(label, **kwargs)


class PostalAddressField(GovukTextareaField):
    def process_formdata(self, valuelist):
        if valuelist:
            self.data = PostalAddress(valuelist[0]).normalised


class VirusScannedFileField(FileField_wtf, RequiredValidatorsMixin):
    required_validators = [
        FileIsVirusFree(),
    ]


class LoginForm(StripWhitespaceForm):
    email_address = make_email_address_field(gov_user=False, thing="uw e-mailadres")
    password = GovukPasswordField("Wachtwoord", validators=[NotifyDataRequired(thing="uw wachtwoord")])


class RegisterUserForm(StripWhitespaceForm):
    name = GovukTextInputField(
        "Uw naam (voluit)",
        validators=[
            NotifyDataRequired(thing="uw naam (voluit)"),
            CannotContainURLsOrLinks(thing="uw naam (voluit)"),
        ],
    )
    email_address = make_email_address_field(gov_user=True, thing="uw e-mailadres")
    mobile_number = valid_phone_number(international=True)
    password = make_password_field(thing="uw wachtwoord")
    # always register as sms type
    auth_type = HiddenField("auth_type", default="sms_auth")


class RegisterUserFromInviteForm(RegisterUserForm):
    custom_field_order = (
        "name",
        "mobile_number",
        "password",
        "service",
        "email_address",
        "auth_type",
    )

    def __init__(self, invited_user):
        super().__init__(
            service=invited_user.service,
            email_address=invited_user.email_address,
            auth_type=invited_user.auth_type,
            name=guess_name_from_email_address(invited_user.email_address),
        )

    mobile_number = PhoneNumber("Mobiel telefoonnummer", validators=[ValidPhoneNumber(allow_international_sms=True)])
    service = HiddenField("service")
    email_address = HiddenField("email_address")
    auth_type = HiddenField("auth_type", validators=[DataRequired()])

    def validate_mobile_number(self, field):
        if self.auth_type.data == "sms_auth" and not field.data:
            raise ValidationError("Voer uw mobiele telefoonnummer in")


class RegisterUserFromOrgInviteForm(StripWhitespaceForm):
    def __init__(self, invited_org_user):
        super().__init__(
            organisation=invited_org_user.organisation,
            email_address=invited_org_user.email_address,
        )

    name = GovukTextInputField("Uw naam (volledig)", validators=[NotifyDataRequired(thing="uw naam")])

    mobile_number = PhoneNumber(
        "Mobiel telefoonnummer",
        validators=[
            NotifyDataRequired(thing="uw mobiele telefoonnummer"),
            ValidPhoneNumber(allow_international_sms=True),
        ],
    )
    password = make_password_field(thing="uw wachtwoord")
    organisation = HiddenField("organisation")
    email_address = HiddenField("email_address")
    auth_type = HiddenField("auth_type", validators=[DataRequired()])


class GovukCheckboxField(GovukFrontendWidgetMixin, BooleanField):
    govuk_frontend_component_name = "checkbox"

    def prepare_params(self, **kwargs):
        params = {
            "name": self.name,
            "errorMessage": self.get_error_message(),
            "items": [
                {
                    "name": self.name,
                    "id": self.id,
                    "text": self.label.text,
                    "value": self._value(),
                    "checked": self.data,
                }
            ],
        }
        return params


# based on work done by @richardjpope: https://github.com/richardjpope/recourse/blob/master/recourse/forms.py#L6
class GovukCheckboxesField(GovukFrontendWidgetMixin, SelectMultipleField):
    govuk_frontend_component_name = "checkbox"
    render_as_list = False

    def get_item_from_option(self, option):
        return {
            "name": option.name,
            "id": option.id,
            "text": option.label.text,
            "value": option._value(),
            "checked": option.checked,
        }

    def get_items_from_options(self, field):
        return [self.get_item_from_option(option) for option in field]

    @property
    def error_summary_id(self):
        items = self.get_items_from_options(self)
        if len(items) > 0:
            return items[0]["id"]

        return self.id

    def prepare_params(self, **kwargs):
        # returns either a list or a hierarchy of lists
        # depending on how get_items_from_options is implemented
        items = self.get_items_from_options(self)

        params = {
            "name": self.name,
            "fieldset": {
                "attributes": {"id": self.name},
                "legend": {"text": self.label.text, "classes": "govuk-fieldset__legend--s"},
            },
            "asList": self.render_as_list,
            "errorMessage": self.get_error_message(),
            "items": items,
        }

        return params


class InterruptibleItemsFieldMixin:
    def __init__(self, *args, items_iteration_interruptible_every=32, **kwargs):
        self.items_iteration_interruptible_every = items_iteration_interruptible_every
        super().__init__(*args, **kwargs)

    def get_items_from_options(self, field):
        r = InterruptibleIterableList(super().get_items_from_options(field))
        r.INTERRUPTIBLE_ITERABLE_INTERRUPTIBLE_EVERY = self.items_iteration_interruptible_every
        r.INTERRUPTIBLE_ITERABLE_LABEL_OVERRIDE = self.__class__.__name__
        # the returned InterruptibleIterableList *usually* survives an encounter with
        # merge_jsonlike, but arbitrary processing steps are liable to replace it with
        # a regular list or other Sequence, defeating its purpose
        return r


class InterruptibleItemsGovukCheckboxesField(InterruptibleItemsFieldMixin, GovukCheckboxesField):
    pass


# Wraps checkboxes rendering in HTML needed by the collapsible JS
class GovukCollapsibleCheckboxesField(GovukCheckboxesField):
    param_extensions = {"hint": {"html": '<div class="selection-summary" role="region" aria-live="polite"></div>'}}

    def __init__(self, *args, field_label="", **kwargs):
        self.field_label = field_label
        super().__init__(*args, **kwargs)

    def widget(self, *args, **kwargs):
        checkboxes_string = super().widget(*args, **kwargs)

        # wrap the checkboxes HTML in the HTML needed by the collapsible JS
        result = Markup(
            f'<div class="selection-wrapper"'
            f'     data-notify-module="collapsible-checkboxes"'
            f'     data-field-label="{self.field_label}">'
            f"  {checkboxes_string}"
            f"</div>"
        )

        return result


# GovukCollapsibleCheckboxesField adds an ARIA live-region to the hint and wraps the render in HTML needed by the
# collapsible JS
# NestedFieldMixin puts the items into a tree hierarchy, pre-rendering the sub-trees of the top-level items
class GovukCollapsibleNestedCheckboxesField(NestedFieldMixin, GovukCollapsibleCheckboxesField):
    NONE_OPTION_VALUE = None
    render_as_list = True


class GovukRadiosField(GovukFrontendWidgetMixin, RadioField):
    govuk_frontend_component_name = "radios"

    class Divider(str):
        """
        Behaves like a normal string but can be used instead of a `(value, label)`
        pair as one of the items in `GovukRadiosField.choices`, for example:

            numbers = GovukRadiosField(choices=(
                (1, "One"),
                (2, "Two"),
                GovukRadiosField.Divider("or")
                (3, "Three"),
            ))

        When rendered it won’t appear as a choice the user can click, but instead
        as text in between the choices, as per:
        https://design-system.service.gov.uk/components/radios/#radio-items-with-a-text-divider
        """

        def __iter__(self):
            # This is what WTForms will use as the value of the choice. We will
            # throw this away, but needs to be unique, unguessable and impossible
            # to confuse with a real choice
            yield object()
            # This is what WTForms will use as the label, which we can later
            # use to see if the choice is actually a divider
            yield self

    def get_item_from_option(self, option):
        if isinstance(option.label.text, self.Divider):
            return {
                "divider": option.label.text,
            }
        return {
            "name": option.name,
            "id": option.id,
            "text": option.label.text,
            "value": option._value(),
            "checked": option.checked,
        }

    def get_items_from_options(self, field):
        return [self.get_item_from_option(option) for option in field]

    @property
    def error_summary_id(self):
        items = self.get_items_from_options(self)
        if len(items) > 0:
            return items[0]["id"]

        return self.id

    def prepare_params(self, **kwargs):
        # returns either a list or a hierarchy of lists
        # depending on how get_items_from_options is implemented
        items = self.get_items_from_options(self)

        return {
            "name": self.name,
            "fieldset": {
                "attributes": {"id": self.name},
                "legend": {
                    "text": self.label.text,
                    "classes": "govuk-fieldset__legend--s, govuk-!-font-weight-regular",
                },
            },
            "errorMessage": self.get_error_message(),
            "items": items,
        }


class OnOffField(GovukRadiosField):
    def __init__(self, label, choices=None, choices_for_error_message=None, *args, **kwargs):
        choices = choices or [
            (True, "Aan"),
            (False, "Uit"),
        ]
        super().__init__(
            label,
            *args,
            choices=choices,
            thing=choices_for_error_message or f"{choices[0][1].lower()} or {choices[1][1].lower()}",
            **kwargs,
        )

    def process_formdata(self, valuelist):
        if valuelist:
            value = valuelist[0]
            self.data = (value == "True") if value in ["True", "False"] else value

    def iter_choices(self):
        for value, label in self.choices:
            # This overrides WTForms default behaviour which is to check
            # > self.coerce(value) == self.data
            # where self.coerce returns a string for a boolean input
            yield (value, label, (self.data in {value, self.coerce(value)}), {})


class OrganisationTypeField(GovukRadiosField):
    def __init__(self, *args, include_only=None, validators=None, **kwargs):
        super().__init__(
            *args,
            choices=[
                (value, label)
                for value, label in Organisation.TYPE_LABELS.items()
                if not include_only or value in include_only
            ],
            thing="een type organisatie",
            validators=validators or [],
            **kwargs,
        )


class GeoJSONBoundaryField(GovukTextareaField):
    def process_formdata(self, valuelist):
        if valuelist and valuelist[0].strip():
            try:
                self.data = json.loads(valuelist[0])
            except ValueError:
                # kept as the raw string so validate_area_boundary can report
                # a friendly error instead of a 500 from a failed json.loads
                self.data = valuelist[0]
        else:
            self.data = None


class GovukRadiosFieldWithNoneOption(FieldWithNoneOption, GovukRadiosField):
    pass


class GovukNestedRadiosField(NestedFieldMixin, GovukRadiosFieldWithNoneOption):
    govuk_frontend_component_name = "nested-radios"
    param_extensions = {"formGroup": {"classes": "govuk-form-group--nested-radio"}}

    def render_children(self, name, label, options):
        params = {
            "name": name,
            "fieldset": {"legend": {"text": label, "classes": "govuk-visually-hidden "}},
            "items": [],
        }
        for option in options:
            item = self.get_item_from_option(option)
            item.update(
                {
                    "hint": {"text": self.option_hints.get(option.data, "")},
                }
            )
            if len(self.children[option.data]):
                item["children"] = self.render_children(name, option.label.text, self.children[option.data])

            params["items"].append(item)

        return render_govuk_frontend_macro(self.govuk_frontend_component_name, params=params)


class InterruptibleChildRenderingNestedFieldMixin:
    def __init__(self, *args, child_rendering_interruptible_every=32, **kwargs):
        self.child_rendering_interruptible_dummy_iterator = interruptible_iter(
            repeat(None),
            child_rendering_interruptible_every,
            label=self.__class__.__name__,
        )
        super().__init__(*args, **kwargs)

    def render_children(self, *args, **kwargs):
        next(self.child_rendering_interruptible_dummy_iterator)
        return super().render_children(*args, **kwargs)


class InterruptibleChildRenderingGovukNestedRadiosField(
    InterruptibleChildRenderingNestedFieldMixin, GovukNestedRadiosField
):
    pass


class GovukRadiosWithImagesField(GovukRadiosField):
    govuk_frontend_component_name = "radios-with-images"

    param_extensions = {
        "classes": "govuk-radios--inline",
        "fieldset": {"legend": {"classes": "govuk-fieldset__legend--l", "isPageHeading": True}},
    }

    def __init__(self, label="", *, image_data, disabled_values=(), **kwargs):
        super(GovukRadiosField, self).__init__(label, **kwargs)

        self.image_data = image_data
        self.disabled_values = set(disabled_values)

    def get_item_from_option(self, option):
        # deepcopy to avoid mutating the same `dict` multiple times
        image_data = deepcopy(self.image_data[option.data])
        image_data["url"] = asset_fingerprinter.get_url(image_data["path"])
        return {
            "name": option.name,
            "id": option.id,
            "text": option.label.text,
            "value": str(option.data),  # to protect against non-string types like uuids
            "checked": option.checked,
            "image": image_data,
            "disabled": option.data in self.disabled_values,
        }


class GovukRadiosFieldWithRequiredMessage(GovukRadiosField):
    def __init__(self, *args, required_message="Geen geldige keuze", **kwargs):
        self.required_message = required_message
        super().__init__(*args, **kwargs)

    def pre_validate(self, form):
        try:
            return super().pre_validate(form)
        except ValueError as e:
            raise ValidationError(self.required_message) from e


class ListEntryFieldList(FieldList):
    def __init__(self, *args, thing, **kwargs):
        super().__init__(*args, **kwargs)
        self.thing = thing


# guard against data entries that aren't a known permission
def filter_by_permissions(valuelist, permissions):
    if valuelist is None:
        return None
    else:
        return [entry for entry in valuelist if any(entry in option for option in permissions)]


class AuthTypeForm(StripWhitespaceForm):
    auth_type = GovukRadiosField(
        "Inlogmethode",
        choices=[
            ("sms_auth", format_auth_type("sms_auth")),
            ("email_auth", format_auth_type("email_auth")),
        ],
    )


class PermissionsForm(StripWhitespaceForm):
    def __init__(self, all_template_folders=None, disable_sms_auth=False, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.folder_permissions.choices = []
        self.disable_sms_auth = disable_sms_auth
        if all_template_folders is not None:
            self.folder_permissions.all_template_folders = all_template_folders
            self.folder_permissions.choices = [
                (item["id"], item["name"]) for item in ([{"name": "Templates", "id": None}] + all_template_folders)
            ]

        # In a scenario where there is no mobile number for the user
        # the option to select sms_auth is disabled
        if self.disable_sms_auth:
            self.login_authentication.param_extensions = {
                "items": [
                    {
                        "hint": {
                            "text": "Niet beschikbaar omdat dit teamlid geen "
                            "telefoonnummer aan zijn account heeft toegevoegd"
                        },
                        "disabled": True,
                    },
                    {"checked": True},
                ]
            }

    folder_permissions = GovukCollapsibleNestedCheckboxesField("Mappen die dit teamlid kan zien", field_label="folder")

    login_authentication = GovukRadiosField(
        "Inlogmethode",
        choices=[
            ("sms_auth", "SMS-code"),
            ("email_auth", "E-maillink"),
        ],
        thing="een inlogmethode",
        param_extensions={"fieldset": {"legend": {"classes": "govuk-fieldset__legend--s"}}},
    )

    permissions_field = GovukCheckboxesField(
        "Rechten",
        filters=[partial(filter_by_permissions, permissions=permission_options)],
        choices=list(permission_options),
        param_extensions={"hint": {"text": "Alle teamleden kunnen verzonden berichten zien."}},
    )

    @property
    def permissions(self):
        return set(self.permissions_field.data or ())

    @classmethod
    def from_user_and_service(cls, user, service):
        if user.platform_admin:
            all_template_folders = None
            folder_permissions = None
        else:
            all_template_folders = service.all_template_folders
            folder_permissions = [
                folder["id"]
                for folder in all_template_folders
                if user.has_template_folder_permission(folder, service=service)
            ]

        form = cls(
            folder_permissions=folder_permissions,
            all_template_folders=all_template_folders,
            permissions_field=user.permissions_for_service(service.id) & all_ui_permissions,
            login_authentication=user.auth_type,
            disable_sms_auth=False if user.mobile_number else True,
        )

        # If a user logs in with a security key, we generally don't want a service admin to be able to change this.
        # As well as enforcing this in the backend, we need to delete the auth radios to prevent validation errors.
        if user.webauthn_auth:
            del form.login_authentication
        return form


class JoinServiceRequestApproveForm(StripWhitespaceForm):
    join_service_approve_request = GovukRadiosField(
        "",
        choices=[
            (SERVICE_JOIN_REQUEST_APPROVED, "Ja"),
            (SERVICE_JOIN_REQUEST_REJECTED, "Nee"),
        ],
        thing="een optie",
        param_extensions={"fieldset": {"legend": {"classes": ""}}},
        default=SERVICE_JOIN_REQUEST_APPROVED,
    )


class OrganisationUserPermissionsForm(StripWhitespaceForm):
    permissions_field = GovukCheckboxesField(
        "Rechten",
        filters=[partial(filter_by_permissions, permissions=organisation_user_permission_options)],
        choices=[(value, f"Dit teamlid kan {label.lower()}") for value, label in organisation_user_permission_options],
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._restrict_permission_choices()

    def _restrict_permission_choices(self):
        # Remove any permissions that an org doesn't have access to
        self.permissions_field.choices = [
            (value, label)
            for value, label in self.permissions_field.choices
            if current_organisation.can_use_org_user_permission(value)
        ]

    @property
    def permissions(self):
        return set(self.permissions_field.data or ())

    @classmethod
    def from_user_and_organisation(cls, user, organisation, **kwargs):
        form = cls(
            permissions_field=user.permissions_for_organisation(organisation.id) & organisation_user_permission_names,
            **kwargs,
        )
        return form


class BaseInviteUserForm:
    email_address = make_email_address_field(gov_user=False, thing="een e-mailadres")

    def __init__(self, inviter_email_address, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.inviter_email_address = inviter_email_address

    def validate_email_address(self, field):
        if current_user.platform_admin:
            return
        if field.data.lower() == self.inviter_email_address.lower():
            raise ValidationError("Vul een e-mailadres in dat niet van dat van uzelf is")


class InviteUserForm(BaseInviteUserForm, PermissionsForm):
    custom_field_order: tuple = (
        "email_address",
        "permissions_field",
        "folder_permissions",
        "login_authentication",
    )


class InviteOrgUserForm(BaseInviteUserForm, OrganisationUserPermissionsForm):
    pass


class TwoFactorForm(StripWhitespaceForm):
    def __init__(self, validate_code_func, *args, **kwargs):
        """
        Keyword arguments:
        validate_code_func -- Validates the code with the API.
        """
        self.validate_code_func = validate_code_func
        super().__init__(*args, **kwargs)

    sms_code = SMSCode("SMS bericht code")

    def validate_sms_code(self, field):
        if field.errors:
            return

        is_valid, reason = self.validate_code_func(field.data)

        if not is_valid:
            raise ValidationError(reason)


class TextNotReceivedForm(StripWhitespaceForm):
    mobile_number = valid_phone_number(international=True)


class RenameServiceForm(StripWhitespaceForm):
    name = GovukTextInputField(
        "Dienstnaam",
        validators=[
            NotifyDataRequired(thing="een dienstnaam"),
            MustContainAlphanumericCharacters(thing="dienstnaam"),
        ],
    )

    def validate_name(self, field):
        """
        Validate that the email from name ("Service Name" <service.name@notifications.service.gov.uk)
        is under 320 characters (if it's over, SES will reject the email and we'll end up with technical errors)
        """
        normalised_service_name = make_string_safe_for_email_local_part(field.data)
        try:
            # TODO: should probs store this value in config["NOTIFY_EMAIL_DOMAIN"] or similar
            email = validate_email_address(f"{normalised_service_name}@notifynl.nl")
        except InvalidEmailError as e:
            raise ValidationError("Dienstnaam mag geen niet-latijns alfabet karakters bevatten") from e

        if len(f'"{field.data}" <{email}>') > 320:
            # This is a little white lie - the service name _can_ be longer, provided the normalised name is short so
            # that the whole email is under 320 characters. 143 is chosen because a 143 char name + 143 char normalised
            # name + 34 characters of email domain, quotes, angle brackets etc = 320 characters total.
            raise ValidationError("Dienstnaam mag niet langer zijn dan 143 karakters")


class RenameOrganisationForm(StripWhitespaceForm):
    name = GovukTextInputField(
        "Organisatienaam",
        validators=[
            NotifyDataRequired(thing="uw organisatienaam"),
            MustContainAlphanumericCharacters(thing="organisatienaam"),
            Length(max=255, thing="organisatienaam"),
        ],
    )


class OrganisationOrganisationTypeForm(StripWhitespaceForm):
    # [NOTIFYNL] Only the NL organisation types; upstream's NHS, GP, emergency service and school types are UK-only.
    organisation_type = OrganisationTypeField(
        "Wat voor een type organisatie is dit?",
        include_only={Organisation.TYPE_CENTRAL, Organisation.TYPE_LOCAL, Organisation.TYPE_OTHER},
    )


class OrganisationAreaBoundaryForm(StripWhitespaceForm):
    area_boundary = GeoJSONBoundaryField("Gebiedsgrens (GeoJSON)")

    def validate_area_boundary(self, field):
        if field.data is None:
            return

        if not isinstance(field.data, dict):
            raise ValidationError("Vul geldige GeoJSON in")

        if field.data.get("type") not in ("Polygon", "MultiPolygon"):
            raise ValidationError("De geometrie moet van het type Polygon of MultiPolygon zijn")

        if not isinstance(field.data.get("coordinates"), list):
            raise ValidationError("De geometrie moet coördinaten bevatten")


class OrganisationCrownStatusForm(StripWhitespaceForm):
    crown_status = GovukRadiosField(
        "Is deze organisatie deel van de rijksoverheid?",
        choices=[
            ("crown", "Ja"),
            ("non-crown", "Nee"),
            ("unknown", "Weet ik niet zeker"),
        ],
        thing="ja als de organisatie deel uitmaakt van de Nederlandse Rijksoverheid",
    )


class OrganisationAgreementSignedForm(StripWhitespaceForm):
    agreement_signed = GovukRadiosField(
        "Heeft deze organisatie de overeenkomst ondertekend?",
        choices=[
            ("yes", "Ja"),
            ("no", "Nee"),
            ("unknown", "Nee (maar is een ander dienstspecifiek document ondertekend)"),
        ],
        thing="of deze organisatie de overeenkomst heeft ondertekend",
        param_extensions={
            "items": [
                {
                    "hint": {
                        "text": "Gebruikers krijgen te horen dat hun organisatie de overeenkomst al heeft ondertekend"
                    }
                },
                {
                    "hint": {
                        "text": "Gebruikers worden gevraagd de overeenkomst te ondertekenen voordat ze live kunnen gaan"
                    }
                },
                {"hint": {"text": "Gebruikers worden niet gevraagd de overeenkomst te ondertekenen"}},
            ]
        },
    )


class FieldInListEntry:
    def pre_validate(self, form):
        self.error_summary_messages = []
        super().pre_validate(form)


class StripWhitespaceStringFieldInListEntry(FieldInListEntry, StripWhitespaceStringField):
    pass


class AdminOrganisationDomainsForm(StripWhitespaceForm):
    def populate(self, domains_list):
        for index, value in enumerate(domains_list):
            self.domains[index].data = value

    domains = ListEntryFieldList(
        StripWhitespaceStringFieldInListEntry(
            "",
            validators=[
                CharactersNotAllowed("@"),
                # [NOTIFYNL] Upstream blocks the nhs.uk and nhs.net domains here with StringsNotAllowed.
                # TODO: decide whether NL needs a configurable domain blocklist instead.
                Optional(),
            ],
            default="",
        ),
        min_entries=30,
        max_entries=30,
        label="Domeinnamen",
        thing="domeinnaam",
    )


class CreateServiceForm(StripWhitespaceForm):
    name = GovukTextInputField(
        "Dienstnaam",
        validators=[
            DataRequired(message="Vul een dienstnaam in"),
            MustContainAlphanumericCharacters(),
            Length(max=255, thing="dienstnaam"),
        ],
    )
    organisation_type = OrganisationTypeField(
        "Wie is er verantwoordelijk voor deze dienst?",
        include_only={Organisation.TYPE_CENTRAL, Organisation.TYPE_LOCAL, Organisation.TYPE_OTHER},
    )


class AdminNewOrganisationForm(
    RenameOrganisationForm,
    OrganisationOrganisationTypeForm,
    OrganisationCrownStatusForm,
):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Don’t offer the ‘not sure’ choice
        self.crown_status.choices = self.crown_status.choices[:-1]

    name = GovukTextInputField(
        "Organisatienaam",
        validators=[
            NotifyDataRequired(thing="een organisatienaam"),
            MustContainAlphanumericCharacters(thing="organisatienaam"),
            Length(max=255, thing="organisatienaam"),
        ],
    )


class AdminServiceSMSAllowanceForm(StripWhitespaceForm):
    free_sms_allowance = GovukIntegerField(
        "Aantal SMS-tekstfragmenten per jaar",
        things="het aantal SMS-tekstfragmenten",
        validators=[
            NotifyInputRequired(thing="een aantal SMS-berichten"),
            NumberRange(min=0, message="Het aantal moet groter dan of gelijk zijn aan 0"),
        ],
    )


class AdminServiceMessageLimitForm(StripWhitespaceForm):
    message_limit = GovukIntegerField("", things="het aantal berichten", validators=[])

    def __init__(self, notification_type, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.message_limit.label.text = f"Dagelijkse limiet voor {message_count_noun(1, notification_type)}"
        self.message_limit.things = f"het aantal {message_count_noun(999, notification_type)}"
        hint_text = f"Het aantal {message_count_noun(999, notification_type)} dat de dienst dagelijks mag versturen"
        if notification_type != "international_sms":
            self.message_limit.param_extensions = {"hint": {"text": hint_text}}

        self.message_limit.validators = [
            NotifyInputRequired(thing=f"het aantal {message_count_noun(2, notification_type)}"),
            NumberRange(min=0, message="Het aantal moet groter dan of gelijk zijn aan 0"),
        ]


class AdminServiceRateLimitForm(StripWhitespaceForm):
    rate_limit = GovukIntegerField(
        "Het aantal berichten dat de dienst tegelijk kan versturen binnen 1 minuut",
        things="het aantal berichten",
        validators=[
            NotifyDataRequired(thing="het aantal berichten"),
            NumberRange(min=0, message="Het aantal moet groter dan of gelijk zijn aan 0"),
        ],
    )


class ConfirmPasswordForm(StripWhitespaceForm):
    def __init__(self, validate_password_func, *args, **kwargs):
        self.validate_password_func = validate_password_func
        super().__init__(*args, **kwargs)

    password = GovukPasswordField("Voer uw wachtwoord in", validators=[NotifyDataRequired(thing="uw wachtwoord")])

    def validate_password(self, field):
        if not self.validate_password_func(field.data):
            raise ValidationError("Onjuist wachtwoord")


class TemplateNameMixin:
    name = GovukTextInputField(
        "Sjabloonnaam",
        validators=[
            NotifyDataRequired(thing="Sjabloonnaam"),
            Length(max=255, thing="Sjabloonnaam"),
        ],
    )


class RenameTemplateForm(StripWhitespaceForm, TemplateNameMixin):
    pass


class BaseTemplateForm(StripWhitespaceForm):
    template_content = GovukTextareaField(
        "Bericht", validators=[NotifyDataRequired(thing="uw bericht"), NoCommasInPlaceHolders()]
    )

    def __init__(self, *args, **kwargs):
        if "content" in kwargs:
            kwargs["template_content"] = kwargs["content"]
        super().__init__(*args, **kwargs)

    @property
    def new_template_data(self):
        new_template_data = {"content": self.template_content.data}

        if hasattr(self, "subject"):
            new_template_data["subject"] = self.subject.data

        if hasattr(self, "name"):
            new_template_data["name"] = self.name.data

        if hasattr(self, "has_unsubscribe_link"):
            new_template_data["has_unsubscribe_link"] = self.has_unsubscribe_link.data

        return new_template_data


class SMSTemplateForm(BaseTemplateForm, TemplateNameMixin):
    def validate_template_content(self, field):
        if SMSMessageTemplate({"content": field.data, "template_type": "sms"}).is_message_too_long():
            raise ValidationError(f"De inhoud heeft meer tekens dan de limiet van {SMS_CHAR_COUNT_LIMIT}")


class LetterAddressForm(StripWhitespaceForm):
    def __init__(self, *args, allow_international_letters=False, **kwargs):
        self.allow_international_letters = allow_international_letters
        super().__init__(*args, **kwargs)

    address = PostalAddressField("Adres", validators=[NotifyDataRequired(thing="een adres")])

    def validate_address(self, field):
        address = PostalAddress(
            field.data,
            allow_international_letters=self.allow_international_letters,
        )

        if not address.has_enough_lines:
            raise ValidationError(f"Adres dient ten minste {PostalAddress.MIN_LINES} regels lang te zijn")

        if address.has_too_many_lines:
            raise ValidationError(f"Adres mag niet meer dan {PostalAddress.MAX_LINES} regels lang zijn")

        if address.has_invalid_country_for_bfpo_address:
            raise ValidationError("De laatse regel van een PostNL adres mag niet de naam van een land zijn")

        if not address.has_valid_last_line:
            if self.allow_international_letters:
                raise ValidationError(
                    "De laatste regel van een adres moet op de naam van een buitenlands land bevatten"
                    "óf een geldige postcode met plaatsnaam."
                )
            if address.international:
                raise ValidationError("U hebt geen toestemming om brieven te sturen naar andere landen")
            raise ValidationError("De laatste regel moet een geldige postcode en plaatsnaam zijn")

        if address.has_invalid_characters:
            raise ValidationError(
                "Adresregels kunnen niet beginnen met de volgende karakters: "
                + " ".join(PostalAddress.INVALID_CHARACTERS_AT_START_OF_ADDRESS_LINE)
            )

        if address.has_no_fixed_abode_address:
            raise ValidationError("Voer een correct adres in")


class EmailTemplateForm(BaseTemplateForm, TemplateNameMixin):
    def __init__(self, *args, email_file_filenames=None, **kwargs):
        self.email_file_filenames = email_file_filenames or set()
        super().__init__(*args, **kwargs)

    subject = GovukTextareaField("Onderwerp", validators=[NotifyDataRequired(thing="het onderwerp van de e-mail")])
    has_unsubscribe_link = GovukCheckboxField(
        "Voeg een afmeldlink toe",
        param_extensions={
            "items": [
                {
                    "hint": {"text": "U ziet afmeldverzoeken in uw dashboard"},
                    "classes": "govuk-checkboxes__item--single-with-hint",
                }
            ],
        },
    )

    def validate_subject(self, field):
        if field.errors:
            return

        if self.email_file_filenames & UtilsField(field.data).placeholders:
            raise ValidationError("U kunt geen bestand in het onderwerp plaatsen")


class LetterTemplateForm(BaseTemplateForm, TemplateNameMixin):
    subject = GovukTextareaField("Heading", validators=[NotifyDataRequired(thing="een hoofdkop voor uw brief")])
    template_content = GovukTextareaField(
        "Berichttekst", validators=[NotifyDataRequired(thing="de tekst in uw brief"), NoCommasInPlaceHolders()]
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if kwargs.get("letter_languages") == LetterLanguageOptions.welsh_then_english:
            self.subject.label.text = f"{self.subject.label.text} (Nederlands)"
            self.template_content.label.text = f"{self.template_content.label.text} (Nederlands)"

    def validate_template_content(self, field):
        template = LetterPreviewTemplate({"subject": "", "content": field.data, "template_type": "letter"})
        if template.has_qr_code_with_too_much_data():
            raise ValidationError(
                "Er kan geen bruikbare QR-code worden gemaakt – de link die u heeft ingevoerd is te lang"
            )


class WelshLetterTemplateForm(BaseTemplateForm, TemplateNameMixin):
    subject = GovukTextareaField("Heading (Fries)", validators=[DataRequired(message="Mag niet leeg zijn")])
    template_content = GovukTextareaField(
        "Berichttekst (Fries)", validators=[DataRequired(message="Mag niet leeg zijn"), NoCommasInPlaceHolders()]
    )

    def __init__(self, *args, subject, content, letter_welsh_subject, letter_welsh_content, **kwargs):
        # Populate subject and template_content form fields using the Welsh template values; we can discard the English
        # data for this form.
        super().__init__(*args, subject=letter_welsh_subject, content=letter_welsh_content, **kwargs)

    @property
    def new_template_data(self):
        data = super().new_template_data

        if "subject" in data:
            data["letter_welsh_subject"] = data.pop("subject")

        if "content" in data:
            data["letter_welsh_content"] = data.pop("content")

        return data


class LetterTemplatePostageForm(StripWhitespaceForm):
    choices = [
        # Todo NL: I dont think we have this or support it
        (Postage.NL, "Nederland"),
        (Postage.EUROPE, "Europa"),
        (Postage.REST_OF_WORLD, "Rest van de wereld"),
    ]

    postage = GovukRadiosField(
        "Wijzig posttarief",
        choices=choices,
        thing="Prioriteit- of standaardverzending",
        validators=[DataRequired()],
    )


class LetterTemplateLanguagesForm(StripWhitespaceForm):
    languages = GovukRadiosField(
        "Taal wijzigen",
        choices=[
            (LetterLanguageOptions.english.value, "Alleen Nederlands"),
            (LetterLanguageOptions.welsh_then_english.value, "Fries, gevolgd door Nederlands"),
        ],
        validators=[InputRequired()],
    )


class LetterUploadPostageForm(StripWhitespaceForm):
    def __init__(self, *args, postage_zone, **kwargs):
        super().__init__(*args, **kwargs)

        # TODO verify that there is a first class or different mail categories
        if postage_zone != Postage.NL:
            self.postage.choices = [(postage_zone, "")]
            self.postage.data = postage_zone

    @property
    def show_postage(self):
        return len(self.postage.choices or ()) > 1

    postage = GovukRadiosField(
        "Kies de frankering voor dit briefsjabloon",
        choices=[
            # Todo NL: I dont think we have this or support it
            ("netherlands", "Netherlands"),
            ("europe", "Europe"),
            ("rest-of-world", "International"),
        ],
        default="netherlands",
        validators=[DataRequired()],
    )


class ForgotPasswordForm(StripWhitespaceForm):
    email_address = make_email_address_field(gov_user=False, thing="uw e-mailadres")


class NewPasswordForm(StripWhitespaceForm):
    new_password = make_password_field(thing="uw nieuwe wachtwoord")


class ChangePasswordForm(StripWhitespaceForm):
    def __init__(self, validate_password_func, *args, **kwargs):
        self.validate_password_func = validate_password_func
        super().__init__(*args, **kwargs)

    old_password = make_password_field("Huidig wachtwoord", thing="uw huidige wachtwoord", validate_length=False)
    new_password = make_password_field("Nieuw wachtwoord", thing="uw nieuwe wachtwoord")

    def validate_old_password(self, field):
        if not self.validate_password_func(field.data):
            raise ValidationError("Onjuist wachtwoord")


class CsvUploadForm(StripWhitespaceForm):
    ALLOWED_FILE_EXTENSIONS = Spreadsheet.ALLOWED_FILE_EXTENSIONS

    file = FileField(
        "Voeg ontvangers toe",
        validators=[
            DataRequired(message="Kies een bestand om te uploaden"),
            CsvFileValidator(),
            FileSize(max_size=10 * 1024 * 1024, message="Het bestand mag niet grote zijn dan 10MB"),
        ],
    )

    @property
    def safe_filename(self):
        return unicode_truncate(SanitiseASCII.encode(self.file.data.filename), 1600)

    def validate_file(self, field):
        from flask import current_app

        if field.errors:
            return

        extra = {"user_id": current_user.id, "file_name": field.data.filename}

        current_app.logger.info(
            "User %(user_id)s uploaded %(file_name)s",
            extra,
            extra=extra,
        )

        try:
            self.as_csv_data = Spreadsheet.from_file(field.data, filename=field.data.filename).as_csv_data
        except (UnicodeDecodeError, BadZipFile, XLRDError) as e:
            current_app.logger.warning(
                "Could not read %s",
                field.data.filename,
                exc_info=True,
                extra={"file_name": field.data.filename},
            )
            raise ValidationError("Notify kan dit bestand niet lezen - probeer een ander bestandstype") from e
        except SoftRequestHandlingTimeout as e:
            current_app.logger.warning(
                "Timed out reading %s",
                field.data.filename,
                exc_info=True,
                extra={"file_name": field.data.filename},
            )
            raise ValidationError(
                "Het verwerken van uw bestand duurde te lang - probeer het opnieuw, of verwijder tabbladen, "
                "kolommen of rijen die niet nodig zijn"
            ) from e
        except XLDateError as e:
            current_app.logger.warning(
                "Could not parse numbers/dates in %s",
                field.data.filename,
                exc_info=True,
                extra={"file_name": field.data.filename},
            )
            raise ValidationError("Notify kan dit bestand niet lezen - probeer het op te slaan als CSV") from e
        except Spreadsheet.TooManyColumnsError as e:
            current_app.logger.warning(
                "Abandoned parsing %s",
                field.data.filename,
                exc_info=True,
                extra={"file_name": field.data.filename},
            )
            raise ValidationError("Uw bestand heeft te veel kolommen (Notify kan tot 1.000 kolommen verwerken)") from e
        except Spreadsheet.TooManyRowsError as e:
            current_app.logger.warning(
                "Abandoned parsing %s",
                field.data.filename,
                exc_info=True,
                extra={"file_name": field.data.filename},
            )
            raise ValidationError(
                "Uw bestand heeft te veel rijen (Notify kan tot 100.000 rijen tegelijk verwerken)"
            ) from e


class ChangeNameForm(StripWhitespaceForm):
    new_name = GovukTextInputField(
        "Wijzig uw naam",
        validators=[
            NotifyDataRequired(thing="uw naam"),
            CannotContainURLsOrLinks(thing="uw naam"),
        ],
    )


class ChangeEmailForm(StripWhitespaceForm):
    def __init__(self, validate_email_func, *args, **kwargs):
        self.validate_email_func = validate_email_func
        super().__init__(*args, **kwargs)

    email_address = make_email_address_field(
        label="Wijzig uw e-mailadres",
        thing="een e-mailadres",
        gov_user=True,
    )

    def validate_email_address(self, field):
        # The validate_email_func can be used to call API to check if the email address is already in
        # use. We don't want to run that check for invalid email addresses, since that will cause an error.
        # If there are any other validation errors on the email_address, we should skip this check.
        if self.email_address.errors:
            return

        is_valid = self.validate_email_func(field.data)
        if is_valid:
            raise ValidationError("Dit e-mailadres is al in gebruik")


class ChangeNonGovEmailForm(ChangeEmailForm):
    email_address = make_email_address_field(gov_user=False)


class ChangeMobileNumberForm(StripWhitespaceForm):
    mobile_number = valid_phone_number(label="Wijzig uw mobiele nummer", international=True)


class ChooseTimeForm(StripWhitespaceForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.scheduled_for.choices = [("", "Nu")] + [
            get_time_value_and_label(hour) for hour in get_next_hours_until(get_furthest_possible_scheduled_time())
        ]
        self.scheduled_for.days = get_next_days_until(get_furthest_possible_scheduled_time())

    scheduled_for = GovukRadiosField(
        "Moment om deze berichten te versturen",
        default="",
    )


class CreateKeyForm(StripWhitespaceForm):
    def __init__(self, existing_keys, *args, **kwargs):
        self.existing_key_names = InsensitiveSet(key.name for key in existing_keys if not key.expiry_date)
        super().__init__(*args, **kwargs)

    key_name = GovukTextInputField(
        "Naam voor deze API sleutel", validators=[NotifyDataRequired(thing="een naam voor deze API sleutel")]
    )

    key_type = GovukRadiosField(
        "Soort API sleutel",
        thing="een type API sleutel",
    )

    def validate_key_name(self, key_name):
        if key_name.data in self.existing_key_names:
            raise ValidationError("Er bestaat al een API sleutel met dezelfde naam")


class SupportType(StripWhitespaceForm):
    support_type = GovukRadiosField(
        choices=[
            (PROBLEM_TICKET_TYPE, "Meld een probleem"),
            (QUESTION_TICKET_TYPE, "Stel een vraag of geef feedback"),
        ],
    )


class SupportProblemTypeForm(StripWhitespaceForm):
    def __init__(self, *args, user_logged_in, **kwargs):
        super().__init__(*args, **kwargs)

        if user_logged_in:
            self.problem_type.choices = [
                ("sending-messages", "Ik heb problemen met het versturen van berichten"),
                ("something-else", "Iets anders"),
            ]
        else:
            self.problem_type.choices = [
                ("signing-in", "Ik kan niet inloggen op mijn account"),
                ("sending-messages", "Ik heb problemen met het versturen van berichten"),
                ("something-else", "Iets anders"),
            ]

    problem_type = GovukRadiosField("Meld een probleem")


class SupportSignInIssuesForm(StripWhitespaceForm):
    sign_in_issue = GovukRadiosField(
        "Vertel ons waarom u niet kunt inloggen",
        choices=[
            ("no-code", "Ik heb geen sms met een beveiligingscode ontvangen"),
            ("mobile-number-changed", "Mijn mobiele telefoonnummer is gewijzigd"),
            ("no-email-link", "Ik heb geen e-mail met een inloglink ontvangen"),
            ("email-address-changed", "Mijn e-mailadres is gewijzigd"),
            ("something-else", "Iets anders"),
        ],
    )


class SupportNoSecurityCodeForm(StripWhitespaceForm):
    name = GovukTextInputField("Naam", validators=[NotifyDataRequired(thing="uw naam")])
    email_address = make_email_address_field(label="E-mailadres", gov_user=False, required=True, thing="uw e-mailadres")
    mobile_number = PhoneNumber(
        "Mobiel telefoonnummer",
        validators=[
            NotifyDataRequired(thing="uw mobiele telefoonnummer"),
            ValidPhoneNumber(allow_international_sms=True),
        ],
    )


class SupportMobileNumberChangedForm(StripWhitespaceForm):
    name = GovukTextInputField("Naam", validators=[NotifyDataRequired(thing="uw naam")])
    email_address = make_email_address_field(label="E-mailadres", gov_user=False, required=True, thing="uw e-mailadres")
    old_mobile_number = PhoneNumber(
        "Oud mobiel telefoonnummer",
        validators=[
            NotifyDataRequired(thing="uw oude mobiele telefoonnummer"),
            ValidPhoneNumber(allow_international_sms=True),
        ],
    )
    new_mobile_number = PhoneNumber(
        "Nieuw mobiel telefoonnummer",
        validators=[
            NotifyDataRequired(thing="uw nieuwe mobiele telefoonnummer"),
            ValidPhoneNumber(allow_international_sms=True),
        ],
    )


class SupportNoEmailLinkForm(StripWhitespaceForm):
    name = GovukTextInputField("Naam", validators=[NotifyDataRequired(thing="uw naam")])
    email_address = make_email_address_field(label="E-mailadres", gov_user=False, required=True, thing="uw e-mailadres")


class SupportEmailAddressChangedForm(StripWhitespaceForm):
    name = GovukTextInputField("Naam", validators=[NotifyDataRequired(thing="uw naam")])
    old_email_address = make_email_address_field(
        label="Oud e-mailadres",
        gov_user=False,
        required=True,
        thing="uw oude e-mailadres",
    )
    new_email_address = make_email_address_field(
        label="Nieuw e-mailadres",
        gov_user=False,
        required=True,
        thing="uw nieuwe e-mailadres",
    )


class SupportRedirect(StripWhitespaceForm):
    who = GovukRadiosField(
        choices=[
            ("public-sector", "Ik werk voor een overheidsorganisatie en ik wil emails, sms of brieven sturen"),
            ("public", "Ik ben een inwoner van Nederland met een vraag voor de overheid"),
        ],
    )


class FeedbackOrProblem(StripWhitespaceForm):
    feedback = GovukTextareaField("Uw bericht", validators=[NotifyDataRequired(thing="uw bericht")])
    name = GovukTextInputField("Naam", validators=[NotifyDataRequired(thing="uw naam")])
    email_address = make_email_address_field(label="E-mailadres", gov_user=False, required=True, thing="uw e-mailadres")


class SupportWhatHappenedForm(StripWhitespaceForm):
    what_happened = GovukRadiosField(
        "Wat is er gebeurd?",
        choices=[
            (
                "technical-difficulties",
                (
                    "Ik kreeg een foutmelding ‘technische storing’ toen ik berichten probeerde te versturen "
                    "via de NotifyNL website"
                ),
            ),
            ("api-500-response", "Ik kreeg een 500-responscode van de API"),
            ("something-else", "Iets anders"),
        ],
    )


class EstimateUsageForm(StripWhitespaceForm):
    volume_email = GovukIntegerField(
        "Hoeveel e-mails verwacht je komend jaar te versturen?",
        things="het aantal e-mails",
    )
    volume_sms = GovukIntegerField(
        "Hoeveel SMS berichten verwacht je komend jaar te versturen?",
        things="het aantal SMSjes",
    )
    volume_letter = GovukIntegerField(
        "Hoeveel brieven verwacht je komend jaar te versturen?",
        things="het aantal brieven",
    )

    at_least_one_volume_filled = True

    def validate(self, *args, **kwargs):
        if self.volume_email.data == self.volume_sms.data == self.volume_letter.data == 0:
            self.at_least_one_volume_filled = False
            return False

        return super().validate(*args, **kwargs)


class AdminProviderRatioForm(OrderableFieldsForm):
    reason: GovukTextInputField

    def __init__(self, providers, *args, **kwargs):
        self._providers = providers

        # hack: https://github.com/wtforms/wtforms/issues/736
        fields: list[tuple[str, Field]] = [
            (
                provider["identifier"],
                GovukIntegerField(
                    f"{provider['display_name']} (%)",
                    things="een percentage",
                    validators=[validators.NumberRange(min=0, max=100, message="Moet tussen de 0 en 100 zijn")],
                    param_extensions={
                        "classes": "govuk-input--width-3",
                    },
                ),
            )
            for provider in providers
        ]
        fields += [
            (
                "reason",
                GovukTextInputField("Reden"),
            )
        ]

        self._unbound_fields = fields
        super().__init__(*args, data={provider["identifier"]: provider["priority"] for provider in providers}, **kwargs)

    def validate(self, *args, **kwargs):
        if not super().validate(*args, **kwargs):
            return False

        total = sum(getattr(self, provider["identifier"]).data for provider in self._providers)

        if total == 100:
            return True

        for provider in self._providers:
            getattr(self, provider["identifier"]).errors += ["Het totaal moet optellen tot 100%"]

        return False


class ServiceContactDetailsForm(StripWhitespaceForm):
    def __init__(self, *args, service=None, **kwargs):
        if service and service.contact_details_type:
            super().__init__(
                *args,
                contact_details_type=service.contact_details_type,
                **{service.contact_details_type: service.contact_link},
                **kwargs,
            )
        else:
            super().__init__(*args, **kwargs)

    contact_details_type = GovukRadiosField(
        "Soort contactgegevens",
        choices=[
            ("url", "Link naar een website"),
            ("email_address", "E-mailadres"),
            ("phone_number", "Telefoonnummer"),
        ],
    )

    url = GovukTextInputField("URL", param_extensions={"hint": {"text": "Bijvoorbeeld, https://www.notifynl.nl"}})
    email_address = GovukEmailField("E-mailadres")
    # This is a text field because the number provided by the user can also be a short code
    phone_number = GovukTextInputField("Telefoonnummer")

    def validate(self, *args, **kwargs):
        if self.contact_details_type.data == "url":
            self.url.validators = [
                NotifyDataRequired(thing="een URL in het juiste formaat"),
                NotifyUrlValidator(),
            ]

        elif self.contact_details_type.data == "email_address":
            self.email_address.validators = [
                NotifyDataRequired(thing="een e-mailadres"),
                Length(min=5, max=255, thing="e-mailadres"),
                ValidEmail(),
            ]

        elif self.contact_details_type.data == "phone_number":
            # we can't use the existing phone number validation functions here since we want to allow landlines
            # and disallow emergency 3-digit numbers
            def valid_non_emergency_phone_number(self, num):
                try:
                    PhoneNumberUtils(num.data, is_service_contact_number=True)
                except InvalidPhoneError as e:
                    if e.code == InvalidPhoneError.Codes.UNSUPPORTED_EMERGENCY_NUMBER:
                        raise ValidationError(str(e)) from e
                    elif e.code == InvalidPhoneError.Codes.TOO_LONG:
                        # assume the number is an extension and return the number with minimal normalisation
                        return True

                    else:
                        raise ValidationError("Vul een telefoonnummer in in het juiste formaat") from e

                return True

            self.phone_number.validators = [
                NotifyDataRequired(thing="een telefoonnummer"),
                Length(min=3, max=20, thing="telefoonnummer"),
                valid_non_emergency_phone_number,
            ]

        return super().validate(*args, **kwargs)

    @property
    def chosen_contact_type(self):
        return self.data[self.contact_details_type.data]


class ServiceReplyToEmailForm(StripWhitespaceForm):
    email_address = make_email_address_field(label="Reply-to e-mailadres", thing="een e-mailadres", gov_user=False)
    is_default = GovukCheckboxField("Maak dit e-mailadres uw standaardadres")


class ServiceSmsSenderForm(StripWhitespaceForm):
    sms_sender = GovukTextInputField(
        "SMS-verzendersidentificatie",
        validators=[
            NotifyDataRequired(thing="een SMS-verzendersidentificatie"),
            Length(min=3, thing="SMS-verzendersidentificatie"),
            Length(max=11, thing="SMS-verzendersidentificatie"),
            Regexp(
                r"^[a-zA-Z0-9 &.\-_]+$",
                message=(
                    "SMS-verzendersidentificatie kan slechts letters, getalllen, spaties, "
                    "en de volgende karakters bevatten: & . - _"
                ),
            ),
            DoesNotStartWithDoubleZero(),
            IsNotAGenericSenderID(),
            IsNotAPotentiallyMaliciousSenderID(),
            IsAUKMobileNumberOrShortCode(),
            IsNotLikeNHSNoReply(),
        ],
    )
    is_default = GovukCheckboxField("Maak dit de standaard SMS-verzendersidentificatie")


class ServiceEditInboundNumberForm(StripWhitespaceForm):
    is_default = GovukCheckboxField("Maak dit de standaard SMS-verzendersidentificatie")


class AdminNotesForm(StripWhitespaceForm):
    notes = GovukTextareaField("Aantekeningen", validators=[])


class AdminBillingDetailsForm(StripWhitespaceForm):
    billing_contact_email_addresses = GovukTextInputField("E-mailadressen voor contact")
    billing_contact_names = GovukTextInputField("Contact namen")
    billing_reference = GovukTextInputField("Referentie")
    purchase_order_number = GovukTextInputField("Inkoopordernummer")
    notes = GovukTextareaField("Aantekeningen", validators=[])


class AdminMessageboxSettingsForm(StripWhitespaceForm):
    oin = GovukTextInputField(
        "OIN",
        validators=[
            Optional(),
            Regexp(regex=r"^\d+$", message="Alleen cijfers"),
            Length(min=20, max=20, thing="OIN", unit="cijfers"),
        ],
    )


class ServiceLetterContactBlockForm(StripWhitespaceForm):
    letter_contact_block = GovukTextInputField(
        validators=[NotifyDataRequired(thing="een verzendadres"), NoCommasInPlaceHolders()]
    )
    is_default = GovukCheckboxField("Maak dit uw standaardadres")

    def validate_letter_contact_block(self, field):
        if "\n" in field.data or "\r" in field.data:
            raise ValidationError("Het adres mag niet meer dan één regel bevatten")


class OnOffSettingForm(StripWhitespaceForm):
    def __init__(self, name, *args, truthy="Aan", falsey="Uit", choices_for_error_message=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.enabled.label.text = name
        self.enabled.choices = [
            (True, truthy),
            (False, falsey),
        ]
        if choices_for_error_message:
            self.enabled.thing = choices_for_error_message

    enabled = OnOffField("Keuzes")


class YesNoSettingForm(OnOffSettingForm):
    def __init__(self, name, *args, **kwargs):
        super().__init__(name, *args, truthy="Ja", falsey="Nee", choices_for_error_message="ja of nee", **kwargs)


class ServiceSwitchChannelForm(OnOffSettingForm):
    def __init__(self, channel, *args, **kwargs):
        name = "Verstuur {}".format(
            {
                "email": "emails",
                "sms": "SMSjes",
                "letter": "brieven",
                "messagebox": "berichten via de berichtenbox",
            }.get(channel)
        )

        super().__init__(name, *args, **kwargs)


class ServiceEmailSenderForm(StripWhitespaceForm):
    BAD_EMAIL_LOCAL_PARTS = {
        # [NOTIFYNL] noreply must be available for Den Haag
        # TODO: remove if this is confirmed to be a standard need
        # "noreply",
        "no.reply",
        "info",
        "support",
        "alert",
    }

    use_custom_email_sender_name = OnOffField(
        "Kies een verstuurdernaam",
        choices_for_error_message="hetzelfde of anders",
        choices=[
            (False, "Gebruik de naam van de dienst"),
            (True, "Vul een andere verstuurdersnaam in"),
        ],
    )

    custom_email_sender_name = GovukTextInputField("Verstuurdersnaam", validators=[])

    def validate(self, *args, **kwargs):
        if self.use_custom_email_sender_name.data is True:
            self.custom_email_sender_name.validators = [
                NotifyDataRequired(thing="een verstuurdersnaam"),
                MustContainAlphanumericCharacters(thing="verstuurdersnaam"),
                Length(max=255, thing="verstuurdersnaam"),
            ]

        return super().validate(*args, **kwargs)

    def validate_custom_email_sender_name(self, field):
        """
        Validate that the email from name ("Sender Name" <sender.name@notifications.service.gov.uk)
        is under 320 characters (if it's over, SES will reject the email and we'll end up with technical errors)
        """
        if self.use_custom_email_sender_name.data is not True:
            return

        normalised_sender_name = make_string_safe_for_email_local_part(field.data)
        try:
            # TODO: should probs store this value in config["NOTIFY_EMAIL_DOMAIN"] or similar
            email = validate_email_address(f"{normalised_sender_name}@notifynl.nl")
        except InvalidEmailError as e:
            raise ValidationError("Verstuurdernaam kan geen tekens bevatten van buiten het Latijns alfabet") from e

        if len(f'"{field.data}" <{email}>') > 320:
            # This is a little white lie - the sender name _can_ be longer, provided the normalised name is short so
            # that the whole email is under 320 characters. 143 is chosen because a 143 char name + 143 char normalised
            # name + 34 characters of email domain, quotes, angle brackets etc = 320 characters total.
            raise ValidationError("Verstuurdersnaam mag niet langer zijn dan 143 karakters")

        if normalised_sender_name in self.BAD_EMAIL_LOCAL_PARTS:
            raise ValidationError("Verstuurdersnaam moet specifieker zijn")

        with suppress(InvalidEmailError):
            validate_email_address(field.data)
            raise ValidationError("Verstuurdersnaam mag niet hetzelfde zijn als het e-mailadres")


class AdminSetEmailBrandingForm(StripWhitespaceForm):
    branding_style = GovukRadiosFieldWithNoneOption(
        "Huisstijl",
        param_extensions={"fieldset": {"legend": {"classes": "govuk-visually-hidden"}}},
        thing="een huisstlijl",
    )

    DEFAULT = (FieldWithNoneOption.NONE_OPTION_VALUE, "NotifyNL")

    def __init__(self, all_branding_options, current_branding):
        super().__init__(branding_style=current_branding)

        self.branding_style.choices = sorted(
            all_branding_options + [self.DEFAULT],
            key=lambda branding: (
                branding[0] != current_branding,
                branding[0] is not self.DEFAULT[0],
                branding[1].lower(),
            ),
        )


class AdminSetLetterBrandingForm(AdminSetEmailBrandingForm):
    # form is the same, but instead of GOV.UK we have None as a valid option
    DEFAULT = (FieldWithNoneOption.NONE_OPTION_VALUE, "Geen")


class AdminPreviewBrandingForm(StripWhitespaceForm):
    branding_style = HiddenFieldWithNoneOption("branding_style")


class AdminEditEmailBrandingForm(StripWhitespaceForm):
    name = GovukTextInputField("Naam van huisstijl")
    text = GovukTextInputField(
        "Logo tekst", param_extensions={"hint": {"text": "Deze tekst verschijnt naast het logo"}}
    )
    alt_text = GovukTextInputField(
        "Alt tekst", param_extensions={"hint": {"text": "Deze tekst is voor mensen die het logo niet kunnen zien"}}
    )
    colour = HexColourCodeField("Kleur")
    file = VirusScannedFileField(
        "Upload een PNG logo", validators=[FileAllowed(["png"], "Het logo moet PNG bestand zijn")]
    )
    brand_type = GovukRadiosField(
        "Huisstijl type",
        choices=[
            ("both", "NotifyNL and huisstijl"),
            ("org", "Alleen huisstijl"),
            ("org_banner", "Huisstijl banner"),
        ],
    )
    height = GovukIntegerField(
        "Logo hoogte (px)",
        things="de hoogte van het logo in pixels",
        validators=[Optional(), NumberRange(min=1, max=300, message="Logo hoogte moet tussen 1 en 300px zijn")],
        param_extensions={"hint": {"text": "Laat leeg om de standaardhoogte te gebruiken"}},
    )
    alignment = GovukRadiosField(
        "Uitlijning logo",
        choices=[
            ("left", "Links"),
            ("center", "Gecentreerd"),
            ("right", "Rechts"),
        ],
        default="left",
    )

    def validate_name(self, name):
        op = request.form.get("operation")
        if op == "email-branding-details" and not self.name.data:
            raise ValidationError("Vul een naam in voor deze huisstijl")

    def validate_alt_text(self, field):
        op = request.form.get("operation")
        if op == "email-branding-details":
            # we only want to validate alt_text/text if we're editing the fields, not the file
            if self.alt_text.data:
                self.alt_text.data = escape(self.alt_text.data)

            if self.alt_text.data and self.text.data:
                raise ValidationError("Alt tekst moet leeg zijn als u al een logo tekst hebt ingevuld")

            if not (self.alt_text.data or self.text.data):
                raise ValidationError("Vul een alt tekst in voor uw logo")


class DuplicatableHiddenField(HiddenField):
    """
    An instance of HiddenField which can be reused in multiple forms on the same
    page without being given the same ID.
    """

    def __init__(self, *args, **kwargs):
        self._call_index = 0
        super().__init__(*args, **kwargs)

    def __call__(self, **kwargs):
        self._call_index += 1
        return super().__call__(id=f"{self.name}_{self._call_index}", **kwargs)


class AdminChangeOrganisationDefaultEmailBrandingForm(StripWhitespaceForm):
    email_branding_id = DuplicatableHiddenField(
        "E-mail huisstijl Identificatie",
        validators=[DataRequired()],
    )


class AdminChangeOrganisationDefaultLetterBrandingForm(StripWhitespaceForm):
    letter_branding_id = DuplicatableHiddenField(
        "Brief huisstijl Identificatie",
        validators=[DataRequired()],
    )


class AddEmailBrandingOptionsForm(StripWhitespaceForm):
    branding_field = GovukCheckboxesField(
        "Huisstijl opties",
        validators=[DataRequired(message="Selecteer ten minste 1 e-mail huisstijloptie")],
        param_extensions={"fieldset": {"legend": {"classes": "govuk-visually-hidden"}}},
    )


class AddLetterBrandingOptionsForm(StripWhitespaceForm):
    branding_field = GovukCheckboxesField(
        "Huisstijl opties",
        validators=[DataRequired(message="Selecteer ten minste 1 brief huisstijloptie")],
        param_extensions={"fieldset": {"legend": {"classes": "govuk-visually-hidden"}}},
    )


class AdminSetBrandingAddToBrandingPoolStepForm(StripWhitespaceForm):
    add_to_pool = GovukRadiosField(
        choices=[("yes", "Ja"), ("no", "Nee")],
        thing="ja of nee",
        param_extensions={
            "fieldset": {
                "legend": {
                    # This removes the `govuk-fieldset__legend--s` class, thereby
                    # making the form label font regular weight, not bold
                    "classes": "",
                },
            }
        },
    )


class AdminEditLetterBrandingForm(StripWhitespaceForm):
    name = GovukTextInputField("Naam van de huisstijl")

    def validate_name(self, name):
        op = request.form.get("operation")
        if op == "branding-details" and not self.name.data:
            raise ValidationError("Voer een naam in voor deze huisstijl")


class AdminEditLetterBrandingSVGUploadForm(StripWhitespaceForm):
    file = VirusScannedFileField(
        "Upload een SVG logo",
        validators=[
            FileAllowed(["svg"], "Het logo met een SVG bestand zijn"),
            DataRequired(message="U moet een bestand uploaden om verder te kunnen"),
            NoEmbeddedImagesInSVG(),
            NoTextInSVG(),
        ],
    )


class LetterBrandingUploadBranding(StripWhitespaceForm):
    EXPECTED_BRANDING_FORMAT = "svg"

    branding = VirusScannedFileField(
        "Upload brief huisstijl",
        validators=[
            FileAllowed(["svg"], "Huisstijl moet een SVG bestand zijn"),
            DataRequired(message="U moet een bestand uploaden om verder te kunnen"),
            FileSize(max_size=2 * 1024 * 1024, message="Het bestand mag niet groter zijn dan 2MB"),
            NoEmbeddedImagesInSVG(),
            NoTextInSVG(),
        ],
    )


class LetterBrandingNameForm(StripWhitespaceForm):
    name = GovukTextInputField("Huisstijlnaam", validators=[DataRequired(message="Mag niet leeg zijn")])


class EmailBrandingLogoUpload(StripWhitespaceForm):
    EXPECTED_LOGO_FORMAT = "png"

    logo = VirusScannedFileField(
        "Upload een logo",
        validators=[
            DataRequired(message="U moet een logo toevoegen om verder te kunnen"),
            FileSize(max_size=2 * 1024 * 1024, message="Het bestand mag niet groter zijn dan 2MB"),
        ],
    )

    def validate_logo(self, field):
        from flask import current_app

        try:
            image_processor = ImageProcessor(field.data, img_format=self.EXPECTED_LOGO_FORMAT)
        except WrongImageFormat as e:
            raise ValidationError(f"Het logo moet een {self.EXPECTED_LOGO_FORMAT.upper()} bestand zijn") from e
        except CorruptImage as e:
            raise ValidationError("Notify kan dit bestand niet lezen") from e

        min_height_px = current_app.config["EMAIL_BRANDING_MIN_LOGO_HEIGHT_PX"]
        max_width_px = current_app.config["EMAIL_BRANDING_MAX_LOGO_WIDTH_PX"]

        # If it's not tall enough, it's probably not high quality enough to look good if we scale it up.
        if image_processor.height < min_height_px:
            raise ValidationError(f"Logo moet ten minste {min_height_px} pixels hoog zijn")

        # If it's too wide, let's scale it down a bit.
        if image_processor.width > max_width_px:
            image_processor.resize(new_width=max_width_px)

        # If after scaling it down, it's not tall enough, let's pad the height as this will probably still look OK.
        if image_processor.height < min_height_px:
            image_processor.pad(to_height=min_height_px)

        field.data.stream = image_processor.get_data()


class PDFUploadForm(StripWhitespaceForm):
    file = VirusScannedFileField(
        "Upload een brief in PDF formaat",
        validators=[
            FileAllowed(["pdf"], "Het bestand moet een PDF zijn"),
            DataRequired(message="U moet een bestand uploaden om door te kunnen"),
            FileSize(max_size=2 * 1024 * 1024, message="Het bestand mag niet groter zijn dan 2MB"),
        ],
    )


class EmailFieldInGuestList(GovukEmailField, StripWhitespaceStringFieldInListEntry):
    pass


class PhoneNumberInGuestList(PhoneNumber, StripWhitespaceStringFieldInListEntry):
    pass


class GuestList(StripWhitespaceForm):
    def populate(self, email_addresses, phone_numbers):
        for form_field, existing_guest_list in (
            (self.email_addresses, email_addresses),
            (self.phone_numbers, phone_numbers),
        ):
            for index, value in enumerate(existing_guest_list):
                form_field[index].data = value

    email_addresses = ListEntryFieldList(
        EmailFieldInGuestList("", validators=[Optional(), ValidEmail()], default=""),
        min_entries=5,
        max_entries=5,
        label="E-mailadressen",
        thing="e-mailadres",
    )

    phone_numbers = ListEntryFieldList(
        PhoneNumberInGuestList("", validators=[Optional(), ValidPhoneNumber(allow_international_sms=True)], default=""),
        min_entries=5,
        max_entries=5,
        label="Mobiele nummers",
        thing="mobiel nummer",
    )


class RequiredDateFilterForm(StripWhitespaceForm):
    start_date = GovukDateField("Startdatum", thing="een startdatum")
    end_date = GovukDateField("Einddatum", thing="een einddatum")


class BillingReportDateFilterForm(StripWhitespaceForm):
    start_date = GovukDateField("Startdatum", thing="een startdatum")
    end_date = GovukDateField("Einddatum", thing="een einddatum")


class SearchByNameForm(StripWhitespaceForm):
    search = GovukSearchField(
        "Zoek op naam",
        validators=[DataRequired("U moet een volledige of gedeeltelijke naam invullen om te zoeken.")],
    )


class SearchUsersForm(StripWhitespaceForm):
    search = GovukSearchField("Zoek op naam of e-mailadres")


class SearchNotificationsForm(StripWhitespaceForm):
    to = GovukSearchField()

    labels = {
        "email": "Zoek op e-mailadres",
        "sms": "Zoek op telefoonnummer",
    }

    def __init__(self, message_type, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.to.label.text = self.labels.get(
            message_type,
            "Zoek op telefoonnummer of e-mailadres",
        )


class SearchTemplatesForm(StripWhitespaceForm):
    search = GovukSearchField()

    def __init__(self, api_keys, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.search.label.text = "Zoek op naam of identificatie" if api_keys else "Zoek op naam"


class PlaceholderForm(StripWhitespaceForm):
    pass


class AdminServiceInboundNumberForm(StripWhitespaceForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.inbound_number.choices = kwargs["inbound_number_choices"]

    inbound_number = GovukRadiosField(
        "Stel inkomend telefoonnummer in",
        thing="een inkomend telefoonnummer",
    )


class AdminServiceInboundNumberArchive(StripWhitespaceForm):
    def __init__(self, *args, service, **kwargs):
        self.service = service
        super().__init__(*args, **kwargs)

    removal_options = GovukRadiosField(
        "Wat wilt u doen met dit nummer?",
        choices=[("true", "Archiveren"), ("false", "Ontsluiten")],
        validators=[DataRequired(message="Selecteer een optie")],
        param_extensions={
            "items": [
                {"hint": {"text": "Andere diensten kunnen dit telefoonnummer niet gebruiken"}},
                {"hint": {"text": "Andere diensten kunnen dit telefoonnummer gebruiken"}},
            ]
        },
    )

    def validate_removal_options(self, field):
        if self.service.default_sms_sender == self.service.inbound_number:
            raise ValidationError("U moet eerst de standaard afzender-ID voor sms-berichten wijzigen")


class ServiceSendClientReferenceToLetterProviderForm(StripWhitespaceForm):
    enabled = OnOffField(
        "Wilt u de klantreferentie van elke brief naar de printleverancier sturen?",
        choices=[(True, "Ja"), (False, "Nee")],
        choices_for_error_message="ja of nee",
        param_extensions={
            "hint": {
                "text": (
                    "De printleverancier gebruikt de referentie om brieven terug te vinden. Heeft een brief geen "
                    "klantreferentie, dan stuurt NotifyNL de referentie die het zelf voor de brief heeft gemaakt."
                )
            }
        },
    )


class AdminServiceLetterAddressPlacementForm(StripWhitespaceForm):
    letter_address_placement = GovukRadiosField(
        "Adresplaatsing op de brief",
        choices=[("50mm", "50mm (standaard)"), ("60mm", "60mm (Pingen)")],
        validators=[DataRequired(message="Selecteer een optie")],
        param_extensions={
            "items": [
                {"hint": {"text": "De standaardpositie van het adresvenster op de envelop."}},
                {
                    "hint": {
                        "text": (
                            "Vereist door Pingen. Dit is de juiste keuze, tenzij voor deze dienst een "
                            "aangepaste printstraat-integratie is geconfigureerd."
                        )
                    }
                },
            ]
        },
    )


class CallbackForm(StripWhitespaceForm):
    url = GovukTextInputField(
        "URL",
        validators=[
            DataRequired(message="Kan niet leeg zijn"),
            Regexp(regex="^https.*", message="Moet een valide https URL zijn"),
            CanEncode(field_type="een webadres"),
        ],
    )
    bearer_token = GovukPasswordField(
        "Bearer token",
        validators=[
            DataRequired(message="Kan niet leeg zijn"),
            Length(min=10, thing="het bearer token"),
            CanEncode(field_type="een bearer token"),
        ],
    )

    def validate(self, *args, **kwargs):
        return super().validate(*args, **kwargs) or self.url.data == ""


class SMSPrefixForm(StripWhitespaceForm):
    enabled = OnOffField("")  # label is assigned on instantiation


def get_placeholder_form_instance(
    placeholder_name,
    dict_to_populate_from,
    template,
    allow_international_phone_numbers=False,
    allow_sms_to_uk_landline=False,
    block_ofcom_protected_blocks=False,
):
    if InsensitiveDict.make_key(placeholder_name) == "emailaddress" and template.template_type == "email":
        field = make_email_address_field(
            label=placeholder_name,
            gov_user=False,
            thing="een e-mailadres",
            param_extensions={"classes": "govuk-!-width-full"},
        )
    elif InsensitiveDict.make_key(placeholder_name) == "phonenumber" and template.template_type == "sms":
        field = valid_phone_number(
            label=placeholder_name,
            international=allow_international_phone_numbers,
            sms_to_uk_landline=allow_sms_to_uk_landline,
            block_ofcom_protected_blocks=block_ofcom_protected_blocks,
            param_extensions={"classes": "govuk-!-width-full govuk-input--extra-letter-spacing"},
        )
    elif template.placeholder_is_only_used_conditionally(placeholder_name):
        field = OnOffField(
            placeholder_name,
            choices=[("yes", "Ja"), ("no", "Nee")],
            param_extensions={"classes": "govuk-radios--inline"},
        )
    else:
        field = GovukTextInputField(
            placeholder_name,
            validators=[DataRequired(message="Kan niet leeg zijn")],
            param_extensions={"classes": "govuk-!-width-full"},
        )

    PlaceholderForm.placeholder_value = field

    return PlaceholderForm(placeholder_value=dict_to_populate_from.get(placeholder_name, ""))


class SetSenderForm(StripWhitespaceForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.sender.choices = kwargs["sender_choices"]
        self.sender.label.text = kwargs["sender_label"]

    sender = GovukRadiosField()


class SetTemplateSenderForm(StripWhitespaceForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.sender.choices = kwargs["sender_choices"]
        self.sender.label.text = "Select your sender"

    sender = GovukRadiosField()


class AdminSetOrganisationForm(StripWhitespaceForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.organisations.choices = kwargs["choices"]

    organisations = GovukRadiosField("Selecteer een organisatie", validators=[DataRequired()])


class ChooseBrandingField(GovukRadiosField):
    FALLBACK_OPTION_VALUE = "something_else"
    FALLBACK_OPTION = (FALLBACK_OPTION_VALUE, "Iets anders")

    param_extensions = {
        "fieldset": {
            "legend": {
                # This removes the `govuk-fieldset__legend--s` class, thereby
                # making the form label font regular weight, not bold
                "classes": "",
            },
        },
    }

    def set_choices(self, choices):
        choices = OrderedSet(choices)
        if len(choices) > 2:
            choices = choices | {ChooseBrandingField.Divider("or")}
        self.choices = tuple(choices | {self.FALLBACK_OPTION})


class ChooseBrandingForm(StripWhitespaceForm):
    @property
    def something_else_is_only_option(self):
        return self.options.choices == (self.options.FALLBACK_OPTION,)


class ChooseEmailBrandingForm(ChooseBrandingForm):
    options = ChooseBrandingField("Kies uw nieuwe e-mail huisstijl")

    def __init__(self, service):
        super().__init__()
        self.options.set_choices(branding.get_email_choices(service))


class ChooseLetterBrandingForm(ChooseBrandingForm):
    options = ChooseBrandingField("Kies uw nieuwe brief huisstijl")

    def __init__(self, service):
        super().__init__()
        self.options.set_choices(branding.get_letter_choices(service))


class BrandingRequestForm(StripWhitespaceForm):
    branding_request = GovukTextareaField(
        "Beschrijf welke huisstijl u zoekt",
        validators=[DataRequired("Kan niet leeg zijn")],
        param_extensions={
            "label": {
                "isPageHeading": True,
                "classes": "govuk-label--l",
            },
            "hint": {"text": "Voeg links naar handleidingen rondom uw huisstijl of voorbeelden toe."},
        },
    )


class GovernmentIdentityLogoForm(StripWhitespaceForm):
    logo_text = GovukTextInputField(
        "Vul de tekst in die in uw logo moet verschijnen",
        validators=[NotifyDataRequired(thing="de tekst die zal verschijnen in uw logo")],
    )


class EmailBrandingChooseLogoForm(StripWhitespaceForm):
    BRANDING_OPTIONS_DATA = {
        "single_identity": {
            "label": "Maak een overheids logo",
            "image": {
                "path": "images/branding_nl/single_identity.png",
                "alt_text": "Een voorbeeld van een e-mail met een overheids identiteits logo,"
                " met een vaantje van de rijsoverheid",
                "dimensions": {"width": 606, "height": 404},
            },
        },
        "org": {
            "label": "Upload een logo",
            "image": {
                "path": "images/branding_nl/org.png",
                "alt_text": (
                    "Een voorbeeld van een e-mail met de heading ‘uw logo’ in blauwe tekst op een witte achtergrond"
                ),
                "dimensions": {"width": 606, "height": 404},
            },
        },
    }

    branding_options = GovukRadiosWithImagesField(
        "Kies een logo voor uw e-mails",
        choices=tuple((key, value["label"]) for key, value in BRANDING_OPTIONS_DATA.items()),
        image_data={key: value["image"] for key, value in BRANDING_OPTIONS_DATA.items()},
        disabled_values={"single_identity"},
    )


class EmailBrandingChooseBanner(OrderableFieldsForm):
    BANNER_CHOICES_DATA = {
        "org_banner": {
            "label": "Ja",
            "image": {
                "path": "images/branding_nl/org_banner.png",
                "alt_text": "Een voorbeeld van een e-mail met een logo op een blauwe banner.",
                "dimensions": {"width": 606, "height": 404},
            },
        },
        "org": {
            "label": "Nee",
            "image": {
                "path": "images/branding_nl/org.png",
                "alt_text": "Een voorbeeld van een logo op een lege achtergrond.",
                "dimensions": {"width": 606, "height": 404},
            },
        },
    }

    banner = GovukRadiosWithImagesField(
        "Verschijnt uw logo op een lege achtergrond?",
        choices=tuple((key, value["label"]) for key, value in BANNER_CHOICES_DATA.items()),
        image_data={key: value["image"] for key, value in BANNER_CHOICES_DATA.items()},
    )


class EmailBrandingChooseBannerColour(StripWhitespaceForm):
    hex_colour = HexColourCodeField("Kies een achtergrondkleur", validators=[DataRequired()])


class EmailBrandingAltTextForm(StripWhitespaceForm):
    alt_text = GovukTextInputField("Alt text", validators=[DataRequired(message="Kan niet leeg zijn")])
    height = GovukIntegerField(
        "Logo hoogte (px)",
        things="de hoogte van het logo in pixels",
        validators=[Optional(), NumberRange(min=1, max=300, message="Logo hoogte moet tussen 1 en 300px zijn")],
        param_extensions={"hint": {"text": "Laat leeg om de standaardhoogte te gebruiken"}},
    )
    alignment = GovukRadiosField(
        "Uitlijning logo",
        choices=[
            ("left", "Links"),
            ("center", "Gecentreerd"),
            ("right", "Rechts"),
        ],
        default="left",
    )

    def validate_alt_text(self, field):
        if "logo" in field.data.lower():
            raise ValidationError("Gebruik het woord ‘logo’ niet in uw alt text")


class SetServiceDataRetentionForm(StripWhitespaceForm):
    days_of_retention = GovukIntegerField(
        label="Aantal dagen",
        things="het aantal dagen",
        validators=[
            NotifyDataRequired(thing="een aantal dagen"),
            validators.NumberRange(min=3, max=90, message="Het aantal dagen dient tussen de 3 en 90 te zijn"),
        ],
        param_extensions={"hint": {"text": "Moet tussen de 3 en 90 zijn"}},
    )


class AdminServiceAddDataRetentionForm(StripWhitespaceForm):
    notification_type = GovukRadiosField(
        "Welk notificatietype?",
        choices=[
            ("email", "E-mail"),
            ("sms", "SMS"),
            ("letter", "Brief"),
            ("messagebox", "Berichtenbox"),
        ],
        thing="een notificatietype",
    )
    days_of_retention = GovukIntegerField(
        label="Bewaartermijn in dagen",
        things="een aantal dagen",
        validators=[validators.NumberRange(min=3, max=90, message="Het aantal dagen moet tussen de 3 en 90 zijn.")],
    )


class AdminServiceEditDataRetentionForm(StripWhitespaceForm):
    days_of_retention = GovukIntegerField(
        label="Bewaartermijn in dagen",
        things="een aantal dagen",
        validators=[validators.NumberRange(min=3, max=90, message="Het aantal dagen moet tussen de 3 en 90 zijn")],
    )


class AdminReturnedLettersForm(StripWhitespaceForm):
    references = GovukTextareaField(
        "Retourbriefjes indienen",
        validators=[
            NotifyDataRequired(thing="de geretourneerde briefreferenties"),
        ],
    )


class TemplateFolderForm(StripWhitespaceForm):
    def __init__(self, all_service_users=None, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if all_service_users is not None:
            self.users_with_permission.all_service_users = all_service_users
            self.users_with_permission.choices = [(item.id, item.name) for item in all_service_users]

    users_with_permission = GovukCollapsibleCheckboxesField(
        "Teamleden die deze map kunnen zien", field_label="team member"
    )
    name = GovukTextInputField("Map naam", validators=[DataRequired(message="Kan niet leeg zijn")])


def required_for_ops(*operations):
    operations = set(operations)

    def validate(form, field):
        if form.op not in operations and any(field.raw_data):
            # super weird
            raise validators.StopValidation("Moet leeg zijn")
        if form.op in operations and not any(field.raw_data):
            raise validators.StopValidation("Vul een naam in voor deze map")

    return validate


class TemplateAndFoldersSelectionForm(OrderableFieldsForm):
    """
    This form expects the form data to include an operation, based on which submit button is clicked.
    If enter is pressed, unknown will be sent by a hidden submit button at the top of the form.
    The value of this operation affects which fields are required, expected to be empty, or optional.

    * unknown
        currently not implemented, but in the future will try and work out if there are any obvious commands that can be
        assumed based on which fields are empty vs populated.
    * move-to-existing-folder
        must have data for templates_and_folders checkboxes, and move_to radios
    * move-to-new-folder
        must have data for move_to_new_folder_name, cannot have data for move_to_existing_folder_name
    * add-new-folder
        must have data for move_to_existing_folder_name, cannot have data for move_to_new_folder_name
    """

    ALL_TEMPLATES_FOLDER = {
        "name": "Sjablonen",
        "id": RadioFieldWithNoneOption.NONE_OPTION_VALUE,
    }

    def __init__(
        self,
        all_template_folders,
        template_list,
        available_template_types,
        allow_adding_copy_of_template,
        option_hints,
        *args,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)

        self.available_template_types = available_template_types

        self.templates_and_folders.choices = [(item.id, item.name) for item in template_list]

        self.op = None
        self.is_move_op = self.is_add_folder_op = self.is_add_template_op = False

        self.move_to.all_template_folders = all_template_folders

        self.move_to.option_hints = option_hints

        self.move_to.choices = [
            (item["id"], item["name"]) for item in ([self.ALL_TEMPLATES_FOLDER] + all_template_folders)
        ]

        self.add_template_by_template_type.choices = list(
            filter(
                None,
                [
                    ("email", "E-mail") if "email" in available_template_types else None,
                    ("sms", "SMS bericht") if "sms" in available_template_types else None,
                    ("letter", "Brief") if "letter" in available_template_types else None,
                    ("copy-existing", "Kopieer een bestaand template") if allow_adding_copy_of_template else None,
                ],
            )
        )

    @property
    def trying_to_add_unavailable_template_type(self):
        return all(
            (
                self.is_add_template_op,
                self.add_template_by_template_type.data,
                self.add_template_by_template_type.data not in self.available_template_types,
            )
        )

    def is_selected(self, template_folder_id):
        return template_folder_id in (self.templates_and_folders.data or [])

    def validate(self, *args, **kwargs):
        self.op = request.form.get("operation")

        self.is_move_op = self.op in {"move-to-existing-folder", "move-to-new-folder"}
        self.is_add_folder_op = self.op in {"add-new-folder", "move-to-new-folder"}
        self.is_add_template_op = self.op in {"add-new-template"}

        if not (self.is_add_folder_op or self.is_move_op or self.is_add_template_op):
            return False

        return super().validate(*args, **kwargs)

    def get_folder_name(self):
        if self.op == "add-new-folder":
            return self.add_new_folder_name.data
        elif self.op == "move-to-new-folder":
            return self.move_to_new_folder_name.data
        return None

    templates_and_folders = InterruptibleItemsGovukCheckboxesField(
        "Kies templates of mappen",
        validators=[required_for_ops("move-to-new-folder", "move-to-existing-folder")],
        choices=[],  # added to keep order of arguments, added properly in __init__
        param_extensions={"fieldset": {"legend": {"classes": "govuk-visually-hidden"}}},
    )

    # if no default set, it is set to None, which process_data transforms to '__NONE__'
    # this means '__NONE__' (self.ALL_TEMPLATES option) is selected when no form data has been submitted
    # set default to empty string so process_data method doesn't perform any transformation
    move_to = InterruptibleChildRenderingGovukNestedRadiosField(
        "Kies een map", default="", validators=[required_for_ops("move-to-existing-folder"), Optional()]
    )

    add_new_folder_name = GovukTextInputField("Map naam", validators=[required_for_ops("add-new-folder")])
    move_to_new_folder_name = GovukTextInputField("Map naam", validators=[required_for_ops("move-to-new-folder")])
    add_template_by_template_type = GovukRadiosFieldWithRequiredMessage(
        "Nieuw template",
        validators=[
            required_for_ops("add-new-template"),
            Optional(),
        ],
        required_message="Selecteer het type sjabloon dat u wil maken",
    )


class AdminClearCacheForm(StripWhitespaceForm):
    model_type = GovukCheckboxesField("Cache wissen")

    def validate_model_type(self, field):
        if not field.data:
            raise ValidationError("Selecteer ten minste een soort cache")


class AdminOrganisationGoLiveNotesForm(StripWhitespaceForm):
    request_to_go_live_notes = GovukTextareaField(
        "Go-live aantekeningen",
        filters=[lambda x: x or None],
    )


class AcceptAgreementForm(StripWhitespaceForm):
    @classmethod
    def from_organisation(cls, org):
        if org.agreement_signed_on_behalf_of_name and org.agreement_signed_on_behalf_of_email_address:
            who = "someone-else"
        elif org.agreement_signed_version:  # only set if user has submitted form previously
            who = "me"
        else:
            who = None

        return cls(
            version=org.agreement_signed_version,
            who=who,
            on_behalf_of_name=org.agreement_signed_on_behalf_of_name,
            on_behalf_of_email=org.agreement_signed_on_behalf_of_email_address,
        )

    version = GovukTextInputField(
        "Welke versie van de overeenkomst wilt u ondertekenen?",
        validators=[NotifyDataRequired(thing="een versienummer")],
    )

    who = GovukRadiosField(
        "Voor wie accepteert u de overeenkomst?",
        choices=[
            (
                "me",
                "Mijzelf",
            ),
            (
                "someone-else",
                "Iemand anders",
            ),
        ],
    )

    on_behalf_of_name = GovukTextInputField("Wat is hun naam?")

    on_behalf_of_email = make_email_address_field(
        "Wat is hun e-mailadres?",
        required=False,
        gov_user=True,
    )

    def __validate_if_nominating(self, field):
        error_messages = {
            "on_behalf_of_name": "Voer de naam in van de persoon die de overeenkomst accepteert",
            "on_behalf_of_email": "Voer het e-mailadres in van de persoon die de overeenkomst accepteert",
        }

        if self.who.data == "someone-else":
            if not field.data:
                error_message = error_messages[field.name]
                raise ValidationError(error_message)
        else:
            field.data = ""

    validate_on_behalf_of_name = __validate_if_nominating
    validate_on_behalf_of_email = __validate_if_nominating

    def validate_version(self, field):
        try:
            float(field.data)
        except (TypeError, ValueError) as e:
            raise ValidationError("Vul een versienummer in, zoals 3.1") from e


class ChangeSecurityKeyNameForm(StripWhitespaceForm):
    security_key_name = GovukTextInputField(
        "Naam van de sleutel",
        validators=[
            DataRequired(message="Voer de naam in van de sleutel"),
            MustContainAlphanumericCharacters(thing="de naam van de sleutel"),
            Length(max=255, thing="de naam van de sleutel"),
        ],
    )


def markup_for_crest_or_insignia(filename):
    return Markup(
        f"""
        <img
            src="{asset_fingerprinter.get_url(f"images/branding/insignia/{filename}")}"
            alt=""
            class="email-branding-crest-or-insignia"
        >
    """
    )


def markup_for_coloured_stripe(colour):
    return Markup(
        f"""
        <span
            class="email-branding-coloured-stripe"
            style="background: {colour};"
        ></span>
    """
    )


class GovernmentIdentityCoatOfArmsOrInsignia(StripWhitespaceForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.coat_of_arms_or_insignia.choices = [
            (name, markup_for_crest_or_insignia(f"{name}.png") + name)
            for name in sorted(get_government_identity_system_crests_or_insignia())
        ]

    coat_of_arms_or_insignia = GovukRadiosField(
        "Een wapen of of insigne",
        thing="een wapen of isnigne",
    )


class GovernmentIdentityColour(StripWhitespaceForm):
    def __init__(self, *args, crest_or_insignia_image_filename, **kwargs):
        super().__init__(*args, **kwargs)
        self.colour.choices = [
            (
                colour,
                (
                    markup_for_coloured_stripe(colour)
                    + markup_for_crest_or_insignia(crest_or_insignia_image_filename)
                    + name
                ),
            )
            for name, colour in GOVERNMENT_IDENTITY_SYSTEM_COLOURS.items()
        ]

    colour = GovukRadiosField(
        "Kleir voor de streep",
        thing="een kleur voor de streep",
    )


class SetAuthTypeForm(StripWhitespaceForm):
    sign_in_method = GovukRadiosField(
        "Inlogmethode",
        choices=(
            (SIGN_IN_METHOD_TEXT, "SMS-code"),
            (SIGN_IN_METHOD_TEXT_OR_EMAIL, "E-maillink or SMS-code"),
        ),
    )


class SetEmailAuthForUsersForm(StripWhitespaceForm):
    def __init__(self, all_service_users=None, *args, **kwargs):
        super().__init__(*args, **kwargs)

        if all_service_users is not None:
            self.users.all_service_users = all_service_users
            self.users.choices = sorted(
                [(user.id, user.email_address if user.is_invited_user else user.name) for user in all_service_users],
                key=lambda t: t[1].lower(),
            )

    users = GovukCheckboxesField("Kies wie er kunnen inloggen met een e-maillink")


class PlatformAdminSearchForm(StripWhitespaceForm):
    search = GovukSearchField(
        "Zoek",
        validators=[NotifyDataRequired(thing="een zoekterm")],
    )


class PlatformAdminUsersListForm(StripWhitespaceForm):
    created_from_date = GovukDateField("Aangemaakt (van)", thing="een startdatum", validators=[Optional()])
    created_to_date = GovukDateField("Aangemaakt (tot)", thing="een einddatum", validators=[Optional()])
    logged_from_date = GovukDateField("Ingelogd (van)", thing="een startdatum", validators=[Optional()])
    logged_to_date = GovukDateField("Ingelogd (tot)", thing="een einddatum", validators=[Optional()])

    take_part_in_research = GovukRadiosField(
        label="Onderzoek opt-in",
        choices=[("yes", "Ja"), ("no", "Nee")],
        validators=[Optional()],
    )

    permissions_field = GovukCheckboxesField(
        "Rechten",
        filters=[partial(filter_by_permissions, permissions=permission_options)],
        choices=list(permission_options),
        param_extensions={"hint": {"text": "Selecteer de rechten waarop u wilt filteren"}},
    )

    custom_field_order: tuple = (
        "permissions_field",
        "created_from_date",
        "created_to_date",
        "logged_from_date",
        "logged_to_date",
        "take_part_in_research",
    )

    def validate(self, extra_validators=None):
        if not (
            self.created_from_date.data
            or self.created_to_date.data
            or self.logged_from_date.data
            or self.logged_to_date.data
            or self.take_part_in_research.data
            or self.permissions_field.data
        ):
            self.form_errors = ("U moet ten minste een filteroptie gebruiken",)
            return False

        if self.created_from_date.data and self.created_to_date.data:
            if self.created_from_date.data > self.created_to_date.data:
                self.created_to_date.errors = (
                    "De 'aangemaakt (van)' datum moet plaatsvinden voor 'aangemaakt (tot)' datum",
                )
                return False

        if self.logged_from_date.data and self.logged_to_date.data:
            if self.logged_from_date.data > self.logged_to_date.data:
                self.logged_to_date.errors = (
                    "De 'ingelogd (van)' datum moet plaatsvinden voor 'ingelogd (tot)' datum",
                )
                return False

        return super().validate(extra_validators=extra_validators)


class ServiceEligibleForFreeAllowanceForm(StripWhitespaceForm):
    is_unique = GovukRadiosField(
        label="Is de service uniek?",
        choices=[("yes", "Ja"), ("no", "Nee"), ("unsure", "Weet ik niet")],
        validators=[DataRequired(message="Selecteer ‘Ja’ als de service uniek is")],
    )

    def __init__(self, service_name, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.is_unique.label.text = f"Is ‘{service_name}’ uniek?"


class ServiceGoLiveDecisionForm(OnOffSettingForm):
    rejection_reason = GovukTextareaField("Vul de reden in voor uw beslissing")

    def validate(self, *args, **kwargs):
        if self.enabled.data is False:
            self.rejection_reason.validators = [
                NotifyDataRequired(thing="een reden"),
            ]

        return super().validate(*args, **kwargs)


class JoinServiceForm(StripWhitespaceForm):
    def __init__(self, users, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.users.choices = [(user.id, user.name) for user in users]

        self.users.param_extensions["items"] = [
            {
                "hint": {
                    "text": (
                        f"Op het laatst Notify gebruikt op: {format_date_human(user.logged_in_at)}"
                        if user.logged_in_at
                        else "Nooit Notify gebruikt"
                    )
                }
            }
            for user in users
        ]

    users = GovukCheckboxesField(
        "Selecteer ten minste 1 teamgenoot die het verzoek kan accepteren",
        validators=[DataRequired(message="Selecteer ten minste 1 persoon")],
        param_extensions={
            "fieldset": {
                "legend": {
                    # This removes the `govuk-fieldset__legend--s` class, thereby
                    # making the form label font regular weight, not bold
                    "classes": "",
                },
            }
        },
    )
    reason = GovukTextareaField("Vertel hen waarom u toegang wil tot deze service")


class CopyTemplateForm(StripWhitespaceForm, TemplateNameMixin):
    template_id = HiddenField(
        "Het sjabloon ID om te kopieren", validators=[NotifyDataRequired(thing="het sjabloon ID om te kopieren")]
    )
    parent_folder_id = HiddenField("Het map ID om dit sjabloon naartoe te plakken")


class ProcessUnsubscribeRequestForm(StripWhitespaceForm):
    report_has_been_processed = GovukCheckboxField("Markeer als voltooid")

    def __init__(self, is_a_batched_report, report_completed, *args, **kwargs):
        self.report_completed = report_completed
        super().__init__(*args, **kwargs)

        if is_a_batched_report:
            self.report_has_been_processed.param_extensions = {
                "items": [
                    {
                        "hint": {"text": "Ik heb deze ontvangers uitgeschreven van de mailinglijst"},
                        "classes": "govuk-checkboxes__item--single-with-hint",
                    },
                ]
            }
        else:
            self.report_has_been_processed.param_extensions = {
                "items": [
                    {
                        "hint": {"text": "U kunt dit niet doen totdat u het rapport hebt gedownload"},
                        "disabled": True,
                        "classes": "govuk-checkboxes__item--single-with-hint",
                    },
                ]
            }

    def validate_report_has_been_processed(self, field):
        if not field.data and not self.report_completed:
            raise ValidationError(
                "Er is een probleem. U moet bevestigen dat u de e-mailadressen van uw mailinglijst hebt verwijderd."
            )

        if field.data and self.report_completed:
            raise ValidationError("Er is een probleem. U hebt het rapport reeds gemarkeerd als voltooid")


class TemplateEmailFilesUploadForm(StripWhitespaceForm):
    def __init__(self, *args, service_id, template, **kwargs):
        self.existing_file_names = template.filenames
        self.placeholders_in_subject = UtilsField(template._subject).placeholders
        self.service_id = service_id
        self.template_id = template.id
        super().__init__(*args, **kwargs)

    allowed_file_formats = {
        "CSV": ("csv",),
        "image": (
            "jpeg",
            "jpg",
            "png",
        ),
        "Microsoft Excel Spreadsheet": ("xlsx",),
        "Microsoft Word Document": (
            "doc",
            "docx",
        ),
        "PDF": ("pdf",),
        "text": ("json", "odt", "rtf", "txt"),
    }
    allowed_file_extensions = tuple(chain(*allowed_file_formats.values()))

    file = FileField(
        "Voeg een bestand toe",
        validators=[
            DataRequired(message="U moet een bestand uploaden om te versturen"),
            DocumentDownloadFileValidator(),
            FileSize(
                max_size=2 * 1_024 * 1_024,
                message="Het bestand moet kleiner zijn dan 2MB",
            ),
            NoBracketsInFileName(),
        ],
    )

    def validate_file(self, field):  # noqa: C901
        from flask import current_app

        if field.errors:
            return

        # Carry out a preliminary file name length checks
        if (length := len(field.data.filename)) > 100:
            raise ValidationError(
                f"Bestandsnaam mag niet langer zijn dan 100 tekens (‘{field.data.filename}’ is {length} tekens)"
            )

        if field.data.filename in self.existing_file_names:
            raise ValidationError(f"Uw sjabloon heeft al een bestand met de naam ‘{field.data.filename}’")

        if field.data.filename in self.placeholders_in_subject:
            raise ValidationError(
                f"U kunt geen bestand in het onderwerp van een sjabloon plaatsen "
                f"– verwijder (({field.data.filename})) of hernoem uw bestand"
            )

        if len(field.data.read()) == 0:
            raise ValidationError("Uw bestand is leeg – controleer uw bestand en probeer het opnieuw")
        field.data.seek(0)

        # hand off file to document download api to perform further validation checks,
        # antivirus scan and determination of the file mimetype
        try:
            document_download_api_client.file_check_and_antivirus_scan(
                service_id=self.service_id, file_name=field.data.filename, file_bytes=field.data.read()
            )
            field.data.seek(0)  # reset for subsequent file scans ie during S3 upload
        except DocumentDownloadError as e:
            raise ValidationError(_document_download_error_message_nl(e.message)) from e

        if Spreadsheet.can_handle(field.data.filename):
            try:
                too_many_email_addresses = Spreadsheet.from_file(
                    BytesIO(bytes(field.data.read())),
                    filename=field.data.filename,
                ).contains_many_email_addresses()
            except (UnicodeDecodeError, BadZipFile, XLRDError) as e:
                raise ValidationError("Notify kan dit bestand niet lezen – probeer een ander bestandstype") from e
            except SoftRequestHandlingTimeout as e:
                raise ValidationError(
                    "Het verwerken van uw bestand duurde te lang – probeer het opnieuw, of verwijder werkbladen, "
                    "kolommen of rijen die u niet nodig heeft"
                ) from e
            except XLDateError as e:
                raise ValidationError("Notify kan dit bestand niet lezen – sla het op als CSV-bestand") from e
            except Spreadsheet.TooManyColumnsError as e:
                raise ValidationError(
                    "Uw bestand heeft te veel kolommen (Notify kan maximaal 1.000 kolommen controleren)"
                ) from e
            except Spreadsheet.TooManyRowsError as e:
                raise ValidationError(
                    "Uw bestand heeft te veel rijen (Notify kan maximaal 100.000 rijen tegelijk controleren)"
                ) from e
            finally:
                field.data.seek(0)  # reset just in case

            if too_many_email_addresses:
                current_app.logger.warning(
                    "Too many email addresses in %s uploaded to template %s",
                    field.data.filename,
                    self.template_id,
                    exc_info=True,
                    extra={
                        "file_name": field.data.filename,
                        "template_id": self.template_id,
                    },
                )
                raise ValidationError(
                    "Uw bestand bevat te veel e-mailadressen. Als u een lijst met ontvangers wilt uploaden, "
                    "ga dan terug naar uw sjabloon en kies ‘Klaar om te versturen’"
                )


# [NOTIFYNL] document-download-api (and its admin client, for a 413) return English errors;
# show the ones we know in Dutch and fall back to the original message otherwise.
_DOCUMENT_DOWNLOAD_ERRORS_NL = {
    "The file must be smaller than 2MB": "Het bestand moet kleiner zijn dan 2MB",
    "File did not pass the virus scan": "Het bestand heeft de virusscan niet doorstaan",
    "Document must not be empty": "Uw bestand is leeg – controleer uw bestand en probeer het opnieuw",
}


def _document_download_error_message_nl(message):
    if message and message.startswith("Unsupported file type"):
        return "Dit bestandstype is niet toegestaan"
    return _DOCUMENT_DOWNLOAD_ERRORS_NL.get(message, message)


class TemplateEmailFileLinkTextForm(StripWhitespaceForm):
    link_text = GovukTextInputField("Linktekst (optioneel)")


class TemplateEmailFileRetentionPeriodForm(StripWhitespaceForm):
    retention_period = GovukIntegerField(
        label="Aantal weken beschikbaar voor ontvangers",
        things="het aantal weken",
        validators=[
            NotifyDataRequired(thing="een aantal weken"),
            validators.NumberRange(min=1, max=78, message="Het aantal weken moet tussen 1 en 78 liggen"),
        ],
        param_extensions={"hint": {"text": "Moet tussen 1 en 78 weken zijn"}},
    )


class DocumentDownloadConfirmEmailAddressForm(StripWhitespaceForm):
    def __init__(self, *args, current_user_email_address, service_name, **kwargs):
        self.current_user_email_address = current_user_email_address
        self.service_name = service_name
        super().__init__(*args, **kwargs)

    email_address = GovukEmailField(
        "E-mailadres",
        validators=[
            NotifyDataRequired(thing="e-mailadres"),
        ],
    )

    def validate_email_address(self, field):
        if self.email_address.data is None:
            return
        try:
            validate_email_address(self.email_address.data)
        except InvalidEmailError as e:
            raise ValidationError("Geen geldig e-mailadres") from e

        if format_email_address(self.email_address.data) != format_email_address(self.current_user_email_address):
            raise ValidationError(
                Markup(
                    "Dit is niet het e-mailadres waar het bestand naartoe is gestuurd.<br><br>"
                    f"Voer het e-mailadres in waar {self.service_name} het bestand naartoe heeft gestuurd "
                    "om te bevestigen dat het bestand voor u bedoeld was."
                )
            )


### [NotifyNL] organisation letter provider ###########################################################################
# Shown in the secret fields of a letter endpoint instead of the stored secret, which the API never returns: leaving it
# keeps the stored secret, as long as the endpoint's URLs don't change
LETTER_ENDPOINT_DUMMY_SECRET = "secret_set"
LETTER_ENDPOINT_AUTH_FIELDS = {
    "basic": ("username", "password"),
    "api_key": ("api_key_header", "api_key"),
    "oauth": ("token_endpoint", "client_id", "client_secret", "scope"),
}
LETTER_ENDPOINT_SECRET_FIELDS = {"password", "api_key", "client_secret"}
# how the error messages refer to each required field
LETTER_ENDPOINT_FIELD_NAMES = {
    "username": "de gebruikersnaam",
    "password": "het wachtwoord",
    "api_key_header": "de naam van de header",
    "api_key": "de API-sleutel",
    "token_endpoint": "de token-URL",
    "client_id": "de client-ID",
    "client_secret": "het client secret",
}
LETTER_ENDPOINT_URL_CREDENTIALS_MESSAGE = (
    "Zet geen gebruikersnaam of wachtwoord in het adres: vul die in bij de inloggegevens"
)
# an HTTP header name (RFC 9110 token), and not one the request itself depends on (as checked by the API)
LETTER_ENDPOINT_HEADER_PATTERN = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]{1,100}")
LETTER_ENDPOINT_RESERVED_HEADERS = {
    "connection",
    "content-length",
    "content-type",
    "host",
    "idempotency-key",
    "transfer-encoding",
    "user-agent",
}


class OrganisationLetterProviderForm(StripWhitespaceForm):
    provider = GovukRadiosField(
        "Via welke printleverancier verstuurt NotifyNL de brieven van uw organisatie?",
        choices=[
            ("pingen", "Pingen"),
            ("rest-endpoint", "Een eigen printleverancier"),
        ],
        thing="een printleverancier",
        param_extensions={
            "items": [
                {"hint": {"text": "De standaard printleverancier van NotifyNL."}},
                {"hint": {"text": "Uw organisatie heeft een contract met een printleverancier met een REST-endpoint."}},
            ]
        },
    )


class OrganisationLetterEndpointForm(StripWhitespaceForm):
    def __init__(self, *args, stored=None, allow_insecure=False, **kwargs):
        # stored: the organisation's current REST endpoint (from the API, without secrets), if it has one
        self.stored = stored or {}
        self.allow_insecure = allow_insecure
        super().__init__(*args, **kwargs)

    endpoint_url = GovukTextInputField("Endpoint-URL")
    address_placement = GovukRadiosField(
        "Waar staat het adres op de brieven?",
        choices=[
            ("50mm", "50 mm vanaf de bovenkant"),
            ("60mm", "60 mm vanaf de bovenkant"),
        ],
        thing="waar het adres staat",
    )
    mark_delivered_on_acceptance = GovukCheckboxField(
        "Brieven als bezorgd markeren zodra uw printleverancier ze aanneemt",
        param_extensions={
            "items": [
                {
                    "hint": {
                        "text": "Alleen voor een printleverancier die geen status terugstuurt naar de callbackUrl. "
                        "Anders blijven brieven op ‘Geaccepteerd door de printleverancier’ staan."
                    },
                    "classes": "govuk-checkboxes__item--single-with-hint",
                }
            ],
        },
    )
    auth_method = GovukRadiosField(
        "Hoe logt NotifyNL in bij uw printleverancier?",
        choices=[
            ("basic", "Met een gebruikersnaam en wachtwoord (Basic)"),
            ("api_key", "Met een API-sleutel in een header"),
            ("oauth", "Met OAuth 2.0 (client credentials)"),
        ],
        thing="hoe NotifyNL inlogt",
    )
    username = GovukTextInputField("Gebruikersnaam")
    password = GovukPasswordField("Wachtwoord")
    api_key_header = GovukTextInputField("Naam van de header", default="X-Api-Key")
    api_key = GovukPasswordField("API-sleutel")
    token_endpoint = GovukTextInputField("Token-URL")
    client_id = GovukTextInputField("Client-ID")
    client_secret = GovukPasswordField("Client secret")
    scope = GovukTextInputField("Scope (optioneel)")

    def validate_endpoint_url(self, field):
        if error := self._url_error(field.data, "Vul de endpoint-URL in"):
            raise ValidationError(error)

    def validate(self, *args, **kwargs):
        valid = super().validate(*args, **kwargs)
        auth_method = self.auth_method.data
        if auth_method not in LETTER_ENDPOINT_AUTH_FIELDS:
            return False

        for name in LETTER_ENDPOINT_AUTH_FIELDS[auth_method]:
            field = getattr(self, name)
            if name == "token_endpoint":
                if error := self._url_error(field.data, "Vul de token-URL in"):
                    valid = self._add_error(field, error)
            elif name in LETTER_ENDPOINT_SECRET_FIELDS:
                if error := self._secret_error(name):
                    valid = self._add_error(field, error)
            elif name in LETTER_ENDPOINT_FIELD_NAMES and not field.data:
                valid = self._add_error(field, f"Vul {LETTER_ENDPOINT_FIELD_NAMES[name]} in")

        header = self.api_key_header.data
        if (
            auth_method == "api_key"
            and header
            and (
                not LETTER_ENDPOINT_HEADER_PATTERN.fullmatch(header)
                or header.lower() in LETTER_ENDPOINT_RESERVED_HEADERS
            )
        ):
            valid = self._add_error(self.api_key_header, "Deze naam kan niet als header worden gebruikt")
        return valid

    @property
    def stored_secrets_can_be_kept(self):
        """Stored secrets are only kept while they keep going to the same place (the API enforces this too)."""
        stored_auth_config = self.stored.get("auth_config") or {}
        return bool(
            self.stored.get("has_credentials")
            and self.stored.get("auth_method") == self.auth_method.data
            and self.stored.get("endpoint_url") == self.endpoint_url.data
            and (
                self.auth_method.data != "oauth" or stored_auth_config.get("token_endpoint") == self.token_endpoint.data
            )
        )

    def api_data(self):
        auth_method = self.auth_method.data
        auth_config = {}
        for name in LETTER_ENDPOINT_AUTH_FIELDS[auth_method]:
            value = getattr(self, name).data
            # the API keeps the stored secret when it gets an empty one
            auth_config[name] = "" if value == LETTER_ENDPOINT_DUMMY_SECRET else value
        data = {
            "provider": "rest-endpoint",
            "endpoint_url": self.endpoint_url.data,
            "auth_method": auth_method,
            "auth_config": auth_config,
        }
        if self.address_placement is not None:  # not on the test endpoint's form
            data["address_placement"] = self.address_placement.data
        if self.mark_delivered_on_acceptance is not None:  # nor is this
            data["mark_delivered_on_acceptance"] = self.mark_delivered_on_acceptance.data
        return data

    def add_api_error(self, message):
        """Show an error the API gave when saving, for checks the admin can't do itself (like resolving hosts)."""
        message = str(message)
        token_endpoint = self.token_endpoint.data if self.auth_method.data == "oauth" else None
        url_field = self.token_endpoint if token_endpoint and token_endpoint in message else self.endpoint_url
        if "private or internal address" in message or "cannot be resolved" in message:
            self._add_error(url_field, "NotifyNL kan dit adres niet gebruiken: het is onbekend of intern")
        elif "must use https" in message:
            self._add_error(url_field, "Het adres moet met https:// beginnen")
        elif "must not contain credentials" in message:
            self._add_error(url_field, LETTER_ENDPOINT_URL_CREDENTIALS_MESSAGE)
        elif "API key header" in message:
            self._add_error(self.api_key_header, "Deze naam kan niet als header worden gebruikt")
        elif "entered again" in message:
            for name in LETTER_ENDPOINT_AUTH_FIELDS[self.auth_method.data]:
                if name in LETTER_ENDPOINT_SECRET_FIELDS:
                    self._add_error(getattr(self, name), self._reenter_message(name))
        else:
            # also shown when testing, so it doesn't say anything was being saved
            self._add_error(self.endpoint_url, f"Deze instellingen kunnen niet worden gebruikt: {message}")

    def _url_error(self, url, missing_message):
        if not url:
            return missing_message
        try:
            parts = urlsplit(url)
            hostname = parts.hostname
        except ValueError:
            hostname = None
        else:
            if parts.scheme not in (("https", "http") if self.allow_insecure else ("https",)):
                return "Het adres moet met https:// beginnen"
            if parts.username or parts.password:
                return LETTER_ENDPOINT_URL_CREDENTIALS_MESSAGE
        if not hostname:
            return "Vul een volledig adres in, zoals https://print.voorbeeld.nl/brieven"
        return None

    def _secret_error(self, name):
        value = getattr(self, name).data
        if value == LETTER_ENDPOINT_DUMMY_SECRET:
            if self.stored_secrets_can_be_kept:
                return None
            if self.stored.get("has_credentials"):
                return self._reenter_message(name)
        if not value or value == LETTER_ENDPOINT_DUMMY_SECRET:
            return f"Vul {LETTER_ENDPOINT_FIELD_NAMES[name]} in"
        return None

    @staticmethod
    def _reenter_message(name):
        thing = LETTER_ENDPOINT_FIELD_NAMES[name]
        return f"Vul {thing} opnieuw in: inloggegevens worden niet bewaard als een URL verandert"

    @staticmethod
    def _add_error(field, message):
        field.errors = [*field.errors, message]
        return False


class OrganisationTestLetterEndpointForm(OrganisationLetterEndpointForm):
    """
    The endpoint for letters sent with test and team keys: the live endpoint's form without the address placement
    (test letters are laid out like live ones) and the delivered-on-acceptance setting, saved as an endpoint on its
    own, not as the letter provider.
    """

    # WTForms drops a field a subclass sets to None; the test endpoint has neither of these live-only settings
    address_placement = None
    mark_delivered_on_acceptance = None

    def api_data(self):
        data = super().api_data()
        del data["provider"]
        return data


########################################################################################################################


class MessageboxCpaUploadForm(StripWhitespaceForm):
    purpose = GovukRadiosField(
        "Waarvoor is deze CPA?",
        choices=[
            ("live", "Live: berichten van live API-sleutels naar de productieomgeving van Logius"),
            ("team", "Team: berichten van team-API-sleutels naar de pre-productieomgeving van Logius"),
        ],
        thing="waarvoor de CPA is",
    )
    file = FileField_wtf(
        "CPA (XML-bestand)",
        validators=[
            DataRequired(message="Kies een XML-bestand"),
            FileAllowed(["xml"], "Kies een XML-bestand"),
            FileSize(max_size=1_000_000, message="Het bestand mag niet groter zijn dan 1 MB"),
        ],
    )


class MessageboxCpaUploadConfirmForm(StripWhitespaceForm):
    # the CPA from the upload step, sent along again: notifynl-api checks it again before inserting it
    cpa_xml = HiddenField(validators=[DataRequired()])
    purpose = HiddenField(validators=[DataRequired()])


class MessageboxCpaSelectForm(StripWhitespaceForm):
    def __init__(self, cpa_ids, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.cpa_id.choices = [(cpa_id, cpa_id) for cpa_id in cpa_ids]

    cpa_id = GovukRadiosField("Welke CPA?", thing="een CPA")
    message_type = GovukTextInputField(
        "BerichtType",
        # notifynl-api stores at most 255 characters
        validators=[
            DataRequired(message="Vul het BerichtType in"),
            Length(max=255, message="Het BerichtType mag niet langer zijn dan 255 tekens"),
        ],
        param_extensions={
            "hint": {
                "text": (
                    "Het BerichtType dat in het Berichtenbox Leveranciersportaal voor deze Logius-omgeving is "
                    "aangemaakt. Een BerichtType in het API-verzoek gaat hier altijd voor."
                )
            }
        },
    )


class MessageboxCpaSelectConfirmForm(StripWhitespaceForm):
    cpa_id = HiddenField(validators=[DataRequired()])
    message_type = HiddenField(validators=[DataRequired()])
