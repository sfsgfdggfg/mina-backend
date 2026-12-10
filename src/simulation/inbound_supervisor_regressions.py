"""Deterministic independent audit regression; no external AI/mail calls."""
from datetime import datetime, timezone
from types import SimpleNamespace
from copy import deepcopy
from tempfile import TemporaryDirectory
from pathlib import Path
from src.ai.inbound_supervisor import IndependentObservation, InboundShadowSupervisor, compare_observation
from src.core.pilot_store import SQLitePilotStore


def _obs(intent, evidence, mode="unknown", mode_evidence="", service="unknown", service_evidence="", commodity=None, commodity_evidence=""):
    return IndependentObservation(intent=intent, intent_evidence=evidence, transport_mode=mode,
        mode_evidence=mode_evidence, service_type=service, service_evidence=service_evidence,
        commodity=commodity, commodity_evidence=commodity_evidence)


class _Store:
    def __init__(self):
        self.state = None
        self.pressure = False
        self.events = []
    def storage_status(self):
        return {"pressure": self.pressure}
    def get(self, **kw):
        return deepcopy(self.state)
    def upsert(self, **kw):
        self.state = deepcopy(kw["payload"])
        self.events.append(kw["event_payload"])


def evaluate():
    body = "Yalova Ekvador Door to Port fiyat teklifi rica ediyoruz. 40 Feet Flatrack Gaz Türbini Paketi."
    old = {"inbound_route": "customer", "extraction_proposal": {"proposal_id": "p2", "proposed_shipment": {"transport_mode": None, "service_type": "FTL", "commodity": "Gaz Türbini Paketi"}}}
    nng = _obs("customer_request", "fiyat teklifi rica ediyoruz", "sea", "Door to Port", "FCL", "40 Feet Flatrack", "Gaz Türbini Paketi", "Gaz Türbini Paketi")
    assert compare_observation(nng, body, old) == ["service_type_discrepancy", "transport_mode_discrepancy"]
    barsan = "Ürün: elektrostatik filtre. Parsiyel navlun fiyatı rica ediyoruz."
    br = _obs("customer_request", "fiyatı rica ediyoruz", commodity="elektrostatik filtre", commodity_evidence="Ürün: elektrostatik filtre")
    assert "commodity_discrepancy" in compare_observation(br, barsan, {"extraction_proposal": {"proposal_id": "p1", "proposed_shipment": {"commodity": "Elektronik"}}})
    for intent, evidence, source in [
        ("supplier_offer", "Navlun teklifimiz aşağıdadır", "Navlun teklifimiz aşağıdadır. İthalat tarifemiz."),
        ("unrelated", "PowerPoint sununuza", "PowerPoint sununuza daha az çabayla başlayın."),
        ("supplier_offer", "gemi programlarımız", "41. hafta ihracat gemi programlarımız aşağıdadır."),
    ]:
        assert compare_observation(_obs(intent, evidence), source, old) == ["possible_false_positive_intake"]
    missed = "Gebze İspanya 1 FTL için imkan ve navlun bilgisi rica ederiz."
    request = _obs("customer_request", "imkan ve navlun bilgisi rica ederiz")
    assert compare_observation(request, missed, {"inbound_route": "manual_review"}) == ["possible_missed_customer_request"]
    assert compare_observation(_obs("customer_request", "invented evidence"), missed, {}) == ["intent_uncertain_or_unsupported"]
    assert "attachment_scope_limited" in compare_observation(request, missed, {}, has_attachments=True)
    calls = []
    store = _Store()
    def analyze(source):
        assert "proposed_shipment" not in source
        assert store.state["days"]["2026-12-02"]["ai_calls"] == len(calls) + 1
        calls.append(source)
        return request
    now = lambda: datetime(2026, 12, 2, tzinfo=timezone.utc)
    supervisor = InboundShadowSupervisor(store, analyze=analyze, now=now)
    def mail(i):
        return SimpleNamespace(external_message_id=str(i), mailbox_id="test.invalid", subject="FTL", body_text=missed, has_attachments=False)
    assert supervisor.review(mail(0), {}) == "finding"
    assert supervisor.review(mail(0), {}) == "already_reviewed"
    for i in range(1, 10):
        assert supervisor.review(mail(i), {}) == "finding"
    assert supervisor.review(mail(10), {}) == "skipped_budget"
    assert len(calls) == 10
    assert missed not in str(store.state)
    assert all(set(e) == {"day", "status", "flag_count"} for e in store.events)
    store.pressure = True
    assert supervisor.review(mail(11), {}) == "skipped_storage_pressure"
    assert len(calls) == 10
    store.pressure = False
    def failing(source):
        raise RuntimeError("simulated failure")
    restarted = InboundShadowSupervisor(store, analyze=failing, now=now)
    assert restarted.review(mail(12), {}) == "supervisor_unavailable"
    assert store.state["days"]["2026-12-02"]["ai_calls"] == 11
    assert restarted.review(mail(12), {}) == "skipped_circuit_open"
    assert restarted.review(mail(13), {}) == "skipped_circuit_open"
    n = len(store.events)
    assert restarted.review(mail(13), {}) == "skipped_circuit_open"
    assert len(store.events) == n
    assert len(store.state["findings"]) == 10
    assert store.state["breaker"]["reason"] == "supervisor_runtime_failure"
    assert restarted.report()["diagnosis"]["recommendations"]
    class QuotaError(Exception):
        code = "credit_balance_exhausted"
        status_code = 429
    def no_credit(source):
        raise QuotaError("secret details must never be persisted")
    fresh = _Store()
    q = InboundShadowSupervisor(fresh, analyze=no_credit, now=now)
    assert q.review(mail(1), {}) == "supervisor_unavailable"
    q = InboundShadowSupervisor(fresh, analyze=no_credit, now=now)
    assert q.review(mail(2), {}) == "skipped_circuit_open"
    assert fresh.state["days"]["2026-12-02"]["ai_calls"] == 1
    assert fresh.state["breaker"]["reason"] == "api_quota_exhausted"
    assert "secret details" not in str(fresh.state)
    recovered = InboundShadowSupervisor(fresh, analyze=lambda _: request,
        now=lambda: datetime(2026, 12, 2, 7, tzinfo=timezone.utc))
    assert recovered.review(mail(1), {}) == "finding"
    assert not fresh.state["breaker"]
    assert fresh.state["days"]["2026-12-02"]["ai_calls"] == 2
    store.state["breaker"] = {}
    store.state["days"]["2026-12-02"]["ai_calls"] = 100
    assert restarted.review(mail(14), {}) == "skipped_budget"
    with TemporaryDirectory() as tmp:
        db = SQLitePilotStore(Path(tmp) / "audit.sqlite3", technical_event_limit=3)
        db.storage_status = lambda: {"pressure": False}
        sup = InboundShadowSupervisor(db, analyze=lambda _: request, now=now)
        for i in range(4):
            assert sup.review(mail(i), {}) == "finding"
        assert len(db.list_events(entity_type="inbound_supervisor_state")) == 3
        assert sup.report()["days"]["2026-12-02"]["ai_calls"] == 4
    print("PASS: independent source, 5 historical patterns, missed RFQ, evidence, attachment scope, dedup, durable call budget, failure, compact bounded audit, storage guard")


if __name__ == "__main__":
    evaluate()
