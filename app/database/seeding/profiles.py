"""Supported local synthetic data profiles and workflow scenarios."""

from dataclasses import dataclass


@dataclass(frozen=True)
class SeedProfile:
    name: str
    patient_count: int
    doctor_count: int
    pharmacist_count: int
    lab_staff_count: int
    admin_count: int
    super_admin_count: int
    organization_count: int
    application_count: int
    medicine_count: int
    prescription_count: int
    prescription_item_count: int
    report_count: int
    measurement_count: int
    vaccination_count: int
    consultation_count: int
    access_grant_count: int
    medication_schedule_count: int
    dose_occurrence_count: int
    medication_log_count: int
    dispensing_count: int
    clinical_history_count: int
    prescription_template_count: int
    ocr_job_count: int
    document_count: int
    extra_prescriptions_per_patient: int
    extra_occurrences_per_patient: int
    extra_logs_per_patient: int
    extra_reports_per_patient: int
    extra_measurements_per_patient: int
    extra_vaccinations_per_patient: int
    extra_consultations_per_patient: int
    extra_templates_per_patient: int
    extra_dispensing_per_patient: int
    extra_ocr_jobs_per_patient: int
    notifications_per_patient: int
    scenarios: tuple[str, ...]


PROFILES = {
    "demo": SeedProfile(
        name="demo",
        patient_count=5,
        doctor_count=3,
        pharmacist_count=2,
        lab_staff_count=2,
        admin_count=2,
        super_admin_count=1,
        organization_count=5,
        application_count=10,
        medicine_count=30,
        prescription_count=20,
        prescription_item_count=55,
        report_count=15,
        measurement_count=100,
        vaccination_count=15,
        consultation_count=15,
        access_grant_count=15,
        medication_schedule_count=15,
        dose_occurrence_count=100,
        medication_log_count=60,
        dispensing_count=10,
        clinical_history_count=30,
        prescription_template_count=10,
        ocr_job_count=10,
        document_count=35,
        extra_prescriptions_per_patient=2,
        extra_occurrences_per_patient=15,
        extra_logs_per_patient=9,
        extra_reports_per_patient=2,
        extra_measurements_per_patient=16,
        extra_vaccinations_per_patient=2,
        extra_consultations_per_patient=2,
        extra_templates_per_patient=1,
        extra_dispensing_per_patient=1,
        extra_ocr_jobs_per_patient=1,
        notifications_per_patient=6,
        scenarios=(
            "patient-doctor-consultation",
            "prescription-and-adherence",
            "lab-report-and-history",
            "pharmacy-sharing-history",
            "measurement-and-vaccination-history",
        ),
    ),
    "qa": SeedProfile(
        name="qa",
        patient_count=100,
        doctor_count=20,
        pharmacist_count=10,
        lab_staff_count=10,
        admin_count=5,
        super_admin_count=2,
        organization_count=30,
        application_count=100,
        medicine_count=500,
        prescription_count=500,
        prescription_item_count=1500,
        report_count=300,
        measurement_count=2000,
        vaccination_count=300,
        consultation_count=300,
        access_grant_count=300,
        medication_schedule_count=300,
        dose_occurrence_count=3000,
        medication_log_count=2000,
        dispensing_count=200,
        clinical_history_count=500,
        prescription_template_count=100,
        ocr_job_count=100,
        document_count=500,
        extra_prescriptions_per_patient=3,
        extra_occurrences_per_patient=25,
        extra_logs_per_patient=17,
        extra_reports_per_patient=2,
        extra_measurements_per_patient=16,
        extra_vaccinations_per_patient=2,
        extra_consultations_per_patient=2,
        extra_templates_per_patient=0,
        extra_dispensing_per_patient=1,
        extra_ocr_jobs_per_patient=0,
        notifications_per_patient=10,
        scenarios=(
            "patient-doctor-consultation",
            "prescription-and-adherence",
            "lab-report-and-history",
            "pharmacy-sharing-history",
            "measurement-and-vaccination-history",
            "pagination-and-search",
            "authorization-boundaries",
            "historical-and-current-records",
        ),
    ),
}


SCENARIOS = {scenario for profile in PROFILES.values() for scenario in profile.scenarios}
