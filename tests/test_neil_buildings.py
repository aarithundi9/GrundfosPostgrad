"""
Smoke tests for Neil's Track B building heat model.

Run:  python -m pytest tests/test_neil_buildings.py -v
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

DATA = ROOT / "data" / "modeling" / "building_heat_train.parquet"
SUB  = ROOT / "submissions" / "neil_buildings.csv"

PLUTO_FEATURES = [
    "bldgarea", "comarea", "resarea", "officearea", "retailarea",
    "garagearea", "strgearea", "factryarea", "otherarea", "lotarea",
    "numbldgs", "numfloors", "unitsres", "unitstotal",
    "lotfront", "lotdepth", "bldgfront", "bldgdepth",
    "yearbuilt", "yearalter1", "yearalter2", "builtfar",
    "building_age", "years_since_alteration", "res_share", "com_share",
    "area_per_unit", "is_condo", "is_landmark", "in_historic_district",
    "bldgclass", "bldgclass_letter", "landuse", "borough", "profile_type",
    "proxcode", "bsmtcode", "latitude", "longitude", "n_lots", "zipcode",
]

LL84_BANNED = [
    "largest_property_use_type", "ll84_profile_type", "gfa_sqft",
    "number_of_buildings", "natural_gas_use_kbtu", "district_steam_use_kbtu",
    "district_hot_water_use_kbtu", "site_eui_kbtu_ft", "heat_from_gas_kwh",
    "heat_from_oil_kwh", "heat_from_propane_kwh", "heat_from_steam_kwh",
    "heat_from_district_hot_water_kwh", "gas_only_proxy_kwh",
    "on_district_steam", "estimated_energy",
]


@pytest.fixture(scope="module")
def df():
    return pd.read_parquet(DATA)


@pytest.fixture(scope="module")
def ok(df):
    return df[df["label_quality_flag"] == "ok"].copy()


@pytest.fixture(scope="module")
def test_set(ok):
    return ok[ok["split"] == "test"].reset_index(drop=True)


@pytest.fixture(scope="module")
def submission():
    if not SUB.exists():
        pytest.skip("submission not yet generated — run the notebook first")
    return pd.read_csv(SUB, dtype={"property_id": str})


# ── data integrity ───────────────────────────────────────────────────────────

class TestDataIntegrity:
    def test_ok_rows_count(self, ok):
        assert len(ok) == 27_838, f"expected 27838 ok rows, got {len(ok)}"

    def test_split_counts(self, ok):
        counts = ok["split"].value_counts()
        assert counts["train"] == 22_441
        assert counts["test"]  ==  5_397

    def test_target_positive(self, ok):
        assert (ok["annual_heat_kwh"] > 0).all(), "all ok rows should have positive target"

    def test_pluto_features_present(self, df):
        missing = [c for c in PLUTO_FEATURES if c not in df.columns]
        assert not missing, f"missing PLUTO columns: {missing}"

    def test_banned_columns_present_in_raw(self, df):
        """LL84 columns exist in the file — make sure we can identify them to exclude."""
        present = [c for c in LL84_BANNED if c in df.columns]
        assert len(present) > 0, "expected at least some banned LL84 columns in raw data"


# ── feature rule compliance ──────────────────────────────────────────────────

class TestFeatureRules:
    def test_no_banned_features_used(self, ok):
        """Verify none of the LL84-banned columns appear in PLUTO_FEATURES list."""
        overlap = set(PLUTO_FEATURES) & set(LL84_BANNED)
        assert not overlap, f"banned columns in feature list: {overlap}"

    def test_bldgarea_nonzero_for_ok_rows(self, ok):
        """bldgarea is the main size signal — should be > 0 for all usable rows."""
        zero_area = (ok["bldgarea"].fillna(0) <= 0).sum()
        # a small number may genuinely be zero due to data quality; allow < 1%
        assert zero_area / len(ok) < 0.01, f"{zero_area} ok rows have zero/null bldgarea"

    def test_log_target_finite(self, ok):
        log_y = np.log1p(ok["annual_heat_kwh"])
        assert np.isfinite(log_y).all(), "log1p of target should be finite for all ok rows"


# ── submission format ────────────────────────────────────────────────────────

class TestSubmission:
    def test_columns(self, submission):
        assert list(submission.columns) == ["property_id", "predicted_heat_kwh"], \
            f"wrong columns: {list(submission.columns)}"

    def test_row_count(self, submission, test_set):
        assert len(submission) == len(test_set), \
            f"expected {len(test_set)} rows, got {len(submission)}"

    def test_all_test_ids_covered(self, submission, test_set):
        expected = set(test_set["property_id"].astype(str))
        got      = set(submission["property_id"].astype(str))
        missing  = expected - got
        assert not missing, f"{len(missing)} test property_ids missing from submission"

    def test_no_nulls(self, submission):
        assert submission["predicted_heat_kwh"].notna().all(), "NaN predictions in submission"

    def test_predictions_positive(self, submission):
        assert (submission["predicted_heat_kwh"] >= 0).all(), "negative predictions in submission"

    def test_median_ape_beats_baseline(self, submission, test_set):
        m = test_set.merge(submission, on="property_id", how="left")
        y    = m["annual_heat_kwh"].to_numpy()
        yhat = m["predicted_heat_kwh"].to_numpy()
        median_ape = float(np.median(np.abs(yhat - y) / y))
        assert median_ape < 0.329, \
            f"median APE {median_ape:.4f} does not beat baseline 0.329 — keep tuning!"


# ── consistency / leakage guards ─────────────────────────────────────────────

class TestConsistency:
    def test_submission_matches_notebook_metrics(self, submission, test_set):
        """The CSV on disk must be the one the notebook produced (catches stale submissions)."""
        import json
        metrics_path = ROOT / "submissions" / "neil_buildings_metrics.json"
        if not metrics_path.exists():
            pytest.skip("metrics json not yet generated — run the notebook first")
        recorded = json.loads(metrics_path.read_text())["median_ape"]
        m = test_set.merge(submission, on="property_id", how="left")
        y, yhat = m["annual_heat_kwh"].to_numpy(), m["predicted_heat_kwh"].to_numpy()
        actual = float(np.median(np.abs(yhat - y) / y))
        assert actual == pytest.approx(recorded, abs=1e-4), \
            f"CSV scores {actual:.4f} but notebook recorded {recorded:.4f}: submission is stale"

    def test_notebook_does_not_fit_or_tune_on_test(self):
        """No test-split data may appear in eval_set (early stopping / tuning on test is leakage)."""
        import json, re
        nb = json.loads((ROOT / "notebooks" / "building_heat" / "neil_buildings.ipynb").read_text())
        code = "\n".join("".join(c["source"]) for c in nb["cells"] if c["cell_type"] == "code")
        for block in re.findall(r"eval_set\s*=\s*\[.*?\]\s*[,)]", code, flags=re.S):
            assert "test" not in block.lower(), f"test data used in eval_set: {block!r}"
