"""Fit and select a PLUTO-only Lasso for annual heat per LL84 property."""

from dataclasses import dataclass
import warnings

import numpy as np
import pandas as pd
from scipy import sparse
from sklearn.compose import ColumnTransformer
from sklearn.exceptions import ConvergenceWarning
from sklearn.impute import SimpleImputer
from sklearn.linear_model import Lasso, lasso_path
from sklearn.model_selection import GroupKFold
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import FunctionTransformer, OneHotEncoder, StandardScaler

COMPACT = tuple("""
bldgarea lotarea numfloors numbldgs unitsres unitstotal building_age
years_since_alteration res_share com_share area_per_unit builtfar profile_type
bldgclass_letter borough is_condo is_landmark in_historic_district
""".split())
FULL = COMPACT + tuple("""
comarea resarea officearea retailarea garagearea strgearea factryarea otherarea
lotfront lotdepth bldgfront bldgdepth proxcode bsmtcode yearbuilt yearalter1
yearalter2 bldgclass landuse latitude longitude n_lots zipcode
""".split())
CATEGORICAL = frozenset("""
profile_type bldgclass_letter borough bldgclass landuse zipcode proxcode bsmtcode
""".split())
FLAGS = ("is_condo", "is_landmark", "in_historic_district")
LOG_COLUMNS = frozenset("""
bldgarea lotarea comarea resarea officearea retailarea garagearea strgearea
factryarea otherarea lotfront lotdepth bldgfront bldgdepth numbldgs unitsres
unitstotal numfloors area_per_unit builtfar n_lots
""".split())


def _safe_log1p(values):
    if np.any(values < 0):
        raise ValueError("The log1p features must be nonnegative")
    return np.log1p(values)


def _preprocessor(feature_set, log_features):
    columns = {"compact": COMPACT, "full": FULL}[feature_set]
    categorical = [c for c in columns if c in CATEGORICAL]
    logged = [c for c in columns if log_features and c in LOG_COLUMNS]
    numeric = [c for c in columns if c not in categorical + logged and c not in FLAGS]
    return ColumnTransformer(
        [
            ("numeric", make_pipeline(SimpleImputer(strategy="median", keep_empty_features=True),
                                      StandardScaler()), numeric),
            ("log", make_pipeline(FunctionTransformer(_safe_log1p, feature_names_out="one-to-one"),
                                  SimpleImputer(strategy="median", keep_empty_features=True),
                                  StandardScaler()), logged),
            ("category", make_pipeline(SimpleImputer(strategy="constant", fill_value="__missing__"),
                                       OneHotEncoder(handle_unknown="ignore")), categorical),
            ("flag", SimpleImputer(strategy="most_frequent", keep_empty_features=True), list(FLAGS)),
        ],
        sparse_threshold=1.0,
    )


def _inputs(buildings, feature_set):
    columns = {"compact": COMPACT, "full": FULL}[feature_set]
    frame = buildings.loc[:, list(columns)].copy()
    for col in CATEGORICAL.intersection(columns):
        frame[col] = frame[col].astype("string").astype(object).where(frame[col].notna(), np.nan)
    for col in FLAGS:
        frame[col] = frame[col].astype(float)
    return frame


def _positive(values, name):
    values = np.asarray(values, dtype=float)
    if not np.isfinite(values).all() or (values <= 0).any():
        raise ValueError(f"{name} must contain finite, positive values")
    return values


def _training_target(train):
    if not train["split"].eq("train").all() or not train["label_quality_flag"].eq("ok").all():
        raise ValueError("Pass only eligible rows from the official training split")
    area = _positive(train["bldgarea"], "PLUTO building area")
    annual = _positive(train["annual_heat_kwh"], "Annual heat")
    intensity = _positive(train["heat_intensity_kwh_per_sqft"], "Heat intensity")
    if not np.allclose(intensity, annual / area):
        raise ValueError("Stored heat intensity does not match annual heat / PLUTO area")
    return np.log(intensity)


def _matrix(preprocessor, X, *, fit=False):
    data = preprocessor.fit_transform(X) if fit else preprocessor.transform(X)
    return sparse.csc_matrix(data)


def _fit(estimator, X, y, alpha):
    for limit in (100_000, 300_000):
        estimator.set_params(alpha=alpha, max_iter=limit)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ConvergenceWarning)
            estimator.fit(X, y)
        if not any(issubclass(w.category, ConvergenceWarning) for w in caught):
            return True
    return False


def _new_lasso():
    return Lasso(tol=1e-5, warm_start=True, selection="random", random_state=0)


def _annual(log_intensity, area):
    return _positive(np.exp(log_intensity) * _positive(area, "PLUTO area"), "Predicted heat")


@dataclass
class AnnualHeatLasso:
    feature_set: str
    preprocessor: ColumnTransformer
    estimator: Lasso

    def predict(self, buildings):
        """Return annual heat in kWh in the order of the supplied properties."""
        X = _matrix(self.preprocessor, _inputs(buildings, self.feature_set))
        return _annual(self.estimator.predict(X), buildings["bldgarea"])

    def coefficients(self):
        return pd.Series(self.estimator.coef_, index=self.preprocessor.get_feature_names_out())


def fit_ml(train, kind="lasso", *, alpha, feature_set, log_features):
    """Refit the selected configuration on the eligible training rows."""
    if kind != "lasso":
        raise ValueError("Only Lasso is supported")
    y = _training_target(train)
    preprocessor = _preprocessor(feature_set, log_features)
    X = _matrix(preprocessor, _inputs(train, feature_set), fit=True)
    estimator = _new_lasso()
    if not _fit(estimator, X, y, alpha):
        raise RuntimeError("Selected Lasso did not converge in the final fit")
    return AnnualHeatLasso(feature_set, preprocessor, estimator)


def grouped_folds(train):
    groups = train["split_group_id"]
    if groups.isna().any():
        raise ValueError("Missing training split groups")
    return list(GroupKFold(n_splits=5).split(train, groups=groups))


def scores(y, predictions, folds):
    y, predictions = np.asarray(y), np.asarray(predictions)
    error = np.abs(predictions - y)
    ape = error / y
    return {
        "median_ape": np.median(ape),
        "mae_kwh": error.mean(),
        "wape": error.sum() / y.sum(),
        "fold_median_ape_sd": np.std([np.median(ape[valid]) for _, valid in folds]),
    }


def baseline_cv(train, folds):
    """Evaluate the team median-intensity baseline on the same validation rows."""
    predictions = np.full(len(train), np.nan)
    for fit, valid in folds:
        source, target = train.iloc[fit], train.iloc[valid]
        intensity = source["heat_intensity_kwh_per_sqft"]
        medians = intensity.groupby(source["profile_type"]).median()
        rates = target["profile_type"].map(medians).fillna(intensity.median())
        predictions[valid] = target["bldgarea"] * rates
    return scores(train["annual_heat_kwh"], predictions, folds)


def sweep(train, folds):
    """Rank raw and log-feature configurations by pooled annual-heat validation error."""
    log_y = _training_target(train)
    annual_y = train["annual_heat_kwh"].to_numpy()
    area = train["bldgarea"].to_numpy()
    results = []
    for feature_set in ("compact", "full"):
        frame = _inputs(train, feature_set)
        for log_features in (False, True):
            prepared = []
            for fit, valid in folds:
                preprocessor = _preprocessor(feature_set, log_features)
                X_fit = _matrix(preprocessor, frame.iloc[fit], fit=True).toarray(order="F")
                X_valid = _matrix(preprocessor, frame.iloc[valid])
                center = X_fit.mean(axis=0)
                X_fit -= center
                y_center = log_y[fit].mean()
                y_fit = log_y[fit] - y_center
                gram = np.ascontiguousarray(X_fit.T @ X_fit)
                xy = X_fit.T @ y_fit
                prepared.append((valid, X_fit, X_valid, center, y_center, y_fit, gram, xy))
            tested = {}

            def evaluate(alphas):
                alphas = sorted(set(map(float, alphas)) - tested.keys(), reverse=True)
                if not alphas:
                    return
                predictions = {alpha: np.full(len(train), np.nan) for alpha in alphas}
                counts = {alpha: [] for alpha in alphas}
                for valid, X_fit, X_valid, center, y_center, y_fit, gram, xy in prepared:
                    # Center once per fold and reuse its Gram matrix across the Lasso path.
                    options = dict(precompute=gram, Xy=xy, tol=1e-5,
                                   selection="random", random_state=0)
                    threshold = options["tol"] * np.mean(y_fit ** 2)
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore", ConvergenceWarning)
                        _, coefs, gaps = lasso_path(
                            X_fit, y_fit, alphas=alphas, max_iter=100_000, **options
                        )
                        for index, alpha in enumerate(alphas):
                            coef, gap = coefs[:, index], gaps[index]
                            if gap > threshold:
                                _, retry, retry_gap = lasso_path(
                                    X_fit, y_fit, alphas=[alpha], coef_init=coef.copy(),
                                    max_iter=300_000, **options
                                )
                                coef, gap = retry[:, 0], retry_gap[0]
                            if np.isfinite(gap) and gap <= threshold:
                                log_prediction = X_valid @ coef + (y_center - center @ coef)
                                predictions[alpha][valid] = _annual(log_prediction, area[valid])
                                counts[alpha].append(np.count_nonzero(coef))
                for alpha in alphas:
                    if len(counts[alpha]) == len(folds):
                        tested[alpha] = {
                            "feature_set": feature_set,
                            "log_features": log_features,
                            "alpha": alpha,
                            "mean_nonzero": np.mean(counts[alpha]),
                            **scores(annual_y, predictions[alpha], folds),
                        }
                    else:
                        tested[alpha] = None

            def rank(row):
                return row["median_ape"], row["mean_nonzero"], row["alpha"]

            evaluate(np.geomspace(1e-5, 10, 40))
            for _ in range(8):
                best = min((row for row in tested.values() if row is not None), key=rank)
                grid = sorted(tested)
                index = grid.index(best["alpha"])
                if 0 < index < len(grid) - 1:
                    evaluate(np.geomspace(grid[index - 1], grid[index + 1], 15))
                    break
                boundary = grid[index]
                outer = boundary / 10 if index == 0 else boundary * 10
                evaluate(np.geomspace(boundary, outer, 8)[1:])
            else:
                raise RuntimeError("Optimum stays at the alpha boundary after eight extensions")
            results.extend(row for row in tested.values() if row is not None)

    return pd.DataFrame(results).sort_values(
        ["median_ape", "mean_nonzero", "feature_set", "log_features", "alpha"],
        ignore_index=True,
    )
