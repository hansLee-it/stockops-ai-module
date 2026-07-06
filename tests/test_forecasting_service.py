"""Unit tests for forecasting service helpers and forecast_async."""

import asyncio

import pandas as pd
import psycopg2
import pytest

from services import forecasting


class FakeModel:
    def predict(self, future: pd.DataFrame) -> pd.DataFrame:
        output = future.copy()
        output["yhat"] = 10.25
        output["yhat_lower"] = 8.0
        output["yhat_upper"] = 12.5
        return output

    def make_future_dataframe(self, periods: int) -> pd.DataFrame:
        return pd.DataFrame({"ds": pd.date_range("2026-06-01", periods=periods, freq="D")})


def test_fill_missing_dates_inserts_zero_demand_days() -> None:
    df = pd.DataFrame({
        "ds": pd.to_datetime(["2026-06-01", "2026-06-03"]),
        "y": [5.0, 7.0],
    })

    result = forecasting._fill_missing_dates(df)

    assert list(result["y"]) == [5.0, 0.0, 7.0]


def test_fill_missing_dates_returns_empty_frame_unchanged() -> None:
    df = pd.DataFrame(columns=["ds", "y"])

    result = forecasting._fill_missing_dates(df)

    assert result.empty
    assert list(result.columns) == ["ds", "y"]


def test_forecast_async_returns_rounded_forecast(monkeypatch: pytest.MonkeyPatch) -> None:
    forecasting._model_cache.clear()

    async def fake_train(product_id: int) -> FakeModel:
        return FakeModel()

    monkeypatch.setattr(forecasting, "train_or_load_model_async", fake_train)

    result = asyncio.run(forecasting.forecast_async(product_id=1, days=2))

    assert result["product_id"] == 1
    assert result["days"] == 2
    assert result["forecast"][0]["yhat"] == 10.25


class ConstantModel:
    """Prophet stand-in that always predicts a fixed yhat, for metric math tests."""

    def __init__(self, yhat: float) -> None:
        self._yhat = yhat

    def fit(self, df: pd.DataFrame) -> "ConstantModel":
        return self

    def make_future_dataframe(self, periods: int) -> pd.DataFrame:
        return pd.DataFrame({"ds": pd.date_range("2026-06-01", periods=periods, freq="D")})

    def predict(self, future: pd.DataFrame) -> pd.DataFrame:
        output = future.copy()
        output["yhat"] = self._yhat
        return output


def _evaluate_with_constant_actuals(
    monkeypatch: pytest.MonkeyPatch,
    *,
    actual: float,
    predicted: float,
    days: int = 30,
) -> dict[str, object]:
    forecasting._model_cache.clear()
    history = pd.DataFrame({
        "ds": pd.date_range("2026-05-01", periods=days, freq="D"),
        "y": [actual] * days,
    })
    monkeypatch.setattr(forecasting, "fetch_outbound_history", lambda product_id: history)
    monkeypatch.setattr(forecasting, "create_prophet_model", lambda **_: ConstantModel(predicted))
    stored: dict[str, object] = {}
    monkeypatch.setattr(
        forecasting,
        "_store_evaluation",
        lambda pid, mae, rmse, mape, mv: stored.update(
            {"product_id": pid, "mae": mae, "rmse": rmse, "mape": mape, "model_version": mv}
        ),
    )
    result = asyncio.run(forecasting.evaluate_async(product_id=7))
    return {"result": result, "stored": stored}


def test_evaluate_async_computes_expected_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    # actual=8, predicted=10.25 → MAE=RMSE=2.25, MAPE=|2.25/8|*100=28.125
    out = _evaluate_with_constant_actuals(monkeypatch, actual=8.0, predicted=10.25)
    result = out["result"]

    assert result["product_id"] == 7
    assert result["mae"] == 2.25
    assert result["rmse"] == 2.25
    assert result["mape"] == 28.125
    # metrics are persisted through _store_evaluation
    assert out["stored"]["mape"] == 28.125


def test_evaluate_async_handles_zero_actuals_without_division_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # actual=0 → denominator falls back to 1, so MAPE = |0-3|/1 * 100 = 300 (no inf/nan)
    out = _evaluate_with_constant_actuals(monkeypatch, actual=0.0, predicted=3.0)
    result = out["result"]

    assert result["mae"] == 3.0
    assert result["mape"] == 300.0


def test_evaluate_async_rejects_insufficient_history(monkeypatch: pytest.MonkeyPatch) -> None:
    forecasting._model_cache.clear()
    short = pd.DataFrame({
        "ds": pd.date_range("2026-05-01", periods=5, freq="D"),
        "y": [1.0] * 5,
    })
    monkeypatch.setattr(forecasting, "fetch_outbound_history", lambda product_id: short)

    with pytest.raises(ValueError, match="Insufficient data for evaluation"):
        asyncio.run(forecasting.evaluate_async(product_id=7))


class _FailingSetCursor:
    """Cursor whose execute (of SET statement_timeout) fails."""

    def __enter__(self) -> "_FailingSetCursor":
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def execute(self, *args: object, **kwargs: object) -> None:
        raise psycopg2.OperationalError("connection lost during SET statement_timeout")


class _FakeConn:
    def cursor(self, *args: object, **kwargs: object) -> _FailingSetCursor:
        return _FailingSetCursor()


class _FakePool:
    """Records checked-out connections and how they were returned."""

    def __init__(self) -> None:
        self.checked_out = 0
        self.returned: list[tuple[object, bool]] = []

    def getconn(self) -> _FakeConn:
        self.checked_out += 1
        return _FakeConn()

    def putconn(self, conn: object, close: bool = False) -> None:
        self.checked_out -= 1
        self.returned.append((conn, close))


def test_get_db_connection_releases_conn_when_set_timeout_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = _FakePool()
    monkeypatch.setattr(forecasting, "_get_db_pool", lambda: pool)

    with pytest.raises(RuntimeError, match="Failed to get pooled connection"):
        forecasting._get_db_connection()

    # The connection must be returned (as closed) so the pool slot is not leaked.
    assert pool.checked_out == 0
    assert pool.returned and pool.returned[0][1] is True
