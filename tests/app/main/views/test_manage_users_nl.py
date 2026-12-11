import pytest
from freezegun import freeze_time
from notifications_python_client.errors import HTTPError

from app.models.user import User
from tests.conftest import SERVICE_ONE_ID, create_service_one_admin, create_service_one_user, normalize_spaces


def test_download_csv_of_users(
    client_request,
    mocker,
    mock_get_invites_for_service,
    service_one,
    active_user_view_permissions,
    active_caseworking_user,
):
    mocker.patch(
        "app.models.user.Users._get_items",
        return_value=[active_user_view_permissions, active_caseworking_user],
    )

    response = client_request.get_response("main.manage_users_download", service_id=SERVICE_ONE_ID)

    assert response.get_data(as_text=True) == (
        'E-mailadres,Naam,"Instellingen, team en gebruik beheren",Dashboard bekijken,Berichten versturen,'
        "Sjablonen toevoegen en bewerken,API-integratie beheren,Aanmeldmethode,Servicenaam,Organisatienaam\r\n"
        "caseworker@example.gov.uk,Test User,Nee,Nee,Ja,Nee,Nee,SMS-code,service one,\r\n"
        "test@user.gov.uk,Test User With Permissions,Nee,Ja,Nee,Nee,Nee,SMS-code,service one,\r\n"
        "user_0@testnotify.gov.uk,(uitgenodigd),Ja,Ja,Ja,Nee,Ja,SMS-code,service one,\r\n"
        "user_1@testnotify.gov.uk,(uitgenodigd),Ja,Ja,Ja,Nee,Ja,SMS-code,service one,\r\n"
        "user_2@testnotify.gov.uk,(uitgenodigd),Ja,Ja,Ja,Nee,Ja,SMS-code,service one,\r\n"
        "user_3@testnotify.gov.uk,(uitgenodigd),Ja,Ja,Ja,Nee,Ja,SMS-code,service one,\r\n"
        "user_4@testnotify.gov.uk,(uitgenodigd),Ja,Ja,Ja,Nee,Ja,SMS-code,service one,\r\n"
    )

    client_request.login(active_user_view_permissions)
    client_request.get_response(
        "main.manage_users_download",
        service_id=SERVICE_ONE_ID,
        _expected_status=403,
    )


@pytest.mark.parametrize(
    "user_is_gov_user, expected_error_msg",
    [
        (
            True,
            (
                "U kunt de rechten van dit teamlid niet wijzigen "
                "Uw dienst heeft ten minste 2 teamleden nodig: "
                "van uw organisatie "
                "met de rechten ‘Instellingen, team en gebruik beheren’ "
                "Voeg nieuwe teamleden toe of werk de rechten van uw team bij en probeer het daarna opnieuw."
            ),
        ),
        (
            False,
            (
                "U kunt de rechten van dit teamlid niet wijzigen "
                "Uw dienst heeft ten minste 2 teamleden nodig: "
                "van een overheidsorganisatie "
                "met de rechten ‘Instellingen, team en gebruik beheren’ "
                "Voeg nieuwe teamleden toe of werk de rechten van uw team bij en probeer het daarna opnieuw."
            ),
        ),
    ],
)
def test_edit_user_permissions_when_api_gives_error_that_permissions_cannot_be_changed(
    client_request,
    active_user_with_permissions,
    mock_get_users_by_service,
    mock_get_template_folders,
    mock_get_organisations,
    service_one,
    api_nongov_user_active,
    user_is_gov_user,
    expected_error_msg,
    mocker,
):
    active_user_with_permissions["email_address"] = "test@amsterdam.nl"
    mocker.patch(
        "app.models.user.User.set_permissions",
        side_effect=HTTPError(
            response=mocker.Mock(
                status_code=400,
                json={
                    "result": "error",
                    "message": "Cannot change user permissions - service would have too few users with manage_settings",
                },
            ),
            message="Cannot change user permissions - service would have too few users with manage_settings",
        ),
    )

    if not user_is_gov_user:
        client_request.login(api_nongov_user_active)
    else:
        client_request.login(active_user_with_permissions)

    page = client_request.post(
        "main.edit_user_permissions",
        service_id=service_one["id"],
        user_id=active_user_with_permissions["id"],
        _data={
            "email_address": "test@example.com",
            "manage_service": "y",
        },
        _follow_redirects=True,
    )

    assert normalize_spaces(page.select_one(".banner-dangerous").text) == expected_error_msg


@pytest.mark.parametrize(
    "user_is_gov_user, expected_error_msg",
    [
        (
            True,
            "Uw dienst heeft ten minste 2 teamleden nodig: van uw organisatie",
        ),
        (
            False,
            "Uw dienst heeft ten minste 2 teamleden nodig: van een overheidsorganisatie",
        ),
    ],
)
def test_remove_user_from_service_when_user_api_gives_error_x(
    client_request,
    active_user_with_permissions,
    service_one,
    mock_get_organisations,
    api_nongov_user_active,
    mock_get_invites_for_service,
    mock_get_template_folders,
    user_is_gov_user,
    expected_error_msg,
    mocker,
):
    active_user_with_permissions["email_address"] = "test@amsterdam.nl"
    mocker.patch(
        "app.models.user.Users._get_items",
        return_value=[active_user_with_permissions, api_nongov_user_active],
    )
    mocker.patch(
        "app.service_api_client.remove_user_from_service",
        side_effect=HTTPError(
            response=mocker.Mock(
                status_code=400,
                json={
                    "result": "error",
                    "message": "User cannot be removed from the service",
                },
            ),
            message="User cannot be removed from the service",
        ),
    )
    mock_event_handler = mocker.patch("app.main.views_nl.manage_users.Events.remove_user_from_service")

    if not user_is_gov_user:
        client_request.login(api_nongov_user_active)
    else:
        client_request.login(active_user_with_permissions)

    page = client_request.post(
        "main.remove_user_from_service",
        service_id=service_one["id"],
        user_id=active_user_with_permissions["id"],
        _follow_redirects=True,
    )
    error_message = normalize_spaces(page.select_one(".banner-dangerous").text)

    assert error_message.startswith("U kunt dit teamlid niet verwijderen")
    assert expected_error_msg in error_message
    assert not mock_event_handler.called


def test_download_csv_of_users_includes_organisation_name(
    client_request,
    mock_get_invites_for_service,
    mock_get_users_by_service,
    mock_get_service_organisation,
):
    response = client_request.get_response("main.manage_users_download", service_id=SERVICE_ONE_ID)

    assert response.get_data(as_text=True).splitlines()[1] == (
        "notify@digital.cabinet-office.gov.uk,Test User,Ja,Ja,Ja,Ja,Ja,SMS-code,service one,Test organisation"
    )


@freeze_time("2026-11-05 12:12:12")
def test_manage_users_shows_last_logged_in_date_when_service_does_not_have_email_auth_enabled(
    client_request,
    service_one,
    mock_get_invites_for_service,
    mock_get_template_folders,
    mock_get_organisations,
    mocker,
):
    user_one = create_service_one_admin(email_address="1@gov.uk", logged_in_at="2022-08-18 10:31:58.065679")
    user_two = create_service_one_user(email_address="2@gov.uk", logged_in_at="2026-01-18 10:31:58.065679")
    mocker.patch("app.models.user.Users._get_items", return_value=[user_one, user_two])

    page = client_request.get("main.manage_users", service_id=service_one["id"])
    sign_in_hint_text = page.select(".tick-cross__hint")

    assert normalize_spaces(sign_in_hint_text[0]) == "Laatst ingelogd 4 jaar geleden"
    assert normalize_spaces(sign_in_hint_text[1]) == "Laatst ingelogd 10 maanden geleden"


@freeze_time("2026-11-05 12:12:12")
def test_manage_users_shows_last_logged_in_date_when_service_has_email_auth_enabled(
    client_request,
    service_one,
    mock_get_invites_for_service,
    mock_get_template_folders,
    mock_get_organisations,
    mocker,
):
    service_one["permissions"].append("email_auth")

    user_one = create_service_one_admin(email_address="1@gov.uk", logged_in_at="2022-08-18 10:31:58.065679")
    user_two = create_service_one_user(email_address="2@gov.uk", logged_in_at="2026-01-18 10:31:58.065679")
    mocker.patch("app.models.user.Users._get_items", return_value=[user_one, user_two])

    page = client_request.get("main.manage_users", service_id=service_one["id"])
    sign_in_hint_text = page.select(".tick-cross__hint")

    # There's a newline character before the closing ")" which the tests need to account for, but when viewed on the
    # page this doesn't show, so visually appears as "ago)"
    assert normalize_spaces(sign_in_hint_text[0]) == "Logt in met een sms-code (laatst ingelogd 4 jaar geleden )"
    assert normalize_spaces(sign_in_hint_text[1]) == "Logt in met een sms-code (laatst ingelogd 10 maanden geleden )"


@freeze_time("2025-07-01 10:59:00.061258")
@pytest.mark.parametrize(
    "last_logged_in_at, signed_in_decription",
    [(None, "Deze persoon heeft nog nooit ingelogd"), ("2025-07-01 10:59:00", "Laatst ingelogd Zojuist")],
)
def test_edit_user_permissions_page_shows_last_signed_in_date(
    client_request,
    service_one,
    mock_get_invites_for_service,
    mock_get_template_folders,
    mock_get_users_by_service,
    last_logged_in_at,
    signed_in_decription,
    mocker,
):
    user_one = create_service_one_admin(email_address="1@gov.uk", logged_in_at=last_logged_in_at)
    mocker.patch("app.models.service.Service.get_team_member", return_value=User(user_one))

    page = client_request.get("main.edit_user_permissions", service_id=service_one["id"], user_id=user_one["id"])

    assert signed_in_decription in normalize_spaces(page.text)
