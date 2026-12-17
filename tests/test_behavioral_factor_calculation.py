from __future__ import annotations

import json
from types import SimpleNamespace


def test_weekly_cache_lists_only_selected_top_four(monkeypatch, tmp_path):
    from core.ashare_behavioral_factor import E30_MODEL_KEY, LEGACY_MODEL_KEY
    from core.transaction_cost_portfolio import MODEL_KEY, ROUTE_B_MODEL_KEY
    from jobs import behavioral_factor_calculation as job

    stocks = [
        {"symbol": f"60000{i}", "market": "a"}
        for i in range(6)
    ]

    class Ledger:
        def ensure_initialized(self, _config):
            return None

    monkeypatch.setattr(job, "load_config", lambda: {
        "holdings": stocks, "watchlist": [],
        "ashare_allocation_model": ROUTE_B_MODEL_KEY, "ashare_shadow_model": MODEL_KEY,
    })
    monkeypatch.setattr(job, "AccountLedger", Ledger)
    monkeypatch.setattr("utils.market_data_provider.get_history_data", lambda *_: SimpleNamespace(empty=False, index=["2026-10-30"]))
    def assess(_histories, *, model_key=LEGACY_MODEL_KEY):
        return {
            stock["symbol"]: SimpleNamespace(
                selected=index < 4,
                as_dict=lambda symbol=stock["symbol"], selected=index < 4: {
                    "symbol": symbol,
                    "selected": selected,
                    "model_key": model_key,
                },
            )
            for index, stock in enumerate(stocks)
        }

    scheduled = []

    def schedule(assessments, *, model_key, state_path=None, **kwargs):
        scheduled.append((model_key, state_path, len(assessments)))

    monkeypatch.setattr("core.ashare_behavioral_factor.assess_behavioral_universe", assess)
    monkeypatch.setattr(job, "schedule_behavioral_factor_targets", schedule)
    output = tmp_path / "behavioral_factor_assessments.json"
    monkeypatch.setattr(job, "ASSESSMENTS_FILE", output)

    result = job.run()

    payload = json.loads(output.read_text(encoding="utf-8"))
    assert result == "Selected 4 of 6 symbols."
    assert scheduled == [(E30_MODEL_KEY, None, 6), (LEGACY_MODEL_KEY, job.SHADOW_P7_FACTOR_STATE_PATH, 6)]
    assert payload["model"] == E30_MODEL_KEY
    assert all(row["model_key"] == E30_MODEL_KEY for row in payload["assessments"].values())
    assert payload["candidate_count"] == 6
    assert payload["selected_count"] == 4
    assert len(payload["assessments"]) == 4
    assert all(row["selected"] for row in payload["assessments"].values())
