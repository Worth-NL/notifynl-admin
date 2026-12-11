import json
from unittest.mock import PropertyMock


def test_complete_register_clears_session(client_request, platform_admin_user, mocker):
    with client_request.session_transaction() as session:
        session["webauthn_registration_state"] = "state"

    mocker.patch("app.user_api_client.create_webauthn_credential_for_user")
    mocker.patch("app.models.webauthn_credential.WebAuthnCredential.from_registration")

    client_request.login(platform_admin_user)
    client_request.post(
        "main.webauthn_complete_register",
        _data=json.dumps("public_key_credential"),
        _content_type="application/json",
        _expected_status=200,
    )

    with client_request.session_transaction() as session:
        assert "webauthn_registration_state" not in session
        assert session["_flashes"] == [
            (
                "default_with_tick",
                (
                    "Registratie voltooid. De volgende keer dat u inlogt bij Notify, "
                    "wordt u gevraagd uw beveiligingssleutel te gebruiken."
                ),
            )
        ]


def test_verify_webauthn_login_clears_old_session_data(
    client_request,
    mocker,
    mock_create_event,
    platform_admin_user,
):
    client_request.logout()
    mocker.patch("app.user_api_client.get_user", return_value=platform_admin_user)
    mocker.patch("app.main.views_nl.webauthn_credentials._verify_webauthn_authentication")
    mocker.patch("app.user_api_client.complete_webauthn_login_attempt", return_value=(True, None))
    mocker.patch("app.models.user.User.email_needs_revalidating", new_callable=PropertyMock, return_value=False)

    with client_request.session_transaction() as session:
        session["user_details"] = {"id": platform_admin_user["id"], "email": platform_admin_user["email_address"]}
        session["csrf_token"] = "old-csrf-token"

    client_request.post_response("main.webauthn_complete_authentication", _expected_status=200)

    with client_request.session_transaction() as session:
        assert "csrf_token" not in session
        assert session["user_id"] == platform_admin_user["id"]
