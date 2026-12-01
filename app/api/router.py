from fastapi import APIRouter

from app.database.session import check_database_connection
from app.modules.audit.router import router as audit_router
from app.modules.clinical_records.router import router as clinical_records_router
from app.modules.consent.router import router as consent_router
from app.modules.consultations.router import router as consultations_router
from app.modules.dispensing.router import router as dispensing_router
from app.modules.documents.router import router as documents_router
from app.modules.identity.router import router as identity_router
from app.modules.integrations.report_router import router as integration_reports_router
from app.modules.integrations.router import router as integrations_router
from app.modules.laboratory.router import router as laboratory_router
from app.modules.measurements.router import router as measurements_router
from app.modules.medication.router import router as medication_router
from app.modules.notifications.router import router as notifications_router
from app.modules.operations.router import router as operations_router
from app.modules.organizations.router import router as organizations_router
from app.modules.prescriptions.router import medicine_router
from app.modules.prescriptions.router import router as prescriptions_router
from app.modules.prescriptions.share_router import router as share_router
from app.modules.prescriptions.template_router import (
    router as prescription_templates_router,
)
from app.modules.profiles.availability import router as availability_router
from app.modules.profiles.doctor_qr.router import router as doctor_qr_router
from app.modules.profiles.router import router as profiles_router
from app.modules.vaccinations.router import router as vaccinations_router
from app.modules.verification.router import router as verification_router

api_router = APIRouter()

for module_router in (
    share_router,
    identity_router,
    profiles_router,
    availability_router,
    organizations_router,
    verification_router,
    consent_router,
    consultations_router,
    clinical_records_router,
    prescriptions_router,
    prescription_templates_router,
    medicine_router,
    medication_router,
    dispensing_router,
    documents_router,
    measurements_router,
    vaccinations_router,
    notifications_router,
    audit_router,
    operations_router,
    integrations_router,
    integration_reports_router,
    laboratory_router,
    doctor_qr_router,
):
    api_router.include_router(module_router)


@api_router.get("/health/database", tags=["health"])
async def database_health_check() -> dict[str, str]:
    await check_database_connection()
    return {"database": "ok"}
