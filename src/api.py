from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from threading import Event, Lock, Thread
import json
import os
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from typing import Any, List, Literal, Optional
from src.core.commodity_profile import get_commodity_record
from src.core.commodity_dictionary_validator import validate_commodity_dictionary_file
from src.core.supplier_capability_validator import validate_supplier_capabilities_file
from src.core.hs_commodity_map_validator import validate_hs_commodity_map_file
from src.core.customer_memory_validator import validate_customer_memory_file
from src.core.data_health import build_data_health_summary
from src.core.data_provenance import (
    DataProvenanceError,
    require_pilot_operational_dataset,
)
from src.core.customer_memory import (
    CustomerMemoryProfile,
    load_customer_memory,
    sender_matches_profile,
    save_customer_profile,
    set_customer_profile_active_status,
    update_customer_profile,
    apply_customer_memory_import,
    list_customer_memory_backups,
    read_customer_memory_backup,
    restore_customer_memory_from_backup,
    build_customer_memory_backup_cleanup_preview,
)
from src.ai.email_parser import (
    EmailParserUnavailableError,
    parse_email_with_ai,
)
from src.ai.supplier_response_parser import (
    OpenAISupplierResponseParser,
)
from src.ai.relationship_history_analyzer import (
    OpenAIRelationshipHistoryAnalyzer,
    RelationshipHistoryAnalyzerUnavailableError,
)
from src.workflow.pipeline import process_shipment
from src.workflow.customer_clarification import apply_customer_clarification
from src.workflow.supplier_rfq_progression import (
    SupplierRFQWorkflowProgressionError,
    SupplierRFQWorkflowNotFoundError,
    resume_supplier_rfq_workflow,
)
from src.workflow.supplier_response_ingestion import (
    SupplierReplyIngestionRequest,
    ingest_supplier_reply,
)
from src.workflow.automation_scheduler import AutomationScheduler
from src.workflow.mail_delivery import (
    send_supplier_rfq_follow_up_via_mail,
    send_supplier_rfq_via_mail,
)
from src.workflow.mail_ingestion import (
    InboundMailIdempotencyConflictError,
    process_customer_inquiry_mail,
)
from src.workflow.outlook_pull import (
    pull_controlled_outlook_inbox,
)
from src.workflow.outlook_inbound_router import process_controlled_outlook_inbound_mail
from src.workflow.inbound_sender_review import resolve_inbound_sender_review
from src.workflow.imap_pull import pull_controlled_imap_inbox
from src.workflow.relationship_onboarding import (
    RelationshipOnboardingAuthorizationError,
    run_outlook_relationship_onboarding,
    run_imap_relationship_onboarding,
)
from src.workflow.agency_learning_bootstrap import (
    run_outlook_agency_learning_bootstrap,
    run_imap_agency_learning_bootstrap,
)
from src.workflow.agency_incremental_learning import (
    run_outlook_incremental_agency_learning,
    run_imap_incremental_agency_learning,
)
from src.workflow.demo_relationship_onboarding import (
    run_demo_relationship_onboarding,
)
from src.workflow.demo_inbound import parse_demo_customer_email
from src.workflow.demo_outlook_pull import run_demo_outlook_pull
from src.workflow.demo_reset import DemoResetUnavailableError, reset_demo_sandbox
from src.integrations.microsoft_auth import (
    MicrosoftAuthConfig,
    MicrosoftAuthConfigurationError,
    MicrosoftAuthenticationError,
    acquire_silent_access_token,
)
from src.integrations.imap_mail import ImapMailboxError, ImapReadClient
from src.core.mailbox_provider import (
    MailboxProviderConfigurationError,
    resolve_mailbox_provider_authority,
)
from src.integrations.mailbox_credentials import (
    ImapMailboxCredential,
    MailboxCredentialConfigurationError,
    MailboxCredentialStore,
    MailboxCredentialStoreError,
    resolve_imap_setup_defaults,
)
from src.integrations.outlook_graph import (
    MAX_PULL_MESSAGES,
    OutlookGraphMessageError,
    OutlookGraphReadClient,
    OutlookGraphReadError,
    outlook_graph_sender_from_environment,
)
from src.workflow.extraction_confirmation import (
    ExtractionConfirmationTransitionError,
    ExtractionCorrectionError,
    ExtractionProposalNotFoundError,
    confirm_extraction_proposal,
    resume_confirmed_extraction,
)
from src.core.pilot_store import SQLitePilotStore
from src.core.agency_learning_bootstrap import (
    AgencyLearningBootstrapSnapshot,
    SQLiteAgencyLearningBootstrapRepository,
)
from src.core.agency_incremental_learning import (
    AgencyIncrementalLearningState,
    SQLiteAgencyIncrementalLearningRepository,
)
from src.core.agency_copy_receipt import SQLiteAgencyCopyReceiptRepository
from src.core.inbound_auto_poll import SQLiteInboundAutoPollStateRepository
from src.core.inbound_sender_review_repository import SQLiteInboundSenderReviewRepository
from src.core.continuous_structured_learning import (
    derive_review_safe_structured_learning,
)
from src.pilot_launcher import validate_controlled_pilot_runtime
from src.core.outbound_runtime import resolve_outbound_runtime_policy
from src.core.demo_runtime import (
    DemoOutboundMailSender, demo_mode_enabled, validate_demo_runtime,
)
from src.core.customer_recipient_authority import build_customer_quote_recipient_authority
from src.core.supplier_dispatch_policy import resolve_supplier_dispatch_policy
from src.core.business_calendar import supplier_calendar_metadata
from src.core.runtime_release import runtime_release_payload
from src.core.pilot_access import (
    PilotAccessConfigurationError,
    authorize_pilot_request,
    authorize_pilot_transport,
    pilot_mode_enabled,
    resolve_pilot_request_scheme,
)
from src.core.web_session import (
    CSRF_HEADER_NAME, SESSION_COOKIE_NAME, WebSessionConfigurationError,
    change_web_user_password, password_change_available,
    list_active_web_operators, resolve_active_web_operator,
    validate_web_session_configuration, web_session_store, web_shell_enabled,
)
from src.web_shell import configure_web_shell_branding_provider, router as web_shell_router
from src.core.operational_data import (
    OperationalDataSourceConfigurationError,
    operational_data_sources_from_environment,
)
from src.core.sqlite_repositories import (
    SQLiteAttachmentInterpretationReviewRepository,
    SQLiteAutomationActionRepository,
    SQLiteOperationalWorkAssignmentRepository,
    SQLiteOperationalShiftCloseReceiptRepository,
    SQLiteOperationalShiftOpenAcceptanceReceiptRepository,
    SQLiteExtractionProposalRepository,
    SQLiteMinaJobRepository,
    SQLiteQuoteApprovalRepository,
    SQLiteQuoteCaseRepository,
    SQLiteSupplierRFQRepository,
)
from src.core.mail import (
    InboundMailEnvelope,
    OutboundMailSender,
    validate_inbound_mail_body,
)
from src.core.mina_job_actions import (
    MinaJobActionError,
    preview_supplier_reminder_now,
    send_supplier_reminder_now,
)
from src.core.automation_approval_service import (
    AutomationApprovalError,
    decide_customer_deadline_update_approval,
    decide_supplier_reminder_approval,
    preview_customer_deadline_update_approval,
    preview_supplier_reminder_approval,
)
from src.core.mina_job_service import (
    MinaJobNotFoundError,
    MinaJobTransitionError,
    create_manual_mina_job,
    set_mina_job_automation_overrides,
    set_mina_job_owners,
    transition_mina_job_stage,
)
from src.core.mina_job_view import build_mina_job_detail, build_mina_job_list
from src.core.customer_loss_feedback import (
    LossFeedbackConflictError,
    build_loss_feedback_view,
    record_loss_feedback,
)
from src.core.models import (
    CustomerQuote,
    QuoteDraft,
    Shipment,
    SupplierQuote,
)
from src.core.pricing_policy import PricingFormula
from src.core.quote_approval import QuoteApproval
from src.core.quote_approval_service import (
    QuoteApprovalNotFoundError,
    QuoteApprovalTransitionError,
    approve_quote,
    invalidate_quote_approval,
    reject_quote,
)
from src.core.quote_revision_service import (
    QuoteRevisionNotFoundError,
    QuoteRevisionTransitionError,
    revise_quote_case as revise_quote_case_service,
)
from src.core.quote_final_output import (
    QuoteFinalOutputNotFoundError,
    QuoteFinalOutputTransitionError,
    build_quote_final_output,
)
from src.core.quote_automated_sent import (
    CustomerQuoteAutomatedSentNotFoundError,
    CustomerQuoteAutomatedSentTransitionError,
    reconcile_customer_quote_delivery,
    send_customer_quote_and_record,
)
from src.core.quote_manual_sent import (
    CustomerQuoteManualSentNotFoundError,
    CustomerQuoteManualSentTransitionError,
    record_customer_quote_manually_sent,
)
from src.core.quote_send_safety import evaluate_quote_send_safety
from src.core.quote_send_service import prepare_quote_for_sending
from src.core.supplier_decision_outcome_service import (
    SupplierDecisionOutcomeConflictError,
    record_supplier_decision_outcome,
)
from src.core.supplier_rfq import SupplierRFQResponse
from src.core.supplier_dispatch_control import (
    SupplierAcknowledgementError,
    SupplierContactAttemptError,
    SupplierEscalationEvidenceError,
    SupplierSecondaryDispatchBlockedError,
    authorize_secondary_after_price_negotiation,
    build_supplier_dispatch_status,
    record_supplier_acknowledgement,
    record_supplier_contact_attempt,
    record_supplier_escalation_evidence,
)
from src.core.supplier_rfq_lifecycle import (
    SupplierRFQFollowUpNotFoundError,
    SupplierRFQNotFoundError,
    SupplierRFQResponseError,
    SupplierRFQTransitionError,
    approve_supplier_rfq,
    approve_supplier_rfq_follow_up,
    attach_supplier_rfq_response,
    reconcile_supplier_rfq_follow_up_send,
    reconcile_supplier_rfq_send,
    record_supplier_rfq_follow_up_manually_sent,
    record_supplier_rfq_manually_sent,
)
from src.core.supplier_rfq_repository import (
    DuplicateSupplierRFQResponseError,
)
from src.core.supplier_price_repository import (
    SQLiteSupplierPriceRepository,
    SupplierPriceIdempotencyConflictError,
)
from src.core.supplier_price_service import (
    build_job_supplier_price_view,
    create_direct_supplier_price_offer,
    record_supplier_negotiation_result,
    create_supplier_fixed_rate,
    set_supplier_fixed_rate_active,
    use_fixed_rate_for_job,
)
from src.core.supplier_award_repository import SQLiteSupplierAwardRepository
from src.core.supplier_operational_inbound import (
    SQLiteSupplierOperationalNotificationRepository,
    matching_supplier_masters,
)
from src.core.supplier_award_service import (
    select_approved_job_supplier_offer,
    supplier_award_view,
)
from src.core.air_shadow_repository import (
    AirShadowConflictError,
    SQLiteAirShadowRepository,
)
from src.core.air_rate_document_store import (
    AirRateDocumentStorageError,
    AirRateDocumentStore,
)
from src.core.air_rate_source_service import (
    AirRateSourceUploadError,
    build_air_rate_source_view,
    register_commercial_air_rate_pdf,
)
from src.core.air_rate_structure_review_repository import (
    AirRateStructureReviewConflictError,
    SQLiteAirRateStructureReviewRepository,
)
from src.core.air_rate_structure_review_service import (
    AirRateStructureReviewNotFoundError,
    AirRateStructureReviewTransitionError,
    build_air_rate_structure_review_view,
    create_air_rate_structure_review,
    decide_air_rate_structure_candidate,
)
from src.core.air_rate_table_review_repository import (
    AirRateTableReviewConflictError,
    SQLiteAirRateTableReviewRepository,
)
from src.core.air_rate_table_review_service import (
    AirRateTableReviewNotFoundError,
    AirRateTableReviewTransitionError,
    build_air_rate_table_review_view,
    create_air_rate_table_review,
    decide_air_rate_table_row,
)
from src.core.air_rate_surcharge_review_repository import (
    AirRateSurchargeReviewConflictError,
    SQLiteAirRateSurchargeReviewRepository,
)
from src.core.air_rate_validity_review_repository import (
    SQLiteAirRateValidityReviewRepository,
)
from src.core.air_rate_weight_rounding_review_repository import (
    SQLiteAirRateWeightRoundingReviewRepository,
)
from src.core.air_rate_weight_rounding_review_service import (
    AirRateWeightRoundingReviewNotFoundError,
    AirRateWeightRoundingReviewTransitionError,
    build_air_rate_weight_rounding_review_view,
    review_air_rate_weight_rounding,
)
from src.core.air_fx_rate_evidence_repository import (
    SQLiteAirFxRateEvidenceRepository,
)
from src.core.air_fx_rate_evidence_service import (
    AirFxRateEvidenceNotFoundError,
    AirFxRateEvidenceTransitionError,
    build_air_fx_rate_evidence_view,
    record_air_fx_rate_evidence,
)
from src.core.air_additional_cost_evidence_repository import (
    SQLiteAirAdditionalCostEvidenceRepository,
)
from src.core.air_additional_cost_evidence_service import (
    AirAdditionalCostEvidenceNotFoundError,
    AirAdditionalCostEvidenceTransitionError,
    build_air_additional_cost_evidence_view,
    record_air_additional_cost_evidence,
)
from src.core.air_cost_scope_review_repository import (
    SQLiteAirCostScopeReviewRepository,
)
from src.core.air_cost_scope_review_service import (
    AirCostScopeReviewNotFoundError,
    AirCostScopeReviewTransitionError,
    build_air_cost_scope_review_view,
    record_air_cost_scope_review,
)
from src.core.air_cost_scope_coverage_preview import (
    AirCostScopeCoveragePreviewError,
    build_air_cost_scope_coverage_preview,
)
from src.core.air_unsupported_cost_semantics_review_repository import (
    SQLiteAirUnsupportedCostSemanticsReviewRepository,
)
from src.core.air_unsupported_cost_semantics_review_service import (
    AirUnsupportedCostSemanticsReviewNotFoundError,
    AirUnsupportedCostSemanticsReviewTransitionError,
    build_air_unsupported_cost_semantics_review_view,
    record_air_unsupported_cost_semantics_review,
)
from src.core.air_cost_completeness_preview import (
    AirCostCompletenessPreviewError,
    build_air_cost_completeness_preview,
)
from src.core.air_customer_pricing_preview import (
    AirCustomerPricingPreviewError,
    build_air_customer_pricing_preview,
)
from src.core.air_quote_readiness_preview import (
    AirQuoteReadinessPreviewError,
    build_air_quote_readiness_preview,
)
from src.core.air_quote_preparation import (
    AirQuotePreparationNotFoundError,
    AirQuotePreparationTransitionError,
    prepare_air_quote_case,
)
from src.core.air_operation_handoff_repository import SQLiteAirOperationHandoffRepository
from src.core.air_operation_handoff_service import (
    AirOperationHandoffNotFoundError,
    AirOperationHandoffTransitionError,
    build_air_operation_handoff_view,
    prepare_air_operation_handoff,
)
from src.core.air_learning_feedback_repository import (
    AirLearningFeedbackConflictError,
    SQLiteAirLearningFeedbackRepository,
)
from src.core.air_learning_service import (
    AirLearningTransitionError,
    build_air_learning_feedback_view,
    build_air_route_learning_advisory_for_route,
    derive_air_route_learning,
    record_air_learning_feedback,
)
from src.core.air_service_availability_repository import (
    SQLiteAirServiceAvailabilityRepository,
)
from src.core.air_service_availability_service import (
    AirServiceAvailabilityNotFoundError,
    AirServiceAvailabilityTransitionError,
    build_air_service_availability_view,
    record_air_service_availability_confirmation,
)
from src.core.air_rate_validity_review_service import (
    AirRateValidityReviewNotFoundError,
    AirRateValidityReviewTransitionError,
    build_air_rate_validity_review_view,
    review_air_rate_validity,
)
from src.core.air_rate_surcharge_review_service import (
    AirRateSurchargeReviewNotFoundError,
    AirRateSurchargeReviewTransitionError,
    build_air_rate_surcharge_review_view,
    create_air_rate_surcharge_review,
    decide_air_rate_surcharge_candidate,
    decide_air_rate_surcharge_application_basis,
    decide_air_rate_surcharge_applicability_scope,
    decide_air_rate_surcharge_operational_conditions,
    decide_air_rate_surcharge_flat_quantity_basis,
)
from src.core.air_freight_calculation_preview import (
    AirFreightCalculationPreviewError,
    build_air_freight_calculation_preview,
)
from src.core.air_reviewed_surcharge_cost_preview import (
    AirReviewedSurchargeCostPreviewError,
    build_air_reviewed_surcharge_cost_preview,
)
from src.core.air_operational_readiness_preview import (
    AirOperationalReadinessPreviewError,
    build_air_operational_readiness_preview,
)
from src.core.attachment_intake_policy import MAX_ATTACHMENT_FILE_BYTES
from src.core.operation_execution_repository import (
    OperationExecutionConflictError,
    SQLiteOperationExecutionRepository,
)
from src.core.operation_start_repository import SQLiteOperationStartMessageRepository
from src.core.operation_start_service import (
    OperationStartError, build_operation_start_view, decide_operation_start_message,
    reconcile_operation_start_message_delivery,
    record_operation_start_message_manually_sent, start_operation,
)
from src.core.operation_execution_service import (
    build_operation_execution_view,
    create_operation_exception,
    resolve_operation_exception,
    update_operation_exception,
    update_operation_execution,
)
from src.core.learning_fact import LearningEvidence
from src.core.learning_fact_repository import (
    LearningFactConflictError,
    SQLiteLearningFactRepository,
)
from src.core.learning_fact_service import (
    LearningFactNotFoundError,
    build_learning_fact_view,
    confirm_learning_fact,
    create_learning_fact,
    list_learning_facts,
    reject_learning_fact,
)
from src.core.supplier_learning_service import derive_supplier_history_learning
from src.core.customer_preference_learning import derive_customer_preference_learning
from src.core.customer_preference_policy import build_customer_preference_policy
from src.core.customer_quote_acceptance_learning import derive_customer_quote_acceptance_learning
from src.core.customer_quote_acceptance_policy import build_customer_quote_acceptance_policy
from src.core.customer_quote_reason_learning import derive_customer_quote_reason_learning
from src.core.customer_quote_reason_policy import build_customer_quote_reason_policy
from src.core.supplier_intelligence_policy import build_supplier_operational_learning_policy
from src.core.reporting_read_model import (
    REPORTING_SECTIONS,
    build_reporting_read_model,
    reporting_section,
)
from src.core.operations_dashboard import build_operations_dashboard
from src.core.master_data import (
    MasterContact,
    SupplierGeographyCapability,
    SupplierRelationshipSettings,
)
from src.core.master_data_repository import (
    MasterDataConflictError,
    SQLiteMasterDataRepository,
)
from src.core.master_data_service import (
    bootstrap_legacy_master_data,
    customer_to_legacy_memory,
    create_customer_master,
    create_supplier_master,
    supplier_geography_view,
    update_customer_master,
    update_supplier_master,
)
from src.core.supplier_master_import import (
    SupplierImportError,
    apply_supplier_import,
    inspect_supplier_import,
    preview_supplier_import,
)
from src.core.attachment_content_verification import AttachmentContentVerificationError
from src.core.attachment_safe_extraction import AttachmentSafeExtractionError
from src.core.automation_policy_repository import (
    SQLiteAgencyAutomationPolicyRepository,
)
from src.core.performance_settings import PerformanceSettings, default_performance_settings
from src.core.performance_settings_repository import SQLitePerformanceSettingsRepository
from src.core.agency_branding import (
    AgencyBrandingSettings,
    AgencyBrandingUpdate,
    branding_public_payload,
    default_branding_settings,
)
from src.core.agency_branding_repository import SQLiteAgencyBrandingRepository
from src.core.automation_policy_service import (
    resolve_effective_automation_policy,
    save_agency_automation_policy,
)
from src.core.attachment_review_queue import build_attachment_review_queue
from src.core.operational_work_queue import build_operational_work_queue
from src.core.operational_work_assignment_service import (
    OperationalWorkAssignmentConflictError,
    OperationalWorkAssignmentNotFoundError,
    OperationalWorkAssignmentTransitionError,
    acknowledge_operational_work,
    assign_operational_work_to_me,
    assign_operational_work_to_operator,
    build_my_operational_work_view,
    decorate_operational_work_queue,
    handoff_operational_work,
    release_operational_work,
    renew_operational_work_assignment,
    takeover_operational_work_assignment,
)
from src.core.operational_shift_summary import build_operational_shift_summary
from src.core.operational_shift_close_readiness import build_operational_shift_close_readiness
from src.core.operational_shift_open_reconciliation import build_operational_shift_open_reconciliation
from src.core.operational_shift_continuity_ledger import build_operational_shift_continuity_ledger
from src.core.operational_shift_open_acceptance import (
    OperationalShiftOpenAcceptanceBlockedError,
    attest_operational_shift_open_acceptance,
    list_operational_shift_open_acceptances,
)
from src.core.operational_shift_close_attestation import (
    OperationalShiftCloseAttestationBlockedError,
    attest_operational_shift_close,
    list_operational_shift_close_receipts,
)
from src.core.operational_work_detail import (
    OperationalWorkItemNotFoundError,
    build_operational_work_item_detail,
)
from src.core.attachment_interpretation_review_service import (
    AttachmentReviewConflictError,
    AttachmentReviewNotFoundError,
    AttachmentReviewTransitionError,
    apply_attachment_interpretation_review,
    attachment_review_public_payload,
    build_attachment_review_preview,
    require_matching_attachment_review_preview,
    reject_attachment_interpretation_review,
)



app = FastAPI(
    title="MINAI Freight OS API",
    description="AI-powered freight operations assistant API",
    version="0.1.0",
)


@app.middleware("http")
async def enforce_pilot_access(request: Request, call_next):
    path = request.url.path
    client_host = request.client.host if request.client is not None else None
    authorization = request.headers.get("Authorization")
    effective_scheme = resolve_pilot_request_scheme(
        request_scheme=request.url.scheme,
        forwarded_proto=request.headers.get("X-Forwarded-Proto"),
    )
    session = None
    should_resolve_session = path.startswith("/app") or (
        not authorization and request.cookies.get(SESSION_COOKIE_NAME) is not None
    )
    if should_resolve_session:
        try:
            if path.startswith("/app"):
                if not web_shell_enabled():
                    return JSONResponse(status_code=404, content={"detail": "pilot_web_shell_disabled"})
                validate_web_session_configuration()
            session = web_session_store.resolve(request.cookies.get(SESSION_COOKIE_NAME))
        except WebSessionConfigurationError as exc:
            return JSONResponse(status_code=503, content={"detail": str(exc)})
    request.state.web_session = session

    if path.startswith("/app"):
        transport = authorize_pilot_transport(
            client_host=client_host, request_scheme=effective_scheme
        )
        if not transport.allowed:
            return JSONResponse(status_code=transport.status_code, content={"detail": transport.reason})
        if pilot_mode_enabled() and effective_scheme != "https":
            return JSONResponse(status_code=426, content={"detail": "pilot_web_https_required"})
        response = await call_next(request)
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        return response

    browser_operator = None if authorization or session is None else session.operator_name
    decision = authorize_pilot_request(
        method=request.method, path=path, client_host=client_host,
        authorization=authorization, request_scheme=effective_scheme,
        authenticated_operator=browser_operator,
    )
    if not decision.allowed:
        return JSONResponse(status_code=decision.status_code, content={"detail": decision.reason})
    if browser_operator and request.method.upper() in {"POST", "PUT", "PATCH", "DELETE"}:
        if not web_session_store.verify_csrf(session, request.headers.get(CSRF_HEADER_NAME)):
            return JSONResponse(status_code=403, content={"detail": "csrf_validation_failed"})
    request.state.pilot_operator = browser_operator or decision.operator_name
    return await call_next(request)


_WEB_ASSET_DIR = Path(__file__).resolve().parents[1] / "ui" / "web_shell"
app.mount("/app/assets", StaticFiles(directory=str(_WEB_ASSET_DIR)), name="web-shell-assets")
app.include_router(web_shell_router)


def _authenticated_operator(
    request: Request | None,
    claimed_identity: str | None = None,
) -> str:
    authenticated = (
        getattr(request.state, "pilot_operator", None)
        if request is not None
        else None
    )
    if authenticated:
        return authenticated
    if pilot_mode_enabled():
        raise HTTPException(
            status_code=401,
            detail="pilot_authentication_required",
        )
    normalized = (claimed_identity or "").strip()
    if not normalized:
        raise HTTPException(
            status_code=422,
            detail="Operator identity is required.",
        )
    return normalized


async def _read_bounded_upload_body(
    request: Request, *, size_error_detail: str,
) -> bytes:
    declared = (request.headers.get("content-length") or "").strip()
    if declared:
        try:
            declared_size = int(declared)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="invalid_content_length") from exc
        if declared_size < 0:
            raise HTTPException(status_code=400, detail="invalid_content_length")
        if declared_size > MAX_ATTACHMENT_FILE_BYTES:
            raise HTTPException(status_code=413, detail=size_error_detail)
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_ATTACHMENT_FILE_BYTES:
            raise HTTPException(status_code=413, detail=size_error_detail)
    return bytes(body)


def _runtime_outbound_delivery_enabled() -> bool:
    return outbound_runtime_policy.delivery_enabled or demo_mode_enabled()

def _runtime_master_data_authority():
    """Real controlled pilot uses durable Master Data; dev/synthetic retains fixtures."""
    return master_data_repository if (pilot_mode_enabled() or demo_mode_enabled()) else None



def _require_runtime_outbound_delivery() -> None:
    if not _runtime_outbound_delivery_enabled():
        raise HTTPException(
            status_code=409,
            detail="outbound_delivery_disabled_by_shadow_mode",
        )


def _build_outbound_mail_sender_if_enabled() -> OutboundMailSender | None:
    if demo_mode_enabled():
        outbox = os.environ.get("MINAI_DEMO_OUTBOX_PATH", "").strip()
        if not outbox:
            raise RuntimeError("MINAI_DEMO_OUTBOX_PATH is required in demo mode.")
        return DemoOutboundMailSender(outbox)
    if not outbound_runtime_policy.delivery_enabled:
        return None
    try:
        return outlook_graph_sender_from_environment()
    except MicrosoftAuthConfigurationError:
        return None


def _require_controlled_outbound_mail_sender() -> OutboundMailSender:
    sender = _build_outbound_mail_sender_if_enabled()
    if sender is None:
        raise PilotAccessConfigurationError(
            "Controlled send requires a valid Outlook sender configuration."
        )
    try:
        acquire_silent_access_token(sender.config)
    except (
        MicrosoftAuthConfigurationError,
        MicrosoftAuthenticationError,
    ) as exc:
        raise PilotAccessConfigurationError(
            "Controlled send requires an authenticated Outlook Mail.Send session."
        ) from exc
    return sender


outbound_runtime_policy = resolve_outbound_runtime_policy()

pilot_store = SQLitePilotStore()
operational_data_sources = operational_data_sources_from_environment()
quote_approval_repository = SQLiteQuoteApprovalRepository(pilot_store)
quote_case_repository = SQLiteQuoteCaseRepository(pilot_store)
mina_job_repository = SQLiteMinaJobRepository(pilot_store)
supplier_rfq_repository = SQLiteSupplierRFQRepository(pilot_store)
supplier_price_repository = SQLiteSupplierPriceRepository(pilot_store)
supplier_award_repository = SQLiteSupplierAwardRepository(pilot_store)
supplier_operational_notification_repository = (
    SQLiteSupplierOperationalNotificationRepository(pilot_store)
)
operation_execution_repository = SQLiteOperationExecutionRepository(pilot_store)
operation_start_message_repository = SQLiteOperationStartMessageRepository(pilot_store)
learning_fact_repository = SQLiteLearningFactRepository(pilot_store)
agency_learning_bootstrap_repository = SQLiteAgencyLearningBootstrapRepository(pilot_store)
agency_incremental_learning_repository = SQLiteAgencyIncrementalLearningRepository(pilot_store)
agency_copy_receipt_repository = SQLiteAgencyCopyReceiptRepository(pilot_store)
inbound_auto_poll_state_repository = SQLiteInboundAutoPollStateRepository(pilot_store)
inbound_sender_review_repository = SQLiteInboundSenderReviewRepository(pilot_store)
_agency_learning_bootstrap_lock = Lock()
_agency_learning_bootstrap_thread: Thread | None = None
_agency_incremental_learning_lock = Lock()
_agency_incremental_learning_stop = Event()
_agency_incremental_learning_thread: Thread | None = None
_inbound_mailbox_poll_lock = Lock()
_inbound_mailbox_poll_stop = Event()
_inbound_mailbox_poll_thread: Thread | None = None
_inbound_mailbox_poll_last_at: datetime | None = None
_inbound_mailbox_poll_last_error: str | None = None
_inbound_mailbox_poll_last_summary: dict | None = None
air_shadow_repository = SQLiteAirShadowRepository(pilot_store)
air_rate_document_store = AirRateDocumentStore()
air_rate_structure_review_repository = SQLiteAirRateStructureReviewRepository(pilot_store)
air_rate_table_review_repository = SQLiteAirRateTableReviewRepository(pilot_store)
air_rate_surcharge_review_repository = SQLiteAirRateSurchargeReviewRepository(pilot_store)
air_rate_validity_review_repository = SQLiteAirRateValidityReviewRepository(pilot_store)
air_rate_weight_rounding_review_repository = SQLiteAirRateWeightRoundingReviewRepository(pilot_store)
air_fx_rate_evidence_repository = SQLiteAirFxRateEvidenceRepository(pilot_store)
air_additional_cost_evidence_repository = SQLiteAirAdditionalCostEvidenceRepository(pilot_store)
air_cost_scope_review_repository = SQLiteAirCostScopeReviewRepository(pilot_store)
air_unsupported_cost_semantics_review_repository = SQLiteAirUnsupportedCostSemanticsReviewRepository(pilot_store)
air_service_availability_repository = SQLiteAirServiceAvailabilityRepository(pilot_store)
air_operation_handoff_repository = SQLiteAirOperationHandoffRepository(pilot_store)
air_learning_feedback_repository = SQLiteAirLearningFeedbackRepository(pilot_store)
master_data_repository = SQLiteMasterDataRepository(pilot_store)
agency_automation_policy_repository = SQLiteAgencyAutomationPolicyRepository(pilot_store)
agency_branding_repository = SQLiteAgencyBrandingRepository(pilot_store)

def _web_shell_branding_payload():
    return branding_public_payload(agency_branding_repository.get() or default_branding_settings())

configure_web_shell_branding_provider(_web_shell_branding_payload)
performance_settings_repository = SQLitePerformanceSettingsRepository(pilot_store)
extraction_proposal_repository = SQLiteExtractionProposalRepository(pilot_store)
attachment_review_repository = SQLiteAttachmentInterpretationReviewRepository(pilot_store)
automation_action_repository = SQLiteAutomationActionRepository(pilot_store)
operational_work_assignment_repository = SQLiteOperationalWorkAssignmentRepository(pilot_store)
operational_shift_close_receipt_repository = SQLiteOperationalShiftCloseReceiptRepository(pilot_store)
operational_shift_open_acceptance_repository = SQLiteOperationalShiftOpenAcceptanceReceiptRepository(pilot_store)
outbound_mail_sender: OutboundMailSender | None = None
if not pilot_mode_enabled():
    outbound_mail_sender = _build_outbound_mail_sender_if_enabled()

automation_scheduler = AutomationScheduler(
    supplier_repository=supplier_rfq_repository,
    action_repository=automation_action_repository,
    sender=outbound_mail_sender,
    mina_job_repository=mina_job_repository,
    master_data_repository=master_data_repository,
    agency_policy_repository=agency_automation_policy_repository,
    learning_fact_repository=learning_fact_repository,
)


@app.on_event("startup")
def validate_controlled_pilot_startup():
    raw_pilot_mode = os.environ.get("MINAI_PILOT_MODE")
    if raw_pilot_mode is not None:
        normalized_pilot_mode = raw_pilot_mode.strip().lower()
        if normalized_pilot_mode not in {
            "0", "1", "false", "true", "no", "yes", "off", "on"
        }:
            raise PilotAccessConfigurationError(
                "MINAI_PILOT_MODE must be an explicit boolean value."
            )
    if pilot_mode_enabled():
        validate_controlled_pilot_runtime()
    if demo_mode_enabled():
        validate_demo_runtime()


@app.on_event("startup")
def start_controlled_automation_scheduler():
    global outbound_mail_sender

    if pilot_mode_enabled() and outbound_runtime_policy.delivery_enabled:
        outbound_mail_sender = _require_controlled_outbound_mail_sender()
        automation_scheduler.sender = outbound_mail_sender
        automation_scheduler.start()
    elif demo_mode_enabled():
        outbound_mail_sender = _build_outbound_mail_sender_if_enabled()
        automation_scheduler.sender = outbound_mail_sender
        automation_scheduler.start()


@app.on_event("startup")
def start_agency_learning_bootstrap():
    _maybe_start_agency_learning_bootstrap()


@app.on_event("startup")
def start_agency_incremental_learning():
    _start_agency_incremental_learning_scheduler()


@app.on_event("startup")
def start_inbound_mailbox_polling():
    _start_inbound_mailbox_poll_scheduler()


@app.on_event("shutdown")
def stop_controlled_automation_scheduler():
    _stop_inbound_mailbox_poll_scheduler()
    _stop_agency_incremental_learning_scheduler()
    automation_scheduler.stop()


@app.get("/automation/status")
def get_automation_status():
    status = automation_scheduler.status()
    policy = resolve_supplier_dispatch_policy()
    durable_policy = agency_automation_policy_repository.get()
    return {
        **status,
        "legacy_workflows_not_auto_activated": True,
        "outbound_runtime_mode": outbound_runtime_policy.mode,
        "outbound_delivery_enabled": _runtime_outbound_delivery_enabled(),
        "supplier_reminders_default_enabled": policy.automatic_supplier_reminders_enabled,
        "customer_deadline_updates_default_enabled": policy.automatic_customer_deadline_updates_enabled,
        "durable_agency_policy": None if durable_policy is None else durable_policy.model_dump(),
        "supplier_communication_calendar": supplier_calendar_metadata(),
    }


class ProcessEmailRequest(BaseModel):
    email_text: str
    sender_address: Optional[str] = None
    sender_name: Optional[str] = None
    subject: Optional[str] = None
    external_message_id: Optional[str] = None

    @field_validator("email_text")
    @classmethod
    def validate_email_text(cls, value: str) -> str:
        return validate_inbound_mail_body(value)



class DemoResetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    confirmation: Literal["RESET_DEMO"]


class OutlookPullRequest(BaseModel):
    limit: int = Field(
        default=10,
        ge=1,
        le=MAX_PULL_MESSAGES,
    )
    interpret_attachments: bool = False


class ImapMailboxConfigureRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mailbox_id: str
    host: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    username: str | None = None
    password: SecretStr
    certificate_sha256: str | None = None
    authorization_confirmed: bool = False


class WebPasswordChangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_password: SecretStr
    new_password: SecretStr
    new_password_confirmation: SecretStr


class RelationshipOnboardingOutlookRequest(BaseModel):
    start_at: datetime
    end_at: datetime
    max_messages: int = Field(default=5000, ge=1, le=10000)
    authorization_confirmed: bool = False
    include_ai_observations: bool = False
    agency_alias_addresses: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("start_at", "end_at")
    @classmethod
    def require_aware_history_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("Relationship onboarding timestamps must be timezone-aware.")
        return value

    @field_validator("agency_alias_addresses")
    @classmethod
    def validate_alias_addresses(cls, values: list[str]) -> list[str]:
        normalized = []
        for value in values:
            item = value.strip().casefold()
            if item.count("@") != 1 or any(ch.isspace() for ch in item):
                raise ValueError("Agency alias addresses must be valid email addresses.")
            if item not in normalized:
                normalized.append(item)
        return normalized

    @model_validator(mode="after")
    def validate_history_window(self):
        if self.end_at <= self.start_at:
            raise ValueError("Relationship onboarding end_at must be after start_at.")
        if self.end_at - self.start_at > timedelta(days=370):
            raise ValueError("Relationship onboarding range must not exceed 370 days.")
        return self


class ConfirmExtractionRequest(BaseModel):
    operator_identity: Optional[str] = None
    corrections: dict[str, Any] = Field(default_factory=dict)


class MinaJobManualCreateRequest(BaseModel):
    manual_intake_id: str = Field(min_length=1, max_length=300)
    job_kind: Literal["price_request", "approved_job"]
    intake_channel: Literal["phone", "whatsapp", "portal", "face_to_face", "other"]
    shipment: Shipment
    sales_owner: Optional[str] = Field(default=None, max_length=200)
    operations_owner: Optional[str] = Field(default=None, max_length=200)


class CustomerClarificationRequest(BaseModel):
    updates: dict[str, Any]
    source_channel: Literal["email", "phone", "whatsapp", "portal", "face_to_face", "other"]
    source_reference: str = Field(min_length=1, max_length=300)
    note: Optional[str] = Field(default=None, max_length=2000)


class SupplierFixedRateCreateRequest(BaseModel):
    entry_id: str = Field(min_length=1, max_length=300)
    supplier_name: str = Field(min_length=1, max_length=200)
    origin_country: str = Field(min_length=1, max_length=100)
    destination_country: str = Field(min_length=1, max_length=100)
    origin_city: Optional[str] = Field(default=None, max_length=120)
    destination_city: Optional[str] = Field(default=None, max_length=120)
    origin_region: Optional[str] = Field(default=None, max_length=120)
    destination_region: Optional[str] = Field(default=None, max_length=120)
    transport_mode: Optional[Literal["road", "rail", "sea", "air", "multimodal"]] = None
    service_type: Optional[str] = Field(default=None, max_length=80)
    equipment_type: Optional[str] = Field(default=None, max_length=120)
    cost: float = Field(gt=0)
    currency: str = "EUR"
    transit_time: Optional[str] = Field(default=None, max_length=120)
    pricing_basis: Optional[Literal["all_in", "base_freight_plus_extras"]] = None
    included_costs: Optional[list[str]] = None
    excluded_costs: Optional[list[str]] = None
    valid_from: date
    valid_to: date
    evidence_source: Literal["agreement", "email", "phone", "whatsapp", "portal", "excel", "manual"]
    evidence_reference: Optional[str] = Field(default=None, max_length=300)
    notes: Optional[str] = Field(default=None, max_length=2000)
    active: bool = True


class SupplierDirectPriceCreateRequest(BaseModel):
    entry_id: str = Field(min_length=1, max_length=300)
    supplier_name: str = Field(min_length=1, max_length=200)
    source_type: Literal["email", "phone", "whatsapp", "portal", "api", "manual"]
    source_reference_id: Optional[str] = Field(default=None, max_length=300)
    cost: float = Field(gt=0)
    currency: str = "EUR"
    transit_time: Optional[str] = Field(default=None, max_length=120)
    validity_date: Optional[str] = Field(default=None, max_length=80)
    vehicle_available_date: Optional[str] = Field(default=None, max_length=80)
    equipment_type: Optional[str] = Field(default=None, max_length=120)
    pricing_basis: Optional[Literal["all_in", "base_freight_plus_extras"]] = None
    included_costs: Optional[list[str]] = None
    excluded_costs: Optional[list[str]] = None
    notes: Optional[str] = Field(default=None, max_length=2000)


class SupplierNegotiationCreateRequest(BaseModel):
    entry_id: str = Field(min_length=1, max_length=300)
    before_offer_id: str = Field(min_length=1, max_length=300)
    after_offer_id: str = Field(min_length=1, max_length=300)
    channel: Literal["phone", "whatsapp", "email", "manual"]
    note: Optional[str] = Field(default=None, max_length=1000)


class SupplierFixedRateUseRequest(BaseModel):
    entry_id: str = Field(min_length=1, max_length=300)


class SupplierFixedRateStatusRequest(BaseModel):
    active: bool


class SupplierAwardSelectRequest(BaseModel):
    offer_id: str = Field(min_length=1, max_length=300)


class MinaJobAutomationOverrideRequest(BaseModel):
    disable_supplier_reminders: bool = False
    disable_customer_deadline_updates: bool = False
    supplier_reminder_mode: Optional[Literal["manual", "approval_required", "automatic"]] = None
    customer_deadline_update_mode: Optional[Literal["manual", "approval_required", "automatic"]] = None


class AutomationApprovalDecisionRequest(BaseModel):
    decision: Literal["approve", "reject"]
    reason: Optional[str] = Field(default=None, max_length=800)


class PerformanceSettingsRequest(BaseModel):
    first_look_target_minutes: Optional[int] = Field(default=15, ge=1, le=240)
    decision_target_minutes: Optional[int] = Field(default=15, ge=1, le=480)


class AgencyAutomationPolicyRequest(BaseModel):
    supplier_reminder_mode: Optional[Literal["manual", "approval_required", "automatic"]] = None
    customer_deadline_update_mode: Optional[Literal["manual", "approval_required", "automatic"]] = None


class CustomerAutomationPolicyRequest(BaseModel):
    supplier_reminder_mode: Optional[Literal["manual", "approval_required", "automatic"]] = None
    customer_deadline_update_mode: Optional[Literal["manual", "approval_required", "automatic"]] = None


class DirectedWorkAssignmentRequest(BaseModel):
    target_email: str = Field(min_length=3, max_length=254)
    reason: Optional[str] = Field(default=None, max_length=500)


class MinaJobOwnersRequest(BaseModel):
    sales_owner: Optional[str] = Field(default=None, max_length=200)
    operations_owner: Optional[str] = Field(default=None, max_length=200)


class MinaJobStageTransitionRequest(BaseModel):
    target_stage: Literal[
        "pricing", "quote_ready", "quote_sent", "negotiation",
        "accepted", "operations", "operation_opened",
        "supplier_confirmation_pending", "vehicle_details_pending",
        "vehicle_assigned", "pre_loading_check", "ready_for_loading",
        "loaded", "in_transit", "delivery", "delivered",
        "pod_cmr_pending", "closing_review", "completed",
        "lost", "cancelled",
    ]
    reason: Optional[str] = None


class MinaJobLossFeedbackRequest(BaseModel):
    entry_id: str = Field(min_length=1, max_length=300)
    category: Literal[
        "price", "transit_time", "capacity_availability", "service_scope",
        "customer_cancelled", "competitor_selected", "customer_no_response",
        "timing_deadline", "payment_terms", "relationship_preference",
        "internal_customer_decision", "other", "unknown",
    ]
    evidence_basis: Literal[
        "customer_explicit", "operator_assessment", "internal_customer_decision", "unknown",
    ]
    source_channel: Literal[
        "email", "phone", "whatsapp", "portal", "face_to_face", "internal", "other", "unknown",
    ]
    note: str = Field(min_length=3, max_length=1200)
    competitor_name: Optional[str] = Field(default=None, max_length=240)
    customer_stated_target_price: Optional[float] = Field(default=None, gt=0)
    currency: Optional[str] = Field(default=None, min_length=3, max_length=3)
    supersedes_feedback_id: Optional[str] = Field(default=None, max_length=100)


class OperationStartRequest(BaseModel):
    closure_reason: Optional[str] = Field(default=None, max_length=1000)


class OperationStartDecisionRequest(BaseModel):
    decision: Literal["approve", "reject"]
    reason: Optional[str] = Field(default=None, max_length=1000)


class OperationExecutionUpdateRequest(BaseModel):
    supplier_confirmed_at: Optional[datetime] = None
    vehicle_plate: Optional[str] = Field(default=None, max_length=80)
    driver_name: Optional[str] = Field(default=None, max_length=200)
    driver_phone: Optional[str] = Field(default=None, max_length=80)
    vehicle_assigned_at: Optional[datetime] = None
    loading_appointment_at: Optional[datetime] = None
    loaded_at: Optional[datetime] = None
    current_location: Optional[str] = Field(default=None, max_length=300)
    current_eta: Optional[datetime] = None
    delivery_appointment_at: Optional[datetime] = None
    delivered_at: Optional[datetime] = None
    pod_received_at: Optional[datetime] = None
    cmr_received_at: Optional[datetime] = None


class OperationExceptionCreateRequest(BaseModel):
    entry_id: str = Field(min_length=1, max_length=300)
    exception_type: Literal[
        "border_congestion", "breakdown", "documentation", "customs", "appointment",
        "route_deviation", "weather", "loading", "delivery", "damage", "other",
    ]
    impact_level: Literal["deviation", "delivery_risk", "actual_delay"]
    cause: str = Field(min_length=1, max_length=1200)
    location: Optional[str] = Field(default=None, max_length=300)
    old_eta: Optional[datetime] = None
    new_eta: Optional[datetime] = None
    customer_impact_summary: Optional[str] = Field(default=None, max_length=1200)
    next_action: Optional[str] = Field(default=None, max_length=1200)
    source_type: Literal[
        "supplier_email", "supplier_phone", "whatsapp", "gps", "operator", "system", "other"
    ]
    source_reference: Optional[str] = Field(default=None, max_length=300)
    reported_at: Optional[datetime] = None


class OperationExceptionUpdateRequest(BaseModel):
    exception_type: Optional[Literal[
        "border_congestion", "breakdown", "documentation", "customs", "appointment",
        "route_deviation", "weather", "loading", "delivery", "damage", "other",
    ]] = None
    impact_level: Optional[Literal["deviation", "delivery_risk", "actual_delay"]] = None
    cause: Optional[str] = Field(default=None, min_length=1, max_length=1200)
    location: Optional[str] = Field(default=None, max_length=300)
    old_eta: Optional[datetime] = None
    new_eta: Optional[datetime] = None
    customer_impact_summary: Optional[str] = Field(default=None, max_length=1200)
    next_action: Optional[str] = Field(default=None, max_length=1200)
    source_type: Optional[Literal[
        "supplier_email", "supplier_phone", "whatsapp", "gps", "operator", "system", "other"
    ]] = None
    source_reference: Optional[str] = Field(default=None, max_length=300)
    reported_at: Optional[datetime] = None


class OperationExceptionResolveRequest(BaseModel):
    resolution_note: str = Field(min_length=1, max_length=1200)


class SupplierDecisionOutcomeRequest(BaseModel):
    entry_id: str = Field(min_length=1, max_length=300)
    overall_outcome: Literal["successful", "acceptable", "problematic"]
    communication_quality: Literal["good", "acceptable", "poor"]
    would_choose_again: Literal["yes", "unsure", "no"]
    note: Optional[str] = Field(default=None, max_length=1200)


class LearningFactCreateRequest(BaseModel):
    entry_id: str = Field(min_length=1, max_length=300)
    subject_type: Literal["customer", "supplier", "route", "operation"]
    subject_id: str = Field(min_length=1, max_length=300)
    subject_label: str = Field(min_length=1, max_length=300)
    fact_key: str = Field(pattern=r"^[a-z0-9][a-z0-9_.-]{1,119}$")
    context_key: Optional[str] = Field(default=None, max_length=240)
    value: Any
    value_unit: Optional[str] = Field(default=None, max_length=80)
    confidence: float = Field(ge=0, le=1)
    source_type: Literal[
        "manual", "excel_import", "email", "operation_history", "portal", "system", "minai_inference"
    ]
    evidence: list[LearningEvidence] = Field(min_length=1, max_length=20)
    supersedes_fact_id: Optional[str] = Field(default=None, max_length=100)


class LearningFactReviewRequest(BaseModel):
    review_note: str = Field(min_length=1, max_length=1200)


class AirRateStructureCandidateDecisionRequest(BaseModel):
    decision: Literal["confirm", "reject"]
    review_note: str = Field(min_length=1, max_length=800)


class AirRateTableRowDecisionRequest(BaseModel):
    decision: Literal["confirm", "reject"]
    review_note: str = Field(min_length=1, max_length=800)


class AirRateSurchargeCandidateDecisionRequest(BaseModel):
    decision: Literal["confirm", "reject"]
    review_note: str = Field(min_length=1, max_length=800)


class AirRateSurchargeApplicationBasisRequest(BaseModel):
    application_basis: Literal["actual_weight", "chargeable_weight", "pivot_billed_weight", "flat"]
    review_note: str = Field(min_length=1, max_length=800)


class AirRateSurchargeApplicabilityScopeRequest(BaseModel):
    applicability_scope: Literal["source_wide", "destination_specific"]
    destination_code: Optional[str] = Field(default=None, pattern=r"^[A-Za-z]{3}$")
    review_note: str = Field(min_length=1, max_length=800)


class AirRateSurchargeOperationalConditionsRequest(BaseModel):
    cargo_applicability: Literal["source_scope", "general_cargo", "special_cargo"]
    routing_applicability: Literal["all_source_routings", "direct_only", "connecting_only", "via_airport"]
    via_airport: Optional[str] = Field(default=None, pattern=r"^[A-Za-z]{3}$")
    review_note: str = Field(min_length=1, max_length=800)


class AirRateSurchargeFlatQuantityBasisRequest(BaseModel):
    flat_quantity_basis: Literal["per_shipment", "per_awb", "per_hawb", "per_mawb"]
    review_note: str = Field(min_length=1, max_length=800)


class AirRateValidityReviewRequest(BaseModel):
    valid_from: date
    valid_to: date
    review_note: str = Field(min_length=1, max_length=800)


class AirRateWeightRoundingReviewRequest(BaseModel):
    rounding_mode: Literal["none", "ceiling"]
    increment_kg: Optional[float] = Field(default=None, gt=0, le=100)
    review_note: str = Field(min_length=1, max_length=800)


class AirFxRateEvidenceRequest(BaseModel):
    entry_id: str = Field(min_length=1, max_length=300)
    inquiry_reference: str = Field(min_length=1, max_length=300)
    base_currency: str = Field(pattern=r"^[A-Za-z]{3}$")
    quote_currency: str = Field(pattern=r"^[A-Za-z]{3}$")
    rate: float = Field(gt=0, le=1_000_000)
    effective_at: datetime
    evidence_source: Literal["bank", "central_bank", "airline", "manual_document", "other"]
    evidence_reference: str = Field(min_length=1, max_length=500)
    evidence_note: str = Field(min_length=1, max_length=800)


class AirAdditionalCostEvidenceRequest(BaseModel):
    entry_id: str = Field(min_length=1, max_length=300)
    inquiry_reference: str = Field(min_length=1, max_length=300)
    cost_category: Literal[
        "pickup", "origin_handling", "origin_terminal", "documentation",
        "customs_service_fee", "destination_handling", "destination_terminal",
        "delivery", "other",
    ]
    provider_name: str = Field(min_length=1, max_length=200)
    amount: float = Field(gt=0, le=1_000_000_000)
    currency: str = Field(pattern=r"^[A-Za-z]{3}$")
    quantity_basis: Literal["per_shipment", "per_awb", "per_hawb", "per_mawb"]
    evidence_source: Literal["email", "phone", "whatsapp", "portal", "manual_document", "other"]
    evidence_reference: str = Field(min_length=1, max_length=500)
    evidence_note: str = Field(min_length=1, max_length=1200)


class AirCostScopeRequirementRequest(BaseModel):
    category: Literal[
        "pickup", "origin_handling", "origin_terminal", "documentation",
        "customs_service_fee", "destination_handling", "destination_terminal",
        "delivery", "other",
    ]
    status: Literal["required", "not_applicable", "unresolved"]
    rationale: str = Field(min_length=1, max_length=800)


class AirCostScopeReviewRequest(BaseModel):
    entry_id: str = Field(min_length=1, max_length=300)
    inquiry_reference: str = Field(min_length=1, max_length=300)
    requirements: list[AirCostScopeRequirementRequest] = Field(min_length=9, max_length=9)
    review_note: str = Field(min_length=1, max_length=1200)


class AirServiceAvailabilityRequest(BaseModel):
    entry_id: str = Field(min_length=1, max_length=300)
    inquiry_reference: str = Field(min_length=1, max_length=300)
    destination_code: str = Field(pattern=r"^[A-Za-z]{3}$")
    routing_context: Literal["direct", "connecting"]
    via_airport: Optional[str] = Field(default=None, pattern=r"^[A-Za-z]{3}$")
    service_date: date
    expected_delivery_date: Optional[date] = None
    capacity_status: Literal["available", "unavailable"]
    schedule_status: Literal["confirmed", "not_confirmed"]
    flight_reference: Optional[str] = Field(default=None, max_length=120)
    evidence_channel: Literal["email", "phone", "whatsapp", "portal", "other"]
    evidence_reference: str = Field(min_length=1, max_length=300)
    evidence_note: str = Field(min_length=1, max_length=1200)


class AirFreightCalculationPreviewRequest(BaseModel):
    actual_weight_kg: float = Field(gt=0, le=1_000_000)
    volumetric_weight_kg: Optional[float] = Field(default=None, gt=0, le=1_000_000)
    total_volume_cm3: Optional[float] = Field(default=None, gt=0, le=1_000_000_000)


class AirReviewedSurchargeCostPreviewRequest(BaseModel):
    actual_weight_kg: float = Field(gt=0, le=1_000_000)
    volumetric_weight_kg: Optional[float] = Field(default=None, gt=0, le=1_000_000)
    total_volume_cm3: Optional[float] = Field(default=None, gt=0, le=1_000_000_000)
    cargo_context: Literal["general_cargo", "special_cargo"]
    routing_context: Literal["direct", "connecting"]
    via_airport: Optional[str] = Field(default=None, pattern=r"^[A-Za-z]{3}$")
    reference_date: Optional[date] = None
    inquiry_reference: Optional[str] = Field(default=None, max_length=300)
    fx_evidence_ids: list[str] = Field(default_factory=list, max_length=20)
    additional_cost_evidence_ids: list[str] = Field(default_factory=list, max_length=100)
    fx_reference_at: Optional[datetime] = None
    shipment_count: Optional[int] = Field(default=None, ge=1, le=1000)
    awb_count: Optional[int] = Field(default=None, ge=1, le=1000)
    hawb_count: Optional[int] = Field(default=None, ge=1, le=1000)
    mawb_count: Optional[int] = Field(default=None, ge=1, le=1000)


class AirCostScopeCoveragePreviewRequest(AirReviewedSurchargeCostPreviewRequest):
    cost_scope_review_id: str = Field(min_length=1, max_length=300)
    inquiry_reference: str = Field(min_length=1, max_length=300)


class AirUnsupportedCostSemanticRequirementRequest(BaseModel):
    semantic: Literal[
        "weight_based_additional_cost", "percentage_additional_cost",
        "minimum_tiered_formula_additional_cost", "customs_duties_taxes",
        "other_unmodeled_cost",
    ]
    status: Literal["unresolved", "not_applicable", "applicable_unresolved"]
    rationale: str = Field(min_length=1, max_length=800)


class AirUnsupportedCostSemanticsReviewRequest(BaseModel):
    entry_id: str = Field(min_length=1, max_length=300)
    inquiry_reference: str = Field(min_length=1, max_length=300)
    requirements: list[AirUnsupportedCostSemanticRequirementRequest] = Field(min_length=5, max_length=5)
    review_note: str = Field(min_length=1, max_length=1200)


class AirCostCompletenessPreviewRequest(AirCostScopeCoveragePreviewRequest):
    unsupported_cost_semantics_review_id: str = Field(min_length=1, max_length=300)


class AirCustomerPricingPreviewRequest(AirCostCompletenessPreviewRequest):
    customer_id: str = Field(min_length=1, max_length=200)
    quote_pricing_override: Optional[PricingFormula] = None


class AirQuoteReadinessPreviewRequest(BaseModel):
    cost_scope_review_id: str = Field(min_length=1, max_length=300)
    unsupported_cost_semantics_review_id: str = Field(min_length=1, max_length=300)
    inquiry_reference: str = Field(min_length=1, max_length=300)
    customer_id: str = Field(min_length=1, max_length=200)
    service_date: date
    shipment: Shipment
    cargo_context: Literal["general_cargo", "special_cargo"]
    routing_context: Literal["direct", "connecting"]
    via_airport: Optional[str] = Field(default=None, pattern=r"^[A-Za-z]{3}$")
    fx_evidence_ids: list[str] = Field(default_factory=list, max_length=20)
    additional_cost_evidence_ids: list[str] = Field(default_factory=list, max_length=100)
    fx_reference_at: Optional[datetime] = None
    shipment_count: Optional[int] = Field(default=None, ge=1, le=1000)
    awb_count: Optional[int] = Field(default=None, ge=1, le=1000)
    hawb_count: Optional[int] = Field(default=None, ge=1, le=1000)
    mawb_count: Optional[int] = Field(default=None, ge=1, le=1000)
    quote_pricing_override: Optional[PricingFormula] = None


class AirLearningAdvisoryRequest(BaseModel):
    routing_context: Literal["direct", "connecting"]
    via_airport: Optional[str] = Field(default=None, pattern=r"^[A-Za-z]{3}$")


class AirLearningFeedbackRequest(BaseModel):
    entry_id: str = Field(min_length=1, max_length=300)
    tariff_usage: Literal["used_as_quoted", "used_with_correction", "not_used"]
    actual_airline_name: str = Field(min_length=1, max_length=200)
    actual_routing_context: Literal["direct", "connecting"]
    actual_via_airport: Optional[str] = Field(default=None, pattern=r"^[A-Za-z]{3}$")
    actual_service_date: Optional[date] = None
    actual_delivery_date: Optional[date] = None
    actual_chargeable_weight_kg: Optional[Decimal] = Field(default=None, gt=0)
    actual_cost_amount: Optional[Decimal] = Field(default=None, gt=0)
    actual_cost_currency: Optional[str] = Field(default=None, pattern=r"^[A-Za-z]{3}$")
    correction_categories: list[Literal[
        "chargeable_weight", "base_rate", "surcharge", "local_cost", "fx", "airline",
        "routing", "service_date", "delivery_date", "other",
    ]] = Field(default_factory=list, max_length=10)
    evidence_source: Literal[
        "airline_invoice", "airline_booking_confirmation", "airline_email", "portal", "operator", "other"
    ]
    source_reference: str = Field(min_length=1, max_length=300)
    note: str = Field(min_length=3, max_length=1200)
    supersedes_feedback_id: Optional[str] = Field(default=None, max_length=100)


class AirQuotePreparationRequest(BaseModel):
    review_id: str = Field(min_length=1, max_length=300)
    candidate_id: str = Field(min_length=1, max_length=300)
    cost_scope_review_id: str = Field(min_length=1, max_length=300)
    unsupported_cost_semantics_review_id: str = Field(min_length=1, max_length=300)
    inquiry_reference: str = Field(min_length=1, max_length=300)
    customer_id: str = Field(min_length=1, max_length=200)
    service_date: date
    cargo_context: Literal["general_cargo", "special_cargo"]
    routing_context: Literal["direct", "connecting"]
    via_airport: Optional[str] = Field(default=None, pattern=r"^[A-Za-z]{3}$")
    fx_evidence_ids: list[str] = Field(default_factory=list, max_length=20)
    additional_cost_evidence_ids: list[str] = Field(default_factory=list, max_length=100)
    fx_reference_at: Optional[datetime] = None
    shipment_count: Optional[int] = Field(default=None, ge=1, le=1000)
    awb_count: Optional[int] = Field(default=None, ge=1, le=1000)
    hawb_count: Optional[int] = Field(default=None, ge=1, le=1000)
    mawb_count: Optional[int] = Field(default=None, ge=1, le=1000)
    quote_pricing_override: Optional[PricingFormula] = None


class AirOperationalReadinessPreviewRequest(BaseModel):
    inquiry_reference: str = Field(min_length=1, max_length=300)
    service_date: date
    actual_weight_kg: float = Field(gt=0, le=1_000_000)
    volumetric_weight_kg: Optional[float] = Field(default=None, gt=0, le=1_000_000)
    total_volume_cm3: Optional[float] = Field(default=None, gt=0, le=1_000_000_000)
    cargo_context: Literal["general_cargo", "special_cargo"]
    routing_context: Literal["direct", "connecting"]
    via_airport: Optional[str] = Field(default=None, pattern=r"^[A-Za-z]{3}$")
    fx_evidence_ids: list[str] = Field(default_factory=list, max_length=20)
    additional_cost_evidence_ids: list[str] = Field(default_factory=list, max_length=100)
    fx_reference_at: Optional[datetime] = None
    shipment_count: Optional[int] = Field(default=None, ge=1, le=1000)
    awb_count: Optional[int] = Field(default=None, ge=1, le=1000)
    hawb_count: Optional[int] = Field(default=None, ge=1, le=1000)
    mawb_count: Optional[int] = Field(default=None, ge=1, le=1000)


class PreviewAttachmentReviewRequest(BaseModel):
    corrections: dict[str, Any] = Field(default_factory=dict)


class ApplyAttachmentReviewRequest(BaseModel):
    operator_identity: Optional[str] = None
    corrections: dict[str, Any] = Field(default_factory=dict)
    preview_token: str = Field(pattern=r"^[0-9a-f]{64}$")


class RejectAttachmentReviewRequest(BaseModel):
    operator_identity: Optional[str] = None
    rejection_reason: str


class PrepareQuoteSendRequest(BaseModel):
    recipient_email: str
    approval_id: str
    supplier_quote: SupplierQuote
    customer_quote: CustomerQuote
    quote_draft: QuoteDraft


class QuoteCaseRevisionRequest(BaseModel):
    expected_approval_id: str
    subject: str
    body: str
    final_price: Optional[float] = Field(
        default=None,
        gt=0,
    )
    operator_note: Optional[str] = None


class QuoteCaseManualSentRequest(BaseModel):
    expected_approval_id: str
    recipient_email: str
    sent_by: Optional[str] = None


class QuoteCaseAutomatedSendRequest(BaseModel):
    expected_approval_id: str
    recipient_email: str


class QuoteCaseSendReconciliationRequest(BaseModel):
    expected_approval_id: str
    outcome: Literal["confirmed_sent", "confirmed_not_sent"]
    observed_sent_at: Optional[datetime] = None
    note: Optional[str] = Field(default=None, max_length=1000)


class SupplierSendReconciliationRequest(BaseModel):
    outcome: Literal["confirmed_sent", "confirmed_not_sent"]
    observed_sent_at: Optional[datetime] = None
    note: Optional[str] = Field(default=None, max_length=1000)


class QuoteApprovalApproveRequest(BaseModel):
    approved_by: Optional[str] = None


class QuoteApprovalRejectRequest(BaseModel):
    rejection_reason: str


class SupplierRFQApproveRequest(BaseModel):
    approved_by: Optional[str] = None


class SupplierRFQManualSentRequest(BaseModel):
    recorded_by: Optional[str] = None


class SupplierRFQAcknowledgementRequest(BaseModel):
    channel: Literal["phone", "whatsapp", "manual"]


class SupplierContactAttemptRequest(BaseModel):
    channel: Literal["phone", "whatsapp"]
    outcome: Literal["acknowledged_working", "no_response", "unreachable"]
    note: Optional[str] = Field(default=None, max_length=500)


class SupplierEscalationEvidenceRequest(BaseModel):
    level: Literal["operator", "management"]
    channel: Literal["phone", "whatsapp"]
    outcome: Literal["acknowledged_working", "no_response", "unreachable"]
    note: Optional[str] = Field(default=None, max_length=500)


class DemoSupplierResponseRequest(BaseModel):
    scenario: Literal[
        "acknowledged", "quoted", "incomplete_quote", "no_capacity", "needs_clarification"
    ]


class SupplierRFQResponseRequest(BaseModel):
    supplier_name: str
    rfq_priority: int
    status: Literal[
        "quoted",
        "no_capacity",
        "declined",
        "needs_clarification",
    ]
    cost: Optional[float] = None
    currency: Optional[str] = None
    transit_time: Optional[str] = None
    validity_date: Optional[str] = None
    vehicle_available_date: Optional[str] = None
    equipment_type: Optional[str] = None
    pricing_basis: Optional[
        Literal["all_in", "base_freight_plus_extras"]
    ] = None
    included_costs: Optional[List[str]] = None
    excluded_costs: Optional[List[str]] = None
    notes: Optional[str] = None
    recorded_by: Optional[str] = None


class ResumeSupplierQuoteRequest(BaseModel):
    quote_pricing_override: Optional[PricingFormula] = None
    supplier_selection_override_name: Optional[str] = Field(default=None, max_length=240)
    supplier_selection_override_reason: Optional[str] = Field(default=None, max_length=1200)
    supplier_selection_override_reason_category: Optional[Literal[
        "price", "capacity_certainty", "relationship_loyalty", "customer_preference",
        "operational_experience", "timing_transit", "management_decision", "other",
    ]] = None



class InboundSenderResolveRequest(BaseModel):
    subject_type: Literal["customer", "supplier"]
    subject_id: Optional[str] = Field(default=None, max_length=120)
    subject_name: Optional[str] = Field(default=None, max_length=240)
    note: Optional[str] = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def validate_target(self):
        subject_id = (self.subject_id or "").strip()
        subject_name = (self.subject_name or "").strip()
        if bool(subject_id) == bool(subject_name):
            raise ValueError(
                "Provide exactly one of subject_id (existing master) or subject_name (new master)."
            )
        self.subject_id = subject_id or None
        self.subject_name = subject_name or None
        return self


class InboundSenderDismissRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=1000)


class CustomerMasterCreateRequest(BaseModel):
    entry_id: str = Field(min_length=1, max_length=300)
    customer_name: str = Field(min_length=1, max_length=240)
    active: bool = True
    aliases: list[str] = Field(default_factory=list)
    trusted_sender_addresses: list[str] = Field(default_factory=list)
    trusted_sender_domains: list[str] = Field(default_factory=list)
    contacts: list[MasterContact] = Field(default_factory=list)
    sales_owner: Optional[str] = Field(default=None, max_length=200)
    default_commodity: Optional[str] = Field(default=None, max_length=300)
    default_equipment_type: Optional[str] = Field(default=None, max_length=300)
    default_pickup_city: Optional[str] = Field(default=None, max_length=200)
    default_pickup_area: Optional[str] = Field(default=None, max_length=300)
    default_pickup_country: Optional[str] = Field(default=None, max_length=120)
    default_delivery_city: Optional[str] = Field(default=None, max_length=200)
    default_delivery_country: Optional[str] = Field(default=None, max_length=120)
    price_sensitivity: Optional[str] = Field(default=None, max_length=80)
    time_sensitivity: Optional[str] = Field(default=None, max_length=80)
    pricing_policy: Optional[PricingFormula] = None
    supplier_reminder_mode: Optional[Literal["manual", "approval_required", "automatic"]] = None
    customer_deadline_update_mode: Optional[Literal["manual", "approval_required", "automatic"]] = None
    operational_notes: list[str] = Field(default_factory=list)


class CustomerMasterUpdateRequest(BaseModel):
    customer_name: str = Field(min_length=1, max_length=240)
    active: bool = True
    aliases: list[str] = Field(default_factory=list)
    trusted_sender_addresses: list[str] = Field(default_factory=list)
    trusted_sender_domains: list[str] = Field(default_factory=list)
    contacts: list[MasterContact] = Field(default_factory=list)
    sales_owner: Optional[str] = Field(default=None, max_length=200)
    default_commodity: Optional[str] = Field(default=None, max_length=300)
    default_equipment_type: Optional[str] = Field(default=None, max_length=300)
    default_pickup_city: Optional[str] = Field(default=None, max_length=200)
    default_pickup_area: Optional[str] = Field(default=None, max_length=300)
    default_pickup_country: Optional[str] = Field(default=None, max_length=120)
    default_delivery_city: Optional[str] = Field(default=None, max_length=200)
    default_delivery_country: Optional[str] = Field(default=None, max_length=120)
    price_sensitivity: Optional[str] = Field(default=None, max_length=80)
    time_sensitivity: Optional[str] = Field(default=None, max_length=80)
    pricing_policy: Optional[PricingFormula] = None
    supplier_reminder_mode: Optional[Literal["manual", "approval_required", "automatic"]] = None
    customer_deadline_update_mode: Optional[Literal["manual", "approval_required", "automatic"]] = None
    operational_notes: list[str] = Field(default_factory=list)


class SupplierMasterCreateRequest(BaseModel):
    entry_id: str = Field(min_length=1, max_length=300)
    supplier_name: str = Field(min_length=1, max_length=240)
    active: bool = True
    role: Literal["primary", "backup", "specialist"] = "backup"
    trusted_sender_addresses: list[str] = Field(default_factory=list)
    trusted_sender_domains: list[str] = Field(default_factory=list)
    contacts: list[MasterContact] = Field(default_factory=list)
    geographies: list[SupplierGeographyCapability] = Field(default_factory=list)
    service_types: list[str] = Field(default_factory=list)
    equipment_types: list[str] = Field(default_factory=list)
    special_capabilities: list[str] = Field(default_factory=list)
    priority_routes: list[str] = Field(default_factory=list)
    legacy_region_tags: list[str] = Field(default_factory=list)
    reliability_score: float = Field(default=0.5, ge=0, le=1)
    price_score: float = Field(default=0.5, ge=0, le=1)
    speed_score: float = Field(default=0.5, ge=0, le=1)
    relationship: SupplierRelationshipSettings = Field(default_factory=SupplierRelationshipSettings)
    notes: str = Field(default="Master supplier profile.", min_length=1, max_length=2000)


class SupplierMasterUpdateRequest(BaseModel):
    supplier_name: str = Field(min_length=1, max_length=240)
    active: bool = True
    role: Literal["primary", "backup", "specialist"] = "backup"
    trusted_sender_addresses: list[str] | None = None
    trusted_sender_domains: list[str] | None = None
    contacts: list[MasterContact] = Field(default_factory=list)
    geographies: list[SupplierGeographyCapability] = Field(default_factory=list)
    service_types: list[str] = Field(default_factory=list)
    equipment_types: list[str] = Field(default_factory=list)
    special_capabilities: list[str] = Field(default_factory=list)
    priority_routes: list[str] = Field(default_factory=list)
    legacy_region_tags: list[str] = Field(default_factory=list)
    reliability_score: float = Field(default=0.5, ge=0, le=1)
    price_score: float = Field(default=0.5, ge=0, le=1)
    speed_score: float = Field(default=0.5, ge=0, le=1)
    relationship: SupplierRelationshipSettings = Field(default_factory=SupplierRelationshipSettings)
    notes: str = Field(default="Master supplier profile.", min_length=1, max_length=2000)


class CustomerMemoryCreateRequest(BaseModel):
    customer_name: str
    active: bool = True
    aliases: List[str] = []
    trusted_sender_addresses: List[str] = []
    trusted_sender_domains: List[str] = []

    default_commodity: Optional[str] = None
    default_equipment_type: Optional[str] = None

    price_sensitivity: Optional[str] = None
    time_sensitivity: Optional[str] = None
    pricing_policy: Optional[PricingFormula] = None

    default_pickup_city: Optional[str] = None
    default_pickup_area: Optional[str] = None
    default_pickup_country: Optional[str] = None

    default_delivery_city: Optional[str] = None
    default_delivery_country: Optional[str] = None

    last_updated_by: Optional[str] = "ui"
    change_note: Optional[str] = "Customer profile created from UI."

    operational_notes: List[str] = []

class CustomerMemoryUpdateRequest(BaseModel):
    original_customer_name: str
    customer_name: str
    active: bool = True
    aliases: List[str] = []
    trusted_sender_addresses: List[str] = []
    trusted_sender_domains: List[str] = []

    default_commodity: Optional[str] = None
    default_equipment_type: Optional[str] = None

    price_sensitivity: Optional[str] = None
    time_sensitivity: Optional[str] = None
    pricing_policy: Optional[PricingFormula] = None

    default_pickup_city: Optional[str] = None
    default_pickup_area: Optional[str] = None
    default_pickup_country: Optional[str] = None

    default_delivery_city: Optional[str] = None
    default_delivery_country: Optional[str] = None

    last_updated_by: Optional[str] = "ui"
    change_note: Optional[str] = "Customer profile updated from UI."

    operational_notes: List[str] = []

class CustomerMemoryStatusUpdateRequest(BaseModel):
    customer_name: str
    active: bool

class CustomerMemoryImportValidateRequest(BaseModel):
    import_data: dict

class CustomerMemoryRestoreRequest(BaseModel):
    file_name: str

RESERVED_CUSTOMER_MEMORY_TERMS = {
    "test",
    "demo",
    "deneme",
    "sample",
    "example",
    "dummy",
    "unknown",
    "unknown customer",
    "müşteri",
    "firma",
    "company",
    "customer",
    "client",
}


def normalize_import_value(value) -> str:
    if value is None:
        return ""

    return str(value).strip().lower()


def validate_customer_memory_import_data(import_data: dict) -> dict:
    profiles = import_data.get("profiles")

    errors = []
    warnings = []

    if profiles is None:
        return {
            "valid": False,
            "profile_count": 0,
            "customer_names": [],
            "errors": ["Geçersiz export formatı: 'profiles' alanı bulunamadı."],
            "warnings": [],
        }

    if not isinstance(profiles, list):
        return {
            "valid": False,
            "profile_count": 0,
            "customer_names": [],
            "errors": ["Geçersiz export formatı: 'profiles' alanı liste olmalı."],
            "warnings": [],
        }

    customer_names = []
    seen_names = set()
    seen_aliases = set()

    duplicate_names = []
    duplicate_aliases = []
    reserved_warnings = []

    for index, profile in enumerate(profiles, start=1):
        if not isinstance(profile, dict):
            errors.append(f"Profile #{index}: profil objesi geçerli değil.")
            continue

        customer_name = str(profile.get("customer_name", "")).strip()
        aliases = profile.get("aliases", [])

        customer_names.append(customer_name or f"Unnamed profile #{index}")

        normalized_name = normalize_import_value(customer_name)

        if normalized_name in RESERVED_CUSTOMER_MEMORY_TERMS:
            reserved_warnings.append(
                f"Profile #{index}: reserved customer name kullanıyor: {customer_name}"
            )

        if normalized_name:
            if normalized_name in seen_names:
                duplicate_names.append(customer_name)
            seen_names.add(normalized_name)

        if not isinstance(aliases, list):
            errors.append(f"Profile #{index}: aliases alanı liste değil.")
            aliases = []

        for alias in aliases:
            normalized_alias = normalize_import_value(alias)

            if normalized_alias in RESERVED_CUSTOMER_MEMORY_TERMS:
                reserved_warnings.append(
                    f"Profile #{index}: reserved alias kullanıyor: {alias}"
                )

            if normalized_alias:
                if normalized_alias in seen_aliases:
                    duplicate_aliases.append(str(alias))
                seen_aliases.add(normalized_alias)

    for name in duplicate_names:
        warnings.append(f"Duplicate customer name bulundu: {name}")

    for alias in duplicate_aliases:
        warnings.append(f"Duplicate alias bulundu: {alias}")

    warnings.extend(reserved_warnings)

    return {
        "valid": len(errors) == 0,
        "profile_count": len(profiles),
        "customer_names": customer_names,
        "errors": errors,
        "warnings": warnings,
        "duplicate_names": duplicate_names,
        "duplicate_aliases": duplicate_aliases,
        "reserved_warnings": reserved_warnings,
    }

def build_customer_memory_import_dry_run(import_data: dict) -> dict:
    validation_result = validate_customer_memory_import_data(import_data)

    if not validation_result.get("valid"):
        return {
            "valid": False,
            "profile_count": validation_result.get("profile_count", 0),
            "errors": validation_result.get("errors", []),
            "warnings": validation_result.get("warnings", []),
            "new_profiles": [],
            "existing_profiles": [],
            "name_conflicts": [],
            "alias_conflicts": [],
            "will_add": [],
            "will_update": [],
            "will_skip": [],
        }

    imported_profiles = import_data.get("profiles", [])
    current_profiles = load_customer_memory()

    current_names = {}
    current_aliases = {}

    for profile in current_profiles:
        normalized_name = normalize_import_value(profile.customer_name)

        if normalized_name:
            current_names[normalized_name] = profile.customer_name

        for alias in profile.aliases:
            normalized_alias = normalize_import_value(alias)

            if normalized_alias:
                current_aliases[normalized_alias] = {
                    "alias": alias,
                    "customer_name": profile.customer_name,
                }

    new_profiles = []
    existing_profiles = []
    name_conflicts = []
    alias_conflicts = []
    will_add = []
    will_update = []
    will_skip = []

    for index, profile in enumerate(imported_profiles, start=1):
        customer_name = str(profile.get("customer_name", "")).strip()
        normalized_name = normalize_import_value(customer_name)
        aliases = profile.get("aliases", [])

        if not customer_name:
            will_skip.append(
                {
                    "profile_index": index,
                    "reason": "Customer name is empty.",
                }
            )
            continue

        if normalized_name in current_names:
            existing_profiles.append(customer_name)
            will_update.append(customer_name)
        else:
            new_profiles.append(customer_name)
            will_add.append(customer_name)

        if not isinstance(aliases, list):
            will_skip.append(
                {
                    "profile_index": index,
                    "customer_name": customer_name,
                    "reason": "Aliases field is not a list.",
                }
            )
            continue

        for alias in aliases:
            normalized_alias = normalize_import_value(alias)

            if not normalized_alias:
                continue

            current_alias_match = current_aliases.get(normalized_alias)

            if current_alias_match:
                matched_customer_name = current_alias_match["customer_name"]

                if normalize_import_value(matched_customer_name) != normalized_name:
                    alias_conflicts.append(
                        {
                            "import_customer_name": customer_name,
                            "alias": alias,
                            "existing_customer_name": matched_customer_name,
                        }
                    )

    return {
        "valid": True,
        "profile_count": len(imported_profiles),
        "current_profile_count": len(current_profiles),
        "errors": validation_result.get("errors", []),
        "warnings": validation_result.get("warnings", []),
        "new_profiles": new_profiles,
        "existing_profiles": existing_profiles,
        "name_conflicts": name_conflicts,
        "alias_conflicts": alias_conflicts,
        "will_add": will_add,
        "will_update": will_update,
        "will_skip": will_skip,
    }

@app.put("/customer-memory")
def update_customer_memory_profile(request: CustomerMemoryUpdateRequest):
    profile = CustomerMemoryProfile(
        customer_name=request.customer_name,
        active=request.active,
        aliases=request.aliases,
        trusted_sender_addresses=request.trusted_sender_addresses,
        trusted_sender_domains=request.trusted_sender_domains,
        default_commodity=request.default_commodity,
        default_equipment_type=request.default_equipment_type,
        price_sensitivity=request.price_sensitivity,
        time_sensitivity=request.time_sensitivity,
        pricing_policy=request.pricing_policy,
        default_pickup_city=request.default_pickup_city,
        default_pickup_area=request.default_pickup_area,
        default_pickup_country=request.default_pickup_country,
        default_delivery_city=request.default_delivery_city,
        default_delivery_country=request.default_delivery_country,
        operational_notes=request.operational_notes,
        last_updated_by=request.last_updated_by,
        change_note=request.change_note,
    )

    try:
        updated_profile = update_customer_profile(
            customer_name=request.original_customer_name,
            updated_profile=profile,
        )
    except ValueError as error:
        raise HTTPException(
            status_code=400,
            detail=str(error),
        )

    return {
        "status": "updated",
        "profile": updated_profile.model_dump(),
    }

@app.patch("/customer-memory/status")
def update_customer_memory_status(request: CustomerMemoryStatusUpdateRequest):
    try:
        updated_profile = set_customer_profile_active_status(
            customer_name=request.customer_name,
            active=request.active,
        )
    except ValueError as error:
        raise HTTPException(
            status_code=404,
            detail=str(error),
        )

    return {
        "status": "updated",
        "profile": updated_profile.model_dump(),
    }

@app.get("/customer-memory")
def get_customer_memory():
    profiles = load_customer_memory()

    return {
        "count": len(profiles),
        "profiles": [
            profile.model_dump()
            for profile in profiles
        ],
    }


@app.post("/customer-memory")
def create_customer_memory_profile(request: CustomerMemoryCreateRequest):
    profile = CustomerMemoryProfile(
        customer_name=request.customer_name,
        active=request.active,
        aliases=request.aliases,
        trusted_sender_addresses=request.trusted_sender_addresses,
        trusted_sender_domains=request.trusted_sender_domains,
        default_commodity=request.default_commodity,
        default_equipment_type=request.default_equipment_type,
        price_sensitivity=request.price_sensitivity,
        time_sensitivity=request.time_sensitivity,
        pricing_policy=request.pricing_policy,
        default_pickup_city=request.default_pickup_city,
        default_pickup_area=request.default_pickup_area,
        default_pickup_country=request.default_pickup_country,
        default_delivery_city=request.default_delivery_city,
        default_delivery_country=request.default_delivery_country,
        operational_notes=request.operational_notes,
        last_updated_by=request.last_updated_by,
        change_note=request.change_note,
    )

    try:
        saved_profile = save_customer_profile(profile)
    except ValueError as error:
        raise HTTPException(
            status_code=400,
            detail=str(error),
        )

    return {
        "status": "created",
        "profile": saved_profile.model_dump(),
    }

@app.get("/master-data/customers")
def list_customer_master_profiles():
    return {
        "customers": [item.model_dump() for item in master_data_repository.list_customers()]
    }


@app.post("/master-data/customers")
def create_customer_master_profile(
    request: CustomerMasterCreateRequest, http_request: Request,
):
    try:
        profile = create_customer_master(
            repository=master_data_repository,
            updated_by=_authenticated_operator(http_request),
            source="manual",
            **request.model_dump(),
        )
    except MasterDataConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return profile.model_dump()


@app.get("/master-data/customers/{customer_id}")
def get_customer_master_profile(customer_id: str):
    profile = master_data_repository.get_customer(customer_id)
    if profile is None:
        raise HTTPException(status_code=404, detail=f"Customer master not found: {customer_id}")
    return profile.model_dump()


@app.post("/master-data/customers/{customer_id}")
def update_customer_master_profile(
    customer_id: str, request: CustomerMasterUpdateRequest, http_request: Request,
):
    try:
        profile = update_customer_master(
            repository=master_data_repository, customer_id=customer_id,
            updated_by=_authenticated_operator(http_request), **request.model_dump(),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Customer master not found: {customer_id}") from exc
    except MasterDataConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return profile.model_dump()


@app.get("/master-data/suppliers")
def list_supplier_master_profiles():
    return {
        "suppliers": [item.model_dump() for item in master_data_repository.list_suppliers()]
    }


@app.post("/master-data/suppliers")
def create_supplier_master_profile(
    request: SupplierMasterCreateRequest, http_request: Request,
):
    try:
        profile = create_supplier_master(
            repository=master_data_repository,
            updated_by=_authenticated_operator(http_request),
            source="manual",
            **request.model_dump(),
        )
    except MasterDataConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return profile.model_dump()


@app.get("/master-data/suppliers/{supplier_id}")
def get_supplier_master_profile(supplier_id: str):
    profile = master_data_repository.get_supplier(supplier_id)
    if profile is None:
        raise HTTPException(status_code=404, detail=f"Supplier master not found: {supplier_id}")
    return profile.model_dump()


@app.post("/master-data/suppliers/{supplier_id}")
def update_supplier_master_profile(
    supplier_id: str, request: SupplierMasterUpdateRequest, http_request: Request,
):
    try:
        profile = update_supplier_master(
            repository=master_data_repository, supplier_id=supplier_id,
            updated_by=_authenticated_operator(http_request),
            **request.model_dump(exclude_none=True),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Supplier master not found: {supplier_id}") from exc
    except MasterDataConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return profile.model_dump()


def _supplier_import_mapping(raw: str) -> dict[str, str]:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=422, detail="supplier_import_mapping_invalid") from exc
    if not isinstance(payload, dict) or any(
        not isinstance(key, str) or not isinstance(value, str)
        for key, value in payload.items()
    ):
        raise HTTPException(status_code=422, detail="supplier_import_mapping_invalid")
    return payload


@app.post("/master-data/suppliers/import/inspect")
async def inspect_supplier_master_file(http_request: Request, file_name: str):
    content = await _read_bounded_upload_body(http_request, size_error_detail="supplier_import_file_size_exceeds_limit")
    try:
        return inspect_supplier_import(file_name=file_name, content=content)
    except (SupplierImportError, AttachmentContentVerificationError, AttachmentSafeExtractionError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/master-data/suppliers/import/preview")
async def preview_supplier_master_file(
    http_request: Request, file_name: str, table_name: str, mapping_json: str,
):
    content = await _read_bounded_upload_body(http_request, size_error_detail="supplier_import_file_size_exceeds_limit")
    try:
        result = preview_supplier_import(
            repository=master_data_repository, file_name=file_name, content=content,
            table_name=table_name, mapping=_supplier_import_mapping(mapping_json),
        )
        result.pop("_valid_payloads", None)
        return result
    except (SupplierImportError, AttachmentContentVerificationError, AttachmentSafeExtractionError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/master-data/suppliers/import/apply")
async def apply_supplier_master_file(
    http_request: Request, file_name: str, table_name: str,
    mapping_json: str, preview_token: str,
):
    content = await _read_bounded_upload_body(http_request, size_error_detail="supplier_import_file_size_exceeds_limit")
    try:
        return apply_supplier_import(
            repository=master_data_repository, file_name=file_name, content=content,
            table_name=table_name, mapping=_supplier_import_mapping(mapping_json),
            preview_token=preview_token,
            operator=_authenticated_operator(http_request),
        )
    except SupplierImportError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (AttachmentContentVerificationError, AttachmentSafeExtractionError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (MasterDataConflictError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/master-data/suppliers/{supplier_id}/geography")
def get_supplier_master_geography(supplier_id: str, destination_country: str):
    profile = master_data_repository.get_supplier(supplier_id)
    if profile is None:
        raise HTTPException(status_code=404, detail=f"Supplier master not found: {supplier_id}")
    return supplier_geography_view(profile, destination_country)


@app.post("/master-data/bootstrap/legacy")
def bootstrap_master_data_from_legacy(http_request: Request):
    sources = operational_data_sources
    if pilot_mode_enabled():
        try:
            sources = operational_data_sources_from_environment(
                require_external=True,
            )
        except OperationalDataSourceConfigurationError as exc:
            raise HTTPException(
                status_code=409,
                detail="legacy_master_data_provenance_invalid",
            ) from exc
    customer_validation = validate_customer_memory_file(
        sources.customer_memory_path
    )
    supplier_validation = validate_supplier_capabilities_file(
        sources.supplier_capabilities_path
    )
    if not customer_validation.get("valid") or not supplier_validation.get("valid"):
        raise HTTPException(
            status_code=409,
            detail={
                "reason": "legacy_master_data_validation_failed",
                "customer_errors": customer_validation.get("errors") or [],
                "supplier_errors": supplier_validation.get("errors") or [],
            },
        )
    try:
        customer_bytes = sources.customer_memory_path.read_bytes()
        supplier_bytes = sources.supplier_capabilities_path.read_bytes()
        if pilot_mode_enabled():
            require_pilot_operational_dataset(
                "customer_memory",
                environ=os.environ,
                path=sources.provenance_registry_path,
                dataset_path=sources.customer_memory_path,
                dataset_bytes=customer_bytes,
            )
            require_pilot_operational_dataset(
                "supplier_capabilities",
                environ=os.environ,
                path=sources.provenance_registry_path,
                dataset_path=sources.supplier_capabilities_path,
                dataset_bytes=supplier_bytes,
            )
        customer_raw = json.loads(customer_bytes.decode("utf-8"))
        supplier_raw = json.loads(supplier_bytes.decode("utf-8"))
    except (
        DataProvenanceError,
        OSError,
        UnicodeError,
        json.JSONDecodeError,
    ) as exc:
        raise HTTPException(
            status_code=409,
            detail="legacy_master_data_provenance_invalid",
        ) from exc
    try:
        return bootstrap_legacy_master_data(
            repository=master_data_repository,
            customer_profiles=[CustomerMemoryProfile.model_validate(item) for item in customer_raw],
            supplier_profiles=supplier_raw,
            updated_by=_authenticated_operator(http_request),
        )
    except MasterDataConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/settings/branding")
def get_agency_branding_settings():
    settings = agency_branding_repository.get() or default_branding_settings()
    return branding_public_payload(settings)


@app.post("/settings/branding")
def update_agency_branding_settings(
    update: AgencyBrandingUpdate, http_request: Request,
):
    settings = AgencyBrandingSettings(
        **update.model_dump(),
        updated_at=datetime.now(timezone.utc),
        updated_by=_authenticated_operator(http_request),
    )
    stored = agency_branding_repository.save(settings)
    return branding_public_payload(stored)


@app.get("/settings/performance")
def get_performance_settings():
    settings = performance_settings_repository.get() or default_performance_settings()
    return settings.model_dump()


@app.post("/settings/performance")
def update_performance_settings(
    request: PerformanceSettingsRequest, http_request: Request,
):
    settings = PerformanceSettings(
        first_look_target_minutes=request.first_look_target_minutes,
        decision_target_minutes=request.decision_target_minutes,
        updated_at=datetime.now(timezone.utc),
        updated_by=_authenticated_operator(http_request),
    )
    return performance_settings_repository.save(settings).model_dump()


@app.get("/automation-policy/agency")
def get_agency_automation_policy():
    policy = agency_automation_policy_repository.get()
    legacy = resolve_supplier_dispatch_policy()
    return {
        "policy": None if policy is None else policy.model_dump(),
        "legacy_fallback": {
            "supplier_reminder_mode": (
                "automatic" if legacy.automatic_supplier_reminders_enabled else "manual"
            ),
            "customer_deadline_update_mode": (
                "automatic" if legacy.automatic_customer_deadline_updates_enabled else "manual"
            ),
        },
    }


@app.post("/automation-policy/agency")
def update_agency_automation_policy(
    request: AgencyAutomationPolicyRequest, http_request: Request,
):
    current = agency_automation_policy_repository.get()
    supplier_mode = (
        request.supplier_reminder_mode
        if "supplier_reminder_mode" in request.model_fields_set
        else (None if current is None else current.supplier_reminder_mode)
    )
    customer_mode = (
        request.customer_deadline_update_mode
        if "customer_deadline_update_mode" in request.model_fields_set
        else (None if current is None else current.customer_deadline_update_mode)
    )
    try:
        policy = save_agency_automation_policy(
            repository=agency_automation_policy_repository,
            updated_by=_authenticated_operator(http_request),
            supplier_reminder_mode=supplier_mode,
            customer_deadline_update_mode=customer_mode,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return policy.model_dump()


@app.post("/master-data/customers/{customer_id}/automation-policy")
def update_customer_automation_policy(
    customer_id: str, request: CustomerAutomationPolicyRequest, http_request: Request,
):
    current = master_data_repository.get_customer(customer_id)
    if current is None:
        raise HTTPException(status_code=404, detail=f"Customer master not found: {customer_id}")
    try:
        updated = update_customer_master(
            repository=master_data_repository,
            customer_id=customer_id,
            updated_by=_authenticated_operator(http_request),
            supplier_reminder_mode=(
                request.supplier_reminder_mode
                if "supplier_reminder_mode" in request.model_fields_set
                else current.supplier_reminder_mode
            ),
            customer_deadline_update_mode=(
                request.customer_deadline_update_mode
                if "customer_deadline_update_mode" in request.model_fields_set
                else current.customer_deadline_update_mode
            ),
        )
    except MasterDataConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "customer_id": updated.customer_id,
        "customer_name": updated.customer_name,
        "supplier_reminder_mode": updated.supplier_reminder_mode,
        "customer_deadline_update_mode": updated.customer_deadline_update_mode,
    }


@app.get("/mina-jobs/{job_id}/automation-policy")
def get_mina_job_automation_policy(job_id: str):
    job = mina_job_repository.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"MINA job not found: {job_id}")
    workflow = (
        supplier_rfq_repository.get_workflow(job.supplier_rfq_workflow_id)
        if job.supplier_rfq_workflow_id else None
    )
    dispatch = workflow.dispatch_policy if workflow is not None else resolve_supplier_dispatch_policy()
    supplier_policy = resolve_effective_automation_policy(
        action="supplier_reminder",
        legacy_dispatch_enabled=dispatch.automatic_supplier_reminders_enabled,
        mina_job_repository=mina_job_repository, job_id=job_id,
        master_data_repository=master_data_repository,
        agency_policy_repository=agency_automation_policy_repository,
    )
    customer_policy = resolve_effective_automation_policy(
        action="customer_deadline_update",
        legacy_dispatch_enabled=dispatch.automatic_customer_deadline_updates_enabled,
        mina_job_repository=mina_job_repository, job_id=job_id,
        master_data_repository=master_data_repository,
        agency_policy_repository=agency_automation_policy_repository,
    )
    return {
        "job_id": job.job_id,
        "mina_code": job.mina_code,
        "supplier_reminder": supplier_policy.model_dump(),
        "customer_deadline_update": customer_policy.model_dump(),
    }


@app.get("/health")
def health_check():
    return {
        "status": "ok",
        "service": "MINAI Freight OS API",
    }


@app.get("/runtime/release")
def runtime_release():
    return runtime_release_payload()


@app.get("/operations-dashboard")
def get_operations_dashboard(
    anchor_date: Optional[date] = None, days: int = 5,
):
    try:
        return build_operations_dashboard(
            mina_repository=mina_job_repository,
            operation_repository=operation_execution_repository,
            inbound_sender_review_repository=inbound_sender_review_repository,
            anchor_date=anchor_date, days=days,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/reports")
def get_reporting_read_model(
    start_date: Optional[date] = None, end_date: Optional[date] = None,
):
    try:
        return build_reporting_read_model(
            mina_repository=mina_job_repository,
            quote_case_repository=quote_case_repository,
            supplier_rfq_repository=supplier_rfq_repository,
            supplier_price_repository=supplier_price_repository,
            operation_execution_repository=operation_execution_repository,
            master_data_repository=master_data_repository,
            learning_fact_repository=learning_fact_repository,
            operational_work_assignment_repository=operational_work_assignment_repository,
            operation_start_message_repository=operation_start_message_repository,
            performance_settings_repository=performance_settings_repository,
            start_date=start_date, end_date=end_date,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/reports/{section}")
def get_reporting_section(
    section: str, start_date: Optional[date] = None, end_date: Optional[date] = None,
):
    if section not in REPORTING_SECTIONS:
        raise HTTPException(status_code=404, detail=f"Unknown reporting section: {section}")
    try:
        report = build_reporting_read_model(
            mina_repository=mina_job_repository,
            quote_case_repository=quote_case_repository,
            supplier_rfq_repository=supplier_rfq_repository,
            supplier_price_repository=supplier_price_repository,
            operation_execution_repository=operation_execution_repository,
            master_data_repository=master_data_repository,
            learning_fact_repository=learning_fact_repository,
            operational_work_assignment_repository=operational_work_assignment_repository,
            operation_start_message_repository=operation_start_message_repository,
            performance_settings_repository=performance_settings_repository,
            start_date=start_date, end_date=end_date,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return reporting_section(report, section)


def _configured_imap_credential() -> ImapMailboxCredential | None:
    try:
        store = MailboxCredentialStore.from_environment()
    except MailboxCredentialConfigurationError:
        return None
    if not store.configured():
        return None
    return store.load_imap()



def _fetch_review_source_mail(review):
    provider = review.provider
    if provider == "microsoft_graph":
        if _mailbox_provider_authority() != "outlook":
            raise HTTPException(status_code=409, detail="review_mailbox_provider_changed")
        config = MicrosoftAuthConfig.from_environment()
        if config.mailbox_id.strip().casefold() != review.mailbox_id:
            raise HTTPException(status_code=409, detail="review_mailbox_identity_changed")
        client = OutlookGraphReadClient(
            access_token=acquire_silent_access_token(config),
            mailbox_id=config.mailbox_id,
        )
        mail = client.get_message(review.external_message_id)
        attachment_retriever = client.retrieve_and_extract_allowlisted_attachments
    elif provider == "imap":
        if _mailbox_provider_authority() != "imap":
            raise HTTPException(status_code=409, detail="review_mailbox_provider_changed")
        credential = _configured_imap_credential()
        if credential is None:
            raise HTTPException(status_code=503, detail="imap_mailbox_not_configured")
        if credential.mailbox_id.strip().casefold() != review.mailbox_id:
            raise HTTPException(status_code=409, detail="review_mailbox_identity_changed")
        client = ImapReadClient(credential=credential)
        mail = client.get_message(review.external_message_id)
        attachment_retriever = None
    else:
        raise HTTPException(status_code=409, detail="review_mailbox_provider_unsupported")

    if (
        mail.provider_name != review.provider
        or (mail.mailbox_id or "").strip().casefold() != review.mailbox_id
        or mail.external_message_id != review.external_message_id
        or mail.sender_address.strip().casefold() != review.sender_address
    ):
        raise HTTPException(status_code=409, detail="review_source_message_identity_mismatch")
    return mail, attachment_retriever


def _reprocess_verified_review_mail(review) -> dict:
    mail, attachment_retriever = _fetch_review_source_mail(review)
    return process_controlled_outlook_inbound_mail(
        mail=mail,
        shipment_parser=parse_email_with_ai,
        proposal_repository=extraction_proposal_repository,
        operational_data_sources=operational_data_sources,
        master_data_repository=_runtime_master_data_authority(),
        supplier_parser=OpenAISupplierResponseParser(),
        supplier_repository=supplier_rfq_repository,
        attachment_retriever=attachment_retriever,
        attachment_interpreter=None,
        attachment_review_repository=None,
        supplier_operational_repository=supplier_operational_notification_repository,
        mina_job_repository=mina_job_repository,
        quote_case_repository=quote_case_repository,
        approval_repository=quote_approval_repository,
        agency_copy_receipt_repository=agency_copy_receipt_repository,
        agency_addresses=_runtime_agency_addresses(review.mailbox_id),
    )


def _mailbox_provider_authority() -> str:
    try:
        return resolve_mailbox_provider_authority()
    except MailboxProviderConfigurationError as exc:
        raise HTTPException(
            status_code=503, detail="mailbox_provider_authority_invalid"
        ) from exc


def _mailbox_status() -> dict:
    if demo_mode_enabled():
        return {
            "configured": True,
            "provider": "synthetic",
            "mailbox_id": "demo.invalid",
            "imap_setup_available": False,
            "read_only_runtime": True,
            "provider_scoped_read_only": True,
            "password_exposed": False,
            "imap_setup_defaults": None,
        }

    authority = _mailbox_provider_authority()
    imap_setup_available = True
    try:
        setup_defaults = resolve_imap_setup_defaults()
    except (MailboxCredentialConfigurationError, ValueError):
        setup_defaults = {"host": None, "port": 993, "username": None,
                          "certificate_sha256": None, "host_source": "invalid"}

    if authority != "outlook":
        imap_credential = None
        try:
            store = MailboxCredentialStore.from_environment()
            if store.configured():
                imap_credential = store.load_imap()
        except MailboxCredentialConfigurationError:
            imap_setup_available = False
        except MailboxCredentialStoreError:
            return {
                "configured": False,
                "provider": "imap" if authority == "imap" else None,
                "mailbox_id": None,
                "imap_setup_available": imap_setup_available,
                "read_only_runtime": True,
                "provider_scoped_read_only": False,
                "password_exposed": False,
                "status": "credential_store_invalid",
                "imap_setup_defaults": setup_defaults,
            }

        if imap_credential is not None:
            payload = imap_credential.safe_summary()
            payload.update(
                {
                    "imap_setup_available": imap_setup_available,
                    "read_only_runtime": True,
                    "provider_scoped_read_only": False,
                    "credential_storage": "fernet_encrypted_external_file",
                    "status": "ready",
                    "imap_setup_defaults": setup_defaults,
                }
            )
            return payload

        if authority == "imap":
            return {
                "configured": False,
                "provider": "imap",
                "mailbox_id": None,
                "imap_setup_available": imap_setup_available,
                "read_only_runtime": True,
                "provider_scoped_read_only": False,
                "password_exposed": False,
                "status": "not_configured",
                "imap_setup_defaults": setup_defaults,
            }
    else:
        try:
            MailboxCredentialStore.from_environment()
        except MailboxCredentialConfigurationError:
            imap_setup_available = False

    try:
        outlook = MicrosoftAuthConfig.from_environment()
    except MicrosoftAuthConfigurationError:
        return {
            "configured": False,
            "provider": "outlook" if authority == "outlook" else None,
            "mailbox_id": None,
            "imap_setup_available": imap_setup_available,
            "read_only_runtime": True,
            "provider_scoped_read_only": False,
            "password_exposed": False,
            "status": "not_configured",
            "imap_setup_defaults": setup_defaults,
        }
    return {
        "configured": True,
        "provider": "outlook",
        "mailbox_id": outlook.mailbox_id,
        "imap_setup_available": imap_setup_available,
        "read_only_runtime": True,
        "provider_scoped_read_only": "Mail.Send" not in outlook.scopes,
        "password_exposed": False,
        "status": "ready",
        "imap_setup_defaults": setup_defaults,
    }



def _runtime_agency_addresses(mailbox_id: str | None = None) -> list[str]:
    mailbox = (mailbox_id or "").strip().casefold()
    addresses: set[str] = set()
    if mailbox:
        addresses.add(mailbox)
    snapshot = agency_learning_bootstrap_repository.get()
    if not mailbox or snapshot.mailbox_id == mailbox:
        addresses.update(
            str(item).strip().casefold()
            for item in snapshot.inferred_agency_addresses
            if str(item).strip()
        )
    raw_aliases = os.environ.get("MINAI_AGENCY_ALIAS_ADDRESSES", "")
    for item in raw_aliases.replace(";", ",").split(","):
        normalized = item.strip().casefold()
        if normalized and "@" in normalized:
            addresses.add(normalized)
    return sorted(addresses)



def _inbound_mailbox_poll_settings() -> tuple[int, int]:
    poll_seconds = int(os.environ.get("MINAI_INBOUND_POLL_SECONDS", "60"))
    limit = int(os.environ.get("MINAI_INBOUND_POLL_LIMIT", "50"))
    if poll_seconds < 30 or poll_seconds > 3600:
        raise ValueError("MINAI_INBOUND_POLL_SECONDS must be 30-3600.")
    if limit < 1 or limit > MAX_PULL_MESSAGES:
        raise ValueError(
            f"MINAI_INBOUND_POLL_LIMIT must be 1-{MAX_PULL_MESSAGES}."
        )
    return poll_seconds, limit


def _inbound_mailbox_poll_enabled() -> bool:
    return (
        not demo_mode_enabled()
        and _agency_learning_env_flag("MINAI_INBOUND_AUTO_POLL", True)
    )


def _safe_inbound_poll_summary(result: dict) -> dict:
    rows = list(result.get("results") or [])
    return {
        **({"supervisor_status_counts": result["supervisor_status_counts"]} if "supervisor_status_counts" in result else {}),
        "provider": result.get("provider"),
        "mailbox_id": result.get("mailbox_id"),
        "fetched_message_count": int(result.get("fetched_message_count") or 0),
        "handled_message_count": int(result.get("handled_message_count") or 0),
        "baseline_initialized": bool(
            result.get("auto_poll_baseline_initialized")
        ),
        "new_message_count": int(
            result.get("auto_poll_new_message_count") or 0
        ),
        "proposal_count": int(result.get("proposal_count") or 0),
        "supplier_response_count": int(result.get("supplier_response_count") or 0),
        "supplier_operational_count": int(
            result.get("supplier_operational_count") or 0
        ),
        "manual_review_count": int(result.get("manual_review_count") or 0),
        "agency_copy_count": sum(
            item.get("inbound_route") == "agency_copy" for item in rows
        ),
        "agency_copy_new_work_count": sum(
            item.get("result_type") == "agency_copy_new_work_candidate"
            for item in rows
        ),
        "agency_copy_job_update_count": sum(
            item.get("result_type") == "agency_copy_job_observation"
            for item in rows
        ),
        "pull_status": result.get("pull_status"),
        "mailbox_write_performed": bool(result.get("mailbox_write_performed")),
        "automated_send_performed": bool(result.get("automated_send_performed")),
    }




def _pull_active_mailbox_inbound_auto(limit: int) -> dict:
    authority = _mailbox_provider_authority()
    if authority == "outlook":
        config = MicrosoftAuthConfig.from_environment()
        supervisor = None
        if _agency_learning_env_flag("MINAI_INBOUND_SUPERVISOR_ENABLED", False):
            from src.ai.inbound_supervisor import InboundShadowSupervisor
            supervisor = InboundShadowSupervisor(pilot_store, mailbox_id=config.mailbox_id)
        return pull_controlled_outlook_inbox(
            **({"inbound_supervisor": supervisor} if supervisor is not None else {}),
            config=config,
            limit=limit,
            shipment_parser=parse_email_with_ai,
            proposal_repository=extraction_proposal_repository,
            operational_data_sources=operational_data_sources,
            master_data_repository=_runtime_master_data_authority(),
            supplier_parser=OpenAISupplierResponseParser(),
            supplier_repository=supplier_rfq_repository,
            attachment_review_repository=attachment_review_repository,
            supplier_operational_repository=(
                supplier_operational_notification_repository
            ),
            mina_job_repository=mina_job_repository,
            quote_case_repository=quote_case_repository,
            approval_repository=quote_approval_repository,
            agency_copy_receipt_repository=agency_copy_receipt_repository,
            inbound_sender_review_repository=inbound_sender_review_repository,
            agency_addresses=_runtime_agency_addresses(config.mailbox_id),
            auto_poll_state_repository=inbound_auto_poll_state_repository,
            interpret_attachments=False,
        )

    credential = _configured_imap_credential()
    if credential is None:
        raise ImapMailboxError("imap_mailbox_not_configured")
    return pull_controlled_imap_inbox(
        credential=credential,
        limit=limit,
        shipment_parser=parse_email_with_ai,
        proposal_repository=extraction_proposal_repository,
        operational_data_sources=operational_data_sources,
        master_data_repository=_runtime_master_data_authority(),
        supplier_parser=OpenAISupplierResponseParser(),
        supplier_repository=supplier_rfq_repository,
        attachment_review_repository=attachment_review_repository,
        supplier_operational_repository=(
            supplier_operational_notification_repository
        ),
        mina_job_repository=mina_job_repository,
        quote_case_repository=quote_case_repository,
        approval_repository=quote_approval_repository,
        agency_copy_receipt_repository=agency_copy_receipt_repository,
        inbound_sender_review_repository=inbound_sender_review_repository,
        agency_addresses=_runtime_agency_addresses(credential.mailbox_id),
        auto_poll_state_repository=inbound_auto_poll_state_repository,
        interpret_attachments=False,
    )


def _run_inbound_mailbox_poll_once() -> dict:
    global _inbound_mailbox_poll_last_at
    global _inbound_mailbox_poll_last_error
    global _inbound_mailbox_poll_last_summary

    if not _inbound_mailbox_poll_enabled():
        return {"status": "disabled"}
    if not _inbound_mailbox_poll_lock.acquire(blocking=False):
        return {"status": "already_running"}

    try:
        status = _mailbox_status()
        if status.get("configured") is not True:
            return {"status": "mailbox_not_configured"}
        _poll_seconds, limit = _inbound_mailbox_poll_settings()
        try:
            result = _pull_active_mailbox_inbound_auto(limit)
            summary = _safe_inbound_poll_summary(result)
            _inbound_mailbox_poll_last_at = datetime.now(timezone.utc)
            _inbound_mailbox_poll_last_error = None
            _inbound_mailbox_poll_last_summary = summary
            return {"status": "healthy", **summary}
        except HTTPException as exc:
            _inbound_mailbox_poll_last_at = datetime.now(timezone.utc)
            _inbound_mailbox_poll_last_error = str(exc.detail)[:300]
            return {
                "status": "failed",
                "error_code": _inbound_mailbox_poll_last_error,
            }
        except Exception as exc:
            _inbound_mailbox_poll_last_at = datetime.now(timezone.utc)
            _inbound_mailbox_poll_last_error = str(
                getattr(exc, "code", None) or type(exc).__name__
            )[:300]
            return {
                "status": "failed",
                "error_code": _inbound_mailbox_poll_last_error,
            }
    finally:
        _inbound_mailbox_poll_lock.release()


def _inbound_mailbox_poll_loop() -> None:
    while not _inbound_mailbox_poll_stop.is_set():
        _run_inbound_mailbox_poll_once()
        try:
            poll_seconds = _inbound_mailbox_poll_settings()[0]
        except ValueError:
            poll_seconds = 60
        if _inbound_mailbox_poll_stop.wait(poll_seconds):
            break


def _start_inbound_mailbox_poll_scheduler() -> bool:
    global _inbound_mailbox_poll_thread
    if not _inbound_mailbox_poll_enabled():
        return False
    if (
        _inbound_mailbox_poll_thread is not None
        and _inbound_mailbox_poll_thread.is_alive()
    ):
        return False
    _inbound_mailbox_poll_stop.clear()
    _inbound_mailbox_poll_thread = Thread(
        target=_inbound_mailbox_poll_loop,
        daemon=True,
        name="minai-inbound-mailbox-poll",
    )
    _inbound_mailbox_poll_thread.start()
    return True


def _stop_inbound_mailbox_poll_scheduler() -> None:
    _inbound_mailbox_poll_stop.set()
    thread = _inbound_mailbox_poll_thread
    if thread is not None and thread.is_alive():
        thread.join(timeout=2.0)


def _inbound_supervisor_report() -> dict:
    enabled = _agency_learning_env_flag("MINAI_INBOUND_SUPERVISOR_ENABLED", False)
    if not enabled or demo_mode_enabled():
        return {"enabled": False, "mode": "shadow"}
    try:
        if _mailbox_provider_authority() != "outlook":
            return {"enabled": True, "status": "unsupported_provider", "mode": "shadow"}
        from src.ai.inbound_supervisor import InboundShadowSupervisor
        config = MicrosoftAuthConfig.from_environment()
        return {"enabled": True, **InboundShadowSupervisor(pilot_store, mailbox_id=config.mailbox_id).report()}
    except Exception:
        return {"enabled": True, "status": "report_unavailable", "mode": "shadow"}


def _inbound_mailbox_poll_status() -> dict:
    try:
        poll_seconds, limit = _inbound_mailbox_poll_settings()
    except ValueError:
        poll_seconds, limit = None, None
    return {
        "enabled": _inbound_mailbox_poll_enabled(),
        "running": bool(
            _inbound_mailbox_poll_thread is not None
            and _inbound_mailbox_poll_thread.is_alive()
        ),
        "poll_seconds": poll_seconds,
        "limit": limit,
        "last_poll_at": (
            None
            if _inbound_mailbox_poll_last_at is None
            else _inbound_mailbox_poll_last_at.isoformat()
        ),
        "last_error": _inbound_mailbox_poll_last_error,
        "last_summary": _inbound_mailbox_poll_last_summary,
        **({"supervisor": _inbound_supervisor_report()} if _agency_learning_env_flag("MINAI_INBOUND_SUPERVISOR_ENABLED", False) else {}),
    }


def _agency_learning_env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().casefold() in {"1", "true", "yes", "on"}


def _agency_learning_settings() -> tuple[int, int, bool]:
    history_days = int(os.environ.get("MINAI_AGENCY_LEARNING_HISTORY_DAYS", "180"))
    max_messages = int(os.environ.get("MINAI_AGENCY_LEARNING_MAX_MESSAGES", "5000"))
    include_ai = _agency_learning_env_flag("MINAI_AGENCY_LEARNING_AI", False)
    if history_days < 30 or history_days > 370:
        raise ValueError("MINAI_AGENCY_LEARNING_HISTORY_DAYS must be 30-370.")
    if max_messages < 1 or max_messages > 10000:
        raise ValueError("MINAI_AGENCY_LEARNING_MAX_MESSAGES must be 1-10000.")
    return history_days, max_messages, include_ai


def _agency_learning_failure_snapshot(
    *, provider: str | None, mailbox_id: str | None, error_code: str,
) -> AgencyLearningBootstrapSnapshot:
    current = agency_learning_bootstrap_repository.get()
    now = datetime.now(timezone.utc)
    return AgencyLearningBootstrapSnapshot(
        status="failed",
        provider=provider or current.provider,
        mailbox_id=mailbox_id or current.mailbox_id,
        started_at=current.started_at or now,
        completed_at=now,
        history_start_at=current.history_start_at,
        history_end_at=current.history_end_at,
        scanned_message_count=current.scanned_message_count,
        inbound_message_count=current.inbound_message_count,
        outbound_message_count=current.outbound_message_count,
        rejected_message_count=current.rejected_message_count,
        inferred_agency_addresses=current.inferred_agency_addresses,
        workflow_patterns=current.workflow_patterns,
        candidate_count=current.candidate_count,
        known_candidate_count=current.known_candidate_count,
        high_confidence_candidate_count=current.high_confidence_candidate_count,
        proposed_fact_count=current.proposed_fact_count,
        matched_subject_count=current.matched_subject_count,
        candidates=current.candidates,
        raw_messages_persisted=False,
        error_code=error_code[:300],
    )


def _run_agency_learning_bootstrap_worker(provider: str, mailbox_id: str) -> None:
    try:
        history_days, max_messages, include_ai = _agency_learning_settings()
        if provider == "outlook":
            config = MicrosoftAuthConfig.from_environment()
            run_outlook_agency_learning_bootstrap(
                config=config,
                master_repository=master_data_repository,
                learning_repository=learning_fact_repository,
                state_repository=agency_learning_bootstrap_repository,
                history_days=history_days,
                max_messages=max_messages,
                include_ai_observations=include_ai,
                agency_alias_addresses=_runtime_agency_addresses(mailbox_id),
            )
        elif provider == "imap":
            credential = _configured_imap_credential()
            if credential is None:
                raise RuntimeError("imap_mailbox_not_configured")
            run_imap_agency_learning_bootstrap(
                credential=credential,
                master_repository=master_data_repository,
                learning_repository=learning_fact_repository,
                state_repository=agency_learning_bootstrap_repository,
                history_days=history_days,
                max_messages=max_messages,
                include_ai_observations=include_ai,
                agency_alias_addresses=_runtime_agency_addresses(mailbox_id),
            )
        _run_agency_incremental_learning_once()
    except Exception as exc:
        error_code = getattr(exc, "code", None) or type(exc).__name__
        agency_learning_bootstrap_repository.save(
            _agency_learning_failure_snapshot(
                provider=provider,
                mailbox_id=mailbox_id,
                error_code=str(error_code),
            )
        )


def _maybe_start_agency_learning_bootstrap(
    mailbox_status: dict | None = None,
    *,
    force: bool = False,
) -> bool:
    global _agency_learning_bootstrap_thread

    if demo_mode_enabled() or not _agency_learning_env_flag(
        "MINAI_AGENCY_LEARNING_AUTO", True
    ):
        return False
    status = mailbox_status or _mailbox_status()
    if status.get("configured") is not True:
        return False
    provider = str(status.get("provider") or "")
    mailbox_id = str(status.get("mailbox_id") or "").strip().casefold()
    if provider not in {"outlook", "imap"} or not mailbox_id:
        return False

    current = agency_learning_bootstrap_repository.get()
    now = datetime.now(timezone.utc)
    same_mailbox = (
        current.mailbox_id == mailbox_id and current.provider == provider
    )
    if not force and same_mailbox and current.status == "completed":
        return False
    if not force and same_mailbox and current.status == "failed":
        completed_at = current.completed_at
        if completed_at is not None and now - completed_at < timedelta(seconds=60):
            return False

    with _agency_learning_bootstrap_lock:
        if (
            _agency_learning_bootstrap_thread is not None
            and _agency_learning_bootstrap_thread.is_alive()
        ):
            return False
        agency_learning_bootstrap_repository.save(
            AgencyLearningBootstrapSnapshot(
                status="running",
                provider=provider,
                mailbox_id=mailbox_id,
                started_at=now,
            )
        )
        _agency_learning_bootstrap_thread = Thread(
            target=_run_agency_learning_bootstrap_worker,
            args=(provider, mailbox_id),
            daemon=True,
            name="minai-agency-learning-bootstrap",
        )
        _agency_learning_bootstrap_thread.start()
        return True




def _agency_incremental_learning_settings() -> tuple[int, int, int, bool, int, int]:
    poll_seconds = int(
        os.environ.get("MINAI_AGENCY_INCREMENTAL_POLL_SECONDS", "300")
    )
    max_messages = int(
        os.environ.get("MINAI_AGENCY_INCREMENTAL_MAX_MESSAGES", "1000")
    )
    overlap_hours = int(
        os.environ.get("MINAI_AGENCY_INCREMENTAL_OVERLAP_HOURS", "48")
    )
    include_ai = _agency_learning_env_flag("MINAI_AGENCY_LEARNING_AI", False)
    ai_min_messages = int(
        os.environ.get("MINAI_AGENCY_INCREMENTAL_AI_MIN_MESSAGES", "3")
    )
    ai_interval_hours = int(
        os.environ.get("MINAI_AGENCY_INCREMENTAL_AI_INTERVAL_HOURS", "6")
    )
    if poll_seconds < 60 or poll_seconds > 86400:
        raise ValueError("MINAI_AGENCY_INCREMENTAL_POLL_SECONDS must be 60-86400.")
    if max_messages < 1 or max_messages > 10000:
        raise ValueError("MINAI_AGENCY_INCREMENTAL_MAX_MESSAGES must be 1-10000.")
    if overlap_hours < 1 or overlap_hours > 168:
        raise ValueError("MINAI_AGENCY_INCREMENTAL_OVERLAP_HOURS must be 1-168.")
    if ai_min_messages < 1 or ai_min_messages > 100:
        raise ValueError("MINAI_AGENCY_INCREMENTAL_AI_MIN_MESSAGES must be 1-100.")
    if ai_interval_hours < 1 or ai_interval_hours > 168:
        raise ValueError(
            "MINAI_AGENCY_INCREMENTAL_AI_INTERVAL_HOURS must be 1-168."
        )
    return (
        poll_seconds,
        max_messages,
        overlap_hours,
        include_ai,
        ai_min_messages,
        ai_interval_hours,
    )




def _agency_structured_learning_interval_hours() -> int:
    interval = int(
        os.environ.get("MINAI_AGENCY_STRUCTURED_LEARNING_INTERVAL_HOURS", "1")
    )
    if interval < 1 or interval > 168:
        raise ValueError(
            "MINAI_AGENCY_STRUCTURED_LEARNING_INTERVAL_HOURS must be 1-168."
        )
    return interval


def _maybe_run_continuous_structured_learning(
    mailbox_result: dict,
) -> dict:
    if mailbox_result.get("status") not in {"healthy", "waiting_bootstrap"}:
        return mailbox_result
    state = agency_incremental_learning_repository.get()
    if state.status != "healthy":
        return mailbox_result
    now = datetime.now(timezone.utc)
    interval = _agency_structured_learning_interval_hours()
    if (
        state.last_structured_derivation_at is not None
        and now - state.last_structured_derivation_at < timedelta(hours=interval)
    ):
        mailbox_result["structured_learning"] = {
            "status": "not_due",
            "last_structured_derivation_at": (
                state.last_structured_derivation_at.isoformat()
            ),
        }
        return mailbox_result

    summary = derive_review_safe_structured_learning(
        master_repository=master_data_repository,
        learning_repository=learning_fact_repository,
        mina_repository=mina_job_repository,
        supplier_repository=supplier_rfq_repository,
        supplier_price_repository=supplier_price_repository,
        quote_case_repository=quote_case_repository,
        occurred_at=now,
    )
    proposed_count = int(summary.get("supplier_proposed_fact_count") or 0) + int(
        summary.get("customer_proposed_fact_count") or 0
    )
    updated = AgencyIncrementalLearningState.model_validate(
        state.model_copy(
            update={
                "last_structured_derivation_at": now,
                "last_structured_proposed_fact_count": proposed_count,
                "total_structured_proposed_fact_count": (
                    state.total_structured_proposed_fact_count + proposed_count
                ),
            }
        ).model_dump(mode="json")
    )
    agency_incremental_learning_repository.save(updated)
    mailbox_result["structured_learning"] = {
        "status": "completed",
        **summary,
    }
    return mailbox_result

def _agency_incremental_failure_state(
    *, error_code: str, provider: str | None, mailbox_id: str | None,
) -> AgencyIncrementalLearningState:
    current = agency_incremental_learning_repository.get()
    return AgencyIncrementalLearningState.model_validate(
        current.model_copy(
            update={
                "status": "failed",
                "provider": provider or current.provider,
                "mailbox_id": mailbox_id or current.mailbox_id,
                "last_completed_at": datetime.now(timezone.utc),
                "error_code": error_code[:300],
            }
        ).model_dump(mode="json")
    )


def _run_agency_incremental_learning_once() -> dict:
    if demo_mode_enabled() or not _agency_learning_env_flag(
        "MINAI_AGENCY_INCREMENTAL_LEARNING_AUTO", True
    ):
        return {"status": "disabled"}
    if not _agency_incremental_learning_lock.acquire(blocking=False):
        return {"status": "already_running"}

    try:
        storage = pilot_store.storage_status()
        if storage["pressure"]:
            return {
                "status": "paused_storage_pressure",
                "storage": storage,
            }
        mailbox = _mailbox_status()
        if mailbox.get("configured") is not True:
            return {"status": "mailbox_not_configured"}
        provider = str(mailbox.get("provider") or "")
        if provider not in {"outlook", "imap"}:
            return {"status": "provider_not_supported"}

        (
            _poll_seconds,
            max_messages,
            overlap_hours,
            include_ai,
            ai_min_messages,
            ai_interval_hours,
        ) = _agency_incremental_learning_settings()
        try:
            if provider == "outlook":
                mailbox_result = run_outlook_incremental_agency_learning(
                    config=MicrosoftAuthConfig.from_environment(),
                    master_repository=master_data_repository,
                    learning_repository=learning_fact_repository,
                    bootstrap_repository=agency_learning_bootstrap_repository,
                    incremental_repository=agency_incremental_learning_repository,
                    max_messages=max_messages,
                    overlap_hours=overlap_hours,
                    include_ai_observations=include_ai,
                    ai_min_new_messages=ai_min_messages,
                    ai_interval_hours=ai_interval_hours,
                    agency_alias_addresses=_runtime_agency_addresses(
                        str(mailbox.get("mailbox_id") or "")
                    ),
                )
            else:
                credential = _configured_imap_credential()
                if credential is None:
                    return {"status": "imap_mailbox_not_configured"}
                mailbox_result = run_imap_incremental_agency_learning(
                    credential=credential,
                    master_repository=master_data_repository,
                    learning_repository=learning_fact_repository,
                    bootstrap_repository=agency_learning_bootstrap_repository,
                    incremental_repository=agency_incremental_learning_repository,
                    max_messages=max_messages,
                    overlap_hours=overlap_hours,
                    include_ai_observations=include_ai,
                    ai_min_new_messages=ai_min_messages,
                    ai_interval_hours=ai_interval_hours,
                    agency_alias_addresses=_runtime_agency_addresses(
                        str(mailbox.get("mailbox_id") or "")
                    ),
                )
            return _maybe_run_continuous_structured_learning(mailbox_result)
        except Exception as exc:
            error_code = str(getattr(exc, "code", None) or type(exc).__name__)
            agency_incremental_learning_repository.save(
                _agency_incremental_failure_state(
                    error_code=error_code,
                    provider=provider,
                    mailbox_id=str(mailbox.get("mailbox_id") or "").strip().casefold() or None,
                )
            )
            return {"status": "failed", "error_code": error_code}
    finally:
        _agency_incremental_learning_lock.release()


def _agency_incremental_learning_loop() -> None:
    while not _agency_incremental_learning_stop.is_set():
        _run_agency_incremental_learning_once()
        try:
            poll_seconds = _agency_incremental_learning_settings()[0]
        except ValueError:
            poll_seconds = 300
        if _agency_incremental_learning_stop.wait(poll_seconds):
            break


def _start_agency_incremental_learning_scheduler() -> bool:
    global _agency_incremental_learning_thread
    if demo_mode_enabled() or not _agency_learning_env_flag(
        "MINAI_AGENCY_INCREMENTAL_LEARNING_AUTO", True
    ):
        return False
    if (
        _agency_incremental_learning_thread is not None
        and _agency_incremental_learning_thread.is_alive()
    ):
        return False
    _agency_incremental_learning_stop.clear()
    _agency_incremental_learning_thread = Thread(
        target=_agency_incremental_learning_loop,
        daemon=True,
        name="minai-agency-incremental-learning",
    )
    _agency_incremental_learning_thread.start()
    return True


def _stop_agency_incremental_learning_scheduler() -> None:
    _agency_incremental_learning_stop.set()
    thread = _agency_incremental_learning_thread
    if thread is not None and thread.is_alive():
        thread.join(timeout=2.0)

@app.get("/mailbox/status")
def get_mailbox_status():
    status = _mailbox_status()
    _maybe_start_agency_learning_bootstrap(status)
    status["agency_learning_status"] = (
        agency_learning_bootstrap_repository.get().status
    )
    status["agency_incremental_learning_status"] = (
        agency_incremental_learning_repository.get().status
    )
    status["inbound_auto_poll"] = _inbound_mailbox_poll_status()
    status["pilot_storage"] = pilot_store.storage_status()
    status["agency_address_count"] = len(
        _runtime_agency_addresses(status.get("mailbox_id"))
    )
    return status



def _review_sender_customer_matches(sender_address: str):
    return [
        customer
        for customer in master_data_repository.list_customers()
        if customer.active
        and sender_matches_profile(
            customer_to_legacy_memory(customer),
            sender_address,
        )
    ]


def _resolve_review_master(
    *,
    review,
    request: InboundSenderResolveRequest,
    operator_name: str,
):
    sender = review.sender_address
    customer_matches = _review_sender_customer_matches(sender)
    supplier_matches = matching_supplier_masters(
        master_data_repository,
        sender,
    )

    if request.subject_type == "customer":
        if supplier_matches:
            raise HTTPException(
                status_code=409,
                detail="review_sender_already_matches_supplier_master",
            )
        if request.subject_id is not None:
            customer = master_data_repository.get_customer(request.subject_id)
            if customer is None:
                raise HTTPException(status_code=404, detail="customer_master_not_found")
            other_matches = [
                item for item in customer_matches
                if item.customer_id != customer.customer_id
            ]
            if other_matches:
                raise HTTPException(
                    status_code=409,
                    detail="review_sender_matches_different_customer_master",
                )
            contacts = list(customer.contacts)
            if not any(
                (contact.email or "").casefold() == sender
                for contact in contacts
            ):
                contacts.append(
                    MasterContact(
                        contact_name=review.sender_name,
                        email=sender,
                        roles=["other"],
                    )
                )
            customer = update_customer_master(
                repository=master_data_repository,
                customer_id=customer.customer_id,
                updated_by=operator_name,
                trusted_sender_addresses=list(
                    dict.fromkeys([*customer.trusted_sender_addresses, sender])
                ),
                contacts=contacts,
            )
            return "existing_customer", "customer", customer.customer_id, customer.customer_name

        if customer_matches:
            raise HTTPException(
                status_code=409,
                detail="review_sender_already_matches_customer_master",
            )
        customer = create_customer_master(
            repository=master_data_repository,
            entry_id=f"inbound-review:{review.review_id}:customer",
            customer_name=request.subject_name,
            updated_by=operator_name,
            source="manual",
            trusted_sender_addresses=[sender],
            contacts=[
                MasterContact(
                    contact_name=review.sender_name,
                    email=sender,
                    roles=["other"],
                )
            ],
            operational_notes=[
                "Customer master created from operator-confirmed inbound sender review."
            ],
        )
        return "new_customer", "customer", customer.customer_id, customer.customer_name

    if customer_matches:
        raise HTTPException(
            status_code=409,
            detail="review_sender_already_matches_customer_master",
        )
    if request.subject_id is not None:
        supplier = master_data_repository.get_supplier(request.subject_id)
        if supplier is None:
            raise HTTPException(status_code=404, detail="supplier_master_not_found")
        other_matches = [
            item for item in supplier_matches
            if item.supplier_id != supplier.supplier_id
        ]
        if other_matches:
            raise HTTPException(
                status_code=409,
                detail="review_sender_matches_different_supplier_master",
            )
        contacts = list(supplier.contacts)
        if not any(
            (contact.email or "").casefold() == sender
            for contact in contacts
        ):
            contacts.append(
                MasterContact(
                    contact_name=review.sender_name,
                    email=sender,
                    roles=["other"],
                )
            )
        supplier = update_supplier_master(
            repository=master_data_repository,
            supplier_id=supplier.supplier_id,
            updated_by=operator_name,
            trusted_sender_addresses=list(
                dict.fromkeys([*supplier.trusted_sender_addresses, sender])
            ),
            contacts=contacts,
        )
        return "existing_supplier", "supplier", supplier.supplier_id, supplier.supplier_name

    if supplier_matches:
        raise HTTPException(
            status_code=409,
            detail="review_sender_already_matches_supplier_master",
        )
    supplier = create_supplier_master(
        repository=master_data_repository,
        entry_id=f"inbound-review:{review.review_id}:supplier",
        supplier_name=request.subject_name,
        updated_by=operator_name,
        source="manual",
        trusted_sender_addresses=[sender],
        contacts=[
            MasterContact(
                contact_name=review.sender_name,
                email=sender,
                roles=["other"],
            )
        ],
        notes="Supplier master created from operator-confirmed inbound sender review.",
    )
    return "new_supplier", "supplier", supplier.supplier_id, supplier.supplier_name


@app.get("/inbound-sender-reviews")
def list_inbound_sender_reviews(include_resolved: bool = False):
    reviews = inbound_sender_review_repository.list_all()
    if not include_resolved:
        reviews = [review for review in reviews if review.status == "pending"]
    reviews.sort(key=lambda review: review.created_at, reverse=True)
    return {
        "reviews": [review.model_dump(mode="json") for review in reviews],
        "pending_count": sum(1 for review in reviews if review.status == "pending"),
    }


@app.post("/inbound-sender-reviews/{review_id}/resolve")
def resolve_inbound_sender_review_endpoint(
    review_id: str,
    request: InboundSenderResolveRequest,
    http_request: Request,
):
    review = inbound_sender_review_repository.get(review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="inbound_sender_review_not_found")
    if review.status != "pending":
        return review.model_dump(mode="json")

    operator_name = _authenticated_operator(http_request)
    try:
        (
            resolution,
            subject_type,
            subject_id,
            subject_label,
        ) = _resolve_review_master(
            review=review,
            request=request,
            operator_name=operator_name,
        )
        reprocess_result = _reprocess_verified_review_mail(review)
    except MasterDataConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (
        MicrosoftAuthConfigurationError,
        MicrosoftAuthenticationError,
        OutlookGraphReadError,
        ImapMailboxError,
    ) as exc:
        detail = getattr(exc, "code", None) or str(exc) or exc.__class__.__name__
        raise HTTPException(status_code=503, detail=f"review_reprocess_unavailable:{detail}") from exc

    if reprocess_result.get("result_type") == "inbound_sender_verification_required":
        raise HTTPException(
            status_code=409,
            detail={
                "code": "review_identity_resolution_did_not_clear_sender_gate",
                "reason_code": reprocess_result.get("reason_code"),
            },
        )

    resolved = resolve_inbound_sender_review(
        review=review,
        repository=inbound_sender_review_repository,
        resolution=resolution,
        resolved_by=operator_name,
        resolved_subject_type=subject_type,
        resolved_subject_id=subject_id,
        resolved_subject_label=subject_label,
        resolution_note=request.note,
        reprocess_result=reprocess_result,
    )
    return {
        "review": resolved.model_dump(mode="json"),
        "reprocess_result": {
            "result_type": reprocess_result.get("result_type"),
            "ingestion_status": reprocess_result.get("ingestion_status"),
            "reason_code": reprocess_result.get("reason_code"),
            "proposal_id": (
                getattr(reprocess_result.get("extraction_proposal"), "proposal_id", None)
                if reprocess_result.get("extraction_proposal") is not None
                else None
            ),
            "job_id": reprocess_result.get("job_id"),
            "mina_code": reprocess_result.get("mina_code"),
        },
    }


@app.post("/inbound-sender-reviews/{review_id}/dismiss")
def dismiss_inbound_sender_review_endpoint(
    review_id: str,
    request: InboundSenderDismissRequest,
    http_request: Request,
):
    review = inbound_sender_review_repository.get(review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="inbound_sender_review_not_found")
    resolved = resolve_inbound_sender_review(
        review=review,
        repository=inbound_sender_review_repository,
        resolution="irrelevant",
        resolved_by=_authenticated_operator(http_request),
        resolution_note=request.reason,
    )
    return resolved.model_dump(mode="json")


@app.get("/settings/password")
def get_password_change_status(http_request: Request):
    session = getattr(http_request.state, "web_session", None)
    if session is None:
        raise HTTPException(status_code=401, detail="browser_session_required")
    try:
        available = password_change_available()
    except WebSessionConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {
        "available": available,
        "reason": None if available else "password_override_path_not_configured",
        "minimum_length": 10,
        "maximum_length": 128,
    }


@app.post("/settings/password/change")
def change_current_web_password(
    request: WebPasswordChangeRequest, http_request: Request,
):
    session = getattr(http_request.state, "web_session", None)
    if session is None:
        raise HTTPException(status_code=401, detail="browser_session_required")
    current = request.current_password.get_secret_value()
    new = request.new_password.get_secret_value()
    confirmation = request.new_password_confirmation.get_secret_value()
    if new != confirmation:
        raise HTTPException(status_code=422, detail="new_password_confirmation_mismatch")
    try:
        change_web_user_password(
            email=session.email, current_password=current, new_password=new,
        )
    except WebSessionConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    web_session_store.invalidate_email(session.email)
    return {"changed": True, "all_sessions_invalidated": True}


@app.post("/mailbox/imap/configure")
def configure_imap_mailbox(
    request: ImapMailboxConfigureRequest,
    http_request: Request,
):
    if request.authorization_confirmed is not True:
        raise HTTPException(
            status_code=403,
            detail="mailbox_configuration_authorization_required",
        )
    if not _authenticated_operator(http_request):
        raise HTTPException(status_code=401, detail="mailbox_operator_required")
    if _mailbox_provider_authority() == "outlook":
        raise HTTPException(
            status_code=409, detail="imap_provider_not_authorized_by_runtime"
        )
    try:
        defaults = resolve_imap_setup_defaults(request.mailbox_id)
        credential = ImapMailboxCredential(
            mailbox_id=request.mailbox_id,
            host=request.host or defaults["host"],
            port=request.port or defaults["port"],
            username=request.username or defaults["username"],
            password=request.password,
            certificate_sha256=(
                request.certificate_sha256
                if request.certificate_sha256 is not None
                else defaults["certificate_sha256"]
            ),
        )
        ImapReadClient(credential=credential).test_connection()
        store = MailboxCredentialStore.from_environment()
        store.save_imap(credential)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except MailboxCredentialConfigurationError as exc:
        raise HTTPException(
            status_code=503,
            detail="imap_credential_storage_not_configured",
        ) from exc
    except MailboxCredentialStoreError as exc:
        raise HTTPException(
            status_code=503,
            detail="imap_credential_storage_failed",
        ) from exc
    except ImapMailboxError as exc:
        raise HTTPException(status_code=422, detail=exc.code) from exc

    payload = credential.safe_summary()
    payload.update(
        {
            "status": "ready",
            "read_only_runtime": True,
            "provider_scoped_read_only": False,
            "credential_storage": "fernet_encrypted_external_file",
            "password_exposed": False,
        }
    )
    _maybe_start_agency_learning_bootstrap(
        {
            "configured": True,
            "provider": "imap",
            "mailbox_id": credential.mailbox_id,
        },
        force=True,
    )
    return payload


@app.get("/relationship-onboarding/status")
def get_relationship_onboarding_status():
    synthetic_mailbox = demo_mode_enabled()
    mailbox = _mailbox_status()
    facts = learning_fact_repository.list_all()
    _maybe_start_agency_learning_bootstrap(mailbox)
    automatic_learning = agency_learning_bootstrap_repository.get()
    incremental_learning = agency_incremental_learning_repository.get()
    inbound_auto_poll = _inbound_mailbox_poll_status()
    agency_addresses = _runtime_agency_addresses(mailbox.get("mailbox_id"))
    try:
        incremental_poll_seconds = _agency_incremental_learning_settings()[0]
    except ValueError:
        incremental_poll_seconds = None
    try:
        structured_learning_interval_hours = (
            _agency_structured_learning_interval_hours()
        )
    except ValueError:
        structured_learning_interval_hours = None
    return {
        "outlook_configured": mailbox.get("provider") == "outlook" and mailbox.get("configured") is True,
        "mailbox_configured": mailbox.get("configured") is True,
        "mailbox_provider": mailbox.get("provider"),
        "mailbox_id": mailbox.get("mailbox_id"),
        "synthetic_mailbox": synthetic_mailbox,
        "customer_master_count": len(master_data_repository.list_customers()),
        "supplier_master_count": len(master_data_repository.list_suppliers()),
        "proposed_customer_fact_count": sum(item.subject_type == "customer" and item.status == "proposed" for item in facts),
        "proposed_supplier_fact_count": sum(item.subject_type == "supplier" and item.status == "proposed" for item in facts),
        "raw_history_persisted": False,
        "max_history_days": 370,
        "max_history_messages": 10000,
        "supplier_operational_backfill_supported": True,
        "supplier_backfill_target_fact_key": "response.median_minutes",
        "automatic_agency_learning_enabled": _agency_learning_env_flag(
            "MINAI_AGENCY_LEARNING_AUTO", True
        ),
        "automatic_agency_learning_ai_enabled": _agency_learning_env_flag(
            "MINAI_AGENCY_LEARNING_AI", False
        ),
        "automatic_agency_learning": automatic_learning.model_dump(mode="json"),
        "incremental_agency_learning_enabled": _agency_learning_env_flag(
            "MINAI_AGENCY_INCREMENTAL_LEARNING_AUTO", True
        ),
        "incremental_agency_learning_poll_seconds": incremental_poll_seconds,
        "structured_learning_interval_hours": structured_learning_interval_hours,
        "incremental_agency_learning": incremental_learning.model_dump(mode="json"),
        "inbound_auto_poll": inbound_auto_poll,
        "agency_address_count": len(agency_addresses),
    }


@app.post("/relationship-onboarding/outlook/analyze")
def analyze_outlook_relationship_history(
    request: RelationshipOnboardingOutlookRequest, http_request: Request,
):
    if request.authorization_confirmed is not True:
        raise HTTPException(
            status_code=403,
            detail="historical_mailbox_authorization_required",
        )
    if not demo_mode_enabled() and _mailbox_provider_authority() == "imap":
        raise HTTPException(
            status_code=409, detail="outlook_provider_not_authorized_by_runtime"
        )
    try:
        if demo_mode_enabled():
            return run_demo_relationship_onboarding(
                start_at=request.start_at, end_at=request.end_at,
                max_messages=request.max_messages,
                authorization_confirmed=request.authorization_confirmed,
                master_repository=master_data_repository,
                learning_repository=learning_fact_repository,
                created_by=_authenticated_operator(http_request),
                include_ai_observations=request.include_ai_observations,
                agency_addresses=request.agency_alias_addresses,
            )
        config = MicrosoftAuthConfig.from_environment()
        ai_analyzer = (
            OpenAIRelationshipHistoryAnalyzer()
            if request.include_ai_observations else None
        )
        return run_outlook_relationship_onboarding(
            config=config, start_at=request.start_at, end_at=request.end_at,
            max_messages=request.max_messages,
            authorization_confirmed=request.authorization_confirmed,
            master_repository=master_data_repository,
            learning_repository=learning_fact_repository,
            created_by=_authenticated_operator(http_request),
            ai_analyzer=ai_analyzer,
            agency_addresses=request.agency_alias_addresses,
        )
    except RelationshipOnboardingAuthorizationError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except MicrosoftAuthConfigurationError as exc:
        raise HTTPException(status_code=503, detail="outlook_history_not_configured") from exc
    except MicrosoftAuthenticationError as exc:
        raise HTTPException(status_code=503, detail=f"outlook_history_authentication_failed:{exc.code}") from exc
    except OutlookGraphReadError as exc:
        raise HTTPException(status_code=503, detail=f"outlook_history_read_failed:{exc.code}") from exc
    except RelationshipHistoryAnalyzerUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/relationship-onboarding/mailbox/analyze")
def analyze_mailbox_relationship_history(
    request: RelationshipOnboardingOutlookRequest,
    http_request: Request,
):
    if request.authorization_confirmed is not True:
        raise HTTPException(
            status_code=403,
            detail="historical_mailbox_authorization_required",
        )
    try:
        if demo_mode_enabled():
            return run_demo_relationship_onboarding(
                start_at=request.start_at,
                end_at=request.end_at,
                max_messages=request.max_messages,
                authorization_confirmed=request.authorization_confirmed,
                master_repository=master_data_repository,
                learning_repository=learning_fact_repository,
                created_by=_authenticated_operator(http_request),
                include_ai_observations=request.include_ai_observations,
                agency_addresses=request.agency_alias_addresses,
            )

        ai_analyzer = (
            OpenAIRelationshipHistoryAnalyzer()
            if request.include_ai_observations
            else None
        )
        authority = _mailbox_provider_authority()
        if authority != "outlook":
            imap_credential = _configured_imap_credential()
            if imap_credential is not None:
                return run_imap_relationship_onboarding(
                    credential=imap_credential,
                    start_at=request.start_at,
                    end_at=request.end_at,
                    max_messages=request.max_messages,
                    authorization_confirmed=request.authorization_confirmed,
                    master_repository=master_data_repository,
                    learning_repository=learning_fact_repository,
                    created_by=_authenticated_operator(http_request),
                    ai_analyzer=ai_analyzer,
                    agency_addresses=request.agency_alias_addresses,
                )
            if authority == "imap":
                raise HTTPException(
                    status_code=503, detail="imap_mailbox_not_configured"
                )

        config = MicrosoftAuthConfig.from_environment()
        return run_outlook_relationship_onboarding(
            config=config,
            start_at=request.start_at,
            end_at=request.end_at,
            max_messages=request.max_messages,
            authorization_confirmed=request.authorization_confirmed,
            master_repository=master_data_repository,
            learning_repository=learning_fact_repository,
            created_by=_authenticated_operator(http_request),
            ai_analyzer=ai_analyzer,
            agency_addresses=request.agency_alias_addresses,
        )
    except RelationshipOnboardingAuthorizationError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (MailboxCredentialConfigurationError, MailboxCredentialStoreError) as exc:
        raise HTTPException(status_code=503, detail="mailbox_history_not_configured") from exc
    except ImapMailboxError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"imap_history_read_failed:{exc.code}",
        ) from exc
    except MicrosoftAuthConfigurationError as exc:
        raise HTTPException(status_code=503, detail="mailbox_history_not_configured") from exc
    except MicrosoftAuthenticationError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"outlook_history_authentication_failed:{exc.code}",
        ) from exc
    except OutlookGraphReadError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"outlook_history_read_failed:{exc.code}",
        ) from exc
    except RelationshipHistoryAnalyzerUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/learning-facts")
def get_learning_facts(
    subject_type: Optional[Literal["customer", "supplier", "route", "operation"]] = None,
    subject_id: Optional[str] = None,
    status: Optional[Literal["proposed", "confirmed", "rejected", "superseded"]] = None,
    runtime_only: bool = False,
):
    items = list_learning_facts(
        repository=learning_fact_repository, subject_type=subject_type,
        subject_id=subject_id, status=status, runtime_only=runtime_only,
    )
    return {"facts": [item.model_dump() for item in items]}


@app.post("/learning-facts")
def post_learning_fact(request: LearningFactCreateRequest, http_request: Request):
    try:
        fact = create_learning_fact(
            repository=learning_fact_repository, created_by=_authenticated_operator(http_request),
            master_repository=master_data_repository, mina_repository=mina_job_repository,
            **request.model_dump(),
        )
    except LearningFactConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return fact.model_dump()


@app.get("/learning-facts/{fact_id}")
def get_learning_fact(fact_id: str):
    fact = learning_fact_repository.get(fact_id)
    if fact is None:
        raise HTTPException(status_code=404, detail=f"Learning fact not found: {fact_id}")
    return fact.model_dump()


@app.post("/learning-facts/{fact_id}/confirm")
def confirm_learning_fact_api(
    fact_id: str, request: LearningFactReviewRequest, http_request: Request,
):
    try:
        fact = confirm_learning_fact(
            repository=learning_fact_repository, fact_id=fact_id,
            reviewed_by=_authenticated_operator(http_request), review_note=request.review_note,
        )
    except LearningFactNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"Learning fact not found: {fact_id}") from exc
    except LearningFactConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return fact.model_dump()


@app.post("/learning-facts/{fact_id}/reject")
def reject_learning_fact_api(
    fact_id: str, request: LearningFactReviewRequest, http_request: Request,
):
    try:
        fact = reject_learning_fact(
            repository=learning_fact_repository, fact_id=fact_id,
            reviewed_by=_authenticated_operator(http_request), review_note=request.review_note,
        )
    except LearningFactNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"Learning fact not found: {fact_id}") from exc
    except LearningFactConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return fact.model_dump()


@app.get("/master-data/customers/{customer_id}/learning-facts")
def get_customer_learning_facts(customer_id: str):
    if master_data_repository.get_customer(customer_id) is None:
        raise HTTPException(status_code=404, detail=f"Customer master not found: {customer_id}")
    return build_learning_fact_view(
        repository=learning_fact_repository, subject_type="customer", subject_id=customer_id,
    )


@app.post("/master-data/customers/{customer_id}/derive-preferences")
def derive_customer_preferences(customer_id: str, http_request: Request):
    try:
        return derive_customer_preference_learning(
            customer_id=customer_id, master_repository=master_data_repository,
            mina_repository=mina_job_repository, learning_repository=learning_fact_repository,
            quote_case_repository=quote_case_repository,
            created_by=_authenticated_operator(http_request),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Customer master not found: {customer_id}") from exc
    except (LearningFactConflictError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/master-data/customers/{customer_id}/preference-policy")
def get_customer_preference_policy(customer_id: str):
    customer = master_data_repository.get_customer(customer_id)
    if customer is None:
        raise HTTPException(status_code=404, detail=f"Customer master not found: {customer_id}")
    return build_customer_preference_policy(
        customer_id=customer_id, learning_repository=learning_fact_repository,
        as_of=datetime.now(timezone.utc),
    ).model_dump(mode="json")


@app.post("/master-data/customers/{customer_id}/derive-quote-acceptance")
def derive_customer_quote_acceptance(customer_id: str, http_request: Request):
    try:
        return derive_customer_quote_acceptance_learning(
            customer_id=customer_id, master_repository=master_data_repository,
            mina_repository=mina_job_repository, quote_case_repository=quote_case_repository,
            learning_repository=learning_fact_repository,
            created_by=_authenticated_operator(http_request),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Customer master not found: {customer_id}") from exc
    except (LearningFactConflictError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/master-data/customers/{customer_id}/quote-acceptance-policy")
def get_customer_quote_acceptance_policy(customer_id: str):
    customer = master_data_repository.get_customer(customer_id)
    if customer is None:
        raise HTTPException(status_code=404, detail=f"Customer master not found: {customer_id}")
    return build_customer_quote_acceptance_policy(
        customer_id=customer_id, learning_repository=learning_fact_repository,
        as_of=datetime.now(timezone.utc),
    ).model_dump(mode="json")


@app.post("/master-data/customers/{customer_id}/derive-quote-reason-learning")
def derive_customer_quote_reasons(customer_id: str, http_request: Request):
    try:
        return derive_customer_quote_reason_learning(
            customer_id=customer_id, master_repository=master_data_repository,
            mina_repository=mina_job_repository, quote_case_repository=quote_case_repository,
            learning_repository=learning_fact_repository,
            created_by=_authenticated_operator(http_request),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Customer master not found: {customer_id}") from exc
    except (LearningFactConflictError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/master-data/customers/{customer_id}/quote-reason-policy")
def get_customer_quote_reason_policy(customer_id: str):
    customer = master_data_repository.get_customer(customer_id)
    if customer is None:
        raise HTTPException(status_code=404, detail=f"Customer master not found: {customer_id}")
    return build_customer_quote_reason_policy(
        customer_id=customer_id, learning_repository=learning_fact_repository,
        as_of=datetime.now(timezone.utc),
    ).model_dump(mode="json")


@app.post("/master-data/suppliers/{supplier_id}/derive-learning")
def derive_supplier_learning_from_history(supplier_id: str, http_request: Request):
    try:
        return derive_supplier_history_learning(
            supplier_id=supplier_id, master_repository=master_data_repository,
            supplier_repository=supplier_rfq_repository, learning_repository=learning_fact_repository,
            price_repository=supplier_price_repository,
            quote_case_repository=quote_case_repository,
            created_by=_authenticated_operator(http_request),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Supplier master not found: {supplier_id}") from exc
    except (LearningFactConflictError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/master-data/suppliers/{supplier_id}/learning-facts")
def get_supplier_learning_facts(supplier_id: str):
    if master_data_repository.get_supplier(supplier_id) is None:
        raise HTTPException(status_code=404, detail=f"Supplier master not found: {supplier_id}")
    return build_learning_fact_view(
        repository=learning_fact_repository, subject_type="supplier", subject_id=supplier_id,
    )


@app.get("/master-data/suppliers/{supplier_id}/operational-policy")
def get_supplier_operational_learning_policy(supplier_id: str):
    supplier = master_data_repository.get_supplier(supplier_id)
    if supplier is None:
        raise HTTPException(status_code=404, detail=f"Supplier master not found: {supplier_id}")
    dispatch = resolve_supplier_dispatch_policy()
    return build_supplier_operational_learning_policy(
        supplier=supplier, learning_repository=learning_fact_repository,
        base_first_reminder_minutes=dispatch.no_response_reminder_minutes,
        base_acknowledged_wait_minutes=dispatch.acknowledged_grace_minutes,
        as_of=datetime.now(timezone.utc),
    ).model_dump(mode="json")


@app.get("/mina-jobs/{job_id}/learning-facts")
def get_mina_job_learning_facts(job_id: str):
    if mina_job_repository.get(job_id) is None:
        raise HTTPException(status_code=404, detail=f"MINA job not found: {job_id}")
    return build_learning_fact_view(
        repository=learning_fact_repository, subject_type="operation", subject_id=job_id,
    )


@app.get("/mina-jobs")
def list_mina_jobs():
    return build_mina_job_list(mina_job_repository)


@app.post("/mina-jobs/manual")
def create_manual_job(request: MinaJobManualCreateRequest, http_request: Request):
    try:
        job = create_manual_mina_job(
            repository=mina_job_repository,
            manual_intake_id=request.manual_intake_id,
            intake_channel=request.intake_channel,
            job_kind=request.job_kind,
            shipment=request.shipment,
            opened_by=_authenticated_operator(http_request),
            sales_owner=request.sales_owner,
            operations_owner=request.operations_owner,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return job.model_dump()


@app.get("/air-rate-sources")
def list_air_rate_sources():
    try:
        return build_air_rate_source_view(
            repository=air_shadow_repository,
            document_store=air_rate_document_store,
        )
    except AirRateDocumentStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/air-rate-sources/upload")
async def upload_air_rate_source(
    http_request: Request,
    entry_id: str,
    airline_name: str,
    document_name: str,
    cargo_scope: Literal["general_cargo", "special_cargo", "mixed", "unknown"] = "unknown",
    origin_airport: Optional[str] = None,
    valid_from: Optional[date] = None,
    valid_to: Optional[date] = None,
    notes: Optional[str] = None,
):
    content = await _read_bounded_upload_body(http_request, size_error_detail="air_rate_pdf_size_exceeds_limit")
    try:
        source, created = register_commercial_air_rate_pdf(
            repository=air_shadow_repository,
            document_store=air_rate_document_store,
            entry_id=entry_id,
            airline_name=airline_name,
            document_name=document_name,
            content_type=http_request.headers.get("content-type") or "",
            content=content,
            cargo_scope=cargo_scope,
            origin_airport=origin_airport,
            valid_from=valid_from,
            valid_to=valid_to,
            recorded_by=_authenticated_operator(http_request),
            notes=notes,
        )
    except AirRateSourceUploadError as exc:
        status = 415 if exc.code == "air_rate_pdf_content_type_required" else 413 if exc.code == "air_rate_pdf_size_exceeds_limit" else 422
        raise HTTPException(status_code=status, detail=exc.code) from exc
    except AirShadowConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except AirRateDocumentStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "rate_source": {
            **source.model_dump(mode="json"),
            "document_stored": air_rate_document_store.is_stored(source.sha256_hex),
            "runtime_authoritative": False,
        },
        "created": created,
        "shadow_only": True,
    }


@app.get("/air-rate-validity-reviews")
def list_air_rate_validity_reviews():
    return build_air_rate_validity_review_view(repository=air_rate_validity_review_repository)


@app.post("/air-rate-sources/{source_id}/validity-review")
def review_air_rate_source_validity(source_id: str, request: AirRateValidityReviewRequest, http_request: Request):
    try:
        review = review_air_rate_validity(
            source_id=source_id,
            valid_from=request.valid_from,
            valid_to=request.valid_to,
            review_note=request.review_note,
            reviewed_by=_authenticated_operator(http_request),
            source_repository=air_shadow_repository,
            repository=air_rate_validity_review_repository,
        )
    except AirRateValidityReviewNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AirRateValidityReviewTransitionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "review": review.model_dump(mode="json"),
        "runtime_authoritative": False,
        "pricing_authority_enabled": False,
        "capacity_confirmed": False,
        "schedule_confirmed": False,
    }


@app.get("/air-rate-weight-rounding-reviews")
def list_air_rate_weight_rounding_reviews():
    return build_air_rate_weight_rounding_review_view(
        repository=air_rate_weight_rounding_review_repository
    )


@app.post("/air-rate-sources/{source_id}/weight-rounding-review")
def review_air_rate_source_weight_rounding(
    source_id: str, request: AirRateWeightRoundingReviewRequest, http_request: Request,
):
    try:
        review = review_air_rate_weight_rounding(
            source_id=source_id,
            rounding_mode=request.rounding_mode,
            increment_kg=(
                None if request.increment_kg is None else Decimal(str(request.increment_kg))
            ),
            review_note=request.review_note,
            reviewed_by=_authenticated_operator(http_request),
            source_repository=air_shadow_repository,
            repository=air_rate_weight_rounding_review_repository,
        )
    except AirRateWeightRoundingReviewNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AirRateWeightRoundingReviewTransitionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "review": review.model_dump(mode="json"),
        "freight_preview_consumption_enabled": True,
        "runtime_authoritative": False,
        "customer_pricing_authority_enabled": False,
        "booking_authority_enabled": False,
    }


@app.get("/air-fx-rate-evidence")
def list_air_fx_rate_evidence():
    return build_air_fx_rate_evidence_view(repository=air_fx_rate_evidence_repository)


@app.post("/air-rate-sources/{source_id}/fx-rate-evidence")
def create_air_fx_rate_evidence(source_id: str, request: AirFxRateEvidenceRequest, http_request: Request):
    try:
        item, created = record_air_fx_rate_evidence(
            source_id=source_id,
            rate=Decimal(str(request.rate)),
            recorded_by=_authenticated_operator(http_request),
            source_repository=air_shadow_repository,
            repository=air_fx_rate_evidence_repository,
            **request.model_dump(exclude={"rate"}),
        )
    except AirFxRateEvidenceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AirFxRateEvidenceTransitionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "evidence": item.model_dump(mode="json"),
        "created": created,
        "runtime_authoritative": False,
        "pricing_authority_enabled": False,
        "cost_preview_consumption_enabled": False,
        "automatic_fx_enabled": False,
    }


@app.get("/air-additional-cost-evidence")
def list_air_additional_cost_evidence():
    return build_air_additional_cost_evidence_view(
        repository=air_additional_cost_evidence_repository
    )


@app.post("/air-rate-sources/{source_id}/additional-cost-evidence")
def create_air_additional_cost_evidence(
    source_id: str, request: AirAdditionalCostEvidenceRequest, http_request: Request,
):
    try:
        item, created = record_air_additional_cost_evidence(
            source_id=source_id,
            amount=Decimal(str(request.amount)),
            recorded_by=_authenticated_operator(http_request),
            source_repository=air_shadow_repository,
            repository=air_additional_cost_evidence_repository,
            **request.model_dump(exclude={"amount"}),
        )
    except AirAdditionalCostEvidenceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AirAdditionalCostEvidenceTransitionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "evidence": item.model_dump(mode="json"),
        "created": created,
        "runtime_authoritative": False,
        "pricing_authority_enabled": False,
        "cost_preview_consumption_enabled": False,
        "customer_quote_eligible": False,
        "duties_and_taxes_supported": False,
    }


@app.get("/air-cost-scope-reviews")
def list_air_cost_scope_reviews():
    return build_air_cost_scope_review_view(repository=air_cost_scope_review_repository)


@app.post("/air-rate-sources/{source_id}/cost-scope-reviews")
def create_air_cost_scope_review(
    source_id: str, request: AirCostScopeReviewRequest, http_request: Request,
):
    try:
        item, created = record_air_cost_scope_review(
            source_id=source_id,
            reviewed_by=_authenticated_operator(http_request),
            source_repository=air_shadow_repository,
            repository=air_cost_scope_review_repository,
            requirements=[item.model_dump() for item in request.requirements],
            **request.model_dump(exclude={"requirements"}),
        )
    except AirCostScopeReviewNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AirCostScopeReviewTransitionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "review": item.model_dump(mode="json"),
        "created": created,
        "scope_classification_complete": item.scope_classification_complete,
        "required_categories": item.required_categories,
        "not_applicable_categories": item.not_applicable_categories,
        "unresolved_categories": item.unresolved_categories,
        "runtime_authoritative": False,
        "pricing_authority_enabled": False,
        "cost_completeness_authority_enabled": False,
        "cost_preview_consumption_enabled": False,
        "customer_quote_eligible": False,
    }


@app.get("/air-unsupported-cost-semantics-reviews")
def list_air_unsupported_cost_semantics_reviews():
    return build_air_unsupported_cost_semantics_review_view(
        repository=air_unsupported_cost_semantics_review_repository
    )


@app.post("/air-rate-sources/{source_id}/unsupported-cost-semantics-reviews")
def create_air_unsupported_cost_semantics_review(
    source_id: str, request: AirUnsupportedCostSemanticsReviewRequest, http_request: Request,
):
    try:
        item, created = record_air_unsupported_cost_semantics_review(
            source_id=source_id,
            reviewed_by=_authenticated_operator(http_request),
            source_repository=air_shadow_repository,
            repository=air_unsupported_cost_semantics_review_repository,
            requirements=[item.model_dump() for item in request.requirements],
            **request.model_dump(exclude={"requirements"}),
        )
    except AirUnsupportedCostSemanticsReviewNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AirUnsupportedCostSemanticsReviewTransitionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "review": item.model_dump(mode="json"),
        "created": created,
        "semantics_classification_complete": item.semantics_classification_complete,
        "applicable_unresolved_semantics": item.applicable_unresolved_semantics,
        "unresolved_semantics": item.unresolved_semantics,
        "unsupported_semantics_cleared": item.unsupported_semantics_cleared,
        "cost_completeness_authority_enabled": False,
        "pricing_authority_enabled": False,
        "customer_quote_eligible": False,
    }


@app.get("/air-service-availability-confirmations")
def list_air_service_availability_confirmations():
    return build_air_service_availability_view(repository=air_service_availability_repository)


@app.post("/air-rate-sources/{source_id}/availability-confirmations")
def create_air_service_availability_confirmation(
    source_id: str, request: AirServiceAvailabilityRequest, http_request: Request,
):
    try:
        item, created = record_air_service_availability_confirmation(
            source_id=source_id,
            confirmed_by=_authenticated_operator(http_request),
            source_repository=air_shadow_repository,
            repository=air_service_availability_repository,
            **request.model_dump(),
        )
    except AirServiceAvailabilityNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AirServiceAvailabilityTransitionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "confirmation": item.model_dump(mode="json"),
        "created": created,
        "runtime_authoritative": False,
        "pricing_authority_enabled": False,
        "booking_authority_enabled": False,
        "cost_preview_consumption_enabled": False,
    }


@app.get("/air-rate-structure-reviews")
def list_air_rate_structure_reviews():
    return build_air_rate_structure_review_view(
        repository=air_rate_structure_review_repository,
        source_repository=air_shadow_repository,
    )


@app.post("/air-rate-sources/{source_id}/extract-structure")
def extract_air_rate_structure(source_id: str, http_request: Request):
    try:
        review, created = create_air_rate_structure_review(
            source_id=source_id,
            source_repository=air_shadow_repository,
            review_repository=air_rate_structure_review_repository,
            document_store=air_rate_document_store,
            requested_by=_authenticated_operator(http_request),
        )
    except AirRateStructureReviewNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AirRateStructureReviewTransitionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AirRateStructureReviewConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except AirRateDocumentStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {
        "review": review.model_dump(mode="json"),
        "created": created,
        "ai_parser_called": False,
        "runtime_authoritative": False,
    }


@app.post("/air-rate-structure-reviews/{review_id}/candidates/{candidate_id}/decision")
def decide_air_rate_structure_candidate_endpoint(
    review_id: str,
    candidate_id: str,
    request: AirRateStructureCandidateDecisionRequest,
    http_request: Request,
):
    try:
        review = decide_air_rate_structure_candidate(
            review_id=review_id,
            candidate_id=candidate_id,
            decision=request.decision,
            review_note=request.review_note,
            reviewed_by=_authenticated_operator(http_request),
            repository=air_rate_structure_review_repository,
        )
    except AirRateStructureReviewNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AirRateStructureReviewTransitionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "review": review.model_dump(mode="json"),
        "runtime_authoritative": False,
        "pricing_authority_enabled": False,
    }


@app.get("/air-rate-table-reviews")
def list_air_rate_table_reviews():
    return build_air_rate_table_review_view(
        repository=air_rate_table_review_repository,
        source_repository=air_shadow_repository,
    )


@app.post("/air-rate-sources/{source_id}/extract-table")
def extract_air_rate_table(source_id: str, http_request: Request):
    try:
        review, created = create_air_rate_table_review(
            source_id=source_id,
            source_repository=air_shadow_repository,
            structure_repository=air_rate_structure_review_repository,
            review_repository=air_rate_table_review_repository,
            document_store=air_rate_document_store,
            requested_by=_authenticated_operator(http_request),
        )
    except AirRateTableReviewNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AirRateTableReviewTransitionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AirRateTableReviewConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except AirRateDocumentStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {
        "review": review.model_dump(mode="json"),
        "created": created,
        "ai_parser_called": False,
        "runtime_authoritative": False,
        "pricing_authority_enabled": False,
    }


@app.post("/air-rate-table-reviews/{review_id}/rows/{candidate_id}/decision")
def decide_air_rate_table_row_endpoint(
    review_id: str,
    candidate_id: str,
    request: AirRateTableRowDecisionRequest,
    http_request: Request,
):
    try:
        review = decide_air_rate_table_row(
            review_id=review_id,
            candidate_id=candidate_id,
            decision=request.decision,
            review_note=request.review_note,
            reviewed_by=_authenticated_operator(http_request),
            repository=air_rate_table_review_repository,
        )
    except AirRateTableReviewNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AirRateTableReviewTransitionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "review": review.model_dump(mode="json"),
        "runtime_authoritative": False,
        "pricing_authority_enabled": False,
        "quote_calculation_enabled": False,
    }


@app.get("/air-rate-surcharge-reviews")
def list_air_rate_surcharge_reviews():
    return build_air_rate_surcharge_review_view(
        repository=air_rate_surcharge_review_repository,
        source_repository=air_shadow_repository,
    )


@app.post("/air-rate-sources/{source_id}/extract-surcharges")
def extract_air_rate_surcharges(source_id: str, http_request: Request):
    try:
        review, created = create_air_rate_surcharge_review(
            source_id=source_id,
            source_repository=air_shadow_repository,
            structure_repository=air_rate_structure_review_repository,
            review_repository=air_rate_surcharge_review_repository,
            document_store=air_rate_document_store,
            requested_by=_authenticated_operator(http_request),
        )
    except AirRateSurchargeReviewNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AirRateSurchargeReviewTransitionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AirRateSurchargeReviewConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except AirRateDocumentStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {
        "review": review.model_dump(mode="json"),
        "created": created,
        "ai_parser_called": False,
        "runtime_authoritative": False,
        "pricing_authority_enabled": False,
        "calculation_consumption_enabled": False,
    }


@app.post("/air-rate-surcharge-reviews/{review_id}/candidates/{candidate_id}/decision")
def decide_air_rate_surcharge_candidate_endpoint(
    review_id: str,
    candidate_id: str,
    request: AirRateSurchargeCandidateDecisionRequest,
    http_request: Request,
):
    try:
        review = decide_air_rate_surcharge_candidate(
            review_id=review_id,
            candidate_id=candidate_id,
            decision=request.decision,
            review_note=request.review_note,
            reviewed_by=_authenticated_operator(http_request),
            repository=air_rate_surcharge_review_repository,
        )
    except AirRateSurchargeReviewNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AirRateSurchargeReviewTransitionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "review": review.model_dump(mode="json"),
        "runtime_authoritative": False,
        "pricing_authority_enabled": False,
        "calculation_consumption_enabled": False,
    }


@app.post("/air-rate-surcharge-reviews/{review_id}/candidates/{candidate_id}/application-basis")
def decide_air_rate_surcharge_application_basis_endpoint(
    review_id: str,
    candidate_id: str,
    request: AirRateSurchargeApplicationBasisRequest,
    http_request: Request,
):
    try:
        review = decide_air_rate_surcharge_application_basis(
            review_id=review_id,
            candidate_id=candidate_id,
            application_basis=request.application_basis,
            review_note=request.review_note,
            reviewed_by=_authenticated_operator(http_request),
            repository=air_rate_surcharge_review_repository,
        )
    except AirRateSurchargeReviewNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AirRateSurchargeReviewTransitionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "review": review.model_dump(mode="json"),
        "runtime_authoritative": False,
        "pricing_authority_enabled": False,
        "calculation_consumption_enabled": False,
    }


@app.post("/air-rate-surcharge-reviews/{review_id}/candidates/{candidate_id}/applicability-scope")
def decide_air_rate_surcharge_applicability_scope_endpoint(
    review_id: str,
    candidate_id: str,
    request: AirRateSurchargeApplicabilityScopeRequest,
    http_request: Request,
):
    try:
        review = decide_air_rate_surcharge_applicability_scope(
            review_id=review_id,
            candidate_id=candidate_id,
            applicability_scope=request.applicability_scope,
            destination_code=request.destination_code,
            review_note=request.review_note,
            reviewed_by=_authenticated_operator(http_request),
            repository=air_rate_surcharge_review_repository,
            table_repository=air_rate_table_review_repository,
        )
    except AirRateSurchargeReviewNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AirRateSurchargeReviewTransitionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "review": review.model_dump(mode="json"),
        "runtime_authoritative": False,
        "pricing_authority_enabled": False,
        "calculation_consumption_enabled": False,
    }


@app.post("/air-rate-surcharge-reviews/{review_id}/candidates/{candidate_id}/operational-conditions")
def decide_air_rate_surcharge_operational_conditions_endpoint(
    review_id: str, candidate_id: str, request: AirRateSurchargeOperationalConditionsRequest, http_request: Request,
):
    try:
        review = decide_air_rate_surcharge_operational_conditions(
            review_id=review_id, candidate_id=candidate_id,
            cargo_applicability=request.cargo_applicability,
            routing_applicability=request.routing_applicability, via_airport=request.via_airport,
            review_note=request.review_note, reviewed_by=_authenticated_operator(http_request),
            repository=air_rate_surcharge_review_repository, source_repository=air_shadow_repository,
        )
    except AirRateSurchargeReviewNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AirRateSurchargeReviewTransitionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"review": review.model_dump(mode="json"), "runtime_authoritative": False, "pricing_authority_enabled": False, "calculation_consumption_enabled": False}


@app.post("/air-rate-surcharge-reviews/{review_id}/candidates/{candidate_id}/flat-quantity-basis")
def decide_air_rate_surcharge_flat_quantity_basis_endpoint(
    review_id: str, candidate_id: str, request: AirRateSurchargeFlatQuantityBasisRequest, http_request: Request,
):
    try:
        review = decide_air_rate_surcharge_flat_quantity_basis(
            review_id=review_id, candidate_id=candidate_id, flat_quantity_basis=request.flat_quantity_basis,
            review_note=request.review_note, reviewed_by=_authenticated_operator(http_request),
            repository=air_rate_surcharge_review_repository,
        )
    except AirRateSurchargeReviewNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AirRateSurchargeReviewTransitionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"review": review.model_dump(mode="json"), "runtime_authoritative": False, "pricing_authority_enabled": False, "calculation_consumption_enabled": False}


@app.post("/air-rate-table-reviews/{review_id}/rows/{candidate_id}/calculation-preview")
def preview_air_freight_calculation(
    review_id: str,
    candidate_id: str,
    request: AirFreightCalculationPreviewRequest,
):
    try:
        preview = build_air_freight_calculation_preview(
            review_id=review_id,
            candidate_id=candidate_id,
            actual_weight_kg=request.actual_weight_kg,
            volumetric_weight_kg=request.volumetric_weight_kg,
            total_volume_cm3=request.total_volume_cm3,
            table_repository=air_rate_table_review_repository,
            structure_repository=air_rate_structure_review_repository,
            rounding_repository=air_rate_weight_rounding_review_repository,
        )
    except AirFreightCalculationPreviewError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return preview.model_dump(mode="json")


@app.post("/air-rate-table-reviews/{review_id}/rows/{candidate_id}/reviewed-surcharge-cost-preview")
def preview_air_reviewed_surcharge_cost(
    review_id: str,
    candidate_id: str,
    request: AirReviewedSurchargeCostPreviewRequest,
):
    try:
        preview = build_air_reviewed_surcharge_cost_preview(
            review_id=review_id,
            candidate_id=candidate_id,
            actual_weight_kg=request.actual_weight_kg,
            volumetric_weight_kg=request.volumetric_weight_kg,
            total_volume_cm3=request.total_volume_cm3,
            cargo_context=request.cargo_context,
            routing_context=request.routing_context,
            via_airport=request.via_airport,
            reference_date=request.reference_date,
            inquiry_reference=request.inquiry_reference,
            fx_evidence_ids=request.fx_evidence_ids,
            additional_cost_evidence_ids=request.additional_cost_evidence_ids,
            fx_reference_at=request.fx_reference_at,
            shipment_count=request.shipment_count,
            awb_count=request.awb_count,
            hawb_count=request.hawb_count,
            mawb_count=request.mawb_count,
            table_repository=air_rate_table_review_repository,
            structure_repository=air_rate_structure_review_repository,
            surcharge_repository=air_rate_surcharge_review_repository,
            source_repository=air_shadow_repository,
            validity_repository=air_rate_validity_review_repository,
            fx_repository=air_fx_rate_evidence_repository,
            additional_cost_repository=air_additional_cost_evidence_repository,
            rounding_repository=air_rate_weight_rounding_review_repository,
        )
    except AirReviewedSurchargeCostPreviewError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return preview.model_dump(mode="json")


@app.post("/air-rate-table-reviews/{review_id}/rows/{candidate_id}/cost-scope-coverage-preview")
def preview_air_cost_scope_coverage(
    review_id: str,
    candidate_id: str,
    request: AirCostScopeCoveragePreviewRequest,
):
    try:
        preview = build_air_cost_scope_coverage_preview(
            review_id=review_id,
            candidate_id=candidate_id,
            cost_scope_review_id=request.cost_scope_review_id,
            inquiry_reference=request.inquiry_reference,
            actual_weight_kg=request.actual_weight_kg,
            volumetric_weight_kg=request.volumetric_weight_kg,
            total_volume_cm3=request.total_volume_cm3,
            cargo_context=request.cargo_context,
            routing_context=request.routing_context,
            via_airport=request.via_airport,
            reference_date=request.reference_date,
            fx_evidence_ids=request.fx_evidence_ids,
            additional_cost_evidence_ids=request.additional_cost_evidence_ids,
            fx_reference_at=request.fx_reference_at,
            shipment_count=request.shipment_count,
            awb_count=request.awb_count,
            hawb_count=request.hawb_count,
            mawb_count=request.mawb_count,
            table_repository=air_rate_table_review_repository,
            structure_repository=air_rate_structure_review_repository,
            surcharge_repository=air_rate_surcharge_review_repository,
            source_repository=air_shadow_repository,
            scope_repository=air_cost_scope_review_repository,
            validity_repository=air_rate_validity_review_repository,
            fx_repository=air_fx_rate_evidence_repository,
            additional_cost_repository=air_additional_cost_evidence_repository,
            rounding_repository=air_rate_weight_rounding_review_repository,
        )
    except AirCostScopeCoveragePreviewError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return preview.model_dump(mode="json")


@app.post("/air-rate-table-reviews/{review_id}/rows/{candidate_id}/cost-completeness-preview")
def preview_air_cost_completeness(
    review_id: str,
    candidate_id: str,
    request: AirCostCompletenessPreviewRequest,
):
    try:
        preview = build_air_cost_completeness_preview(
            review_id=review_id, candidate_id=candidate_id,
            cost_scope_review_id=request.cost_scope_review_id,
            unsupported_cost_semantics_review_id=request.unsupported_cost_semantics_review_id,
            inquiry_reference=request.inquiry_reference,
            actual_weight_kg=request.actual_weight_kg,
            volumetric_weight_kg=request.volumetric_weight_kg,
            total_volume_cm3=request.total_volume_cm3,
            cargo_context=request.cargo_context, routing_context=request.routing_context,
            via_airport=request.via_airport, reference_date=request.reference_date,
            fx_evidence_ids=request.fx_evidence_ids,
            additional_cost_evidence_ids=request.additional_cost_evidence_ids,
            fx_reference_at=request.fx_reference_at,
            shipment_count=request.shipment_count, awb_count=request.awb_count,
            hawb_count=request.hawb_count, mawb_count=request.mawb_count,
            table_repository=air_rate_table_review_repository,
            structure_repository=air_rate_structure_review_repository,
            surcharge_repository=air_rate_surcharge_review_repository,
            source_repository=air_shadow_repository,
            scope_repository=air_cost_scope_review_repository,
            unsupported_semantics_repository=air_unsupported_cost_semantics_review_repository,
            validity_repository=air_rate_validity_review_repository,
            fx_repository=air_fx_rate_evidence_repository,
            additional_cost_repository=air_additional_cost_evidence_repository,
            rounding_repository=air_rate_weight_rounding_review_repository,
        )
    except AirCostCompletenessPreviewError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return preview.model_dump(mode="json")


@app.post("/air-rate-table-reviews/{review_id}/rows/{candidate_id}/customer-pricing-preview")
def preview_air_customer_pricing(
    review_id: str,
    candidate_id: str,
    request: AirCustomerPricingPreviewRequest,
):
    try:
        preview = build_air_customer_pricing_preview(
            review_id=review_id, candidate_id=candidate_id,
            cost_scope_review_id=request.cost_scope_review_id,
            unsupported_cost_semantics_review_id=request.unsupported_cost_semantics_review_id,
            inquiry_reference=request.inquiry_reference, customer_id=request.customer_id,
            quote_pricing_override=request.quote_pricing_override,
            actual_weight_kg=request.actual_weight_kg,
            volumetric_weight_kg=request.volumetric_weight_kg,
            total_volume_cm3=request.total_volume_cm3,
            cargo_context=request.cargo_context, routing_context=request.routing_context,
            via_airport=request.via_airport, reference_date=request.reference_date,
            fx_evidence_ids=request.fx_evidence_ids,
            additional_cost_evidence_ids=request.additional_cost_evidence_ids,
            fx_reference_at=request.fx_reference_at,
            shipment_count=request.shipment_count, awb_count=request.awb_count,
            hawb_count=request.hawb_count, mawb_count=request.mawb_count,
            table_repository=air_rate_table_review_repository,
            structure_repository=air_rate_structure_review_repository,
            surcharge_repository=air_rate_surcharge_review_repository,
            source_repository=air_shadow_repository,
            scope_repository=air_cost_scope_review_repository,
            unsupported_semantics_repository=air_unsupported_cost_semantics_review_repository,
            validity_repository=air_rate_validity_review_repository,
            fx_repository=air_fx_rate_evidence_repository,
            additional_cost_repository=air_additional_cost_evidence_repository,
            rounding_repository=air_rate_weight_rounding_review_repository,
            master_data_repository=master_data_repository,
        )
    except AirCustomerPricingPreviewError as exc:
        detail = str(exc)
        status = 404 if detail == "customer_master_profile_not_found" else 422
        raise HTTPException(status_code=status, detail=detail) from exc
    return preview.model_dump(mode="json")


@app.post("/air-rate-table-reviews/{review_id}/rows/{candidate_id}/learning-advisory")
def preview_air_learning_advisory(
    review_id: str, candidate_id: str, request: AirLearningAdvisoryRequest,
):
    review = air_rate_table_review_repository.get(review_id)
    if review is None:
        raise HTTPException(status_code=404, detail=f"Air rate table review not found: {review_id}")
    candidate = next((item for item in review.candidates if item.candidate_id == candidate_id), None)
    if candidate is None:
        raise HTTPException(status_code=404, detail=f"Air rate table row not found: {candidate_id}")
    if candidate.status != "confirmed":
        raise HTTPException(status_code=409, detail="Air learning advisory requires a confirmed tariff row.")
    source = air_shadow_repository.get_rate_source(review.source_id)
    if source is None or source.sha256_hex != review.source_sha256:
        raise HTTPException(status_code=409, detail="Air learning advisory source provenance mismatch.")
    if not source.origin_airport or not candidate.destination_code:
        raise HTTPException(status_code=422, detail="Air learning advisory requires exact origin and destination IATA codes.")
    try:
        return build_air_route_learning_advisory_for_route(
            learning_repository=learning_fact_repository,
            origin_airport=source.origin_airport, destination_code=candidate.destination_code,
            airline_name=source.airline_name, routing_context=request.routing_context,
            via_airport=request.via_airport,
        )
    except AirLearningTransitionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/air-rate-table-reviews/{review_id}/rows/{candidate_id}/quote-readiness-preview")
def preview_air_quote_readiness(
    review_id: str,
    candidate_id: str,
    request: AirQuoteReadinessPreviewRequest,
):
    try:
        preview = build_air_quote_readiness_preview(
            review_id=review_id, candidate_id=candidate_id,
            cost_scope_review_id=request.cost_scope_review_id,
            unsupported_cost_semantics_review_id=request.unsupported_cost_semantics_review_id,
            inquiry_reference=request.inquiry_reference, customer_id=request.customer_id,
            service_date=request.service_date, shipment=request.shipment,
            cargo_context=request.cargo_context, routing_context=request.routing_context,
            via_airport=request.via_airport,
            fx_evidence_ids=request.fx_evidence_ids,
            additional_cost_evidence_ids=request.additional_cost_evidence_ids,
            fx_reference_at=request.fx_reference_at,
            shipment_count=request.shipment_count, awb_count=request.awb_count,
            hawb_count=request.hawb_count, mawb_count=request.mawb_count,
            quote_pricing_override=request.quote_pricing_override,
            table_repository=air_rate_table_review_repository,
            structure_repository=air_rate_structure_review_repository,
            surcharge_repository=air_rate_surcharge_review_repository,
            source_repository=air_shadow_repository,
            scope_repository=air_cost_scope_review_repository,
            unsupported_semantics_repository=air_unsupported_cost_semantics_review_repository,
            additional_cost_repository=air_additional_cost_evidence_repository,
            rounding_repository=air_rate_weight_rounding_review_repository,
            validity_repository=air_rate_validity_review_repository,
            availability_repository=air_service_availability_repository,
            fx_repository=air_fx_rate_evidence_repository,
            master_data_repository=master_data_repository,
        )
    except AirQuoteReadinessPreviewError as exc:
        detail = str(exc)
        status = 404 if detail == "customer_master_profile_not_found" else 422
        raise HTTPException(status_code=status, detail=detail) from exc
    return preview.model_dump(mode="json")


@app.post("/mina-jobs/{job_id}/air-quote/prepare")
def prepare_mina_job_air_quote(
    job_id: str, request: AirQuotePreparationRequest, http_request: Request,
):
    try:
        result = prepare_air_quote_case(
            job_id=job_id,
            review_id=request.review_id,
            candidate_id=request.candidate_id,
            cost_scope_review_id=request.cost_scope_review_id,
            unsupported_cost_semantics_review_id=request.unsupported_cost_semantics_review_id,
            inquiry_reference=request.inquiry_reference,
            customer_id=request.customer_id,
            service_date=request.service_date,
            cargo_context=request.cargo_context,
            routing_context=request.routing_context,
            via_airport=request.via_airport,
            fx_evidence_ids=request.fx_evidence_ids,
            additional_cost_evidence_ids=request.additional_cost_evidence_ids,
            fx_reference_at=request.fx_reference_at,
            shipment_count=request.shipment_count,
            awb_count=request.awb_count,
            hawb_count=request.hawb_count,
            mawb_count=request.mawb_count,
            quote_pricing_override=request.quote_pricing_override,
            prepared_by=_authenticated_operator(http_request),
            mina_job_repository=mina_job_repository,
            quote_case_repository=quote_case_repository,
            approval_repository=quote_approval_repository,
            table_repository=air_rate_table_review_repository,
            structure_repository=air_rate_structure_review_repository,
            surcharge_repository=air_rate_surcharge_review_repository,
            source_repository=air_shadow_repository,
            scope_repository=air_cost_scope_review_repository,
            unsupported_semantics_repository=air_unsupported_cost_semantics_review_repository,
            additional_cost_repository=air_additional_cost_evidence_repository,
            rounding_repository=air_rate_weight_rounding_review_repository,
            validity_repository=air_rate_validity_review_repository,
            availability_repository=air_service_availability_repository,
            fx_repository=air_fx_rate_evidence_repository,
            master_data_repository=master_data_repository,
            learning_fact_repository=learning_fact_repository,
        )
    except AirQuotePreparationNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AirQuotePreparationTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return result.model_dump(mode="json")


@app.post("/air-rate-table-reviews/{review_id}/rows/{candidate_id}/operational-readiness-preview")
def preview_air_operational_readiness(
    review_id: str,
    candidate_id: str,
    request: AirOperationalReadinessPreviewRequest,
):
    try:
        preview = build_air_operational_readiness_preview(
            review_id=review_id,
            candidate_id=candidate_id,
            inquiry_reference=request.inquiry_reference,
            service_date=request.service_date,
            actual_weight_kg=request.actual_weight_kg,
            volumetric_weight_kg=request.volumetric_weight_kg,
            total_volume_cm3=request.total_volume_cm3,
            cargo_context=request.cargo_context,
            routing_context=request.routing_context,
            via_airport=request.via_airport,
            fx_evidence_ids=request.fx_evidence_ids,
            additional_cost_evidence_ids=request.additional_cost_evidence_ids,
            fx_reference_at=request.fx_reference_at,
            shipment_count=request.shipment_count,
            awb_count=request.awb_count,
            hawb_count=request.hawb_count,
            mawb_count=request.mawb_count,
            table_repository=air_rate_table_review_repository,
            structure_repository=air_rate_structure_review_repository,
            surcharge_repository=air_rate_surcharge_review_repository,
            source_repository=air_shadow_repository,
            validity_repository=air_rate_validity_review_repository,
            availability_repository=air_service_availability_repository,
            fx_repository=air_fx_rate_evidence_repository,
            additional_cost_repository=air_additional_cost_evidence_repository,
            rounding_repository=air_rate_weight_rounding_review_repository,
        )
    except AirOperationalReadinessPreviewError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return preview.model_dump(mode="json")


@app.post("/supplier-fixed-rates")
def create_fixed_rate(request: SupplierFixedRateCreateRequest, http_request: Request):
    try:
        rate = create_supplier_fixed_rate(
            repository=supplier_price_repository,
            recorded_by=_authenticated_operator(http_request),
            **request.model_dump(),
        )
    except SupplierPriceIdempotencyConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return rate.model_dump()


@app.get("/supplier-fixed-rates")
def list_fixed_rates():
    return {
        "fixed_rates": [item.model_dump() for item in supplier_price_repository.list_fixed_rates()]
    }


@app.post("/supplier-fixed-rates/{rate_id}/status")
def update_fixed_rate_status(
    rate_id: str, request: SupplierFixedRateStatusRequest, http_request: Request,
):
    try:
        rate = set_supplier_fixed_rate_active(
            repository=supplier_price_repository, rate_id=rate_id, active=request.active,
            updated_by=_authenticated_operator(http_request),
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return rate.model_dump()


@app.get("/mina-jobs/{job_id}/supplier-prices")
def get_mina_job_supplier_prices(job_id: str):
    try:
        return build_job_supplier_price_view(
            price_repository=supplier_price_repository,
            mina_repository=mina_job_repository,
            supplier_repository=supplier_rfq_repository,
            job_id=job_id,
        )
    except MinaJobNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/mina-jobs/{job_id}/supplier-award")
def get_mina_job_supplier_award(job_id: str):
    if mina_job_repository.get(job_id) is None:
        raise HTTPException(status_code=404, detail=f"MINA job not found: {job_id}")
    return supplier_award_view(
        award_repository=supplier_award_repository,
        price_repository=supplier_price_repository,
        mina_repository=mina_job_repository,
        supplier_repository=supplier_rfq_repository,
        job_id=job_id,
    )


@app.post("/mina-jobs/{job_id}/supplier-award")
def select_mina_job_supplier_award(
    job_id: str, request: SupplierAwardSelectRequest, http_request: Request,
):
    try:
        selection = select_approved_job_supplier_offer(
            award_repository=supplier_award_repository,
            price_repository=supplier_price_repository,
            mina_repository=mina_job_repository,
            supplier_repository=supplier_rfq_repository,
            job_id=job_id, offer_id=request.offer_id,
            selected_by=_authenticated_operator(http_request),
        )
    except MinaJobNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except MinaJobTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return selection.model_dump(mode="json")


@app.post("/mina-jobs/{job_id}/supplier-prices/manual")
def create_mina_job_supplier_price(
    job_id: str, request: SupplierDirectPriceCreateRequest, http_request: Request,
):
    try:
        offer = create_direct_supplier_price_offer(
            price_repository=supplier_price_repository,
            mina_repository=mina_job_repository,
            job_id=job_id, recorded_by=_authenticated_operator(http_request),
            **request.model_dump(),
        )
    except MinaJobNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except MinaJobTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SupplierPriceIdempotencyConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return offer.model_dump()


@app.post("/mina-jobs/{job_id}/supplier-prices/negotiations")
def create_mina_job_supplier_negotiation(
    job_id: str, request: SupplierNegotiationCreateRequest, http_request: Request,
):
    try:
        evidence = record_supplier_negotiation_result(
            price_repository=supplier_price_repository,
            mina_repository=mina_job_repository,
            supplier_repository=supplier_rfq_repository,
            job_id=job_id, recorded_by=_authenticated_operator(http_request),
            **request.model_dump(),
        )
    except MinaJobNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except MinaJobTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SupplierPriceIdempotencyConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return evidence.model_dump()


@app.post("/mina-jobs/{job_id}/supplier-prices/fixed-rate/{rate_id}")
def use_mina_job_fixed_rate(
    job_id: str, rate_id: str, request: SupplierFixedRateUseRequest, http_request: Request,
):
    try:
        offer = use_fixed_rate_for_job(
            price_repository=supplier_price_repository,
            mina_repository=mina_job_repository,
            job_id=job_id, rate_id=rate_id, entry_id=request.entry_id,
            recorded_by=_authenticated_operator(http_request),
        )
    except MinaJobNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except MinaJobTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SupplierPriceIdempotencyConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return offer.model_dump()


@app.post("/mina-jobs/{job_id}/supplier-prices/progress")
def progress_mina_job_supplier_prices(
    job_id: str, http_request: Request, request: ResumeSupplierQuoteRequest | None = None,
):
    job = mina_job_repository.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"MINA job not found: {job_id}")
    if not job.supplier_rfq_workflow_id:
        raise HTTPException(
            status_code=409,
            detail="MINA job has no supplier sourcing workflow to progress into a quote.",
        )
    try:
        result = resume_supplier_rfq_workflow(
            workflow_id=job.supplier_rfq_workflow_id,
            rfq_repository=supplier_rfq_repository,
            approval_repository=quote_approval_repository,
            quote_case_repository=quote_case_repository,
            mina_job_repository=mina_job_repository,
            operational_data_sources=operational_data_sources,
            quote_pricing_override=(
                request.quote_pricing_override if request is not None else None
            ),
            master_data_repository=_runtime_master_data_authority(),
            price_repository=supplier_price_repository,
            learning_fact_repository=learning_fact_repository,
            supplier_selection_override_name=(request.supplier_selection_override_name if request is not None else None),
            supplier_selection_override_reason=(request.supplier_selection_override_reason if request is not None else None),
            supplier_selection_override_reason_category=(request.supplier_selection_override_reason_category if request is not None else None),
            supplier_selection_overridden_by=(
                _authenticated_operator(http_request)
                if request is not None and request.supplier_selection_override_name
                else None
            ),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except SupplierRFQWorkflowNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SupplierRFQWorkflowProgressionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return serialize_result(result)


@app.post("/mina-jobs/{job_id}/supplier-decision-outcome")
def record_mina_job_supplier_decision_outcome(
    job_id: str, request: SupplierDecisionOutcomeRequest, http_request: Request,
):
    try:
        feedback = record_supplier_decision_outcome(
            mina_repository=mina_job_repository,
            quote_case_repository=quote_case_repository,
            execution_repository=operation_execution_repository,
            job_id=job_id,
            entry_id=request.entry_id,
            overall_outcome=request.overall_outcome,
            communication_quality=request.communication_quality,
            would_choose_again=request.would_choose_again,
            note=request.note,
            recorded_by=_authenticated_operator(http_request),
        )
    except MinaJobNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (MinaJobTransitionError, SupplierDecisionOutcomeConflictError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return feedback.model_dump(mode="json")


@app.post("/mina-jobs/{job_id}/customer-clarification")
def apply_mina_job_customer_clarification(
    job_id: str, request: CustomerClarificationRequest, http_request: Request,
):
    try:
        return apply_customer_clarification(
            mina_repository=mina_job_repository,
            proposal_repository=extraction_proposal_repository,
            rfq_repository=supplier_rfq_repository,
            approval_repository=quote_approval_repository,
            quote_case_repository=quote_case_repository,
            job_id=job_id,
            actor=_authenticated_operator(http_request),
            updates=request.updates,
            source_channel=request.source_channel,
            source_reference=request.source_reference,
            note=request.note,
            operational_data_sources=operational_data_sources,
            master_data_repository=master_data_repository,
            learning_fact_repository=learning_fact_repository,
        )
    except MinaJobNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except MinaJobTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/mina-jobs/{job_id}")
def get_mina_job(job_id: str):
    try:
        payload = build_mina_job_detail(
            repository=mina_job_repository,
            supplier_repository=supplier_rfq_repository,
            quote_case_repository=quote_case_repository,
            action_repository=automation_action_repository,
            quote_approval_repository=quote_approval_repository,
            price_repository=supplier_price_repository,
            master_data_repository=master_data_repository,
            agency_policy_repository=agency_automation_policy_repository,
            operation_execution_repository=operation_execution_repository,
            operation_start_message_repository=operation_start_message_repository,
            air_operation_handoff_repository=air_operation_handoff_repository,
            air_learning_feedback_repository=air_learning_feedback_repository,
            learning_fact_repository=learning_fact_repository,
            job_id=job_id,
        )
        payload["supplier_award"] = supplier_award_view(
            award_repository=supplier_award_repository,
            price_repository=supplier_price_repository,
            mina_repository=mina_job_repository,
            supplier_repository=supplier_rfq_repository,
            job_id=job_id,
        )
        return payload
    except MinaJobNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/mina-jobs/{job_id}/air-operation-handoff")
def get_mina_job_air_operation_handoff(job_id: str):
    try:
        return build_air_operation_handoff_view(
            handoff_repository=air_operation_handoff_repository,
            mina_repository=mina_job_repository,
            job_id=job_id,
        )
    except AirOperationHandoffNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/mina-jobs/{job_id}/air-operation-handoff")
def prepare_mina_job_air_operation_handoff(job_id: str, http_request: Request):
    try:
        result = prepare_air_operation_handoff(
            job_id=job_id,
            handed_off_by=_authenticated_operator(http_request),
            handoff_repository=air_operation_handoff_repository,
            mina_repository=mina_job_repository,
            quote_case_repository=quote_case_repository,
            approval_repository=quote_approval_repository,
        )
    except AirOperationHandoffNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AirOperationHandoffTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return result.model_dump(mode="json")


@app.get("/mina-jobs/{job_id}/air-learning-feedback")
def get_mina_job_air_learning_feedback(job_id: str):
    if mina_job_repository.get(job_id) is None:
        raise HTTPException(status_code=404, detail=f"MINA job not found: {job_id}")
    try:
        return build_air_learning_feedback_view(
            job_id=job_id,
            feedback_repository=air_learning_feedback_repository,
            learning_repository=learning_fact_repository,
            handoff_repository=air_operation_handoff_repository,
        )
    except (AirLearningFeedbackConflictError, AirLearningTransitionError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/mina-jobs/{job_id}/air-learning-feedback")
def record_mina_job_air_learning_feedback(
    job_id: str, request: AirLearningFeedbackRequest, http_request: Request,
):
    try:
        feedback = record_air_learning_feedback(
            feedback_repository=air_learning_feedback_repository,
            handoff_repository=air_operation_handoff_repository,
            mina_repository=mina_job_repository,
            job_id=job_id, recorded_by=_authenticated_operator(http_request),
            **request.model_dump(),
        )
        derivation = derive_air_route_learning(
            job_id=job_id, feedback_repository=air_learning_feedback_repository,
            learning_repository=learning_fact_repository,
            created_by=_authenticated_operator(http_request),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"MINA job not found: {job_id}") from exc
    except (AirLearningFeedbackConflictError, AirLearningTransitionError, LearningFactConflictError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "feedback": feedback.model_dump(mode="json"),
        "derivation": derivation,
        "pricing_authority_created": False,
        "tariff_authority_created": False,
        "routing_authority_created": False,
        "booking_authority_created": False,
    }


@app.post("/mina-jobs/{job_id}/derive-air-learning")
def derive_mina_job_air_learning(job_id: str, http_request: Request):
    if mina_job_repository.get(job_id) is None:
        raise HTTPException(status_code=404, detail=f"MINA job not found: {job_id}")
    try:
        return derive_air_route_learning(
            job_id=job_id, feedback_repository=air_learning_feedback_repository,
            learning_repository=learning_fact_repository,
            created_by=_authenticated_operator(http_request),
        )
    except (AirLearningFeedbackConflictError, AirLearningTransitionError, LearningFactConflictError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/mina-jobs/{job_id}/operation-start")
def get_mina_job_operation_start(job_id: str):
    if mina_job_repository.get(job_id) is None:
        raise HTTPException(status_code=404, detail=f"MINA job not found: {job_id}")
    return build_operation_start_view(operation_start_message_repository, job_id=job_id)


@app.post("/mina-jobs/{job_id}/operation-start")
def start_mina_job_operation(
    job_id: str, request: OperationStartRequest, http_request: Request,
):
    try:
        return start_operation(
            mina_repository=mina_job_repository,
            quote_case_repository=quote_case_repository,
            supplier_repository=supplier_rfq_repository,
            master_repository=master_data_repository,
            message_repository=operation_start_message_repository,
            sender=outbound_mail_sender, job_id=job_id,
            actor=_authenticated_operator(http_request),
            closure_reason=request.closure_reason,
            allow_automatic_delivery=_runtime_outbound_delivery_enabled(),
        )
    except OperationStartError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (MinaJobTransitionError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/operation-start-messages/{message_id}/decision")
def decide_operation_start_message_endpoint(
    message_id: str, request: OperationStartDecisionRequest, http_request: Request,
):
    if request.decision == "approve":
        _require_runtime_outbound_delivery()
    try:
        result = decide_operation_start_message(
            repository=operation_start_message_repository,
            mina_repository=mina_job_repository, sender=outbound_mail_sender,
            message_id=message_id, decision=request.decision,
            actor=_authenticated_operator(http_request), reason=request.reason,
        )
    except OperationStartError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return result.model_dump()


@app.post("/operation-start-messages/{message_id}/send-reconciliation")
def reconcile_operation_start_message_send_endpoint(
    message_id: str, request: SupplierSendReconciliationRequest, http_request: Request,
):
    try:
        return reconcile_operation_start_message_delivery(
            repository=operation_start_message_repository,
            mina_repository=mina_job_repository,
            message_id=message_id,
            outcome=request.outcome,
            observed_sent_at=request.observed_sent_at,
            note=request.note,
            actor=_authenticated_operator(http_request),
        ).model_dump()
    except OperationStartError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/operation-start-messages/{message_id}/record-manually-sent")
def record_operation_start_message_manually_sent_endpoint(
    message_id: str, http_request: Request,
):
    try:
        result = record_operation_start_message_manually_sent(
            repository=operation_start_message_repository,
            mina_repository=mina_job_repository, message_id=message_id,
            actor=_authenticated_operator(http_request),
        )
    except OperationStartError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return result.model_dump()


@app.get("/mina-jobs/{job_id}/operation")
def get_mina_job_operation(job_id: str):
    try:
        return build_operation_execution_view(
            execution_repository=operation_execution_repository,
            mina_repository=mina_job_repository, job_id=job_id,
        )
    except MinaJobNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/mina-jobs/{job_id}/operation")
def update_mina_job_operation(
    job_id: str, request: OperationExecutionUpdateRequest, http_request: Request,
):
    try:
        snapshot = update_operation_execution(
            execution_repository=operation_execution_repository,
            mina_repository=mina_job_repository, job_id=job_id,
            updated_by=_authenticated_operator(http_request),
            changes=request.model_dump(exclude_unset=True),
        )
    except MinaJobNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except MinaJobTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return snapshot.model_dump()


@app.get("/mina-jobs/{job_id}/exceptions")
def list_mina_job_exceptions(job_id: str):
    try:
        return build_operation_execution_view(
            execution_repository=operation_execution_repository,
            mina_repository=mina_job_repository, job_id=job_id,
        )
    except MinaJobNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/mina-jobs/{job_id}/exceptions")
def create_mina_job_exception(
    job_id: str, request: OperationExceptionCreateRequest, http_request: Request,
):
    try:
        incident = create_operation_exception(
            execution_repository=operation_execution_repository,
            mina_repository=mina_job_repository, job_id=job_id,
            created_by=_authenticated_operator(http_request),
            **request.model_dump(),
        )
    except MinaJobNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except MinaJobTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except OperationExecutionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return incident.model_dump()


@app.post("/mina-jobs/{job_id}/exceptions/{exception_id}")
def update_mina_job_exception(
    job_id: str, exception_id: str, request: OperationExceptionUpdateRequest,
    http_request: Request,
):
    try:
        incident = update_operation_exception(
            execution_repository=operation_execution_repository,
            mina_repository=mina_job_repository, job_id=job_id, exception_id=exception_id,
            updated_by=_authenticated_operator(http_request),
            changes=request.model_dump(exclude_unset=True),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Operation exception not found: {exception_id}") from exc
    except MinaJobNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except MinaJobTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return incident.model_dump()


@app.post("/mina-jobs/{job_id}/exceptions/{exception_id}/resolve")
def resolve_mina_job_exception(
    job_id: str, exception_id: str, request: OperationExceptionResolveRequest,
    http_request: Request,
):
    try:
        incident = resolve_operation_exception(
            execution_repository=operation_execution_repository,
            mina_repository=mina_job_repository, job_id=job_id, exception_id=exception_id,
            resolved_by=_authenticated_operator(http_request),
            resolution_note=request.resolution_note,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Operation exception not found: {exception_id}") from exc
    except MinaJobNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except MinaJobTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return incident.model_dump()


@app.post("/mina-jobs/{job_id}/automation-overrides")
def update_mina_job_automation_overrides(
    job_id: str, request: MinaJobAutomationOverrideRequest,
    http_request: Request,
):
    job = mina_job_repository.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"MINA job not found: {job_id}")
    try:
        updated = set_mina_job_automation_overrides(
            repository=mina_job_repository,
            mina_code=job.mina_code,
            actor=_authenticated_operator(http_request),
            disable_supplier_reminders=(
                request.disable_supplier_reminders
                if "disable_supplier_reminders" in request.model_fields_set
                else job.automation_overrides.disable_supplier_reminders
            ),
            disable_customer_deadline_updates=(
                request.disable_customer_deadline_updates
                if "disable_customer_deadline_updates" in request.model_fields_set
                else job.automation_overrides.disable_customer_deadline_updates
            ),
            supplier_reminder_mode=(
                request.supplier_reminder_mode
                if "supplier_reminder_mode" in request.model_fields_set
                else job.automation_overrides.supplier_reminder_mode
            ),
            customer_deadline_update_mode=(
                request.customer_deadline_update_mode
                if "customer_deadline_update_mode" in request.model_fields_set
                else job.automation_overrides.customer_deadline_update_mode
            ),
        )
    except MinaJobTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return updated.model_dump()


@app.post("/mina-jobs/{job_id}/owners")
def update_mina_job_owners(
    job_id: str, request: MinaJobOwnersRequest, http_request: Request,
):
    job = mina_job_repository.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"MINA job not found: {job_id}")
    try:
        updated = set_mina_job_owners(
            repository=mina_job_repository,
            mina_code=job.mina_code,
            actor=_authenticated_operator(http_request),
            sales_owner=request.sales_owner,
            operations_owner=request.operations_owner,
        )
    except MinaJobTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return updated.model_dump()


@app.get("/mina-jobs/{job_id}/loss-feedback")
def get_mina_job_loss_feedback(job_id: str):
    try:
        return build_loss_feedback_view(mina_job_repository, job_id=job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"MINA job not found: {job_id}") from exc


@app.post("/mina-jobs/{job_id}/loss-feedback")
def post_mina_job_loss_feedback(
    job_id: str, request: MinaJobLossFeedbackRequest, http_request: Request,
):
    try:
        feedback = record_loss_feedback(
            repository=mina_job_repository, job_id=job_id,
            recorded_by=_authenticated_operator(http_request),
            **request.model_dump(),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"MINA job not found: {job_id}") from exc
    except LossFeedbackConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return feedback.model_dump(mode="json")


@app.post("/mina-jobs/{job_id}/stage")
def update_mina_job_stage(
    job_id: str, request: MinaJobStageTransitionRequest,
    http_request: Request,
):
    job = mina_job_repository.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"MINA job not found: {job_id}")
    try:
        updated = transition_mina_job_stage(
            repository=mina_job_repository,
            mina_code=job.mina_code,
            target_stage=request.target_stage,
            actor=_authenticated_operator(http_request),
            reason=request.reason,
            operation_execution_repository=operation_execution_repository,
            air_operation_handoff_repository=air_operation_handoff_repository,
            supplier_award_repository=supplier_award_repository,
            supplier_price_repository=supplier_price_repository,
            supplier_rfq_repository=supplier_rfq_repository,
        )
    except MinaJobTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return updated.model_dump()


@app.get("/mina-jobs/{job_id}/supplier-rfqs/{rfq_id}/reminder-preview")
def preview_mina_job_supplier_reminder(job_id: str, rfq_id: str):
    job = mina_job_repository.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"MINA job not found: {job_id}")
    try:
        return preview_supplier_reminder_now(
            mina_job_repository=mina_job_repository,
            supplier_repository=supplier_rfq_repository,
            action_repository=automation_action_repository,
            mina_code=job.mina_code,
            rfq_id=rfq_id,
            master_data_repository=_runtime_master_data_authority(),
            learning_fact_repository=learning_fact_repository,
        )
    except MinaJobNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except MinaJobActionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/mina-jobs/{job_id}/supplier-rfqs/{rfq_id}/reminder-now")
def send_mina_job_supplier_reminder_now(
    job_id: str, rfq_id: str, http_request: Request,
):
    _require_runtime_outbound_delivery()
    job = mina_job_repository.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"MINA job not found: {job_id}")
    draft = supplier_rfq_repository.get_draft(rfq_id)
    workflow = (
        None if draft is None else supplier_rfq_repository.get_workflow(draft.workflow_id)
    )
    if workflow is not None and workflow.mina_job_id == job.job_id:
        effective = resolve_effective_automation_policy(
            action="supplier_reminder",
            legacy_dispatch_enabled=workflow.dispatch_policy.automatic_supplier_reminders_enabled,
            mina_job_repository=mina_job_repository,
            job_id=job.job_id,
            master_data_repository=master_data_repository,
            agency_policy_repository=agency_automation_policy_repository,
            supplier_name=draft.supplier_name,
        )
        if effective.effective_mode == "approval_required":
            raise HTTPException(
                status_code=409,
                detail="Supplier reminder requires approval; use the approval decision endpoint.",
            )
    try:
        result = send_supplier_reminder_now(
            mina_job_repository=mina_job_repository,
            supplier_repository=supplier_rfq_repository,
            action_repository=automation_action_repository,
            sender=outbound_mail_sender,
            mina_code=job.mina_code,
            rfq_id=rfq_id,
            actor=_authenticated_operator(http_request),
            master_data_repository=master_data_repository,
            agency_policy_repository=agency_automation_policy_repository,
            learning_fact_repository=learning_fact_repository,
        )
    except MinaJobNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except MinaJobActionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return serialize_result(result)


@app.get("/mina-jobs/{job_id}/supplier-rfqs/{rfq_id}/reminder-approval-preview")
def preview_mina_job_supplier_reminder_approval(job_id: str, rfq_id: str):
    try:
        return preview_supplier_reminder_approval(
            mina_job_repository=mina_job_repository,
            supplier_repository=supplier_rfq_repository,
            action_repository=automation_action_repository,
            master_data_repository=master_data_repository,
            agency_policy_repository=agency_automation_policy_repository,
            job_id=job_id,
            rfq_id=rfq_id,
        )
    except AutomationApprovalError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/mina-jobs/{job_id}/supplier-rfqs/{rfq_id}/reminder-approval")
def decide_mina_job_supplier_reminder_approval(
    job_id: str, rfq_id: str, request: AutomationApprovalDecisionRequest,
    http_request: Request,
):
    if request.decision == "approve":
        _require_runtime_outbound_delivery()
    try:
        result = decide_supplier_reminder_approval(
            mina_job_repository=mina_job_repository,
            supplier_repository=supplier_rfq_repository,
            action_repository=automation_action_repository,
            master_data_repository=master_data_repository,
            agency_policy_repository=agency_automation_policy_repository,
            sender=outbound_mail_sender,
            job_id=job_id,
            rfq_id=rfq_id,
            decision=request.decision,
            actor=_authenticated_operator(http_request),
            reason=request.reason,
        )
    except AutomationApprovalError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return serialize_result(result)


@app.get("/mina-jobs/{job_id}/customer-deadline-update/approval-preview")
def preview_mina_job_customer_deadline_approval(job_id: str):
    try:
        return preview_customer_deadline_update_approval(
            mina_job_repository=mina_job_repository,
            supplier_repository=supplier_rfq_repository,
            action_repository=automation_action_repository,
            master_data_repository=master_data_repository,
            agency_policy_repository=agency_automation_policy_repository,
            job_id=job_id,
        )
    except AutomationApprovalError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/mina-jobs/{job_id}/customer-deadline-update/approval")
def decide_mina_job_customer_deadline_approval(
    job_id: str, request: AutomationApprovalDecisionRequest, http_request: Request,
):
    if request.decision == "approve":
        _require_runtime_outbound_delivery()
    try:
        result = decide_customer_deadline_update_approval(
            mina_job_repository=mina_job_repository,
            supplier_repository=supplier_rfq_repository,
            action_repository=automation_action_repository,
            master_data_repository=master_data_repository,
            agency_policy_repository=agency_automation_policy_repository,
            sender=outbound_mail_sender,
            job_id=job_id,
            decision=request.decision,
            actor=_authenticated_operator(http_request),
            reason=request.reason,
        )
    except AutomationApprovalError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return serialize_result(result)


def _enrich_quote_case_with_current_approval(quote_case):
    snapshot_approval = quote_case.quote_approval

    if snapshot_approval is None:
        return quote_case

    current_approval = quote_approval_repository.get(
        snapshot_approval.approval_id
    )

    if not all(
        [
            quote_case.supplier_quote,
            quote_case.customer_quote,
            quote_case.quote_draft,
        ]
    ):
        return quote_case.model_copy(
            update={"quote_approval": current_approval}
        )

    current_send_safety = evaluate_quote_send_safety(
        approval=current_approval,
        supplier_quote=quote_case.supplier_quote,
        customer_quote=quote_case.customer_quote,
        quote_draft=quote_case.quote_draft,
        regulatory_compliance=quote_case.regulatory_compliance,
    )

    return quote_case.model_copy(
        update={
            "quote_approval": current_approval,
            "quote_send_safety": current_send_safety,
        }
    )


@app.get("/quote-cases")
def list_quote_cases():
    return {
        "quote_cases": [
            _enrich_quote_case_with_current_approval(
                quote_case
            ).model_dump()
            for quote_case in quote_case_repository.list_all()
        ]
    }


@app.get("/quote-cases/{case_id}")
def get_quote_case(case_id: str):
    quote_case = quote_case_repository.get(case_id)

    if quote_case is None:
        raise HTTPException(
            status_code=404,
            detail=f"Quote case not found: {case_id}",
        )

    return _enrich_quote_case_with_current_approval(
        quote_case
    ).model_dump()


@app.post("/quote-cases/{case_id}/record-manually-sent")
def record_quote_case_manually_sent(
    case_id: str,
    request: QuoteCaseManualSentRequest,
    http_request: Request = None,
):
    try:
        result = record_customer_quote_manually_sent(
            quote_case_repository=quote_case_repository,
            approval_repository=quote_approval_repository,
            case_id=case_id,
            expected_approval_id=request.expected_approval_id,
            recipient_email=request.recipient_email,
            sent_by=_authenticated_operator(
                http_request,
                request.sent_by,
            ),
            mina_job_repository=mina_job_repository,
        )
    except CustomerQuoteManualSentNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except CustomerQuoteManualSentTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return result.model_dump()


@app.post("/quote-cases/{case_id}/send")
def send_quote_case_endpoint(
    case_id: str,
    request: QuoteCaseAutomatedSendRequest,
    http_request: Request = None,
):
    _require_runtime_outbound_delivery()
    try:
        recipient_authority = build_customer_quote_recipient_authority(
            quote_case_repository=quote_case_repository,
            supplier_repository=supplier_rfq_repository,
            master_repository=master_data_repository,
            case_id=case_id,
        )
        if not recipient_authority.allows(request.recipient_email):
            raise CustomerQuoteAutomatedSentTransitionError(
                "Customer quote recipient is not authorized by the trusted inbound or active customer-contact evidence."
            )
        result = send_customer_quote_and_record(
            quote_case_repository=quote_case_repository,
            approval_repository=quote_approval_repository,
            case_id=case_id,
            expected_approval_id=request.expected_approval_id,
            recipient_email=request.recipient_email,
            sender=outbound_mail_sender,
            mina_job_repository=mina_job_repository,
            triggered_by=_authenticated_operator(http_request, "MINAI direct send"),
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except CustomerQuoteAutomatedSentNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except CustomerQuoteAutomatedSentTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return result.model_dump()


@app.post("/quote-cases/{case_id}/send-reconciliation")
def reconcile_quote_case_send_endpoint(
    case_id: str, request: QuoteCaseSendReconciliationRequest, http_request: Request = None,
):
    try:
        result = reconcile_customer_quote_delivery(
            quote_case_repository=quote_case_repository,
            approval_repository=quote_approval_repository,
            mina_job_repository=mina_job_repository,
            case_id=case_id,
            expected_approval_id=request.expected_approval_id,
            outcome=request.outcome,
            observed_sent_at=request.observed_sent_at,
            note=request.note,
            reconciled_by=_authenticated_operator(http_request, "MINAI reconciliation"),
        )
    except CustomerQuoteAutomatedSentNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except CustomerQuoteAutomatedSentTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return result.model_dump()


@app.get("/quote-cases/{case_id}/final-output")
def get_quote_case_final_output(case_id: str):
    try:
        result = build_quote_final_output(
            quote_case_repository=quote_case_repository,
            approval_repository=quote_approval_repository,
            case_id=case_id,
        )
    except QuoteFinalOutputNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail=str(exc),
        ) from exc
    except QuoteFinalOutputTransitionError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc

    return result.model_dump()


@app.get("/quote-cases/{case_id}/recipient-authority")
def get_quote_case_recipient_authority(case_id: str):
    try:
        return build_customer_quote_recipient_authority(
            quote_case_repository=quote_case_repository,
            supplier_repository=supplier_rfq_repository,
            master_repository=master_data_repository,
            case_id=case_id,
        ).model_dump()
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/quote-cases/{case_id}/revise")
def revise_quote_case_endpoint(
    case_id: str,
    request: QuoteCaseRevisionRequest,
    http_request: Request = None,
):
    try:
        result = revise_quote_case_service(
            quote_case_repository=(
                quote_case_repository
            ),
            approval_repository=(
                quote_approval_repository
            ),
            case_id=case_id,
            expected_approval_id=(
                request.expected_approval_id
            ),
            subject=request.subject,
            body=request.body,
            final_price=request.final_price,
            operator_note=request.operator_note,
            edited_by=_authenticated_operator(
                http_request
            ),
            mina_job_repository=mina_job_repository,
            master_data_repository=_runtime_master_data_authority(),
            learning_fact_repository=learning_fact_repository,
        )
    except QuoteRevisionNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail=str(exc),
        ) from exc
    except QuoteRevisionTransitionError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc

    return result.model_dump()


@app.get("/quote-approvals")
def list_quote_approvals():
    return {
        "approvals": [
            approval.model_dump()
            for approval in quote_approval_repository.list_all()
        ]
    }


@app.get("/quote-approvals/{approval_id}")
def get_quote_approval(approval_id: str):
    approval = quote_approval_repository.get(approval_id)

    if approval is None:
        raise HTTPException(
            status_code=404,
            detail=f"Quote approval not found: {approval_id}",
        )

    return approval.model_dump()


@app.post("/quote-approvals/{approval_id}/approve")
def approve_quote_approval(
    approval_id: str,
    request: QuoteApprovalApproveRequest,
    http_request: Request = None,
):
    try:
        approval = approve_quote(
            repository=quote_approval_repository,
            approval_id=approval_id,
            approved_by=_authenticated_operator(
                http_request,
                request.approved_by,
            ),
            quote_case_repository=quote_case_repository,
        )
    except QuoteApprovalNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail=str(exc),
        ) from exc
    except QuoteApprovalTransitionError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc

    return approval.model_dump()


@app.post("/quote-approvals/{approval_id}/reject")
def reject_quote_approval(
    approval_id: str,
    request: QuoteApprovalRejectRequest,
    http_request: Request = None,
):
    try:
        approval = reject_quote(
            repository=quote_approval_repository,
            approval_id=approval_id,
            rejection_reason=request.rejection_reason,
            rejected_by=_authenticated_operator(http_request),
            quote_case_repository=quote_case_repository,
        )
    except QuoteApprovalNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail=str(exc),
        ) from exc
    except QuoteApprovalTransitionError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc

    return approval.model_dump()


@app.post("/quote-approvals/{approval_id}/invalidate")
def invalidate_quote_approval_endpoint(
    approval_id: str,
    http_request: Request = None,
):
    try:
        approval = invalidate_quote_approval(
            repository=quote_approval_repository,
            approval_id=approval_id,
            invalidated_by=_authenticated_operator(http_request),
            quote_case_repository=quote_case_repository,
        )
    except QuoteApprovalNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail=str(exc),
        ) from exc
    except QuoteApprovalTransitionError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc

    return approval.model_dump()


@app.post("/quotes/prepare-send")
def prepare_quote_send(request: PrepareQuoteSendRequest):
    approval = quote_approval_repository.get(
        request.approval_id
    )

    if approval is None:
        raise HTTPException(
            status_code=404,
            detail=(
                "Quote approval not found: "
                f"{request.approval_id}"
            ),
        )

    regulatory_compliance = next(
        (
            quote_case.regulatory_compliance
            for quote_case in quote_case_repository.list_all()
            if quote_case.quote_approval is not None
            and quote_case.quote_approval.approval_id
            == request.approval_id
        ),
        None,
    )

    try:
        result = prepare_quote_for_sending(
            recipient_email=request.recipient_email,
            approval=approval,
            supplier_quote=request.supplier_quote,
            customer_quote=request.customer_quote,
            quote_draft=request.quote_draft,
            regulatory_compliance=regulatory_compliance,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc

    return result.model_dump()


@app.post("/demo/reset")
def reset_demo_endpoint(request: DemoResetRequest, http_request: Request):
    if not demo_mode_enabled():
        raise HTTPException(status_code=404, detail="demo_reset_unavailable")
    if not getattr(http_request.state, "pilot_operator", None):
        raise HTTPException(status_code=401, detail="demo_web_session_required")
    try:
        return reset_demo_sandbox()
    except DemoResetUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/inbound/outlook/pull")
def pull_outlook_inbound(
    request: OutlookPullRequest,
):
    if demo_mode_enabled():
        return run_demo_outlook_pull(
            limit=request.limit,
            proposal_repository=extraction_proposal_repository,
            operational_data_sources=operational_data_sources,
            master_data_repository=_runtime_master_data_authority(),
            supplier_repository=supplier_rfq_repository,
            attachment_review_repository=attachment_review_repository,
            interpret_attachments=request.interpret_attachments,
        )

    if _mailbox_provider_authority() == "imap":
        raise HTTPException(
            status_code=409, detail="outlook_provider_not_authorized_by_runtime"
        )

    try:
        config = (
            MicrosoftAuthConfig.from_environment()
        )

        result = (
            pull_controlled_outlook_inbox(
                config=config,
                limit=request.limit,
                shipment_parser=(
                    parse_email_with_ai
                ),
                proposal_repository=(
                    extraction_proposal_repository
                ),
                operational_data_sources=(
                    operational_data_sources
                ),
                master_data_repository=_runtime_master_data_authority(),
                supplier_parser=(
                    OpenAISupplierResponseParser()
                ),
                supplier_repository=(
                    supplier_rfq_repository
                ),
                attachment_review_repository=(
                    attachment_review_repository
                ),
                supplier_operational_repository=(
                    supplier_operational_notification_repository
                ),
                mina_job_repository=mina_job_repository,
                quote_case_repository=quote_case_repository,
                approval_repository=quote_approval_repository,
                agency_copy_receipt_repository=agency_copy_receipt_repository,
                inbound_sender_review_repository=inbound_sender_review_repository,
                agency_addresses=_runtime_agency_addresses(config.mailbox_id),
                interpret_attachments=(
                    request.interpret_attachments
                ),
            )
        )

    except MicrosoftAuthConfigurationError as exc:
        raise HTTPException(
            status_code=503,
            detail=(
                "outlook_auth_configuration_invalid"
            ),
        ) from exc

    except MicrosoftAuthenticationError as exc:
        raise HTTPException(
            status_code=428,
            detail=exc.code,
        ) from exc

    except (
        OutlookGraphReadError,
        OutlookGraphMessageError,
    ) as exc:
        raise HTTPException(
            status_code=503,
            detail=getattr(
                exc,
                "code",
                "outlook_graph_read_failed",
            ),
        ) from exc

    return result


@app.post("/inbound/mailbox/pull")
def pull_active_mailbox_inbound(
    request: OutlookPullRequest,
):
    if not demo_mode_enabled():
        _maybe_start_agency_learning_bootstrap(_mailbox_status())
    if demo_mode_enabled():
        return pull_outlook_inbound(request)
    authority = _mailbox_provider_authority()
    if authority == "outlook":
        return pull_outlook_inbound(request)
    try:
        imap_credential = _configured_imap_credential()
    except (MailboxCredentialConfigurationError, MailboxCredentialStoreError) as exc:
        raise HTTPException(
            status_code=503,
            detail="imap_credential_storage_failed",
        ) from exc

    if imap_credential is None:
        if authority == "imap":
            raise HTTPException(
                status_code=503, detail="imap_mailbox_not_configured"
            )
        return pull_outlook_inbound(request)

    try:
        return pull_controlled_imap_inbox(
            credential=imap_credential,
            limit=request.limit,
            shipment_parser=parse_email_with_ai,
            proposal_repository=extraction_proposal_repository,
            operational_data_sources=operational_data_sources,
            master_data_repository=_runtime_master_data_authority(),
            supplier_parser=OpenAISupplierResponseParser(),
            supplier_repository=supplier_rfq_repository,
            attachment_review_repository=attachment_review_repository,
            supplier_operational_repository=(
                supplier_operational_notification_repository
            ),
            mina_job_repository=mina_job_repository,
            quote_case_repository=quote_case_repository,
            approval_repository=quote_approval_repository,
            agency_copy_receipt_repository=agency_copy_receipt_repository,
            inbound_sender_review_repository=inbound_sender_review_repository,
            agency_addresses=_runtime_agency_addresses(
                imap_credential.mailbox_id
            ),
            interpret_attachments=request.interpret_attachments,
        )
    except ImapMailboxError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"imap_read_failed:{exc.code}",
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/supplier-operational-notifications")
def list_supplier_operational_notifications():
    items = supplier_operational_notification_repository.list_all()
    return {
        "count": len(items),
        "notifications": [
            item.model_dump(mode="json")
            for item in items
        ],
    }


@app.get("/attachment-review-queue")
def list_attachment_review_queue():
    return build_attachment_review_queue(
        repository=attachment_review_repository,
        supplier_repository=supplier_rfq_repository,
    )


@app.get("/operators")
def list_active_operator_directory():
    return {"operators": list_active_web_operators()}


@app.get("/operational-work-queue")
def list_operational_work_queue():
    queue = build_operational_work_queue(
        attachment_repository=attachment_review_repository,
        proposal_repository=extraction_proposal_repository,
        supplier_repository=supplier_rfq_repository,
        approval_repository=quote_approval_repository,
        quote_case_repository=quote_case_repository,
    )
    return decorate_operational_work_queue(
        queue, operational_work_assignment_repository
    )


@app.get("/operational-work-my")
def list_my_operational_work(http_request: Request):
    return build_my_operational_work_view(
        operator_name=_authenticated_operator(http_request),
        assignment_repository=operational_work_assignment_repository,
        attachment_repository=attachment_review_repository,
        proposal_repository=extraction_proposal_repository,
        supplier_repository=supplier_rfq_repository,
        approval_repository=quote_approval_repository,
        quote_case_repository=quote_case_repository,
    )


@app.get("/operational-work-shift-summary")
def get_operational_work_shift_summary(http_request: Request):
    return build_operational_shift_summary(
        operator_name=_authenticated_operator(http_request),
        assignment_repository=operational_work_assignment_repository,
        attachment_repository=attachment_review_repository,
        proposal_repository=extraction_proposal_repository,
        supplier_repository=supplier_rfq_repository,
        approval_repository=quote_approval_repository,
        quote_case_repository=quote_case_repository,
    )


@app.get("/operational-work-shift-close-readiness")
def get_operational_work_shift_close_readiness(http_request: Request):
    return build_operational_shift_close_readiness(
        operator_name=_authenticated_operator(http_request),
        assignment_repository=operational_work_assignment_repository,
        attachment_repository=attachment_review_repository,
        proposal_repository=extraction_proposal_repository,
        supplier_repository=supplier_rfq_repository,
        approval_repository=quote_approval_repository,
        quote_case_repository=quote_case_repository,
    )


@app.get("/operational-work-shift-open-reconciliation")
def get_operational_work_shift_open_reconciliation(http_request: Request):
    return build_operational_shift_open_reconciliation(
        operator_name=_authenticated_operator(http_request),
        receipt_repository=operational_shift_close_receipt_repository,
        assignment_repository=operational_work_assignment_repository,
        attachment_repository=attachment_review_repository,
        proposal_repository=extraction_proposal_repository,
        supplier_repository=supplier_rfq_repository,
        approval_repository=quote_approval_repository,
        quote_case_repository=quote_case_repository,
    )


@app.get("/operational-work-shift-continuity")
def get_operational_work_shift_continuity(http_request: Request):
    _authenticated_operator(http_request)
    return build_operational_shift_continuity_ledger(
        receipt_repository=operational_shift_close_receipt_repository,
        acceptance_repository=operational_shift_open_acceptance_repository,
        assignment_repository=operational_work_assignment_repository,
        attachment_repository=attachment_review_repository,
        proposal_repository=extraction_proposal_repository,
        supplier_repository=supplier_rfq_repository,
        approval_repository=quote_approval_repository,
        quote_case_repository=quote_case_repository,
    )


@app.post("/operational-work-shift-open-accept")
def accept_operational_work_shift_open(http_request: Request):
    try:
        return attest_operational_shift_open_acceptance(
            operator_name=_authenticated_operator(http_request),
            acceptance_repository=operational_shift_open_acceptance_repository,
            receipt_repository=operational_shift_close_receipt_repository,
            assignment_repository=operational_work_assignment_repository,
            attachment_repository=attachment_review_repository,
            proposal_repository=extraction_proposal_repository,
            supplier_repository=supplier_rfq_repository,
            approval_repository=quote_approval_repository,
            quote_case_repository=quote_case_repository,
        )
    except OperationalShiftOpenAcceptanceBlockedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/operational-work-shift-open-acceptances")
def get_operational_work_shift_open_acceptances(http_request: Request):
    return list_operational_shift_open_acceptances(
        operator_name=_authenticated_operator(http_request),
        acceptance_repository=operational_shift_open_acceptance_repository,
        receipt_repository=operational_shift_close_receipt_repository,
        assignment_repository=operational_work_assignment_repository,
        attachment_repository=attachment_review_repository,
        proposal_repository=extraction_proposal_repository,
        supplier_repository=supplier_rfq_repository,
        approval_repository=quote_approval_repository,
        quote_case_repository=quote_case_repository,
    )


@app.post("/operational-work-shift-close-attest")
def attest_operational_work_shift_close(http_request: Request):
    try:
        return attest_operational_shift_close(
            operator_name=_authenticated_operator(http_request),
            receipt_repository=operational_shift_close_receipt_repository,
            assignment_repository=operational_work_assignment_repository,
            attachment_repository=attachment_review_repository,
            proposal_repository=extraction_proposal_repository,
            supplier_repository=supplier_rfq_repository,
            approval_repository=quote_approval_repository,
            quote_case_repository=quote_case_repository,
        )
    except OperationalShiftCloseAttestationBlockedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/operational-work-shift-close-receipts")
def get_operational_work_shift_close_receipts(http_request: Request):
    return list_operational_shift_close_receipts(
        operator_name=_authenticated_operator(http_request),
        receipt_repository=operational_shift_close_receipt_repository,
        assignment_repository=operational_work_assignment_repository,
        attachment_repository=attachment_review_repository,
        proposal_repository=extraction_proposal_repository,
        supplier_repository=supplier_rfq_repository,
        approval_repository=quote_approval_repository,
        quote_case_repository=quote_case_repository,
    )


@app.get("/operational-work-items/{work_id}")
def get_operational_work_item(work_id: str):
    try:
        return build_operational_work_item_detail(
            work_id=work_id,
            attachment_repository=attachment_review_repository,
            proposal_repository=extraction_proposal_repository,
            supplier_repository=supplier_rfq_repository,
            approval_repository=quote_approval_repository,
            quote_case_repository=quote_case_repository,
            assignment_repository=operational_work_assignment_repository,
        )
    except OperationalWorkItemNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def _work_assignment_args(work_id: str) -> dict[str, Any]:
    return {
        "work_id": work_id,
        "assignment_repository": operational_work_assignment_repository,
        "attachment_repository": attachment_review_repository,
        "proposal_repository": extraction_proposal_repository,
        "supplier_repository": supplier_rfq_repository,
        "approval_repository": quote_approval_repository,
        "quote_case_repository": quote_case_repository,
    }


def _assignment_error(exc: Exception):
    if isinstance(exc, OperationalWorkAssignmentNotFoundError):
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if isinstance(exc, (OperationalWorkAssignmentConflictError, OperationalWorkAssignmentTransitionError)):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    raise exc


@app.post("/operational-work-items/{work_id}/assign-to-me")
def assign_operational_work_endpoint(work_id: str, http_request: Request):
    try:
        result = assign_operational_work_to_me(
            operator_name=_authenticated_operator(http_request),
            **_work_assignment_args(work_id),
        )
    except (OperationalWorkAssignmentNotFoundError, OperationalWorkAssignmentConflictError, OperationalWorkAssignmentTransitionError) as exc:
        _assignment_error(exc)
    return result.model_dump(exclude={"work_state_sha256"})


@app.post("/operational-work-items/{work_id}/assign")
def assign_operational_work_to_operator_endpoint(
    work_id: str, request: DirectedWorkAssignmentRequest, http_request: Request,
):
    target = resolve_active_web_operator(request.target_email)
    if target is None:
        raise HTTPException(status_code=422, detail="Target operator is not an active login user.")
    try:
        result = assign_operational_work_to_operator(
            target_operator_name=target.operator_name,
            assigned_by=_authenticated_operator(http_request),
            reason=request.reason,
            **_work_assignment_args(work_id),
        )
    except (
        OperationalWorkAssignmentNotFoundError, OperationalWorkAssignmentConflictError,
        OperationalWorkAssignmentTransitionError, ValueError,
    ) as exc:
        if isinstance(exc, ValueError):
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _assignment_error(exc)
    return result.model_dump(exclude={"work_state_sha256"})


@app.post("/operational-work-items/{work_id}/acknowledge")
def acknowledge_operational_work_endpoint(work_id: str, http_request: Request):
    try:
        result = acknowledge_operational_work(
            operator_name=_authenticated_operator(http_request),
            **_work_assignment_args(work_id),
        )
    except (OperationalWorkAssignmentNotFoundError, OperationalWorkAssignmentConflictError, OperationalWorkAssignmentTransitionError) as exc:
        _assignment_error(exc)
    return result.model_dump(exclude={"work_state_sha256"})


@app.post("/operational-work-items/{work_id}/renew")
def renew_operational_work_endpoint(work_id: str, http_request: Request):
    try:
        result = renew_operational_work_assignment(
            operator_name=_authenticated_operator(http_request),
            **_work_assignment_args(work_id),
        )
    except (OperationalWorkAssignmentNotFoundError, OperationalWorkAssignmentConflictError, OperationalWorkAssignmentTransitionError) as exc:
        _assignment_error(exc)
    return result.model_dump(exclude={"work_state_sha256"})


@app.post("/operational-work-items/{work_id}/takeover")
def takeover_operational_work_endpoint(work_id: str, http_request: Request):
    try:
        result = takeover_operational_work_assignment(
            operator_name=_authenticated_operator(http_request),
            **_work_assignment_args(work_id),
        )
    except (OperationalWorkAssignmentNotFoundError, OperationalWorkAssignmentConflictError, OperationalWorkAssignmentTransitionError) as exc:
        _assignment_error(exc)
    return result.model_dump(exclude={"work_state_sha256"})


@app.post("/operational-work-items/{work_id}/handoff")
def handoff_operational_work_endpoint(work_id: str, http_request: Request):
    try:
        result = handoff_operational_work(
            operator_name=_authenticated_operator(http_request),
            **_work_assignment_args(work_id),
        )
    except (
        OperationalWorkAssignmentNotFoundError,
        OperationalWorkAssignmentConflictError,
        OperationalWorkAssignmentTransitionError,
    ) as exc:
        _assignment_error(exc)
    return result.model_dump(exclude={"work_state_sha256"})


@app.post("/operational-work-items/{work_id}/release")
def release_operational_work_endpoint(work_id: str, http_request: Request):
    try:
        result = release_operational_work(
            work_id=work_id,
            operator_name=_authenticated_operator(http_request),
            assignment_repository=operational_work_assignment_repository,
        )
    except (OperationalWorkAssignmentConflictError, OperationalWorkAssignmentTransitionError) as exc:
        _assignment_error(exc)
    return result.model_dump(exclude={"work_state_sha256"})


@app.get("/attachment-reviews")
def list_attachment_reviews():
    return {
        "reviews": [
            attachment_review_public_payload(review, include_candidate=False)
            for review in attachment_review_repository.list_all()
        ]
    }


@app.get("/attachment-reviews/{review_id}")
def get_attachment_review(review_id: str):
    review = attachment_review_repository.get(review_id)
    if review is None:
        raise HTTPException(status_code=404, detail=f"Attachment review not found: {review_id}")
    payload = attachment_review_public_payload(review, include_candidate=True)
    payload["field_review"] = build_attachment_review_preview(review, {})
    return payload


@app.post("/attachment-reviews/{review_id}/preview")
def preview_attachment_review_endpoint(
    review_id: str, request: PreviewAttachmentReviewRequest
):
    review = attachment_review_repository.get(review_id)
    if review is None:
        raise HTTPException(status_code=404, detail=f"Attachment review not found: {review_id}")
    return build_attachment_review_preview(review, request.corrections)


@app.post("/attachment-reviews/{review_id}/apply")
def apply_attachment_review_endpoint(
    review_id: str,
    request: ApplyAttachmentReviewRequest,
    http_request: Request = None,
):
    try:
        current_review = attachment_review_repository.get(review_id)
        if current_review is None:
            raise AttachmentReviewNotFoundError(
                f"Attachment interpretation review not found: {review_id}"
            )
        require_matching_attachment_review_preview(
            current_review,
            corrections=request.corrections,
            preview_token=request.preview_token,
        )
        review = apply_attachment_interpretation_review(
            repository=attachment_review_repository,
            review_id=review_id,
            operator_identity=_authenticated_operator(http_request, request.operator_identity),
            corrections=request.corrections,
            proposal_repository=extraction_proposal_repository,
            supplier_repository=supplier_rfq_repository,
        )
    except AttachmentReviewNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (AttachmentReviewTransitionError, AttachmentReviewConflictError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return attachment_review_public_payload(review, include_candidate=True)


@app.post("/attachment-reviews/{review_id}/reject")
def reject_attachment_review_endpoint(
    review_id: str,
    request: RejectAttachmentReviewRequest,
    http_request: Request = None,
):
    try:
        review = reject_attachment_interpretation_review(
            repository=attachment_review_repository,
            review_id=review_id,
            operator_identity=_authenticated_operator(http_request, request.operator_identity),
            rejection_reason=request.rejection_reason,
        )
    except AttachmentReviewNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AttachmentReviewTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return attachment_review_public_payload(review, include_candidate=True)


@app.post("/process-email")
def process_email(request: ProcessEmailRequest):
    trusted_customer_name = None
    if pilot_mode_enabled():
        sender = (request.sender_address or "").strip()
        if not sender:
            raise HTTPException(
                status_code=422,
                detail="pilot_manual_email_sender_required",
            )
        active_profiles = [
            customer_to_legacy_memory(item)
            for item in master_data_repository.list_customers()
            if item.active
        ]
        matches = [
            profile
            for profile in active_profiles
            if sender_matches_profile(profile, sender)
        ]
        if not matches:
            raise HTTPException(
                status_code=422,
                detail="sender_not_in_verified_pilot_scope",
            )
        if len(matches) != 1:
            raise HTTPException(
                status_code=409,
                detail="sender_matches_multiple_pilot_customers",
            )
        trusted_customer_name = matches[0].customer_name

    try:
        result = process_customer_inquiry_mail(
            mail=InboundMailEnvelope(
                body_text=request.email_text,
                sender_address=request.sender_address,
                sender_name=request.sender_name,
                subject=request.subject,
                external_message_id=(
                    request.external_message_id
                ),
                source="manual",
            ),
            shipment_parser=(parse_demo_customer_email if demo_mode_enabled() else parse_email_with_ai),
            proposal_repository=(
                extraction_proposal_repository
            ),
            trusted_customer_name=trusted_customer_name,
        )
    except InboundMailIdempotencyConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail="inbound_message_id_conflict",
        ) from exc
    except EmailParserUnavailableError as exc:
        raise HTTPException(
            status_code=503,
            detail="email_parser_unavailable",
        ) from exc

    return serialize_result(result)


@app.get("/extraction-proposals")
def list_extraction_proposals():
    proposals = extraction_proposal_repository.list_all()
    proposals.sort(
        key=lambda item: (
            item.inbound_mail.received_at
            or datetime.min.replace(tzinfo=timezone.utc)
        ),
        reverse=True,
    )
    return {"proposals": [item.model_dump() for item in proposals]}


@app.get("/extraction-proposals/{proposal_id}")
def get_extraction_proposal(proposal_id: str):
    proposal = extraction_proposal_repository.get(proposal_id)
    if proposal is None:
        raise HTTPException(
            status_code=404,
            detail=f"Extraction proposal not found: {proposal_id}",
        )
    return proposal.model_dump()


@app.post("/extraction-proposals/{proposal_id}/confirm")
def confirm_extraction_proposal_endpoint(
    proposal_id: str,
    request: ConfirmExtractionRequest,
    http_request: Request = None,
):
    try:
        proposal = confirm_extraction_proposal(
            repository=extraction_proposal_repository,
            proposal_id=proposal_id,
            operator_identity=_authenticated_operator(
                http_request,
                request.operator_identity,
            ),
            corrections=request.corrections,
            mina_job_repository=mina_job_repository,
        )
    except ExtractionProposalNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ExtractionConfirmationTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (ExtractionCorrectionError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return proposal.model_dump()


@app.post("/extraction-proposals/{proposal_id}/resume")
def resume_extraction_proposal_endpoint(proposal_id: str):
    try:
        result = resume_confirmed_extraction(
            repository=extraction_proposal_repository,
            proposal_id=proposal_id,
            rfq_repository=supplier_rfq_repository,
            approval_repository=quote_approval_repository,
            quote_case_repository=quote_case_repository,
            mina_job_repository=mina_job_repository,
            evidence_recorder=pilot_store,
            operational_data_sources=operational_data_sources,
            master_data_repository=_runtime_master_data_authority(),
            learning_fact_repository=learning_fact_repository,
        )
    except ExtractionProposalNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ExtractionConfirmationTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return serialize_result(result)


@app.get("/supplier-rfqs")
def list_supplier_rfqs():
    return {
        "supplier_rfqs": [
            draft.model_dump()
            for draft in supplier_rfq_repository.list_drafts()
        ]
    }


@app.get("/supplier-rfqs/{rfq_id}")
def get_supplier_rfq(rfq_id: str):
    draft = supplier_rfq_repository.get_draft(rfq_id)
    if draft is None:
        raise HTTPException(
            status_code=404,
            detail=f"Supplier RFQ not found: {rfq_id}",
        )
    return {
        **draft.model_dump(),
        "responses": [
            response.model_dump()
            for response in supplier_rfq_repository.list_responses(rfq_id)
        ],
        "automated_sent_evidence": [
            evidence.model_dump()
            for evidence in supplier_rfq_repository.list_automated_sent_evidence(rfq_id)
        ],
        "manual_sent_evidence": [
            evidence.model_dump()
            for evidence in supplier_rfq_repository.list_manual_sent_evidence(rfq_id)
        ],
        "acknowledgements": [
            {
                "acknowledged_at": evidence.acknowledged_at,
                "channel": evidence.channel,
            }
            for evidence in supplier_rfq_repository.list_acknowledgements(rfq_id)
        ],
        "follow_ups": [
            item.model_dump()
            for item in supplier_rfq_repository.list_follow_up_drafts(rfq_id)
        ],
    }


@app.get("/supplier-rfqs/{rfq_id}/follow-ups")
def list_supplier_rfq_follow_ups(rfq_id: str):
    draft = supplier_rfq_repository.get_draft(rfq_id)
    if draft is None:
        raise HTTPException(
            status_code=404,
            detail=f"Supplier RFQ not found: {rfq_id}",
        )
    return {
        "rfq_id": rfq_id,
        "follow_ups": [
            {
                **item.model_dump(),
                "automated_sent_evidence": [
                    evidence.model_dump()
                    for evidence in (
                        supplier_rfq_repository
                        .list_follow_up_automated_sent_evidence(item.follow_up_id)
                    )
                ],
                "manual_sent_evidence": [
                    evidence.model_dump()
                    for evidence in (
                        supplier_rfq_repository
                        .list_follow_up_manual_sent_evidence(item.follow_up_id)
                    )
                ],
            }
            for item in supplier_rfq_repository.list_follow_up_drafts(rfq_id)
        ],
    }


@app.get("/supplier-rfq-follow-ups/{follow_up_id}")
def get_supplier_rfq_follow_up(follow_up_id: str):
    follow_up = supplier_rfq_repository.get_follow_up_draft(follow_up_id)
    if follow_up is None:
        raise HTTPException(
            status_code=404,
            detail=f"Supplier RFQ follow-up not found: {follow_up_id}",
        )
    return {
        **follow_up.model_dump(),
        "automated_sent_evidence": [
            evidence.model_dump()
            for evidence in (
                supplier_rfq_repository
                .list_follow_up_automated_sent_evidence(follow_up_id)
            )
        ],
        "manual_sent_evidence": [
            evidence.model_dump()
            for evidence in (
                supplier_rfq_repository
                .list_follow_up_manual_sent_evidence(follow_up_id)
            )
        ],
    }


@app.post("/supplier-rfq-follow-ups/{follow_up_id}/approve")
def approve_supplier_rfq_follow_up_endpoint(
    follow_up_id: str,
    request: SupplierRFQApproveRequest,
    http_request: Request = None,
):
    try:
        return approve_supplier_rfq_follow_up(
            repository=supplier_rfq_repository,
            follow_up_id=follow_up_id,
            approved_by=_authenticated_operator(
                http_request,
                request.approved_by,
            ),
        ).model_dump()
    except SupplierRFQFollowUpNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SupplierRFQTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/supplier-rfq-follow-ups/{follow_up_id}/send")
def send_supplier_rfq_follow_up_endpoint(
    follow_up_id: str, http_request: Request = None,
):
    _require_runtime_outbound_delivery()
    try:
        result = send_supplier_rfq_follow_up_via_mail(
            repository=supplier_rfq_repository,
            follow_up_id=follow_up_id,
            sender=outbound_mail_sender,
            enforce_business_hours=True,
            triggered_by=_authenticated_operator(http_request, "MINAI direct send"),
        )
    except SupplierRFQFollowUpNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SupplierRFQTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if result.delivery.status == "rejected_before_provider":
        raise HTTPException(status_code=409, detail=result.delivery.reason)
    if result.delivery.status != "sent":
        raise HTTPException(status_code=503, detail=result.delivery.reason)
    return result.model_dump()


@app.post("/supplier-rfq-follow-ups/{follow_up_id}/send-reconciliation")
def reconcile_supplier_rfq_follow_up_send_endpoint(
    follow_up_id: str, request: SupplierSendReconciliationRequest, http_request: Request = None,
):
    try:
        return reconcile_supplier_rfq_follow_up_send(
            supplier_rfq_repository,
            follow_up_id,
            outcome=request.outcome,
            observed_sent_at=request.observed_sent_at,
            note=request.note,
            reconciled_by=_authenticated_operator(http_request, "MINAI reconciliation"),
        ).model_dump()
    except SupplierRFQFollowUpNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SupplierRFQTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/supplier-rfq-follow-ups/{follow_up_id}/record-manually-sent")
def record_supplier_rfq_follow_up_manually_sent_endpoint(
    follow_up_id: str,
    request: SupplierRFQManualSentRequest,
    http_request: Request = None,
):
    try:
        follow_up, evidence = record_supplier_rfq_follow_up_manually_sent(
            repository=supplier_rfq_repository,
            follow_up_id=follow_up_id,
            recorded_by=_authenticated_operator(
                http_request,
                request.recorded_by,
            ),
        )
    except SupplierRFQFollowUpNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SupplierRFQTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "supplier_rfq_follow_up": follow_up.model_dump(),
        "manual_sent_evidence": evidence.model_dump(),
    }


@app.post("/supplier-rfqs/{rfq_id}/acknowledge-seen")
def record_supplier_rfq_seen(
    rfq_id: str,
    request: SupplierRFQAcknowledgementRequest,
    http_request: Request = None,
):
    try:
        return record_supplier_acknowledgement(
            repository=supplier_rfq_repository,
            rfq_id=rfq_id,
            channel=request.channel,
            recorded_by=_authenticated_operator(http_request),
        )
    except SupplierAcknowledgementError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/supplier-rfqs/{rfq_id}/contact-attempts")
def record_supplier_rfq_contact_attempt(
    rfq_id: str, request: SupplierContactAttemptRequest, http_request: Request,
):
    try:
        return record_supplier_contact_attempt(
            repository=supplier_rfq_repository, rfq_id=rfq_id, channel=request.channel,
            outcome=request.outcome, note=request.note, recorded_by=_authenticated_operator(http_request),
        )
    except SupplierContactAttemptError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/supplier-rfqs/{rfq_id}/escalations")
def record_supplier_rfq_escalation(
    rfq_id: str, request: SupplierEscalationEvidenceRequest, http_request: Request,
):
    try:
        return record_supplier_escalation_evidence(
            repository=supplier_rfq_repository, action_repository=automation_action_repository,
            rfq_id=rfq_id, level=request.level, channel=request.channel, outcome=request.outcome,
            note=request.note, recorded_by=_authenticated_operator(http_request),
            mina_job_repository=mina_job_repository, master_data_repository=master_data_repository,
            agency_policy_repository=agency_automation_policy_repository,
            learning_fact_repository=learning_fact_repository,
        )
    except SupplierEscalationEvidenceError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/supplier-rfq-workflows/{workflow_id}/dispatch-status")
def get_supplier_rfq_dispatch_status(workflow_id: str):
    try:
        return build_supplier_dispatch_status(
            repository=supplier_rfq_repository,
            workflow_id=workflow_id,
            action_repository=automation_action_repository,
        )
    except SupplierSecondaryDispatchBlockedError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/supplier-rfq-workflows/{workflow_id}/authorize-secondary-after-negotiation")
def authorize_supplier_secondary_dispatch(
    workflow_id: str,
    http_request: Request = None,
):
    try:
        return authorize_secondary_after_price_negotiation(
            repository=supplier_rfq_repository,
            workflow_id=workflow_id,
            authorized_by=_authenticated_operator(http_request),
        )
    except SupplierSecondaryDispatchBlockedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/supplier-rfqs/{rfq_id}/approve")
def approve_supplier_rfq_endpoint(
    rfq_id: str,
    request: SupplierRFQApproveRequest,
    http_request: Request = None,
):
    try:
        return approve_supplier_rfq(
            repository=supplier_rfq_repository,
            rfq_id=rfq_id,
            approved_by=_authenticated_operator(
                http_request,
                request.approved_by,
            ),
        ).model_dump()
    except SupplierRFQNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SupplierRFQTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/supplier-rfqs/{rfq_id}/send")
def send_supplier_rfq_endpoint(rfq_id: str, http_request: Request = None):
    _require_runtime_outbound_delivery()
    try:
        result = send_supplier_rfq_via_mail(
            repository=supplier_rfq_repository,
            rfq_id=rfq_id,
            sender=outbound_mail_sender,
            enforce_business_hours=True,
            triggered_by=_authenticated_operator(http_request, "MINAI direct send"),
        )
        if result.delivery.status == "rejected_before_provider":
            raise HTTPException(
                status_code=409,
                detail=result.delivery.reason,
            )
        if result.delivery.status != "sent":
            raise HTTPException(
                status_code=503,
                detail=result.delivery.reason,
            )
        return result.model_dump()
    except SupplierRFQNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SupplierRFQTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/supplier-rfqs/{rfq_id}/send-reconciliation")
def reconcile_supplier_rfq_send_endpoint(
    rfq_id: str, request: SupplierSendReconciliationRequest, http_request: Request = None,
):
    try:
        return reconcile_supplier_rfq_send(
            supplier_rfq_repository,
            rfq_id,
            outcome=request.outcome,
            observed_sent_at=request.observed_sent_at,
            note=request.note,
            reconciled_by=_authenticated_operator(http_request, "MINAI reconciliation"),
        ).model_dump()
    except SupplierRFQNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SupplierRFQTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/supplier-rfqs/{rfq_id}/record-manually-sent")
def record_supplier_rfq_manually_sent_endpoint(
    rfq_id: str,
    request: SupplierRFQManualSentRequest,
    http_request: Request = None,
):
    try:
        draft, evidence = record_supplier_rfq_manually_sent(
            repository=supplier_rfq_repository,
            rfq_id=rfq_id,
            recorded_by=_authenticated_operator(
                http_request,
                request.recorded_by,
            ),
        )
    except SupplierRFQNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SupplierRFQTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "supplier_rfq": draft.model_dump(),
        "manual_sent_evidence": evidence.model_dump(),
    }


@app.post("/supplier-rfqs/{rfq_id}/responses")
def attach_supplier_rfq_response_endpoint(
    rfq_id: str,
    request: SupplierRFQResponseRequest,
    http_request: Request = None,
):
    try:
        response_payload = request.model_dump(
            exclude={"recorded_by"}
        )
        response = SupplierRFQResponse(
            rfq_id=rfq_id,
            **response_payload,
            source="manual",
            recorded_by=_authenticated_operator(
                http_request,
                request.recorded_by,
            ),
        )
        draft = attach_supplier_rfq_response(
            repository=supplier_rfq_repository,
            response=response,
        )
        return {
            "supplier_rfq": draft.model_dump(),
            "response": response.model_dump(),
        }
    except SupplierRFQNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (
        SupplierRFQTransitionError,
        SupplierRFQResponseError,
        DuplicateSupplierRFQResponseError,
    ) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

@app.post("/supplier-rfq-workflows/{workflow_id}/resume-quote")
def resume_supplier_rfq_quote(
    workflow_id: str,
    request: ResumeSupplierQuoteRequest | None = None,
):
    try:
        result = resume_supplier_rfq_workflow(
            workflow_id=workflow_id,
            rfq_repository=supplier_rfq_repository,
            approval_repository=quote_approval_repository,
            quote_case_repository=quote_case_repository,
            mina_job_repository=mina_job_repository,
            operational_data_sources=operational_data_sources,
            quote_pricing_override=(
                request.quote_pricing_override if request is not None else None
            ),
            master_data_repository=_runtime_master_data_authority(),
            price_repository=supplier_price_repository,
            learning_fact_repository=learning_fact_repository,
        )
    except SupplierRFQWorkflowNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SupplierRFQWorkflowProgressionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return serialize_result(result)


@app.post("/supplier-responses/ingest")
def ingest_supplier_response(request: SupplierReplyIngestionRequest):
    return ingest_supplier_reply(
        reply=request.reply,
        extracted_response=request.extracted_response,
        repository=supplier_rfq_repository,
    ).model_dump()


@app.post("/demo/supplier-rfqs/{rfq_id}/simulate-response")
def simulate_demo_supplier_response(rfq_id: str, request: DemoSupplierResponseRequest):
    if not demo_mode_enabled():
        raise HTTPException(status_code=404, detail="demo_supplier_response_unavailable")
    draft = supplier_rfq_repository.get_draft(rfq_id)
    if draft is None:
        raise HTTPException(status_code=404, detail=f"Supplier RFQ not found: {rfq_id}")
    if not draft.recipient_email:
        raise HTTPException(status_code=409, detail="demo_supplier_recipient_missing")

    now = datetime.now(timezone.utc)
    cost = 2300.0 + (draft.priority * 70.0)
    bodies = {
        "acknowledged": "Talebinizi aldık, çalışıyoruz.",
        "quoted": f"Teklifimiz {cost:.0f} EUR all-in, transit 5 gün.",
        "incomplete_quote": f"Teklifimiz {cost:.0f} EUR all-in. Transit bilgisini ayrıca teyit edeceğiz.",
        "no_capacity": "Maalesef bu yük için araç veremiyoruz.",
        "needs_clarification": "Yükleme posta kodunu teyit eder misiniz?",
    }
    extracted = None
    if request.scenario == "quoted":
        extracted = {
            "status": "quoted", "cost": cost, "currency": "EUR",
            "transit_time": "5 gün", "equipment_type": "Tenteli",
            "pricing_basis": "all_in",
        }
    elif request.scenario == "incomplete_quote":
        extracted = {
            "status": "quoted", "cost": cost, "currency": "EUR",
            "equipment_type": "Tenteli", "pricing_basis": "all_in",
        }
    elif request.scenario == "no_capacity":
        extracted = {"status": "no_capacity", "notes": bodies[request.scenario]}
    elif request.scenario == "needs_clarification":
        extracted = {"status": "needs_clarification", "notes": bodies[request.scenario]}

    reply = InboundMailEnvelope(
        external_message_id=f"demo-supplier-reply-{rfq_id}-{int(now.timestamp() * 1_000_000)}",
        provider_name="synthetic_demo_mailbox", mailbox_id="demo",
        sender_address=draft.recipient_email, sender_name=draft.supplier_name,
        recipient_addresses=["ops@minai.invalid"], subject=f"Re: {draft.subject}",
        body_text=bodies[request.scenario], received_at=now,
        explicit_rfq_reference=rfq_id, source="email",
    )
    return ingest_supplier_reply(
        reply=reply, extracted_response=extracted, repository=supplier_rfq_repository
    ).model_dump()



@app.post("/customer-memory/import/validate")
def validate_customer_memory_import(
    request: CustomerMemoryImportValidateRequest,
):
    return validate_customer_memory_import_data(request.import_data)

@app.get("/customer-memory/export")
def export_customer_memory():
    profiles = load_customer_memory()

    return {
        "export_type": "customer_memory",
        "profile_count": len(profiles),
        "profiles": [
            profile.model_dump()
            for profile in profiles
        ],
    }

@app.post("/customer-memory/import/dry-run")
def dry_run_customer_memory_import(
    request: CustomerMemoryImportValidateRequest,
):
    return build_customer_memory_import_dry_run(request.import_data)

@app.post("/customer-memory/import/apply")
def apply_customer_memory_import_endpoint(
    request: CustomerMemoryImportValidateRequest,
):
    validation_result = validate_customer_memory_import_data(request.import_data)

    if not validation_result.get("valid"):
        return {
            "success": False,
            "message": "Import validation failed.",
            "validation_result": validation_result,
        }

    dry_run_result = build_customer_memory_import_dry_run(request.import_data)

    if dry_run_result.get("alias_conflicts"):
        return {
            "success": False,
            "message": "Import blocked because alias conflicts were found.",
            "dry_run_result": dry_run_result,
        }

    result = apply_customer_memory_import(
        request.import_data,
        updated_by="api_import",
    )

    return {
        "success": True,
        "message": "Customer memory import applied successfully.",
        "result": result,
    }

@app.get("/customer-memory/backups")
def get_customer_memory_backups():
    return {
        "backups": list_customer_memory_backups()
    }

@app.get("/customer-memory/backups/cleanup-preview")
def get_customer_memory_backup_cleanup_preview(
    keep_latest: int = 10,
):
    return build_customer_memory_backup_cleanup_preview(
        keep_latest=keep_latest,
    )

@app.get("/customer-memory/backups/{file_name}")
def get_customer_memory_backup(file_name: str):
    return read_customer_memory_backup(file_name)

@app.post("/customer-memory/backups/restore")
def restore_customer_memory_backup(
    request: CustomerMemoryRestoreRequest,
):
    backup_data = read_customer_memory_backup(request.file_name)

    backup_import_data = {
        "profiles": backup_data.get("profiles", [])
    }

    validation_result = validate_customer_memory_import_data(backup_import_data)

    if not validation_result.get("valid"):
        return {
            "success": False,
            "message": "Restore validation failed.",
            "validation_result": validation_result,
        }

    dry_run_result = build_customer_memory_import_dry_run(backup_import_data)

    if dry_run_result.get("alias_conflicts"):
        return {
            "success": False,
            "message": "Restore blocked because alias conflicts were found.",
            "dry_run_result": dry_run_result,
        }

    result = restore_customer_memory_from_backup(
        request.file_name,
        updated_by="api_restore",
    )

    return {
        "success": True,
        "message": "Customer memory restored successfully.",
        "result": result,
    }


@app.get("/commodity-dictionary/validation")
def get_commodity_dictionary_validation():
    return validate_commodity_dictionary_file()


@app.get("/supplier-capabilities/validation")
def get_supplier_capabilities_validation():
    return validate_supplier_capabilities_file()


@app.get("/customer-memory/validation")
def get_customer_memory_validation():
    return validate_customer_memory_file()


@app.get("/hs-commodity-map/validation")
def get_hs_commodity_map_validation():
    return validate_hs_commodity_map_file()



@app.get("/data-health/summary")
def get_data_health_summary():
    return build_data_health_summary()

def serialize_result(result: dict) -> dict:
    shipment = result.get("shipment")
    pilot_scope = result.get("pilot_scope")
    extraction_proposal = result.get("extraction_proposal")
    missing_info = result.get("missing_info")
    regulatory_compliance = result.get("regulatory_compliance")
    equipment_decision = result.get("equipment_decision")
    risk_assessment = result.get("risk_assessment")
    supplier_selection = result.get("supplier_selection")
    operational_consistency = result.get("operational_consistency")
    quote_readiness = result.get("quote_readiness")
    supplier_rfq_workflow = result.get("supplier_rfq_workflow")
    supplier_rfq_drafts = result.get("supplier_rfq_drafts") or []
    supplier_rfq_responses = result.get("supplier_rfq_responses") or []
    valid_supplier_rfq_responses = result.get(
        "valid_supplier_rfq_responses"
    ) or []
    supplier_rfq_response_validation = result.get(
        "supplier_rfq_response_validation"
    )
    supplier_quote_comparisons = result.get(
        "supplier_quote_comparisons"
    ) or []
    supplier_quote_selection_decision = result.get(
        "supplier_quote_selection_decision"
    )
    supplier_quote = result.get("supplier_quote")
    customer_quote = result.get("customer_quote")
    quote_draft = result.get("quote_draft")
    quote_approval = result.get("quote_approval")
    quote_send_safety = result.get("quote_send_safety")
    quote_case = result.get("quote_case")
    clarification_draft = result.get("clarification_draft")
    management_review_draft = result.get("management_review_draft")
    customer_memory = result.get("customer_memory")
    action_recommendation = result.get("action_recommendation")
    commodity_profile = result.get("commodity_profile") or (get_commodity_record(getattr(shipment, "commodity_category", None) or shipment.commodity) if shipment else None)

    return {
        "ingestion_status": result.get(
            "ingestion_status"
        ),
        "extraction_proposal": (
            extraction_proposal.model_dump()
            if hasattr(extraction_proposal, "model_dump")
            else extraction_proposal
        ),
        "shipment": shipment.model_dump() if shipment else None,
        "pilot_scope": (
            pilot_scope.model_dump()
            if hasattr(pilot_scope, "model_dump")
            else pilot_scope
        ),
        "missing_info": missing_info.model_dump() if missing_info else None,
        "regulatory_compliance": (
            regulatory_compliance.model_dump()
            if hasattr(regulatory_compliance, "model_dump")
            else regulatory_compliance
        ),
        "equipment_decision": equipment_decision.model_dump() if equipment_decision else None,
        "risk_assessment": risk_assessment.model_dump() if risk_assessment else None,
        "supplier_selection": supplier_selection,
        "operational_consistency": operational_consistency,
        "quote_readiness": quote_readiness.model_dump() if quote_readiness else None,
        "supplier_rfq_workflow": (
            supplier_rfq_workflow.model_dump()
            if hasattr(supplier_rfq_workflow, "model_dump")
            else supplier_rfq_workflow
        ),
        "supplier_rfq_drafts": [
            draft.model_dump() if hasattr(draft, "model_dump") else draft
            for draft in supplier_rfq_drafts
        ],
        "supplier_rfq_responses": [
            response.model_dump() if hasattr(response, "model_dump") else response
            for response in supplier_rfq_responses
        ],
        "valid_supplier_rfq_responses": [
            response.model_dump() if hasattr(response, "model_dump") else response
            for response in valid_supplier_rfq_responses
        ],
        "supplier_rfq_response_validation": (
            supplier_rfq_response_validation.model_dump()
            if hasattr(supplier_rfq_response_validation, "model_dump")
            else supplier_rfq_response_validation
        ),
        "supplier_quote_comparisons": [
            comparison.model_dump()
            if hasattr(comparison, "model_dump")
            else comparison
            for comparison in supplier_quote_comparisons
        ],
        "supplier_quote_selection_decision": (
            supplier_quote_selection_decision.model_dump()
            if hasattr(
                supplier_quote_selection_decision,
                "model_dump",
            )
            else supplier_quote_selection_decision
        ),
        "supplier_quote": supplier_quote.model_dump() if supplier_quote else None,
        "customer_quote": customer_quote.model_dump() if customer_quote else None,
        "quote_draft": quote_draft.model_dump() if quote_draft else None,
        "quote_approval": (
            quote_approval.model_dump()
            if hasattr(quote_approval, "model_dump")
            else quote_approval
        ),
        "quote_send_safety": (
            quote_send_safety.model_dump()
            if hasattr(quote_send_safety, "model_dump")
            else quote_send_safety
        ),
        "quote_case": (
            quote_case.model_dump()
            if hasattr(quote_case, "model_dump")
            else quote_case
        ),
        "clarification_draft": clarification_draft.model_dump() if clarification_draft else None,
        "management_review_draft": management_review_draft.model_dump() if management_review_draft else None,
        "customer_memory": customer_memory.model_dump() if customer_memory else None,
        "commodity_profile": commodity_profile,
        "result_type": determine_result_type(result),
        "action_recommendation": action_recommendation.model_dump() if action_recommendation else None,
    }


def determine_result_type(result: dict) -> str:
    direct_result_type = result.get("result_type")

    if direct_result_type:
        return str(direct_result_type)

    quote_readiness = result.get("quote_readiness")

    if quote_readiness:
        return quote_readiness.result_type

    return "unknown"
