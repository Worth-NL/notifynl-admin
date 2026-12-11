import pytest

from app.models.organisation import Organisation
from tests import organisation_json
from tests.conftest import ORGANISATION_ID, SERVICE_ONE_ID, SERVICE_TWO_ID


@pytest.mark.parametrize(
    "letter_provider, expected_identifier",
    [
        (None, "pingen"),
        ({"identifier": "pingen", "address_placement": "60mm"}, "pingen"),
        ({"identifier": "rest-endpoint", "address_placement": "50mm"}, "rest-endpoint"),
    ],
)
def test_organisation_letter_provider(letter_provider, expected_identifier):
    organisation = Organisation(organisation_json(letter_provider=letter_provider))

    assert organisation.letter_provider == letter_provider
    assert organisation.letter_provider_identifier == expected_identifier


def test_organisation_json_without_a_letter_provider_field_sends_letters_with_pingen():
    # organisation JSON from a notifynl-api that predates letter providers
    organisation_dict = organisation_json()
    del organisation_dict["letter_provider"]

    organisation = Organisation(organisation_dict)

    assert organisation.letter_provider is None
    assert organisation.letter_provider_identifier == "pingen"


def test_set_letter_provider_clears_the_organisations_cached_services(notify_admin, mocker):
    mocker.patch(
        "app.organisations_client.get_organisation_services",
        return_value=[{"id": SERVICE_ONE_ID, "name": "a"}, {"id": SERVICE_TWO_ID, "name": "b"}],
    )
    mock_set = mocker.patch("app.organisations_client.set_organisation_letter_provider")
    organisation = Organisation(organisation_json(id_=ORGANISATION_ID))

    organisation.set_letter_provider(provider="pingen", updated_by_id="user-1")

    mock_set.assert_called_once_with(
        ORGANISATION_ID,
        {"provider": "pingen", "updated_by_id": "user-1"},
        cached_service_ids=[SERVICE_ONE_ID, SERVICE_TWO_ID],
    )
