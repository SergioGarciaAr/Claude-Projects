"""Pruebas de la estrategia experimental ml_baseline: contrato, walk-forward y no look-ahead."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("sklearn")

from bybit_quant_lab.backtesting.engine import run_backtest
from bybit_quant_lab.config import AppConfig
from bybit_quant_lab.strategies import (
    SIGNAL_COLUMNS,
    available_strategies,
    create_strategy,
)
from bybit_quant_lab.strategies.ml_baseline import (
    build_features,
    build_labels,
    walk_forward_proba,
)

FAST = {"train_bars": 800, "retrain_every": 300}


def test_experimental_not_in_default_list() -> None:
    assert "ml_baseline" not in available_strategies()
    assert "ml_baseline" in available_strategies(include_experimental=True)
    assert create_strategy("ml_baseline").category.value == "ml"


@pytest.mark.parametrize("model", ["logreg", "hgb"])
def test_output_contract(model: str, synth: pd.DataFrame) -> None:
    out = create_strategy("ml_baseline", {**FAST, "model": model}).generate_signals(synth)
    assert list(out.columns) == list(SIGNAL_COLUMNS)
    assert out.index.equals(synth.index)
    assert set(out["signal"].unique()) <= {-1, 0, 1}
    assert out["conviction"].between(0, 1).all()
    # Antes de train_bars no hay modelo: FLAT.
    assert (out["signal"].iloc[: FAST["train_bars"]] == 0).all()
    assert (out["signal"] != 0).any()


def test_features_are_causal(synth: pd.DataFrame) -> None:
    full = build_features(synth)
    part = build_features(synth.iloc[:1500])
    pd.testing.assert_frame_equal(full.iloc[:1500], part)


def test_labels_unknown_at_the_end(synth: pd.DataFrame) -> None:
    y = build_labels(synth["close"], 4)
    assert y.iloc[-4:].isna().all() and y.iloc[:-4].notna().all()


def test_no_lookahead_truncation_invariance(synth: pd.DataFrame) -> None:
    """Las señales hasta la vela k no cambian si se eliminan las velas posteriores."""
    strat = create_strategy("ml_baseline", FAST)
    full = strat.generate_signals(synth)
    for k in (1100, 1700, 2400):
        part = strat.generate_signals(synth.iloc[:k])
        pd.testing.assert_frame_equal(full.iloc[:k], part)


def test_training_rows_purged_by_horizon() -> None:
    """Un rasgo que filtra la etiqueta solo ayuda si el entrenamiento ve etiquetas futuras.

    Con la purga, el modelo nunca se ajusta con filas cuya etiqueta se conoce después de
    ``t``: si la purga fallara (``last = t``) la etiqueta de las últimas filas incluiría
    información del bloque de predicción.
    """
    rng = np.random.default_rng(0)
    n, h = 1200, 5
    idx = pd.date_range("2024-01-01", periods=n, freq="1h", tz="UTC")
    feats = pd.DataFrame({"x": rng.normal(size=n)}, index=idx)
    labels = pd.Series(rng.integers(0, 2, n).astype(float), index=idx)
    labels.iloc[-h:] = np.nan
    seen: list[int] = []

    import bybit_quant_lab.strategies.ml_baseline as mod

    real = mod._make_model

    class Spy:
        def __init__(self) -> None:
            self.m = real("logreg", 0)

        def fit(self, x: np.ndarray, y: np.ndarray) -> None:
            seen.append(len(x))
            self.m.fit(x, y)

        def predict_proba(self, x: np.ndarray) -> np.ndarray:
            return self.m.predict_proba(x)

    mod._make_model = lambda kind, seed: Spy()  # type: ignore[assignment]
    try:
        walk_forward_proba(
            feats, labels, model="logreg", horizon=h, train_bars=500, retrain_every=200
        )
    finally:
        mod._make_model = real  # type: ignore[assignment]
    # t = 500, 700, 900, 1100 -> filas 0..t-h (t-h+1 filas)
    assert seen == [500 - h + 1, 700 - h + 1, 900 - h + 1, 1100 - h + 1]


def test_rolling_window_limits_training_rows(synth: pd.DataFrame) -> None:
    p_exp = create_strategy("ml_baseline", FAST).predict_proba(synth)
    p_roll = create_strategy("ml_baseline", {**FAST, "max_train_bars": 500}).predict_proba(synth)
    assert p_exp.iloc[: FAST["train_bars"]].isna().all()
    assert not np.allclose(p_exp.dropna(), p_roll.dropna())


def test_runs_in_engine(synth: pd.DataFrame) -> None:
    sig = create_strategy("ml_baseline", FAST).generate_signals(synth)
    res = run_backtest(synth, sig, AppConfig(), "BTCUSDT", "1h")
    assert len(res.trades) > 0
    assert np.isfinite(res.equity["equity"]).all()


def _with_extras(data: pd.DataFrame) -> pd.DataFrame:
    rng = np.random.default_rng(3)
    out = data.copy()
    fr = pd.Series(rng.normal(1e-4, 5e-5, len(out)), index=out.index)
    out["funding_rate"] = fr.where(out.index.hour % 8 == 0).ffill()
    out["open_interest"] = 1e5 * np.exp(np.cumsum(rng.normal(0, 0.01, len(out))))
    return out


def test_extra_features_added_and_causal(synth: pd.DataFrame) -> None:
    data = _with_extras(synth)
    full = build_features(data)
    assert {"funding", "funding_z_720", "oi_chg_24", "oi_price_div_24"} <= set(full.columns)
    pd.testing.assert_frame_equal(full.iloc[:1500], build_features(data.iloc[:1500]))
    base = build_features(data, use_funding=False, use_open_interest=False)
    assert "funding" not in base.columns and "oi_chg_1" not in base.columns


def test_constant_funding_does_not_drop_rows(synth: pd.DataFrame) -> None:
    data = synth.assign(funding_rate=1e-4)
    f = build_features(data, use_open_interest=False)
    assert f["funding_z_720"].iloc[800:].eq(0).all()


def test_extras_no_lookahead_truncation(synth: pd.DataFrame) -> None:
    data = _with_extras(synth)
    strat = create_strategy("ml_baseline", FAST)
    full = strat.generate_signals(data)
    pd.testing.assert_frame_equal(full.iloc[:1700], strat.generate_signals(data.iloc[:1700]))
    assert not full.equals(
        create_strategy(
            "ml_baseline", {**FAST, "use_funding": False, "use_open_interest": False}
        ).generate_signals(data)
    )
