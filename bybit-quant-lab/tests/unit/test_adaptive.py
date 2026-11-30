"""Pruebas de la selección adaptativa de parámetros por régimen."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("sklearn")

from bybit_quant_lab.config import load_config
from bybit_quant_lab.validation.adaptive import (
    AdaptiveConfig,
    _choose_ml,
    _choose_regime,
    adaptive_walk_forward,
    composite_signals,
    regime_features,
)
from bybit_quant_lab.validation.research import Researcher

SPACE = {"channel": [20, 40], "stop_atr_mult": [2.0, 3.0]}
CFG = AdaptiveConfig(train_bars=800, test_bars=300, hold_bars=24, ml_horizon=12)


def _research(synth: pd.DataFrame) -> Researcher:
    cfg = load_config(None, {"risk": {"max_drawdown": 1.0, "max_daily_loss": 1.0}})
    return Researcher(synth, "BTCUSDT", "1h", cfg)


def test_regime_features_causal(synth: pd.DataFrame) -> None:
    full = regime_features(synth)
    pd.testing.assert_frame_equal(full.iloc[:1200], regime_features(synth.iloc[:1200]))


def test_composite_picks_rows_and_flat(synth: pd.DataFrame) -> None:
    r = _research(synth)
    a = r.strategy_candidate("donchian_breakout", {"channel": 20})
    b = r.strategy_candidate("donchian_breakout", {"channel": 55})
    choice = np.full(len(synth), -1)
    choice[100:200] = 0
    choice[200:300] = 1
    comp = composite_signals([a, b], choice)
    pd.testing.assert_series_equal(
        comp["signal"].iloc[100:200], a.signals["signal"].iloc[100:200], check_names=False
    )
    pd.testing.assert_series_equal(
        comp["signal"].iloc[200:300], b.signals["signal"].iloc[200:300], check_names=False
    )
    assert (comp["signal"].iloc[:100] == 0).all() and (comp["signal"].iloc[300:] == 0).all()


def test_regime_selector_uses_only_train_window() -> None:
    """Cambiar rendimientos fuera de [a, b] no cambia la elección."""
    rng = np.random.default_rng(0)
    rets = rng.normal(0, 0.01, (3, 3000))
    labels = np.array(["trend|high_vol", "range|low_vol"] * 1500)
    decisions = np.array([2100, 2124, 2148])
    base = _choose_regime(rets, labels, 1000, 1999, decisions, CFG)
    rets2 = rets.copy()
    rets2[:, 2000:] = rng.normal(0.05, 0.01, (3, 1000))
    rets2[:, :1000] = rng.normal(-0.05, 0.01, (3, 1000))
    assert (base == _choose_regime(rets2, labels, 1000, 1999, decisions, CFG)).all()


def test_ml_selector_purged_target() -> None:
    """El objetivo ML no usa rendimientos posteriores a b (purga de ml_horizon)."""
    rng = np.random.default_rng(1)
    rets = rng.normal(0, 0.01, (2, 3000))
    feats = rng.normal(size=(3000, 3))
    decisions = np.array([2050, 2074])
    base = _choose_ml(rets, feats, 1000, 1999, decisions, CFG)
    rets2 = rets.copy()
    rets2[:, 2000:] = 1.0  # futuro extremo: no debe influir
    assert (base == _choose_ml(rets2, feats, 1000, 1999, decisions, CFG)).all()


def test_ml_selector_learns_obvious_mapping() -> None:
    """Si la config 1 gana solo cuando el rasgo es positivo, el ML debe elegirla entonces."""
    n = 3000
    rng = np.random.default_rng(2)
    x = rng.normal(size=n)
    feats = np.column_stack([x, rng.normal(size=n)])
    rets = np.zeros((2, n))
    rets[0, 1:] = np.where(x[:-1] < 0, 0.002, -0.002) + rng.normal(0, 1e-4, n - 1)
    rets[1, 1:] = np.where(x[:-1] > 0, 0.002, -0.002) + rng.normal(0, 1e-4, n - 1)
    cfg = AdaptiveConfig(ml_horizon=1)
    decisions = np.arange(2100, 2400)
    picks = _choose_ml(rets, feats, 0, 1999, decisions, cfg)
    sign = x[decisions] > 0
    assert (picks[sign] == 1).mean() > 0.9 and (picks[~sign] == 0).mean() > 0.9


def test_adaptive_walk_forward_end_to_end(synth: pd.DataFrame) -> None:
    r = _research(synth)
    out = adaptive_walk_forward(r, "donchian_breakout", SPACE, CFG)
    assert set(out["selectors"]) == {"static", "regime", "ml"}
    val_end = r.segments["validation"].end
    for res in out["selectors"].values():
        assert pd.Timestamp(res["oos_end"]) <= val_end  # nunca entra en el test
        assert np.isfinite(res["returns"]).all()
        assert 0 <= res["flat_share"] <= 1
        assert not res["windows"].empty
