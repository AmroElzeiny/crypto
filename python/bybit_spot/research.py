"""Research and calibration records, with the authority of every field (Part 2 §8).

A research record is written *after* a decision, for a human to learn from.
It is never read by sizing, gating or protection -- those read ``trades`` /
``orders`` / ``executions`` -- and that separation is only useful if a later
reader can tell, field by field, what kind of number it is holding.  So every
field of every record carries one classification from a closed set:

``authoritative``  a fact: reported by Bybit, sent to Bybit, or the policy
                   limit the decision was actually held to;
``derived``        computed deterministically, by versioned code, from
                   authoritative inputs;
``diagnostic``     a label that qualifies other fields (a source, a state, a
                   version), an assumption, or a figure computed from a
                   substitute for a fact -- trust it only together with the
                   label that explains it;
``research_only``  a comparison made for calibration.  No authority path may
                   consume it, ever.

The classification is enforced, not documented: ``classify_payload`` refuses a
payload with a field it cannot classify, so a new field cannot reach the ledger
unlabelled.
"""

from __future__ import annotations

from typing import Any, Mapping

from .cost import FEE_SOURCE_ACCOUNT, IMPACT_ORDERBOOK

RESEARCH_RECORD_SCHEMA_VERSION = "20260912_bybit_spot_research_record_v1"

AUTHORITATIVE = "authoritative"
DERIVED = "derived"
DIAGNOSTIC = "diagnostic"
RESEARCH_ONLY = "research_only"
FIELD_AUTHORITIES: tuple[str, ...] = (AUTHORITATIVE, DERIVED, DIAGNOSTIC, RESEARCH_ONLY)

STAGE_ENTRY_SIZED = "entry_sized"
STAGE_ENTRY_RESIZED = "entry_resized_after_insufficient_balance"
STAGE_TRADE_CLOSED = "trade_closed"
STAGES: tuple[str, ...] = (STAGE_ENTRY_SIZED, STAGE_ENTRY_RESIZED, STAGE_TRADE_CLOSED)


class ResearchFieldUnclassified(ValueError):
    """A payload field has no classification, or a classification is invalid."""


def classify_payload(payload: Mapping[str, Any], authority: Mapping[str, str]) -> dict[str, str]:
    """Return the classification of exactly ``payload``'s fields, or refuse.

    Refuses three ways, all of which would let a reader misjudge a field:
    a field with no classification, a classification outside the closed set,
    and a classification for a field the payload does not carry (a stale map
    that would describe a record that does not exist).
    """

    unclassified = sorted(set(payload) - set(authority))
    stale = sorted(set(authority) - set(payload))
    invalid = sorted(key for key, value in authority.items() if value not in FIELD_AUTHORITIES)
    if unclassified or stale or invalid:
        parts = []
        if unclassified:
            parts.append("unclassified=" + ",".join(unclassified))
        if stale:
            parts.append("stale=" + ",".join(stale))
        if invalid:
            parts.append("invalid=" + ",".join(invalid))
        raise ResearchFieldUnclassified("research_field_authority_invalid:" + ";".join(parts))
    return {key: authority[key] for key in payload}


# --- entry: the sizing row persisted as ``expected_cost_json`` ----------------

_SIZING_AUTHORITY: dict[str, str] = {
    "cost_model_version": DIAGNOSTIC,
    "expected_entry_price": AUTHORITATIVE,
    "expected_stop_price": AUTHORITATIVE,
    "expected_notional_quote": DERIVED,
    "expected_entry_fee_quote": DERIVED,
    "expected_exit_fee_quote": DERIVED,
    "expected_entry_slippage_quote": DERIVED,
    "expected_exit_slippage_quote": DERIVED,
    "expected_impact_quote": DERIVED,
    "expected_total_cost_quote": DERIVED,
    "expected_total_cost_pct": DERIVED,
    "expected_total_cost_bps": DERIVED,
    "expected_total_cost_r": DERIVED,
    "maker_fee_rate": AUTHORITATIVE,
    "taker_fee_rate": AUTHORITATIVE,
    # Configured estimates, not measurements.
    "expected_slippage_rate": DIAGNOSTIC,
    "exit_slippage_multiplier": DIAGNOSTIC,
    "expected_impact_rate": DERIVED,
    "fee_rate_source": DIAGNOSTIC,
    "impact_source": DIAGNOSTIC,
    "sizing_schema_version": DIAGNOSTIC,
    # What was actually sent, and what the wallet and the venue said.
    "quantity": AUTHORITATIVE,
    "sizing_mode": DERIVED,
    "requested_risk_quote": AUTHORITATIVE,
    "actual_risk_quote": DERIVED,
    "available_quote": AUTHORITATIVE,
    "qty_by_risk": DERIVED,
    "qty_by_funds": DERIVED,
    "max_qty": AUTHORITATIVE,
    "balance_shortfall": DERIVED,
    # The policy limits the decision was held to.
    "balance_fallback_pct": AUTHORITATIVE,
    "max_total_cost_r": AUTHORITATIVE,
    "per_base_cost": DERIVED,
    "per_base_loss": DERIVED,
}

#: Every figure that contains the fee rate.  When the rate is the configured
#: fallback rather than the account's own (§3), these are computed from a
#: substitute for a fact and are therefore diagnostic, not derived.
_FEE_DEPENDENT: frozenset[str] = frozenset(
    {
        "maker_fee_rate",
        "taker_fee_rate",
        "expected_entry_fee_quote",
        "expected_exit_fee_quote",
        "expected_total_cost_quote",
        "expected_total_cost_pct",
        "expected_total_cost_bps",
        "expected_total_cost_r",
        "actual_risk_quote",
        "qty_by_risk",
        "qty_by_funds",
        "per_base_cost",
        "per_base_loss",
    }
)

_IMPACT_DEPENDENT: frozenset[str] = frozenset({"expected_impact_rate", "expected_impact_quote"})


def sizing_field_authority(row: Mapping[str, Any]) -> dict[str, str]:
    """Classify an ``expected_cost_json`` row, demoting what its provenance weakens."""

    authority = {key: value for key, value in _SIZING_AUTHORITY.items() if key in row}
    for key in row:
        if key not in authority:
            # Left unclassified on purpose: classify_payload will refuse it.
            continue
        if key in _FEE_DEPENDENT and row.get("fee_rate_source") != FEE_SOURCE_ACCOUNT:
            authority[key] = DIAGNOSTIC
        if key in _IMPACT_DEPENDENT and row.get("impact_source") != IMPACT_ORDERBOOK:
            authority[key] = DIAGNOSTIC
    return authority


# --- close: realized cost and its error against the expectation --------------

_TRADE_CLOSED_AUTHORITY: dict[str, str] = {
    "cost_model_version": DIAGNOSTIC,
    "realized_entry_qty": DERIVED,
    "realized_exit_qty": DERIVED,
    "realized_residue_qty": DERIVED,
    "realized_entry_avg_price": DERIVED,
    "realized_exit_avg_price": DERIVED,
    "realized_entry_fee_quote": DERIVED,
    "realized_exit_fee_quote": DERIVED,
    "realized_entry_slippage_quote": DERIVED,
    "realized_exit_slippage_quote": DERIVED,
    "realized_total_cost_quote": DERIVED,
    "realized_total_cost_bps": DERIVED,
    "realized_total_cost_r": DERIVED,
    "realized_fee_currencies": AUTHORITATIVE,
    "realized_cost_complete": DIAGNOSTIC,
    "realized_cost_incomplete_reason": DIAGNOSTIC,
    "entry_reference_price": AUTHORITATIVE,
    "entry_reference_source": DIAGNOSTIC,
    "exit_role": AUTHORITATIVE,
    "exit_reference_price": AUTHORITATIVE,
    "exit_reference_source": DIAGNOSTIC,
    "planned_stop_price": AUTHORITATIVE,
    "planned_take_profit_price": AUTHORITATIVE,
    "entry_fill_count": DERIVED,
    "exit_fill_count": DERIVED,
    "expected_total_cost_bps": RESEARCH_ONLY,
    "expected_total_cost_r": RESEARCH_ONLY,
    "expected_scaled_total_cost_quote": RESEARCH_ONLY,
    "cost_error_quote": RESEARCH_ONLY,
    "cost_error_bps": RESEARCH_ONLY,
    "cost_error_r": RESEARCH_ONLY,
    "cost_error_ratio": RESEARCH_ONLY,
    "cost_error_classification": DIAGNOSTIC,
    "cost_error_complete": DIAGNOSTIC,
    "cost_error_incomplete_reason": DIAGNOSTIC,
}


def trade_closed_field_authority(payload: Mapping[str, Any]) -> dict[str, str]:
    """Classify a ``trade_closed`` payload (realized row plus its error)."""

    return {key: value for key, value in _TRADE_CLOSED_AUTHORITY.items() if key in payload}
