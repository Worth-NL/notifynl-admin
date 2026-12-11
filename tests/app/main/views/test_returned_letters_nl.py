from tests.conftest import SERVICE_ONE_ID


def test_returned_letters_reports(client_request, mocker):
    data = {
        "returned_letters": [
            {
                "notification_id": "12345678",
                "client_reference": "2344567",
                "created_at": "2019-12-24 13:30",
                "email_address": "test@gov.uk",
                "template_name": "First letter template",
                "template_id": "3445667",
                "template_version": 2,
                "original_file_name": None,
                "job_row_number": None,
                "uploaded_letter_file_name": "test_letter.pdf",
            }
        ],
        "orphaned_count": 123,
    }
    mock = mocker.patch("app.service_api_client.get_returned_letters", return_value=data)

    response = client_request.get_response(
        "main.returned_letters_report", service_id=SERVICE_ONE_ID, reported_at="2019-12-24"
    )
    assert response.headers["Content-Type"] == "text/csv; charset=utf-8"
    assert response.headers["Content-Disposition"] == ('attachment; filename="2019-12-24 retourbrieven.csv"')

    report = response.get_data(as_text=True)
    mock.assert_called_once_with(SERVICE_ONE_ID, "2019-12-24")
    assert report.strip() == (
        "Bericht-ID,Referentie,Verzenddatum,Verzonden door,Sjabloonnaam,Sjabloon-ID,Sjabloonversie,"
        "Naam spreadsheetbestand,Rijnummer in spreadsheet,Naam geüpload briefbestand\r\n"
        "12345678,2344567,2019-12-24 13:30,test@gov.uk,"
        "First letter template,3445667,2,,,test_letter.pdf"
    )
