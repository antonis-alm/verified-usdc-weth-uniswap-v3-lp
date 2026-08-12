import copy
import json
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock

_streamlit = ModuleType("streamlit")
for _name in ("title", "subheader", "success", "error", "warning", "info", "caption", "columns"):
    setattr(_streamlit, _name, Mock())
sys.modules.setdefault("streamlit", _streamlit)


class _LPDashboardConfig:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


_templates = ModuleType("almanak.framework.dashboard.templates")
_templates.LPDashboardConfig = _LPDashboardConfig
_templates.prepare_lp_session_state = Mock()
_templates.render_lp_dashboard = Mock()
sys.modules.setdefault("almanak.framework.dashboard.templates", _templates)

from dashboard import ui


CONFIG = json.loads((Path(__file__).parent.parent / "config.json").read_text())


def test_fixed_lp_config_has_only_the_approved_binding() -> None:
    config = ui._fixed_lp_config()

    assert config.protocol == "uniswap_v3"
    assert config.chain == "ethereum"
    assert config.pool_address == ui.POOL
    assert config.token0 == "USDC"
    assert config.token0_address == ui.USDC
    assert config.token1 == "WETH"
    assert config.token1_address == ui.WETH
    assert config.fee_tier == "0.05%"


def test_binding_reasons_accept_exact_approved_config() -> None:
    assert ui._binding_reasons(CONFIG) == []


def test_binding_reasons_report_pool_token_and_fee_changes() -> None:
    altered = copy.deepcopy(CONFIG)
    altered["pool"] = "0x0000000000000000000000000000000000000000"
    altered["fee_tier"] = 3000
    altered["tokens"]["quote"]["address"] = "0x0000000000000000000000000000000000000000"

    reasons = ui._binding_reasons(altered)

    assert "pool address differs from the approved pool" in reasons
    assert "fee tier is not 500 (0.05%)" in reasons
    assert "WETH address differs from the approved binding" in reasons


def test_dashboard_renders_fixed_template_and_read_only_status(monkeypatch) -> None:
    columns = [[Mock(), Mock(), Mock()], [Mock(), Mock(), Mock()], [Mock(), Mock()]]
    monkeypatch.setattr(ui.st, "title", Mock())
    monkeypatch.setattr(ui.st, "subheader", Mock())
    monkeypatch.setattr(ui.st, "success", Mock())
    monkeypatch.setattr(ui.st, "error", Mock())
    monkeypatch.setattr(ui.st, "warning", Mock())
    monkeypatch.setattr(ui.st, "info", Mock())
    monkeypatch.setattr(ui.st, "caption", Mock())
    monkeypatch.setattr(ui.st, "columns", Mock(side_effect=columns))
    prepare = Mock(return_value={"position_id": "42", "halted_after_exit": True})
    render = Mock()
    monkeypatch.setattr(ui, "prepare_lp_session_state", prepare)
    monkeypatch.setattr(ui, "render_lp_dashboard", render)

    ui.render_custom_dashboard(
        "deployment-1",
        CONFIG,
        Mock(),
        {
            "position_id": "42",
            "entry_weth_usd": "2000",
            "range_lower": "0.00045",
            "range_upper": "0.00055",
            "halted_after_exit": True,
        },
    )

    ui.st.title.assert_called_once_with("Immutable USDC/WETH Uniswap V3 LP")
    prepare.assert_called_once()
    rendered_strategy_config = render.call_args.args[1]
    assert rendered_strategy_config["pool"] == ui.POOL
    assert rendered_strategy_config["protocol"] == "uniswap_v3"
    assert rendered_strategy_config["fee_tier"] == ui.FEE_TIER
    rendered_config = render.call_args.args[3]
    assert rendered_config.pool_address == ui.POOL
    assert rendered_config.token0_address == ui.USDC
    assert rendered_config.token1_address == ui.WETH
    assert rendered_config.fee_tier == "0.05%"
    assert render.call_args.kwargs["api_client"] is not None
    ui.st.info.assert_called_once_with("A close returns only USDC and WETH.")
