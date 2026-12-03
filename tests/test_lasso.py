"""Regression tests for the annual heat prediction contract."""

import unittest

import numpy as np
import pandas as pd

from heatreuse.heat_demand import lasso


class TestAnnualHeatLasso(unittest.TestCase):
    def setUp(self):
        area = np.arange(1_000., 7_000., 1_000.)
        self.train = pd.DataFrame({
            column: (
                ["known"] * 6 if column in lasso.CATEGORICAL else
                [False] * 6 if column in lasso.FLAGS else area.copy()
            )
            for column in lasso.COMPACT
        })
        self.train = self.train.assign(
            split="train",
            label_quality_flag="ok",
            split_group_id=["a", "a", "b", "c", "d", "e"],
            annual_heat_kwh=area * 4,
            heat_intensity_kwh_per_sqft=4.,
        )
        self.train.loc[0, "lotarea"] = np.nan
        self.train.loc[1, "profile_type"] = None

    def fit(self):
        return lasso.fit_ml(self.train, alpha=.01, feature_set="compact", log_features=True)

    def test_predictions_allow_missing_and_unseen_features(self):
        model = self.fit()
        properties = self.train.iloc[:2].copy()
        properties["profile_type"] = ["new", None]
        properties["annual_heat_kwh"] = 1e12
        properties["heat_intensity_kwh_per_sqft"] = 1e10
        np.testing.assert_allclose(model.predict(properties), [4_000, 8_000])

    def test_grouped_validation_never_splits_a_campus(self):
        seen = []
        for fit, valid in lasso.grouped_folds(self.train):
            train_groups = set(self.train.iloc[fit].split_group_id)
            self.assertTrue(train_groups.isdisjoint(self.train.iloc[valid].split_group_id))
            seen.extend(valid)
        self.assertEqual(sorted(seen), list(range(len(self.train))))

    def test_fit_rejects_test_rows(self):
        self.train.loc[0, "split"] = "test"
        with self.assertRaisesRegex(ValueError, "official training split"):
            self.fit()

    def test_log_features_reject_negative_values(self):
        self.train.loc[0, "lotarea"] = -1.
        with self.assertRaisesRegex(ValueError, "nonnegative"):
            self.fit()
