from tests.conftest import normalize_spaces


def test_platform_admin_confirm_archive_letter_branding(
    client_request,
    platform_admin_user,
    mock_get_letter_branding_by_id,
    fake_uuid,
    mock_get_orgs_and_services_associated_with_letter_branding_empty,
):
    client_request.login(platform_admin_user)

    page = client_request.get(".platform_admin_confirm_archive_letter_branding", branding_id=fake_uuid)

    assert normalize_spaces(page.select_one(".banner-dangerous").text) == (
        "Weet u zeker dat u deze briefbranding wilt verwijderen? Ja, verwijderen"
    )
    assert "action" not in page.select_one(".banner-dangerous form")
    assert page.select_one(".banner-dangerous form")["method"] == "post"


def test_platform_admin_confirm_archive_letter_branding_that_is_in_use(
    client_request,
    platform_admin_user,
    mock_get_letter_branding_by_id,
    fake_uuid,
    mock_get_orgs_and_services_associated_with_letter_branding_no_orgs,
):
    client_request.login(platform_admin_user)

    page = client_request.get(".platform_admin_confirm_archive_letter_branding", branding_id=fake_uuid)

    assert normalize_spaces(page.select_one(".banner-dangerous").text) == (
        "Deze briefbranding is in gebruik. U kunt deze niet verwijderen."
    )


def test_letter_branding_page_has_no_delete_link(
    client_request,
    platform_admin_user,
    mock_get_letter_branding_by_id,
    fake_uuid,
    mock_get_orgs_and_services_associated_with_letter_branding_empty,
):
    # [NOTIFYNL] Deleting works through its URL, the page does not offer it (ADR upstream-divergences 0089)
    client_request.login(platform_admin_user)

    page = client_request.get(".platform_admin_view_letter_branding", branding_id=fake_uuid)

    assert not page.select('a[href$="/archive"]')
