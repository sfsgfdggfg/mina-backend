from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from src.ai.email_parser import (
    EmailParserUnavailableError,
)
from src.ai.supplier_response_parser import (
    SupplierResponseParserUnavailableError,
)
from src.core.extraction_confirmation_repository import (
    ExtractionProposalRepository,
)
from src.core.attachment_safe_interpretation import (
    interpret_extracted_attachment_mail,
)
from src.core.operational_data import (
    OperationalDataSources,
)
from src.core.inbound_auto_poll import (
    initialize_baseline,
    mark_message_seen,
    reset_for_mailbox,
    unseen_messages,
)
from src.integrations.microsoft_auth import (
    MicrosoftAuthConfig,
    acquire_silent_access_token,
)
from src.integrations.outlook_graph import (
    GRAPH_PROVIDER_NAME,
    OutlookGraphMessageRejection,
    OutlookGraphReadClient,
)
from src.workflow.mail_ingestion import (
    InboundMailIdempotencyConflictError,
)
from src.workflow.inbound_sender_review import capture_inbound_sender_review
from src.workflow.outlook_inbound_router import (
    process_controlled_outlook_inbound_mail,
)


def _safe_result_summary(
    mail,
    result: dict,
) -> dict:
    proposal = result.get(
        "extraction_proposal"
    )

    proposal_id = result.get("proposal_id")

    if proposal is not None:
        proposal_id = getattr(
            proposal,
            "proposal_id",
            None,
        )

        if (
            proposal_id is None
            and isinstance(proposal, dict)
        ):
            proposal_id = proposal.get(
                "proposal_id"
            )

    summary = {
        "external_message_id": (
            mail.external_message_id
        ),
        "received_at": (
            mail.received_at.isoformat()
            if mail.received_at is not None
            else None
        ),
        "result_type": str(
            result.get("result_type")
            or "unknown"
        ),
        "ingestion_status": result.get(
            "ingestion_status"
        ),
        "reason_code": result.get(
            "reason_code"
        ),
        "inbound_route": result.get(
            "inbound_route"
        ),
        "rfq_id": result.get(
            "rfq_id"
        ),
        "correlation_method": result.get(
            "correlation_method"
        ),
        "proposal_id": proposal_id,
        "notification_id": result.get("notification_id"),
        "job_id": result.get("job_id"),
        "mina_code": result.get("mina_code"),
        "supplier_id": result.get("supplier_id"),
        "supplier_name": result.get("supplier_name"),
        "counterparty_type": result.get("counterparty_type"),
        "counterparty_name": result.get("counterparty_name"),
        "evidence_origin": result.get("evidence_origin"),
        "changed_fields": result.get("changed_fields"),
        "quote_case_id": result.get("quote_case_id"),
        "inbound_sender_review_id": result.get("inbound_sender_review_id"),
        "inbound_sender_review_status": result.get("inbound_sender_review_status"),
        "transport_mode": result.get("transport_mode"),
        "operational_event_types": result.get("operational_event_types"),
        "operational_reference_tokens": result.get("operational_reference_tokens"),
        "attachment_intake_status": result.get(
            "attachment_intake_status"
        ),
        "attachment_intake_reason_code": result.get(
            "attachment_intake_reason_code"
        ),
        "attachment_count": result.get(
            "attachment_count"
        ),
        "attachment_total_size_bytes": result.get(
            "attachment_total_size_bytes"
        ),
        "attachment_retrieval_status": result.get(
            "attachment_retrieval_status"
        ),
        "attachment_retrieval_reason_code": result.get(
            "attachment_retrieval_reason_code"
        ),
        "attachment_content_download_performed": result.get(
            "attachment_content_download_performed"
        ),
        "attachment_verified_count": result.get(
            "attachment_verified_count"
        ),
        "attachment_extraction_status": result.get(
            "attachment_extraction_status"
        ),
        "attachment_extraction_reason_code": result.get(
            "attachment_extraction_reason_code"
        ),
        "attachment_extracted_count": result.get(
            "attachment_extracted_count"
        ),
        "attachment_extracted_character_count": result.get(
            "attachment_extracted_character_count"
        ),
        "attachment_extracted_table_count": result.get(
            "attachment_extracted_table_count"
        ),
        "attachment_interpretation_status": result.get(
            "attachment_interpretation_status"
        ),
        "attachment_interpretation_reason_code": result.get(
            "attachment_interpretation_reason_code"
        ),
        "attachment_interpretation_parser_called": result.get(
            "attachment_interpretation_parser_called"
        ),
        "attachment_interpretation_privacy_transform_version": result.get(
            "attachment_interpretation_privacy_transform_version"
        ),
        "attachment_interpretation_source_profiles": result.get(
            "attachment_interpretation_source_profiles"
        ),
        "attachment_review_id": result.get("attachment_review_id"),
        "attachment_review_status": result.get("attachment_review_status"),
    }

    return {
        key: value
        for key, value in summary.items()
        if value is not None
    }


def _safe_rejection_summary(
    rejection: OutlookGraphMessageRejection,
) -> dict:
    return {
        "external_message_id": (
            rejection.external_message_id
        ),
        "received_at": rejection.received_at,
        "result_type": "inbound_message_rejected",
        "ingestion_status": "blocked",
        "reason_code": rejection.reason_code,
        "inbound_route": "manual_review",
    }


def pull_controlled_outlook_inbox(
    *,
    config: MicrosoftAuthConfig,
    limit: int,
    shipment_parser,
    proposal_repository: (
        ExtractionProposalRepository
    ),
    operational_data_sources: (
        OperationalDataSources | None
    ),
    master_data_repository: MasterDataRepository | None = None,
    supplier_parser=None,
    supplier_repository=None,
    attachment_review_repository=None,
    supplier_operational_repository=None,
    mina_job_repository=None,
    quote_case_repository=None,
    approval_repository=None,
    agency_copy_receipt_repository=None,
    inbound_sender_review_repository=None,
    agency_addresses=(),
    auto_poll_state_repository=None,
    interpret_attachments: bool = False,
    inbound_supervisor=None,
    token_provider: Callable[
        [MicrosoftAuthConfig],
        str,
    ] = acquire_silent_access_token,
    graph_client_factory: Callable[
        ..., Any
    ] = OutlookGraphReadClient,
    inbound_processor: Callable[
        ..., dict
    ] = process_controlled_outlook_inbound_mail,
) -> dict:
    access_token = token_provider(
        config
    )

    graph_client = graph_client_factory(
        access_token=access_token,
        mailbox_id=config.mailbox_id,
    )

    mails = graph_client.list_inbox_messages(
        limit=limit
    )
    rejections = list(
        getattr(
            graph_client,
            "last_message_rejections",
            (),
        )
    )

    auto_poll_state = None
    auto_poll_baseline_initialized = False
    mails_to_process = list(mails)
    if auto_poll_state_repository is not None:
        now = datetime.now(timezone.utc)
        auto_poll_state = reset_for_mailbox(
            state=auto_poll_state_repository.get(),
            provider=GRAPH_PROVIDER_NAME,
            mailbox_id=config.mailbox_id.strip().casefold(),
        )
        if auto_poll_state.initialized_at is None:
            auto_poll_state = initialize_baseline(
                state=auto_poll_state,
                messages=mails,
                initialized_at=now,
            )
            auto_poll_state_repository.save(auto_poll_state)
            mails_to_process = []
            auto_poll_baseline_initialized = True
        else:
            mails_to_process = unseen_messages(
                state=auto_poll_state,
                messages=mails,
            )

    summaries: list[dict] = [
        _safe_rejection_summary(rejection)
        for rejection in rejections
    ]
    parser_unavailable = False
    supervisor_inputs = []

    for mail in mails_to_process:
        try:
            result = inbound_processor(
                mail=mail,
                shipment_parser=shipment_parser,
                proposal_repository=(
                    proposal_repository
                ),
                operational_data_sources=(
                    operational_data_sources
                ),
                master_data_repository=master_data_repository,
                supplier_parser=(
                    supplier_parser
                ),
                supplier_repository=(
                    supplier_repository
                ),
                attachment_retriever=(
                    getattr(
                        graph_client,
                        "retrieve_and_extract_allowlisted_attachments",
                        None,
                    )
                    or getattr(
                        graph_client,
                        "retrieve_allowlisted_attachments",
                        None,
                    )
                ),
                attachment_interpreter=(
                    interpret_extracted_attachment_mail
                    if interpret_attachments
                    else None
                ),
                attachment_review_repository=(
                    attachment_review_repository
                    if interpret_attachments
                    else None
                ),
                supplier_operational_repository=supplier_operational_repository,
                mina_job_repository=mina_job_repository,
                quote_case_repository=quote_case_repository,
                approval_repository=approval_repository,
                agency_copy_receipt_repository=agency_copy_receipt_repository,
                agency_addresses=agency_addresses,
            )

        except (
            InboundMailIdempotencyConflictError
        ):
            result = {
                "result_type": (
                    "inbound_mail_rejected"
                ),
                "ingestion_status": "blocked",
                "reason_code": (
                    "inbound_message_id_conflict"
                ),
                "extraction_proposal": None,
            }

        except EmailParserUnavailableError:
            result = {
                "result_type": (
                    "email_parser_unavailable"
                ),
                "ingestion_status": "blocked",
                "reason_code": (
                    "email_parser_unavailable"
                ),
                "extraction_proposal": None,
            }
            parser_unavailable = True

        except SupplierResponseParserUnavailableError:
            result = {
                "result_type": (
                    "supplier_response_parser_unavailable"
                ),
                "ingestion_status": "blocked",
                "reason_code": (
                    "supplier_response_parser_unavailable"
                ),
                "inbound_route": "supplier",
                "extraction_proposal": None,
            }
            parser_unavailable = True

        review = capture_inbound_sender_review(
            mail=mail,
            result=result,
            repository=inbound_sender_review_repository,
        )
        if review is not None:
            result["inbound_sender_review_id"] = review.review_id
            result["inbound_sender_review_status"] = review.status

        summaries.append(
            _safe_result_summary(
                mail,
                result,
            )
        )

        if auto_poll_state_repository is not None and not parser_unavailable:
            auto_poll_state = mark_message_seen(
                state=auto_poll_state,
                mail=mail,
                completed_at=datetime.now(timezone.utc),
            )
            auto_poll_state_repository.save(auto_poll_state)

        if inbound_supervisor is not None:
            supervisor_inputs.append((mail, result))

        if parser_unavailable:
            break

    # Intake transactions and cursors complete before shadow review.
    supervisor_status_counts = {}
    if inbound_supervisor is not None:
        if rejections:
            supervisor_status_counts["unreviewable_provider_rejection"] = len(rejections)
        for audit_mail, audit_result in supervisor_inputs:
            try:
                status = inbound_supervisor.review(audit_mail, audit_result)
            except Exception:
                status = "supervisor_storage_or_runtime_failure"
            supervisor_status_counts[status] = supervisor_status_counts.get(status, 0) + 1

    proposal_count = sum(
        1
        for item in summaries
        if item.get("proposal_id")
    )

    supplier_response_count = sum(
        1
        for item in summaries
        if (
            item.get("inbound_route")
            == "supplier"
            and item.get(
                "ingestion_status"
            )
            == "response_attached"
        )
    )

    manual_review_count = sum(
        1
        for item in summaries
        if (
            item.get("inbound_route") == "manual_review"
            or item.get("result_type")
            == "inbound_mail_manual_review_required"
            or item.get("ingestion_status") == "review_required"
        )
    )
    supplier_operational_count = sum(
        1
        for item in summaries
        if item.get("result_type") == "supplier_operational_notification"
    )
    attachment_review_count = sum(
        1 for item in summaries if item.get("attachment_review_id")
    )

    return {
        "provider": GRAPH_PROVIDER_NAME,
        "mailbox_id": config.mailbox_id,
        "requested_limit": limit,
        "fetched_message_count": (
            len(mails) + len(rejections)
        ),
        "handled_message_count": (
            len(summaries)
        ),
        "auto_poll_baseline_initialized": auto_poll_baseline_initialized,
        "auto_poll_new_message_count": len(mails_to_process),
        "proposal_count": proposal_count,
        "supplier_response_count": (
            supplier_response_count
        ),
        "manual_review_count": (
            manual_review_count
        ),
        "supplier_operational_count": supplier_operational_count,
        "attachment_review_count": attachment_review_count,
        "pull_status": (
            "partial_parser_unavailable"
            if parser_unavailable
            else "complete"
        ),
        "mailbox_write_performed": False,
        "automated_send_performed": False,
        "attachment_interpretation_requested": interpret_attachments,
        "results": summaries,
        **({"supervisor_status_counts": supervisor_status_counts} if inbound_supervisor is not None else {}),
    }
