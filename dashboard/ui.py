"""Read-only dashboard for the immutable USDC/WETH Uniswap V3 LP."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

import streamlit as st
from almanak.framework.dashboard.templates import (
    LPDashboardConfig,
    prepare_lp_session_state,
    render_lp_dashboard,
)

POOL = "0x88e6a0c2ddd26feeb64f039a2c41296fcb3f5640"
USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
FEE_TIER = 500
ATTESTATION_FINGERPRINTS = {
    "pool": "d5c04b688fe6cd07810d4beb5c45d179ffcb22e8b3ac3e75e7ac8eaef6e030bb",
    "tokens": "9aee92cf530c9114926a73962b57de67b2d0bc19019076e40a412a8c550901aa",
    "yield_source": "24ba4054853373bf7211d474c9f93c7b6f04abffafd17e0e4df31ae5c4bdb867",
}


def _decimal(value: Any) -> Decimal | None:
    try:
        return Decimal(str(value)) if value is not None else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def _binding_reasons(strategy_config: dict[str, Any]) -> list[str]:
    """Return every immutable-binding mismatch without changing configuration."""
    tokens = strategy_config.get("tokens", {})
    base = tokens.get("base", {}) if isinstance(tokens, dict) else {}
    quote = tokens.get("quote", {}) if isinstance(tokens, dict) else {}
    required = (
        (strategy_config.get("chain") == "ethereum", "chain is not Ethereum"),
        (strategy_config.get("chain_id") == 1, "chain ID is not 1"),
        (strategy_config.get("protocol") == "uniswap_v3", "protocol is not Uniswap V3"),
        (str(strategy_config.get("pool", "")).lower() == POOL, "pool address differs from the approved pool"),
        (strategy_config.get("fee_tier") == FEE_TIER, "fee tier is not 500 (0.05%)"),
        (base.get("symbol") == "USDC", "base token symbol is not USDC"),
        (str(base.get("address", "")).lower() == USDC, "USDC address differs from the approved binding"),
        (quote.get("symbol") == "WETH", "quote token symbol is not WETH"),
        (str(quote.get("address", "")).lower() == WETH, "WETH address differs from the approved binding"),
    )
    reasons = [reason for matches, reason in required if not matches]
    attestations = strategy_config.get("attestations", {})
    for component, fingerprint in ATTESTATION_FINGERPRINTS.items():
        record = attestations.get(component, {}) if isinstance(attestations, dict) else {}
        if record.get("status") != "VERIFIED" or record.get("fingerprint") != fingerprint:
            reasons.append(f"{component} attestation is not the approved verified record")
    return reasons


def _render_immutable_status(strategy_config: dict[str, Any], session_state: dict[str, Any]) -> None:
    st.subheader("Immutable Binding")
    reasons = _binding_reasons(strategy_config)
    if reasons:
        st.error("Binding unverified: " + "; ".join(reasons))
    else:
        st.success("Binding verified: this dashboard is fixed to the approved USDC/WETH LP.")

    binding_columns = st.columns(2)
    binding_columns[0].metric("Pool", POOL)
    binding_columns[1].metric("Protocol / fee", "Uniswap V3 / 500 (0.05%)")
    st.caption(f"USDC: `{USDC}`")
    st.caption(f"WETH: `{WETH}`")

    st.subheader("Position and Risk State")
    entry = _decimal(session_state.get("entry_weth_usd"))
    range_lower = _decimal(session_state.get("range_lower"))
    range_upper = _decimal(session_state.get("range_upper"))
    stop_loss = _decimal(strategy_config.get("stop_loss_pct"))
    position_columns = st.columns(3)
    position_columns[0].metric("Position ID", str(session_state.get("position_id") or "No active position"))
    position_columns[1].metric("Entry WETH/USD", f"${entry:,.2f}" if entry is not None else "Not entered")
    position_columns[2].metric(
        "Range (WETH per USDC)",
        f"{range_lower} — {range_upper}" if range_lower is not None and range_upper is not None else "No active range",
    )
    risk_columns = st.columns(2)
    risk_columns[0].metric("Stop-loss", f"{stop_loss * Decimal('100')}%" if stop_loss is not None else "Unavailable")
    halted = bool(session_state.get("halted_after_exit", False))
    risk_columns[1].metric("Halted after exit", "Yes" if halted else "No")
    if halted:
        st.warning("Close-only halt is active; no new position is opened.")

    st.subheader("Close-only Outputs")
    st.info("A close returns only USDC and WETH.")


def _fixed_lp_config() -> LPDashboardConfig:
    return LPDashboardConfig(
        protocol="uniswap_v3",
        token0="USDC",
        token1="WETH",
        fee_tier="0.05%",
        chain="ethereum",
        pool_address=POOL,
        token0_address=USDC,
        token1_address=WETH,
    )


def render_custom_dashboard(
    deployment_id: str,
    strategy_config: dict[str, Any],
    api_client: Any,
    session_state: dict[str, Any],
) -> None:
    """Render immutable binding and live LP state without execution controls."""
    state = dict(session_state or {})
    st.title("Immutable USDC/WETH Uniswap V3 LP")
    _render_immutable_status(strategy_config, state)

    config = _fixed_lp_config()
    try:
        live_state = prepare_lp_session_state(
            api_client,
            session_state=state,
            config=config,
            deployment_id=deployment_id,
        )
    except Exception as exc:
        st.warning(f"Live position refresh unavailable: {exc}")
        live_state = state

    template_strategy_config = dict(strategy_config)
    template_strategy_config.update(
        {
            "chain": "ethereum",
            "chain_id": 1,
            "protocol": "uniswap_v3",
            "pool": POOL,
            "fee_tier": FEE_TIER,
            "token0": "USDC",
            "token1": "WETH",
        }
    )
    try:
        render_lp_dashboard(deployment_id, template_strategy_config, live_state, config, api_client=api_client)
    except Exception as exc:
        st.warning(f"LP detail view unavailable: {exc}")
