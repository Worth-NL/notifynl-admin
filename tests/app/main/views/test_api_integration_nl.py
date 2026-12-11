import uuid

import pytest
from flask import url_for
from freezegun import freeze_time

from tests.conftest import SERVICE_ONE_ID, create_user, normalize_spaces


@freeze_time("2026-09-14 12:00")
def test_should_show_api_keys_page_nl(
    client_request,
    mock_get_api_keys,
    mock_get_users_by_service,
    api_user_active,
    mocker,
):
    mocker.patch(
        "app.user_api_client.get_user",
        side_effect=[
            api_user_active,
            create_user(id=str(uuid.uuid4()), name="Gearchiveerde gebruiker", state="inactive"),
        ],
    )

    page = client_request.get("main.api_keys", service_id=SERVICE_ONE_ID)

    keys = {normalize_spaces(key.select_one(".api-key__name").text): key for key in page.select("li.api-key")}
    assert set(keys) == {"some key name", "another key name", "third key"}

    # The revoke link's accessible name stays "Intrekken <key name>" (as before the summary-list redesign)
    assert [normalize_spaces(link.text) for link in page.select("a.api-key__action-link")] == [
        "Intrekken some key name",
        "Intrekken third key",
    ]

    assert "Ingetrokken op" in normalize_spaces(keys["another key name"].select_one(".api-key__revoked").text)
    assert normalize_spaces(keys["some key name"].select_one(".api-key__type").text) == "Live – verzendt naar iedereen"
    assert normalize_spaces(keys["another key name"].select_one(".api-key__type").text) == (
        "Test – simuleert het verzenden van berichten"
    )
    assert normalize_spaces(keys["third key"].select_one(".api-key__type").text) == (
        "Team en gastenlijst – beperkt wie u kunt benaderen"
    )


LIVE_KEY = "Live – verstuurt naar iedereen"
TEAM_KEY = "Team en gastenlijst – beperkt naar wie je kunt sturen"
TEST_KEY = "Test – simuleert het versturen van berichten"
LETTER_HINT = "Brieven worden niet verstuurd, alleen gesimuleerd."
MESSAGEBOX_HINT = (
    "Berichtenboxberichten gaan naar de pre-productieomgeving van Logius en werken alleen met test-BSN’s van Logius."
)


@pytest.mark.parametrize(
    "restricted, permissions, expected_options",
    [
        (
            True,
            [],
            [(LIVE_KEY, "Niet beschikbaar omdat uw dienst in test modus is"), TEAM_KEY, TEST_KEY],
        ),
        (False, [], [LIVE_KEY, TEAM_KEY, TEST_KEY]),
        (False, ["letter"], [LIVE_KEY, (TEAM_KEY, LETTER_HINT), TEST_KEY]),
        (False, ["messagebox"], [LIVE_KEY, (TEAM_KEY, MESSAGEBOX_HINT), TEST_KEY]),
        (False, ["letter", "messagebox"], [LIVE_KEY, (TEAM_KEY, f"{LETTER_HINT} {MESSAGEBOX_HINT}"), TEST_KEY]),
    ],
)
def test_should_show_create_api_key_page(
    client_request,
    mocker,
    mock_get_api_keys,
    restricted,
    permissions,
    expected_options,
    service_one,
):
    service_one["restricted"] = restricted
    service_one["permissions"] = [
        permission for permission in service_one["permissions"] if permission not in {"letter", "messagebox"}
    ] + permissions
    mocker.patch("app.service_api_client.get_service", return_value={"data": service_one})

    page = client_request.get("main.create_api_key", service_id=SERVICE_ONE_ID)

    items = page.select(".govuk-radios__item")
    assert len(items) == len(expected_options)
    for item, option in zip(items, expected_options, strict=True):
        label, hint = option if isinstance(option, tuple) else (option, None)
        assert normalize_spaces(item.select_one(".govuk-label").text) == label
        assert (
            normalize_spaces(item.select_one(".govuk-hint").text) if item.select_one(".govuk-hint") else None
        ) == hint


def test_api_keys_page_empty_when_no_api_keys_set_up(
    client_request,
    api_user_active,
    mock_login,
    mock_get_no_api_keys,
    mock_has_permissions,
    mock_get_users_by_service,
):
    client_request.login(api_user_active)
    page = client_request.get("main.api_keys", service_id=SERVICE_ONE_ID)

    assert "U heeft nog geen API-sleutels aangemaakt" in page.text
    assert "Maak een API-sleutel aan" in page.text
    assert not page.select(".govuk-notification-banner")
    mock_get_no_api_keys.assert_called_once_with(SERVICE_ONE_ID)


@freeze_time("2026-10-21 12:00")
def test_api_keys_page_shows_api_keys_with_creation_and_usage_info(
    client_request,
    mock_get_api_keys,
    fake_uuid,
    mock_get_users_by_service,
    api_user_active,
    mocker,
):
    mocker.patch(
        "app.user_api_client.get_user",
        side_effect=[
            # First call is to authenticate the user viewing the page
            api_user_active,
            # Second call returns an archived user who is not longer in the team
            create_user(
                id=str(uuid.uuid4()),
                name="Archived user",
                state="inactive",
            ),
        ],
    )

    page = client_request.get("main.api_keys", service_id=SERVICE_ONE_ID)

    # show banner reminding users to rotate an API key
    assert normalize_spaces(page.select_one(".govuk-notification-banner").text) == (
        "Vervang uw API-sleutel "
        "Uw API-sleutel is ouder dan 12 maanden. "
        "Vervang deze sleutel minstens één keer per jaar of verwijder hem als u hem niet meer nodig heeft."
    )

    # fmt: off
    # show list of api keys, who created them, and when they were last used
    assert [normalize_spaces(item.text) for item in page.select("ul.api-key-list li")] == [
        (
            "another key name "
            "Ingetrokken op gisteren om 12.00 uur "
            "Test – simuleert het verzenden van berichten "
            "Aangemaakt door Test User 12 dagen geleden "
            "Al 6 dagen niet gebruikt"
        ),
        (
            "some key name "
            "Intrekken some key name "
            "Live – verzendt naar iedereen "
            "Aangemaakt door Test User vandaag "
            "Nooit gebruikt"
        ),
        (
            "third key "
            "Intrekken third key "
            "Team en gastenlijst – beperkt wie u kunt benaderen "
            "Aangemaakt door een gearchiveerde gebruiker 2 jaar geleden "
            "Laatst gebruikt vandaag"
        ),
    ]
    # fmt: on

    # Check the correct datetime metadata is on the keys
    assert [
        tuple(
            (normalize_spaces(time_element), time_element["datetime"], time_element.get("title", None))
            for time_element in key.select("time")
        )
        for key in page.select("ul.api-key-list li")
    ] == [
        (
            # Created
            (
                "12 dagen geleden",
                "2026-10-09 12:00:00+00:00",
                "2026-10-09 12:00:00+00:00",
            ),
            # Not used in the last…
            (
                "6 dagen",
                "6d",
                None,
            ),
        ),
        (
            # Created
            (
                "vandaag",
                "2026-10-21 10:00:00+00:00",
                "2026-10-21 10:00:00+00:00",
            ),
            # Never used
        ),
        (
            # Created
            (
                "2 jaar geleden",
                "2024-04-04 04:04:04+00:00",
                "2024-04-04 04:04:04+00:00",
            ),
            # Last used
            (
                "vandaag",
                "2026-10-21",
                "2026-10-21",
            ),
        ),
    ]

    revoke_link = page.select_one("ul li a.govuk-link.govuk-link--destructive")
    assert normalize_spaces(revoke_link.text) == "Intrekken some key name"
    assert revoke_link["href"] == url_for(
        "main.revoke_api_key",
        service_id=SERVICE_ONE_ID,
        key_id=fake_uuid,
    )

    mock_get_api_keys.assert_called_once_with(SERVICE_ONE_ID)


@freeze_time("2027-10-25 12:00")
def test_api_keys_page_with_multiple_old_keys(
    client_request,
    mock_get_api_keys,
    fake_uuid,
    mock_get_users_by_service,
    api_user_active,
    mocker,
):
    page = client_request.get("main.api_keys", service_id=SERVICE_ONE_ID)

    assert normalize_spaces(page.select_one(".govuk-notification-banner").text) == (
        "Vervang uw API-sleutels "
        "U heeft 2 API-sleutels die ouder zijn dan 12 maanden. "
        "Vervang deze sleutels minstens één keer per jaar of verwijder de sleutels die u niet meer nodig heeft."
    )
    mock_get_api_keys.assert_called_once_with(SERVICE_ONE_ID)
