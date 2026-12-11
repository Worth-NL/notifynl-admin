from tests.conftest import normalize_spaces


def test_accepted_invite_when_other_user_already_logged_in(client_request, mock_check_org_invite_token):
    page = client_request.get(
        "main.accept_org_invite",
        token="thisisnotarealtoken",
        follow_redirects=True,
        _expected_status=403,
    )

    banner = normalize_spaces(page.select_one(".banner-dangerous").text)
    assert "Deze uitnodiging is voor een ander e-mailadres." in banner
    assert "Log uit en klik opnieuw op de link om de uitnodiging te accepteren." in banner
