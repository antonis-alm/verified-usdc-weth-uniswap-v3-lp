import copy
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from almanak.framework.market.models import TokenBalance
from almanak.framework.market.testing import seeded
from almanak.framework.teardown import TeardownAssetPolicy, TeardownMode
from strategy import POOL, POOL_FEE_TIER, USDC, WETH, VerifiedUsdcWethUniswapV3LpStrategy

T0 = datetime(2026, 1, 1, tzinfo=UTC)
WALLET = "0x" + "1" * 40


@pytest.fixture
def config() -> dict:
    return json.loads((Path(__file__).parent.parent / "config.json").read_text())


@pytest.fixture
def strategy(config: dict) -> VerifiedUsdcWethUniswapV3LpStrategy:
    return VerifiedUsdcWethUniswapV3LpStrategy(config=config, chain="ethereum", wallet_address=WALLET)


def market(*, usdc_usd: Decimal = Decimal("10000"), weth_usd: Decimal = Decimal("10000"), weth_price: Decimal = Decimal("2000")):
    return seeded(
        chain="ethereum",
        wallet_address=WALLET,
        timestamp=T0,
        prices={USDC: Decimal("1"), WETH: weth_price},
        balances={
            USDC: TokenBalance(symbol="USDC", address=USDC, balance=usdc_usd, balance_usd=usdc_usd),
            WETH: TokenBalance(symbol="WETH", address=WETH, balance=weth_usd / weth_price, balance_usd=weth_usd),
        },
    )


def intent_type(intent) -> str:
    return intent.intent_type.value


def test_exact_config_emits_exact_lp_open(strategy: VerifiedUsdcWethUniswapV3LpStrategy) -> None:
    intent = strategy.decide(market())
    assert intent_type(intent) == "LP_OPEN"
    assert intent.pool == POOL
    assert intent.protocol == "uniswap_v3"
    assert intent.chain == "ethereum"
    assert intent.require_two_sided_minimums is True
    assert intent.max_slippage == Decimal("0.005")
    assert intent.amount0 == Decimal("1000")
    assert intent.amount1 == Decimal("0.5")


def test_altered_binding_fails_closed(config: dict) -> None:
    altered = copy.deepcopy(config)
    altered["fee_tier"] = 3000
    subject = VerifiedUsdcWethUniswapV3LpStrategy(config=altered, chain="ethereum", wallet_address=WALLET)
    result = subject.decide(market())
    assert intent_type(result) == "HOLD"
    assert "IMMUTABLE_BINDING_UNVERIFIED" in result.reason


def test_altered_attestation_fails_closed(config: dict) -> None:
    altered = copy.deepcopy(config)
    altered["attestations"]["pool"]["fingerprint"] = "wrong"
    subject = VerifiedUsdcWethUniswapV3LpStrategy(config=altered, chain="ethereum", wallet_address=WALLET)
    result = subject.decide(market())
    assert intent_type(result) == "HOLD"
    assert "attestation" in result.reason


def test_one_sided_inventory_holds_without_swap(strategy: VerifiedUsdcWethUniswapV3LpStrategy) -> None:
    result = strategy.decide(market(usdc_usd=Decimal("10000"), weth_usd=Decimal("10")))
    assert intent_type(result) == "HOLD"
    assert "no swap permitted" in result.reason


def test_stop_loss_closes_exact_position(strategy: VerifiedUsdcWethUniswapV3LpStrategy) -> None:
    opened = strategy.decide(market())
    strategy.on_intent_executed(opened, True, SimpleNamespace(position_id=123))
    result = strategy.decide(market(weth_price=Decimal("1800")))
    assert intent_type(result) == "LP_CLOSE"
    assert result.position_id == "123"
    assert result.pool == POOL
    assert result.collect_fees is True
    assert result.protocol == "uniswap_v3"


def test_successful_risk_close_halts_reentry(strategy: VerifiedUsdcWethUniswapV3LpStrategy) -> None:
    opened = strategy.decide(market())
    strategy.on_intent_executed(opened, True, SimpleNamespace(position_id=123))
    close = strategy.decide(market(weth_price=Decimal("1800")))
    strategy.on_intent_executed(close, True, SimpleNamespace())
    result = strategy.decide(market())
    assert intent_type(result) == "HOLD"
    assert "halted" in result.reason


def test_state_round_trip_preserves_halt_and_position(config: dict, strategy: VerifiedUsdcWethUniswapV3LpStrategy) -> None:
    strategy.load_persistent_state({
        "position_id": "123",
        "entry_weth_usd": "2000",
        "range_lower": "0.00045",
        "range_upper": "0.00055",
        "opened_at": T0.isoformat(),
        "halted_after_exit": True,
    })
    restored = VerifiedUsdcWethUniswapV3LpStrategy(config=config, chain="ethereum", wallet_address=WALLET)
    restored.load_persistent_state(strategy.get_persistent_state())
    assert restored.get_persistent_state() == strategy.get_persistent_state()


def test_close_only_teardown_and_keep_outputs(strategy: VerifiedUsdcWethUniswapV3LpStrategy) -> None:
    strategy._position_id = "123"
    intents = strategy.generate_teardown_intents(mode=TeardownMode.SOFT)
    assert len(intents) == 1
    assert intent_type(intents[0]) == "LP_CLOSE"
    assert intents[0].pool == POOL
    assert strategy.get_teardown_profile().preferred_asset_policy == TeardownAssetPolicy.KEEP_OUTPUTS
    summary = strategy.get_open_positions()
    assert summary.positions[0].details["fee_tier"] == POOL_FEE_TIER


def test_force_close_requires_tracked_position(config: dict) -> None:
    config["force_action"] = "close"
    subject = VerifiedUsdcWethUniswapV3LpStrategy(config=config, chain="ethereum", wallet_address=WALLET)
    result = subject.decide(market())
    assert intent_type(result) == "HOLD"
    assert "no exact LP" in result.reason
