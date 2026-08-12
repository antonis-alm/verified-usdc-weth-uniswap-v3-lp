"""Strict-binding USDC/WETH Uniswap V3 liquidity strategy."""

import logging
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from almanak.framework.intents import AnyIntent, Intent
from almanak.framework.market import MarketSnapshot
from almanak.framework.market.errors import BalanceUnavailableError, PriceUnavailableError, StaleDataError
from almanak.framework.strategies import DecideResult, IntentStrategy, almanak_strategy
from almanak.framework.teardown import (
    PositionInfo,
    PositionType,
    TeardownAssetPolicy,
    TeardownPositionSummary,
    TeardownProfile,
)

logger = logging.getLogger(__name__)

POOL = "0x88e6a0c2ddd26feeb64f039a2c41296fcb3f5640"
USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
POOL_FEE_TIER = 500
ATTESTATION_FINGERPRINTS = {
    "pool": "d5c04b688fe6cd07810d4beb5c45d179ffcb22e8b3ac3e75e7ac8eaef6e030bb",
    "tokens": "9aee92cf530c9114926a73962b57de67b2d0bc19019076e40a412a8c550901aa",
    "yield_source": "24ba4054853373bf7211d474c9f93c7b6f04abffafd17e0e4df31ae5c4bdb867",
}


@almanak_strategy(
    name="verified_usdc_weth_uniswap_v3_lp",
    description="Immutable exact-pool USDC/WETH Uniswap V3 LP with close-only exits",
    version="1.0.0",
    author="Almanak",
    tags=["uniswap_v3", "lp", "strict_binding"],
    supported_chains=["ethereum"],
    supported_protocols=["uniswap_v3"],
    intent_types=["LP_OPEN", "LP_CLOSE", "HOLD"],
    default_chain="ethereum",
    quote_asset="USD",
)
class VerifiedUsdcWethUniswapV3LpStrategy(IntentStrategy):
    """Provide two-sided liquidity only to the approved exact pool address."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._config_error = self._validate_immutable_config()
        self.portfolio_pct = self._decimal_config("portfolio_pct")
        self.max_exposure_pct = self._decimal_config("max_exposure_pct")
        self.stop_loss_pct = self._decimal_config("stop_loss_pct")
        self.max_slippage = self._decimal_config("max_slippage_bps") / Decimal("10000")
        self.force_action = str(self._get_config("force_action", "")).lower()

        self._position_id: str | None = None
        self._entry_weth_usd: Decimal | None = None
        self._range_lower: Decimal | None = None
        self._range_upper: Decimal | None = None
        self._opened_at: datetime | None = None
        self._halted_after_exit = False
        self._pending_risk_exit = False
        self._pending_open: dict[str, Any] | None = None

    def _get_config(self, key: str, default: Any = None) -> Any:
        return self.config.get(key, default) if isinstance(self.config, dict) else getattr(self.config, key, default)

    def _decimal_config(self, key: str) -> Decimal:
        try:
            return Decimal(str(self._get_config(key)))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError(f"{key} must be a decimal") from exc

    def _validate_immutable_config(self) -> str | None:
        tokens = self._get_config("tokens", {})
        base = tokens.get("base", {}) if isinstance(tokens, dict) else {}
        quote = tokens.get("quote", {}) if isinstance(tokens, dict) else {}
        expected = (
            (self._get_config("chain"), "ethereum", "chain"),
            (self._get_config("chain_id"), 1, "chain_id"),
            (self._get_config("protocol"), "uniswap_v3", "protocol"),
            (str(self._get_config("pool", "")).lower(), POOL, "pool"),
            (self._get_config("fee_tier"), POOL_FEE_TIER, "fee_tier"),
            (base.get("symbol"), "USDC", "base symbol"),
            (str(base.get("address", "")).lower(), USDC, "base address"),
            (quote.get("symbol"), "WETH", "quote symbol"),
            (str(quote.get("address", "")).lower(), WETH, "quote address"),
        )
        for actual, required, label in expected:
            if actual != required:
                return f"IMMUTABLE_BINDING_UNVERIFIED: {label} does not match approved binding"
        attestations = self._get_config("attestations", {})
        for component, fingerprint in ATTESTATION_FINGERPRINTS.items():
            record = attestations.get(component, {}) if isinstance(attestations, dict) else {}
            if record.get("status") != "VERIFIED" or record.get("fingerprint") != fingerprint:
                return f"IMMUTABLE_BINDING_UNVERIFIED: {component} attestation does not match approved binding"
        return None

    def _healthy_parameters(self) -> str | None:
        if not Decimal("0") < self.portfolio_pct <= Decimal("1"):
            return "portfolio_pct must be in (0, 1]"
        if not Decimal("0") < self.max_exposure_pct <= Decimal("1"):
            return "max_exposure_pct must be in (0, 1]"
        if not Decimal("0") < self.stop_loss_pct < Decimal("1"):
            return "stop_loss_pct must be in (0, 1)"
        if not Decimal("0") < self.max_slippage < self.stop_loss_pct:
            return "max_slippage must be positive and narrower than stop_loss_pct"
        return None

    def decide(self, market: MarketSnapshot) -> DecideResult:
        if self._config_error:
            logger.error(self._config_error)
            return Intent.hold(reason=self._config_error)
        parameter_error = self._healthy_parameters()
        if parameter_error:
            return Intent.hold(reason=f"IMMUTABLE_BINDING_UNVERIFIED: {parameter_error}")
        if self.force_action:
            return self._forced_intent(market)
        if self._position_id is not None:
            return self._monitor_position(market)
        if self._halted_after_exit:
            return Intent.hold(reason="Position exited; immutable strategy halted pending manual review")
        return self._open_intent(market)

    def _forced_intent(self, market: MarketSnapshot) -> Intent:
        if self.force_action == "open":
            if self._position_id is not None:
                return Intent.hold(reason="Force open ignored: exact LP already tracked")
            return self._open_intent(market)
        if self.force_action == "close":
            if self._position_id is None:
                return Intent.hold(reason="Force close requested but no exact LP is tracked")
            return self._close_intent(risk_exit=False)
        return Intent.hold(reason=f"Invalid force_action: {self.force_action}")

    def _market_values(self, market: MarketSnapshot) -> tuple[Decimal, Decimal, Any, Any]:
        usdc_price = Decimal(str(market.price(USDC)))
        weth_price = Decimal(str(market.price(WETH)))
        usdc_balance = market.balance(USDC)
        weth_balance = market.balance(WETH)
        if usdc_price <= 0 or weth_price <= 0:
            raise ValueError("non-positive token price")
        if usdc_balance.balance < 0 or weth_balance.balance < 0:
            raise ValueError("negative token balance")
        return usdc_price, weth_price, usdc_balance, weth_balance

    def _open_intent(self, market: MarketSnapshot) -> Intent:
        try:
            usdc_price, weth_price, usdc_balance, weth_balance = self._market_values(market)
        except (PriceUnavailableError, BalanceUnavailableError, StaleDataError, ValueError) as exc:
            return Intent.hold(reason=f"Market data unavailable for exact LP entry: {exc}")

        total_usd = Decimal(str(usdc_balance.balance_usd)) + Decimal(str(weth_balance.balance_usd))
        deploy_usd = total_usd * min(self.portfolio_pct, self.max_exposure_pct)
        leg_usd = deploy_usd / Decimal("2")
        if leg_usd <= 0 or Decimal(str(usdc_balance.balance_usd)) < leg_usd or Decimal(str(weth_balance.balance_usd)) < leg_usd:
            return Intent.hold(reason="Insufficient two-sided USDC/WETH inventory; no swap permitted")

        # The exact pool's canonical orientation is USDC token0 / WETH token1.
        # The compiler independently authenticates this bare address against the
        # Uniswap V3 factory before emitting calldata.
        amount0 = leg_usd / usdc_price
        amount1 = leg_usd / weth_price
        pool_spot = usdc_price / weth_price  # WETH per USDC, canonical token1/token0
        range_lower = pool_spot * (Decimal("1") - self.stop_loss_pct)
        range_upper = pool_spot * (Decimal("1") + self.stop_loss_pct)
        self._pending_open = {
            "entry_weth_usd": weth_price,
            "range_lower": range_lower,
            "range_upper": range_upper,
            "opened_at": market.timestamp,
        }
        return Intent.lp_open(
            pool=POOL,
            amount0=amount0,
            amount1=amount1,
            range_lower=range_lower,
            range_upper=range_upper,
            protocol="uniswap_v3",
            chain="ethereum",
            max_slippage=self.max_slippage,
            require_two_sided_minimums=True,
        )

    def _monitor_position(self, market: MarketSnapshot) -> Intent:
        try:
            weth_price = Decimal(str(market.price(WETH)))
            usdc_price = Decimal(str(market.price(USDC)))
            if weth_price <= 0 or usdc_price <= 0:
                raise ValueError("non-positive token price")
        except (PriceUnavailableError, StaleDataError, ValueError) as exc:
            return Intent.hold(reason=f"Market data unavailable for exact LP monitoring: {exc}")
        if self._entry_weth_usd is None or self._range_lower is None or self._range_upper is None:
            return Intent.hold(reason="Exact LP state incomplete; manual review required")
        pool_spot = usdc_price / weth_price
        if weth_price <= self._entry_weth_usd * (Decimal("1") - self.stop_loss_pct):
            return self._close_intent(risk_exit=True)
        if pool_spot <= self._range_lower or pool_spot >= self._range_upper:
            return self._close_intent(risk_exit=True)
        return Intent.hold(reason="Exact immutable LP remains in range")

    def _close_intent(self, risk_exit: bool) -> Intent:
        self._pending_risk_exit = risk_exit
        return Intent.lp_close(
            position_id=self._position_id,
            pool=POOL,
            collect_fees=True,
            protocol="uniswap_v3",
            chain="ethereum",
        )

    def on_intent_executed(self, intent: Any, success: bool, result: Any) -> None:
        if not success:
            return
        kind = getattr(getattr(intent, "intent_type", None), "value", None)
        if kind == "LP_OPEN":
            position_id = getattr(result, "position_id", None) if result else None
            if position_id is None or self._pending_open is None:
                logger.error("LP open succeeded without a position ID or pending entry state")
                return
            self._position_id = str(position_id)
            self._entry_weth_usd = self._pending_open["entry_weth_usd"]
            self._range_lower = self._pending_open["range_lower"]
            self._range_upper = self._pending_open["range_upper"]
            self._opened_at = self._pending_open["opened_at"]
            self._halted_after_exit = False
            self._pending_open = None
        elif kind == "LP_CLOSE":
            self._position_id = None
            self._entry_weth_usd = None
            self._range_lower = None
            self._range_upper = None
            self._opened_at = None
            self._halted_after_exit = self._pending_risk_exit
            self._pending_risk_exit = False

    def get_persistent_state(self) -> dict[str, Any]:
        return {
            "position_id": self._position_id,
            "entry_weth_usd": str(self._entry_weth_usd) if self._entry_weth_usd is not None else None,
            "range_lower": str(self._range_lower) if self._range_lower is not None else None,
            "range_upper": str(self._range_upper) if self._range_upper is not None else None,
            "opened_at": self._opened_at.isoformat() if self._opened_at else None,
            "halted_after_exit": self._halted_after_exit,
        }

    def load_persistent_state(self, state: dict[str, Any]) -> None:
        self._position_id = str(state["position_id"]) if state.get("position_id") is not None else None
        self._entry_weth_usd = Decimal(state["entry_weth_usd"]) if state.get("entry_weth_usd") else None
        self._range_lower = Decimal(state["range_lower"]) if state.get("range_lower") else None
        self._range_upper = Decimal(state["range_upper"]) if state.get("range_upper") else None
        self._opened_at = datetime.fromisoformat(state["opened_at"]) if state.get("opened_at") else None
        self._halted_after_exit = bool(state.get("halted_after_exit", False))

    def get_open_positions(self) -> TeardownPositionSummary:
        positions: list[PositionInfo] = []
        if self._position_id is not None:
            positions.append(PositionInfo(
                position_type=PositionType.LP,
                position_id=self._position_id,
                chain="ethereum",
                protocol="uniswap_v3",
                value_usd=Decimal("0"),
                details={"pool": POOL, "fee_tier": POOL_FEE_TIER, "value_usd_unknown": True},
                entry_price=self._entry_weth_usd,
            ))
        return TeardownPositionSummary(
            deployment_id=getattr(self, "deployment_id", "verified_usdc_weth_uniswap_v3_lp"),
            timestamp=datetime.now(UTC),
            positions=positions,
        )

    def generate_teardown_intents(self, mode: Any = None, market: Any = None) -> list[AnyIntent]:
        if self._position_id is None:
            return []
        return [self._close_intent(risk_exit=False)]

    def get_teardown_profile(self) -> TeardownProfile:
        return TeardownProfile(
            natural_exit_assets=["USDC", "WETH"],
            original_entry_assets=["USDC", "WETH"],
            recommended_target="USDC",
            estimated_steps=1,
            chains_involved=["ethereum"],
            has_lp_positions=True,
            preferred_asset_policy=TeardownAssetPolicy.KEEP_OUTPUTS,
        )
