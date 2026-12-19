from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from edmn_trader.adapters.kalshi import (
    KalshiDemoConnectorConfig,
    KalshiDemoConnectorError,
    preview_or_submit_kalshi_demo,
    reconcile_kalshi_demo_events,
)
from edmn_trader.arb.approval import create_pending_approval, verify_manual_approval
from edmn_trader.arb.long_term_validation import build_rolling_validation_report
from edmn_trader.arb.paper_engine import hash_record
from edmn_trader.arb.paper_ledger import replay_paper_ledger
from edmn_trader.arb.risk import ComplementRiskInput, evaluate_complement_risk
from edmn_trader.arb.scanner import scan_fixture_file, write_jsonl_report
from edmn_trader.data.jsonl import read_jsonl_records
from edmn_trader.scripts import paper_complement_engine, simulate_taker_fill

FIXTURE = Path(__file__).parent / "synthetic_fixtures" / "complement_pipeline_chain.json"
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def test_one_synthetic_market_flows_from_scanner_to_rolling_validation(tmp_path: Path) -> None:
    candidates_path = tmp_path / "candidates.jsonl"
    simulations_path = tmp_path / "simulations.jsonl"
    proposals_path = tmp_path / "proposals.jsonl"
    audit_path = tmp_path / "audit.jsonl"

    write_jsonl_report(candidates_path, scan_fixture_file(FIXTURE))
    [candidate] = list(read_jsonl_records(candidates_path))
    assert candidate["decision"] == "paper_candidate"

    simulate_taker_fill.run(
        input_path=FIXTURE,
        jsonl_output_path=simulations_path,
        markdown_output_path=tmp_path / "simulations.md",
    )
    [simulation] = list(read_jsonl_records(simulations_path))
    assert simulation["completed_pair_size"] == "1"

    paper_complement_engine.run(
        candidates_path=candidates_path,
        simulations_path=simulations_path,
        jsonl_output_path=proposals_path,
        markdown_output_path=tmp_path / "proposals.md",
    )
    [proposal] = list(read_jsonl_records(proposals_path))
    proposal_id = proposal["proposal_id"]
    candidate_hash = proposal["candidate_hash"]
    assert candidate_hash == hash_record(candidate)
    assert proposal["simulation_hash"] == hash_record(simulation)
    assert proposal["risk_preview"]["reasons"] == ["manual_approval_required"]
    assert [(leg["side"], leg["limit_price"], leg["quantity"]) for leg in proposal["legs"]] == [
        ("yes", simulation["yes_fill_price"], "1"),
        ("no", simulation["no_fill_price"], "1"),
    ]

    ledger = replay_paper_ledger(
        [proposal, *(_paper_fill(proposal, leg) for leg in proposal["legs"])]
    ).to_record()
    assert ledger["reconciliation_mismatch_count"] == 0
    assert ledger["source_hashes"] == [
        {
            "proposal_id": proposal_id,
            "candidate_hash": candidate_hash,
            "simulation_hash": proposal["simulation_hash"],
        }
    ]

    risk = evaluate_complement_risk(
        ComplementRiskInput(
            proposal_id=proposal_id,
            candidate_hash=candidate_hash,
            fee_status=candidate["fee_status"],
            net_edge_per_contract=Decimal(candidate["net_edge_per_contract"]),
            minimum_net_edge_per_contract=Decimal("0.0100"),
            projected_exposure=sum(
                Decimal(leg["limit_price"]) * Decimal(leg["quantity"])
                for leg in proposal["legs"]
            ),
            max_exposure=Decimal("1"),
            open_order_count=0,
            max_open_orders=2,
            daily_loss=Decimal("0"),
            max_daily_loss=Decimal("1"),
            data_quality_flags=tuple(candidate["data_quality_flags"]),
            reconciliation_mismatch_count=ledger["reconciliation_mismatch_count"],
            candidate_decision=candidate["decision"],
        )
    ).to_record()
    assert risk["decision"] == "manual_review_required"
    assert (risk["proposal_id"], risk["candidate_hash"]) == (proposal_id, candidate_hash)

    pending = create_pending_approval(
        risk,
        requested_at=NOW,
        expires_at=NOW + timedelta(minutes=5),
    )
    approval = verify_manual_approval(
        pending,
        {
            "approval_id": pending.approval_id,
            "proposal_id": proposal_id,
            "candidate_hash": candidate_hash,
            "approved": True,
        },
        now=NOW,
    )
    assert approval.approved is True
    assert (approval.proposal_id, approval.candidate_hash) == (proposal_id, candidate_hash)

    gate_records = {
        "proposal_record": proposal,
        "risk_decision_record": risk,
        "pending_approval_record": pending.to_record(),
        "approval_decision_record": approval.to_record(),
        "paper_ledger_state_record": ledger,
    }
    preview = preview_or_submit_kalshi_demo(
        **gate_records,
        config=KalshiDemoConnectorConfig(),
        audit_log_path=audit_path,
        now=NOW,
    )
    assert preview.status == "preview"
    [preview_audit] = list(read_jsonl_records(audit_path))
    preview_state = reconcile_kalshi_demo_events(preview_audit, []).to_record()
    assert preview_state["submit_eligible"] is True

    posted: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append(request)
        return httpx.Response(201, json={"status": "accepted"})

    submitted = preview_or_submit_kalshi_demo(
        **gate_records,
        config=KalshiDemoConnectorConfig(submit_opt_in=True),
        audit_log_path=audit_path,
        demo_reconciliation_state_record=preview_state,
        now=NOW,
        credential_loader=_mock_headers,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert submitted.status == "submitted"
    assert len(posted) == 2

    submit_audit = list(read_jsonl_records(audit_path))[-1]
    assert (submit_audit["proposal_id"], submit_audit["candidate_hash"]) == (
        proposal_id,
        candidate_hash,
    )
    events = [
        event
        for preview_record in submit_audit["request_previews"]
        for event in _filled_order_events(submit_audit, preview_record["body"], proposal)
    ]
    filled_state = reconcile_kalshi_demo_events(submit_audit, events).to_record()
    assert filled_state["submit_eligible"] is True
    assert filled_state["full_fill_count"] == 2
    assert (
        filled_state["proposal_id"],
        filled_state["candidate_hash"],
        filled_state["approval_id"],
    ) == (proposal_id, candidate_hash, pending.approval_id)

    with pytest.raises(KalshiDemoConnectorError, match="already used"):
        preview_or_submit_kalshi_demo(
            **gate_records,
            config=KalshiDemoConnectorConfig(submit_opt_in=True),
            audit_log_path=audit_path,
            demo_reconciliation_state_record=filled_state,
            now=NOW,
            credential_loader=_mock_headers,
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
    assert len(posted) == 2

    pipeline_records = [
        candidate,
        simulation,
        proposal,
        ledger,
        risk,
        pending.to_record(),
        approval.to_record(),
        *read_jsonl_records(audit_path),
        preview_state,
        filled_state,
    ]
    report = build_rolling_validation_report(
        pipeline_records,
        as_of_date=NOW.date().isoformat(),
        input_source="synthetic pipeline chain",
    )
    assert report.validation_completed is False
    assert report.artifact_counts["kalshi_demo_reconciliation_state"] == 2
    assert report.artifact_counts["kalshi_demo_submission_preview"] == 2
    assert all(window.reconciliation_mismatch_count == 0 for window in report.windows)
    assert all(window.failed_leg_incident_count == 0 for window in report.windows)


def _paper_fill(proposal: dict[str, object], leg: dict[str, str]) -> dict[str, object]:
    return {
        "record_type": "paper_fill",
        "research_use": "paper_research_record_only",
        "executable_order_intent": False,
        "proposal_id": proposal["proposal_id"],
        "candidate_hash": proposal["candidate_hash"],
        "simulation_hash": proposal["simulation_hash"],
        "side": leg["side"],
        "price": leg["limit_price"],
        "quantity": leg["quantity"],
        "fee": "0",
    }


def _filled_order_events(
    audit: dict[str, object],
    body: dict[str, object],
    proposal: dict[str, object],
) -> list[dict[str, object]]:
    [leg] = [leg for leg in proposal["legs"] if leg["side"] == body["side"]]
    base = {
        "record_type": "kalshi_demo_event",
        "research_use": "demo_paper_research_reconciliation_only",
        "executable_order_intent": False,
        "proposal_id": audit["proposal_id"],
        "candidate_hash": audit["candidate_hash"],
        "approval_id": audit["approval_id"],
        "client_order_id": body["client_order_id"],
        "side": body["side"],
        "occurred_at": NOW.isoformat(),
    }
    return [
        {**base, "event_id": f"{body['client_order_id']}-accepted", "event_type": "accepted"},
        {
            **base,
            "event_id": f"{body['client_order_id']}-filled",
            "event_type": "full_fill",
            "quantity": leg["quantity"],
            "price": leg["limit_price"],
        },
    ]


def _mock_headers() -> dict[str, str]:
    return {
        "KALSHI-ACCESS-KEY": "mock-access-value",
        "KALSHI-ACCESS-SIGNATURE": "mock-signature-value",
        "KALSHI-ACCESS-TIMESTAMP": "mock-timestamp-value",
    }
