from unittest.mock import ANY

import pytest
from flask import url_for

from tests.conftest import ORGANISATION_ID, SERVICE_ONE_ID


@pytest.mark.parametrize(
    "brand_type, expected_name",
    (
        ("org", "some alt text"),
        ("both", "Rijkshuisstijl and some alt text"),
    ),
)
def test_POST_email_branding_set_alt_text_creates_branding_adds_to_pool_and_redirects(
    client_request,
    service_one,
    mock_get_organisation,
    mock_create_email_branding,
    mock_get_email_branding_name_for_alt_text,
    active_user_with_permissions,
    mock_update_service,
    fake_uuid,
    mocker,
    brand_type,
    expected_name,
):
    service_one["organisation"] = ORGANISATION_ID
    mock_flash = mocker.patch("app.main.views_nl.service_settings.branding.flash")
    mocker.patch(
        "app.main.views_nl.service_settings.branding.logo_client.save_permanent_logo",
        return_value="permanent-example.png",
    )
    mocker.patch(
        "app.main.views_nl.service_settings.branding._should_set_default_org_email_branding",
        return_value=False,
    )
    mocker.patch(
        "app.organisations_client.add_brandings_to_email_branding_pool",
        return_value=None,
    )
    client_request.post(
        "main.email_branding_set_alt_text",
        service_id=service_one["id"],
        brand_type=brand_type,
        logo="example.png",
        _data={"alt_text": "some alt text"},
        _expected_status=302,
        _expected_redirect=url_for("main.service_settings", service_id=SERVICE_ONE_ID),
    )
    mock_flash.assert_called_once_with(
        "Uw e-mailhuisstijl is gewijzigd. Stuur uzelf een e-mail om te controleren of alles er goed uitziet.",
        "default_with_tick",
    )


@pytest.mark.parametrize(
    "email_branding_data",
    (
        {},
        {"brand_type": "org"},
        {"brand_type": "org_banner", "colour": "#abcdef"},
    ),
)
def test_POST_email_branding_upload_logo_success(
    client_request,
    service_one,
    email_branding_data,
    mocker,
):
    antivirus_mock = mocker.patch("app.extensions.antivirus_client.scan", return_value=True)
    mock_save_temporary = mocker.patch(
        "app.main.views_nl.service_settings.branding.logo_client.save_temporary_logo", return_value="my-logo-path"
    )

    mocker.patch.dict(
        "flask.current_app.config", {"EMAIL_BRANDING_MIN_LOGO_HEIGHT_PX": 1, "EMAIL_BRANDING_MAX_LOGO_WIDTH_PX": 1}
    )

    client_request.post(
        "main.email_branding_upload_logo",
        _data={"logo": (open("tests/test_img_files/small-but-perfectly-formed.png", "rb"), "logo.png")},
        service_id=service_one["id"],
        **email_branding_data,
        _expected_redirect=url_for(
            "main.email_branding_set_alt_text",
            service_id=service_one["id"],
            **email_branding_data,
            logo="my-logo-path",
        ),
    )

    assert antivirus_mock.call_count == 1
    assert mock_save_temporary.call_args_list == [
        mocker.call(
            mocker.ANY,
            logo_type="email",
        )
    ]


def test_POST_email_branding_set_alt_text_creates_branding_and_redirects_if_service_has_no_org(
    client_request,
    service_one,
    mock_create_email_branding,
    mock_get_email_branding_name_for_alt_text,
    active_user_with_permissions,
    mock_update_service,
    fake_uuid,
    mocker,
):
    mock_save_permanent = mocker.patch(
        "app.main.views_nl.service_settings.branding.logo_client.save_permanent_logo",
        return_value="permanent-example.png",
    )
    mock_set_default_org_email_branding = mocker.patch(
        "app.main.views_nl.service_settings.branding._should_set_default_org_email_branding"
    )
    mock_add_to_branding_pool = mocker.patch("app.organisations_client.add_brandings_to_email_branding_pool")

    client_request.post(
        "main.email_branding_set_alt_text",
        service_id=service_one["id"],
        brand_type="org",
        logo="example.png",
        _data={"alt_text": "some alt text"},
        _expected_status=302,
        _expected_redirect=url_for("main.service_settings", service_id=SERVICE_ONE_ID),
    )
    mock_create_email_branding.assert_called_once_with(
        logo="permanent-example.png",
        name="some alt text",
        alt_text="some alt text",
        text=None,
        colour=None,
        brand_type="org",
        height=None,
        alignment="left",
        created_by_id=active_user_with_permissions["id"],
    )
    assert not mock_add_to_branding_pool.called
    assert not mock_set_default_org_email_branding.called
    mock_update_service.assert_called_once_with(
        service_one["id"],
        email_branding=fake_uuid,
    )
    assert mock_save_permanent.call_args_list == [
        mocker.call(
            "example.png",
            logo_type="email",
            logo_key_extra="some alt text",
        )
    ]


def test_POST_email_branding_set_alt_text_creates_branding_sets_org_default_if_appropriate(
    client_request,
    service_one,
    mock_create_email_branding,
    mock_get_email_branding_name_for_alt_text,
    active_user_with_permissions,
    mock_update_service,
    mock_get_organisation,
    mock_get_organisation_services,
    mock_update_organisation,
    fake_uuid,
    mocker,
):
    service_one["organisation"] = ORGANISATION_ID
    mock_save_permanent = mocker.patch(
        "app.main.views_nl.service_settings.branding.logo_client.save_permanent_logo",
        return_value="permanent-example.png",
    )
    mock_should_set_default_org_email_branding = mocker.patch(
        "app.main.views_nl.service_settings.branding._should_set_default_org_email_branding", return_value=True
    )
    mock_add_to_branding_pool = mocker.patch(
        "app.organisations_client.add_brandings_to_email_branding_pool", return_value=None
    )
    client_request.post(
        "main.email_branding_set_alt_text",
        service_id=service_one["id"],
        brand_type="org",
        logo="example.png",
        branding_choice="organisation",
        _data={"alt_text": "some alt text"},
        _expected_status=302,
        _expected_redirect=url_for("main.service_settings", service_id=SERVICE_ONE_ID),
    )
    mock_create_email_branding.assert_called_once_with(
        logo="permanent-example.png",
        name="some alt text",
        alt_text="some alt text",
        text=None,
        colour=None,
        brand_type="org",
        height=None,
        alignment="left",
        created_by_id=active_user_with_permissions["id"],
    )
    mock_add_to_branding_pool.assert_called_once_with(service_one["organisation"], [fake_uuid])
    mock_should_set_default_org_email_branding.assert_called_once_with("organisation")
    mock_update_organisation.assert_called_once_with(
        ORGANISATION_ID, cached_service_ids=ANY, email_branding_id=fake_uuid
    )
    assert mock_save_permanent.call_args_list == [
        mocker.call(
            "example.png",
            logo_type="email",
            logo_key_extra="some alt text",
        )
    ]
