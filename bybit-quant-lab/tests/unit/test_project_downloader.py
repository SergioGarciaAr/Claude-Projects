"""Pruebas del adaptador de datos de bybit_downloader.py."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from bybit_quant_lab.cli import main
from bybit_quant_lab.data.downloader import load_funding
from bybit_quant_lab.data.project_downloader import import_from_downloader
from bybit_quant_lab.data.storage import dataset_path, load_dataset


def _ms(ts: pd.DatetimeIndex) -> np.ndarray:
    return ((ts - pd.Timestamp("1970-01-01", tz="UTC")) // pd.Timedelta(milliseconds=1)).to_numpy()


def _write_downloader_files(root: Path, symbol: str, ext: str = "parquet") -> pd.DatetimeIndex:
    """Reproduce el formato de salida de bybit_downloader.py (columnas y nombres)."""
    ts = pd.date_range("2024-01-01", periods=300, freq="1h", tz="UTC")
    c = 100 + np.cumsum(np.random.default_rng(1).normal(0, 0.5, len(ts)))
    o = np.r_[c[0], c[:-1]]
    k = pd.DataFrame(
        {
            "timestamp": _ms(ts).astype("int64"),
            "datetime": ts,
            "open": o,
            "high": np.maximum(o, c) + 0.2,
            "low": np.minimum(o, c) - 0.2,
            "close": c,
            "volume": 10.0,
            "turnover": 10.0 * c,
        }
    )
    fts = pd.date_range("2024-01-01", periods=37, freq="8h", tz="UTC")
    f = pd.DataFrame(
        {"timestamp": _ms(fts).astype("int64"), "datetime": fts, "funding_rate": 0.0001}
    )
    (root / "kline").mkdir(parents=True)
    (root / "funding").mkdir(parents=True)
    if ext == "parquet":
        k.to_parquet(root / "kline" / f"{symbol}_60.parquet", index=False)
        f.to_parquet(root / "funding" / f"{symbol}_hist.parquet", index=False)
    else:
        k.to_csv(root / "kline" / f"{symbol}_60.csv", index=False)
        f.to_csv(root / "funding" / f"{symbol}_hist.csv", index=False)
    return ts


@pytest.mark.parametrize("ext", ["parquet", "csv"])
def test_import_klines_and_funding(tmp_path: Path, ext: str) -> None:
    src, dst = tmp_path / "src", tmp_path / "data"
    ts = _write_downloader_files(src, "SOLUSDT", ext)
    s = import_from_downloader(src, "SOLUSDT", "1h", dst)
    assert s.report.is_valid and s.report.rows == 300
    df = load_dataset(dataset_path(dst, "SOLUSDT", "1h"))
    assert df.index[0] == ts[0] and df.index[-1] == ts[-1]
    assert {"open", "high", "low", "close", "volume"} <= set(df.columns)
    assert "datetime" not in df.columns
    fund = load_funding(dst, "SOLUSDT")
    assert fund is not None and len(fund) == 37
    assert fund.index[1] == pd.Timestamp("2024-01-01 08:00", tz="UTC")
    assert np.allclose(fund.to_numpy(), 0.0001)


def test_missing_klines_raise(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        import_from_downloader(tmp_path, "XRPUSDT", "1h", tmp_path / "data")


def test_cli_import_downloader(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    src = tmp_path / "src"
    _write_downloader_files(src, "BNBUSDT")
    args = ["--data-dir", str(tmp_path / "data"), "import-downloader", "--source", str(src)]
    assert main([*args, "--symbols", "bnbusdt", "--timeframe", "1h"]) == 0
    assert "BNBUSDT 1h: 300 velas" in capsys.readouterr().out
    assert main([*args, "--symbols", "XRPUSDT", "--timeframe", "1h"]) == 1


def test_downloader_extras_alignment(tmp_path: Path) -> None:
    from bybit_quant_lab.data.project_downloader import downloader_extras

    src = tmp_path / "src"
    ts = _write_downloader_files(src, "ETHUSDT")
    oits = pd.date_range("2024-01-01", periods=300, freq="1h", tz="UTC")
    (src / "open_interest").mkdir()
    pd.DataFrame(
        {"timestamp": _ms(oits).astype("int64"), "open_interest": np.arange(300.0)}
    ).to_parquet(src / "open_interest" / "ETHUSDT_1h.parquet", index=False)
    rates = pd.read_parquet(src / "funding" / "ETHUSDT_hist.parquet")
    rates["funding_rate"] = np.arange(len(rates), dtype=float)
    rates.to_parquet(src / "funding" / "ETHUSDT_hist.parquet", index=False)
    ex = downloader_extras(src, "ETHUSDT", "1h", ts)
    # Funding liquidado a las 08:00 rige desde la vela de las 08:00, no antes.
    assert ex.loc[pd.Timestamp("2024-01-01 07:00", tz="UTC"), "funding_rate"] == 0
    assert ex.loc[pd.Timestamp("2024-01-01 08:00", tz="UTC"), "funding_rate"] == 1
    # Open interest desplazado una vela adicional.
    assert np.isnan(ex["open_interest"].iloc[0])
    assert ex["open_interest"].iloc[10] == 9
    assert downloader_extras(tmp_path / "vacio", "ETHUSDT", "1h", ts).columns.empty
