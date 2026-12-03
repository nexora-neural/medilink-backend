"""ML-126 vaccination history API contract tests."""

from app.main import app


def test_vaccination_endpoints_registered():
    paths = app.openapi()["paths"]

    assert "/api/v1/patients/{patient_id}/vaccinations" in paths
    assert "get" in paths["/api/v1/patients/{patient_id}/vaccinations"]
    assert "post" in paths["/api/v1/patients/{patient_id}/vaccinations"]

    assert "/api/v1/vaccinations/{record_id}/versions" in paths
    assert "post" in paths["/api/v1/vaccinations/{record_id}/versions"]

    assert "/api/v1/vaccinations/{record_id}/history" in paths
    assert "get" in paths["/api/v1/vaccinations/{record_id}/history"]


def test_vaccination_operation_ids():
    paths = app.openapi()["paths"]

    assert (
        paths["/api/v1/patients/{patient_id}/vaccinations"]["get"]["operationId"]
        == "medilink_033"
    )
    assert (
        paths["/api/v1/patients/{patient_id}/vaccinations"]["post"]["operationId"]
        == "medilink_034"
    )
    assert (
        paths["/api/v1/vaccinations/{record_id}/versions"]["post"]["operationId"]
        == "medilink_035"
    )
    assert (
        paths["/api/v1/vaccinations/{record_id}/history"]["get"]["operationId"]
        == "medilink_036"
    )


def test_vaccination_input_required_fields():
    schemas = app.openapi()["components"]["schemas"]

    assert schemas["VaccinationInput"]["required"] == [
        "consultation_id",
        "vaccine_name",
        "administered_on",
    ]

    assert schemas["VaccinationVersionInput"]["required"] == [
        "consultation_id",
        "vaccine_name",
        "administered_on",
        "reason",
    ]


def test_vaccination_response_schema_fields():
    schemas = app.openapi()["components"]["schemas"]

    assert set(schemas["VaccinationsRead"]["required"]) == {
        "id",
        "patient_user_id",
        "vaccine_name",
        "administered_on",
        "recorded_by",
        "source",
        "created_at",
    }

    assert set(schemas["VaccinationsReadPage"]["required"]) == {
        "items",
        "page",
        "page_size",
        "total",
    }
