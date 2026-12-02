"""Functions for the house offer analysis. analysis.ipynb imports this file.

Two methods give a "fair price" for a house:

- the rule of thumb (baseline): the zip code's median price per square foot
  times the house's square feet,
- the model: a linear regression on the log of the sale price.

Both get low and high estimates the same way, from how far their fair
prices were from real prices on training sales.

A third method, the quantile regression, fits the low estimate directly.
Since 2026-11-29 my offer is its 10% estimate: the price that only 10% of
similar houses sold below. The linear regression is the comparison.

Every choice in this file is written down in decisions.md.
"""

import hashlib
from pathlib import Path

import numpy as np
import pandas as pd
import statsmodels.api as sm
from scipy import stats

DATA_FILE = Path("data") / "fairfax_selected.csv"
# The file select_sales.py wrote on 2026-11-18. If the file changes, every
# number in the notebook can change, so the notebook stops when this differs.
EXPECTED_SHA256 = "822756ecb502bc589e8ec9b02c3426a2f01861bfe04e70818876e59bffc6c3d5"

# My choices. See decisions.md, entries dated 2026-11-18.
CUTOFF = "2026-03-01"          # sales on or after this date are test sales
WINDOW_START = "2025-03-01"    # both methods learn from this date up to the cutoff
MIN_ZIP_SALES = 30             # a zip code with fewer window sales is not used alone
OFFER_LEVELS = [0.05, 0.10, 0.25]                  # comfort levels I compare
ALL_LEVELS = [0.05, 0.10, 0.25, 0.50, 0.75, 0.90]  # cut points I read off
CLOSE_FROM = 0.95              # an offer from 95% to 100% of the price is "close"
POOLED_ZIP = "small zips"      # the name of the group of small zip codes
# My loss, in dollars. A dollar offered above the sale price counts 9, a
# dollar offered below it counts 1. 1 / (1 + 9) = 0.10, so the offer that
# makes this loss smallest is the 10% quantile of the sale price.
OVER_WEIGHT = 9
UNDER_WEIGHT = 1
HIGH_PRICE = 1_500_000         # the professor asked for houses above this
# The quantile regression is fitted at these levels: three offers to
# compare, the middle (50%), and the high estimate (90%).
QUANTILE_LEVELS = [0.05, 0.10, 0.25, 0.50, 0.90]
# The practice test uses training sales only. Methods learn from the 12
# months before PRACTICE_START and are scored on the sales from then on.
PRACTICE_LEARN_START = "2024-09-01"
PRACTICE_START = "2025-09-01"
PRICE_BANDS = [0, 750_000, HIGH_PRICE, np.inf]
PRICE_BAND_NAMES = ["under $750k", "$750k to $1.5M", "above $1.5M"]


# ---------------------------------------------------------------- data

def file_sha256(path):
    """Hash a file, to check it is the same file I analysed."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_sales(path=DATA_FILE, expected_sha256=EXPECTED_SHA256):
    """Read the selected sales. Stop if the file is not the expected one."""
    found = file_sha256(path)
    if found != expected_sha256:
        raise RuntimeError(
            f"{path} is not the file this analysis was made with.\n"
            f"  expected SHA-256 {expected_sha256}\n"
            f"  found    SHA-256 {found}\n"
            "Rebuild it with prepare_data.py and select_sales.py, or update "
            "the hash in house_model.py and data/README.md.")
    # Zip codes and parcel IDs stay text, so nothing is reformatted.
    sales = pd.read_csv(path, dtype={"parcel_id": str, "zip": str},
                        parse_dates=["sale_date"], low_memory=False)
    return add_helper_columns(sales)


def add_helper_columns(sales):
    """Add the columns both methods need. Each is known on the sale date."""
    out = sales.copy()
    out["price_per_sqft"] = out["price"] / out["living_area_sqft"]
    out["age"] = out["sale_year"] - out["year_built"]
    return out


def split_by_date(sales, cutoff=CUTOFF):
    """Older sales train, newer sales test. No random draw, so no seed."""
    is_test = sales["sale_date"] >= cutoff
    return sales[~is_test], sales[is_test]


def training_window(train, start=WINDOW_START):
    """The recent training sales both methods learn from.

    Why not all years: prices rose about 35% from 2020 to 2025. Old sales
    would pull every estimate down.
    """
    return train[train["sale_date"] >= start]


def practice_split(train, learn_start=PRACTICE_LEARN_START, start=PRACTICE_START):
    """A practice test made of training sales only.

    Why: settings must be fixed before the test sales are scored, so I
    need a place to try them that the test sales are not part of.
    """
    practice = train[train["sale_date"] >= start]
    learn = train[(train["sale_date"] >= learn_start) & (train["sale_date"] < start)]
    return learn, practice


def error_spread_by_size(sales, groups=5):
    """Why log price: compare the error spread of two very simple models.

    One predicts the price in dollars from the living area. The other
    predicts the log of the price from the log of the living area. The
    table shows the spread of their errors for small to large houses.
    """
    area = sales["living_area_sqft"].astype(float)
    in_dollars = sm.OLS(sales["price"], sm.add_constant(area)).fit()
    in_logs = sm.OLS(np.log(sales["price"]), sm.add_constant(np.log(area))).fit()
    fifth = pd.qcut(area, groups)
    table = pd.DataFrame({
        "sales": area.groupby(fifth, observed=True).size(),
        "error_spread_dollars": in_dollars.resid.groupby(fifth, observed=True).std(),
        "error_spread_log": in_logs.resid.groupby(fifth, observed=True).std(),
    })
    return table.rename_axis("living_area_sqft")


# ---------------------------------------------------------------- baseline

def fit_zip_medians(window, min_sales=MIN_ZIP_SALES):
    """Median price per square foot for each zip code, from the window.

    A zip code with few sales has a shaky median, so it is left out here
    and its houses get the county-wide median instead.
    """
    by_zip = window.groupby("zip")["price_per_sqft"].agg(["median", "size"])
    enough = by_zip[by_zip["size"] >= min_sales]
    return {"zip_median": enough["median"],
            "zip_sales": by_zip["size"],
            "county_median": window["price_per_sqft"].median()}


def baseline_fair_price(houses, medians):
    """Rule of thumb: the zip code's median price per square foot times square feet."""
    per_sqft = houses["zip"].map(medians["zip_median"]).fillna(medians["county_median"])
    return per_sqft * houses["living_area_sqft"]


# ---------------------------------------------------------------- model

def zip_groups(window, min_sales=MIN_ZIP_SALES):
    """The zip codes that get their own level in the model, largest first.

    The largest zip code is the reference: its effect is 0 and the other
    zip effects are measured against it.
    """
    counts = window["zip"].value_counts()
    return list(counts[counts >= min_sales].index)


def build_features(houses, zips):
    """Turn houses into the table of numbers the regression uses.

    One column per term of the model. A zip code that is small or was
    never seen in training goes to the pooled group.
    """
    features = pd.DataFrame({"intercept": 1.0}, index=houses.index)
    features["log_living_area"] = np.log(houses["living_area_sqft"])
    features["townhouse"] = (houses["property_type"] == "townhouse").astype(float)
    features["age"] = houses["age"].astype(float)
    features["bedrooms"] = houses["bedrooms"].astype(float)
    features["full_baths"] = houses["full_baths"].astype(float)
    # The county leaves half baths empty when there is none.
    features["half_baths"] = houses["half_baths"].fillna(0).astype(float)
    # Townhouses in condominium developments have no lot of their own. The
    # log lot is set to 0 for them and the marker column carries the level.
    lot_missing = houses["lot_sqft"].isna()
    features["log_lot"] = np.log(houses["lot_sqft"].where(~lot_missing, 1.0))
    features["lot_missing"] = lot_missing.astype(float)
    zip_group = houses["zip"].where(houses["zip"].isin(zips), POOLED_ZIP)
    for name in zips[1:] + [POOLED_ZIP]:   # zips[0] is the reference
        features["zip_" + name] = (zip_group == name).astype(float)
    return features


def fit_model(window):
    """Fit the regression on log price. Returns the zip list and the fit."""
    zips = zip_groups(window)
    result = sm.OLS(np.log(window["price"]), build_features(window, zips)).fit()
    return {"zips": zips, "result": result}


def model_fair_price(houses, model):
    """The model's middle estimate in dollars: e to the power of the fitted sum."""
    log_price = model["result"].predict(build_features(houses, model["zips"]))
    return np.exp(log_price)


def coefficient_table(model):
    """Every non-zip coefficient with its standard error, and its meaning in percent."""
    result = model["result"]
    table = pd.DataFrame({"coefficient": result.params, "standard_error": result.bse})
    table = table[~table.index.str.startswith("zip_")]
    # For a yes/no or count feature, one more unit multiplies the price by
    # e^coefficient. The two log features are read per 10% instead.
    table["percent_effect"] = 100 * (np.exp(table["coefficient"]) - 1)
    for name in ["log_living_area", "log_lot"]:
        table.loc[name, "percent_effect"] = 100 * (1.10 ** table.loc[name, "coefficient"] - 1)
    table.loc["intercept", "percent_effect"] = np.nan
    return table


def zip_effect_table(model, zips_to_show):
    """Zip effects against the reference zip code, for a few zip codes."""
    result = model["result"]
    rows = []
    for name in zips_to_show:
        column = "zip_" + name
        if name == model["zips"][0]:
            rows.append({"zip": name, "coefficient": 0.0, "standard_error": np.nan})
        elif column in result.params.index:
            rows.append({"zip": name, "coefficient": result.params[column],
                         "standard_error": result.bse[column]})
    table = pd.DataFrame(rows).set_index("zip")
    table["percent_vs_reference"] = 100 * (np.exp(table["coefficient"]) - 1)
    return table


def worked_example(one_house, model):
    """Each term of the model sum for one house: value, coefficient, product.

    `one_house` is a table with a single row.
    """
    values = build_features(one_house, model["zips"]).iloc[0]
    params = model["result"].params
    used = values[values != 0].index
    table = pd.DataFrame({"value": values[used], "coefficient": params[used]})
    table["value_x_coefficient"] = table["value"] * table["coefficient"]
    return table


# ---------------------------------------------------------------- quantile regression

def fit_quantile_model(window, levels=OFFER_LEVELS):
    """Fit one quantile regression on log price for each level.

    Same features and same zip groups as the linear regression, so the
    only difference between the two models is how the low estimate is
    made. Here each feature can move the low estimate itself, so the
    discount can be wider where prices spread more.
    """
    zips = zip_groups(window)
    features = build_features(window, zips)
    log_price = np.log(window["price"])
    fits = {level: sm.QuantReg(log_price, features).fit(q=level) for level in levels}
    return {"zips": zips, "fits": fits}


def quantile_estimate(houses, qmodel, level):
    """The price a house sells below with chance `level`, in dollars.

    The 10% point of the log price, turned back with e to the power, is
    the 10% point of the price. Sorting prices or their logs gives the
    same order.
    """
    log_quantile = qmodel["fits"][level].predict(build_features(houses, qmodel["zips"]))
    return np.exp(log_quantile)


def worked_quantile_example(one_house, qmodel, level=0.10):
    """Each term of one quantile line for one house: value, coefficient, product.

    The same table as `worked_example`, with the coefficients of the line
    my offer comes from. The sum of the last column is the log of the estimate.
    """
    values = build_features(one_house, qmodel["zips"]).iloc[0]
    params = qmodel["fits"][level].params
    used = values[values != 0].index
    table = pd.DataFrame({"value": values[used], "coefficient": params[used]})
    table["value_x_coefficient"] = table["value"] * table["coefficient"]
    return table


def quantile_offers(houses, qmodel, levels=OFFER_LEVELS):
    """One column of offers per comfort level, from the quantile model."""
    return pd.DataFrame({level: quantile_estimate(houses, qmodel, level) for level in levels})


def cut_point_offers(fair_price, property_type, cut_points, levels=OFFER_LEVELS):
    """One column of offers per comfort level, from a fair price and cut points."""
    return pd.DataFrame({level: estimate_at_level(fair_price, property_type, cut_points, level)
                         for level in levels})


def count_crossings(offers):
    """How many houses have a lower level's estimate above a higher level's.

    Each level is fitted on its own, so nothing forces the 5% estimate to
    stay below the 10% estimate. This counts where it does not.
    """
    levels = sorted(offers.columns)
    return {f"{low:.0%} above {high:.0%}": int((offers[low] > offers[high]).sum())
            for low, high in zip(levels[:-1], levels[1:])}


# ---------------------------------------------------------------- low and high estimates

def fit_cut_points(price, fair_price, property_type, levels=ALL_LEVELS):
    """How far real prices were from the fair price, as ratios, by house type.

    The ratio is real price / fair price. The 10% cut point is the ratio
    that 10% of training sales fall below. Why by type: townhouses are
    more alike than single family houses, so their ratios spread less.
    """
    ratio = price / fair_price
    table = ratio.groupby(property_type).quantile(levels).unstack()
    table.columns = [float(level) for level in table.columns]
    return table


def estimate_at_level(fair_price, property_type, cut_points, level):
    """The price a house falls below with chance `level`, by this method.

    It is the fair price times the cut point for the house's type. Level
    0.10 is my offer. Levels 0.10 and 0.90 are the ends of the 80% range.
    """
    return fair_price * property_type.map(cut_points[level])


# ---------------------------------------------------------------- scoring

def typical_miss(fair_price, price):
    """Median distance between the fair price and the real price."""
    miss = (fair_price - price).abs()
    return {"median_miss_dollars": miss.median(),
            "median_miss_percent": 100 * (miss / price).median()}


def score_offers(offer, price):
    """Score offers against recorded sale prices, in the units of my decision.

    Overpaid: the offer is above the sale price. Close: the offer is from
    95% to 100% of the sale price. This simplifies real bidding.

    The recorded sale price is the highest bid. An offer below it lost the
    house, so none of these numbers is a share of houses bought.

    Loss for one house = 9 x dollars the offer is above the price
                       + 1 x dollars the offer is below the price.
    Only one of the two terms is not zero for any one house.
    """
    overpaid = offer > price
    close = (offer >= CLOSE_FROM * price) & (offer <= price)
    dollars_over = (offer - price)[overpaid]
    dollars_under = (price - offer)[~overpaid]
    count = len(price)
    loss = OVER_WEIGHT * dollars_over.sum() + UNDER_WEIGHT * dollars_under.sum()
    return {
        "sales": count,
        "overpaid_count": int(overpaid.sum()),
        "overpaid_percent": 100 * overpaid.mean(),
        "avg_dollars_over_when_overpaid": dollars_over.mean() if overpaid.any() else 0.0,
        "avg_dollars_over_all_offers": dollars_over.sum() / count,
        "close_count": int(close.sum()),
        "close_percent": 100 * close.mean(),
        "median_offer_percent_of_price": 100 * (offer / price).median(),
        "avg_dollars_under_all_offers": dollars_under.sum() / count,
        "avg_loss_per_house": loss / count,
    }


def score_method(houses, fair_price, cut_points, levels=OFFER_LEVELS):
    """One row of scores per comfort level, for one method."""
    rows = {}
    for level in levels:
        offer = estimate_at_level(fair_price, houses["property_type"], cut_points, level)
        rows[f"{level:.0%}"] = score_offers(offer, houses["price"])
    return pd.DataFrame(rows).T.rename_axis("comfort_level")


def score_by_group(houses, fair_price, cut_points, groups, level=0.10):
    """The same scores at one comfort level, split by a grouping column."""
    offer = estimate_at_level(fair_price, houses["property_type"], cut_points, level)
    rows = {}
    for name, index in houses.groupby(groups, observed=True).groups.items():
        row = score_offers(offer[index], houses.loc[index, "price"])
        row.update(typical_miss(fair_price[index], houses.loc[index, "price"]))
        rows[name] = row
    return pd.DataFrame(rows).T


def score_offer_table(offers, price):
    """One row of scores per comfort level, for offers given directly.

    `offers` has one column per level. The quantile model has no cut
    points, so its offers come in this way.
    """
    rows = {f"{level:.0%}": score_offers(offers[level], price) for level in offers.columns}
    return pd.DataFrame(rows).T.rename_axis("comfort_level")


def score_offers_by_group(offer, price, groups):
    """The scores of one column of offers, split by a grouping column."""
    rows = {name: score_offers(offer[index], price[index])
            for name, index in groups.groupby(groups, observed=True).groups.items()}
    return pd.DataFrame(rows).T


def high_price_marks(houses, linear_fair_price, limit=HIGH_PRICE):
    """Mark houses above the limit in two ways.

    By the linear model's middle estimate: known before the sale, so this
    is the group I can recognise on a real listing. By sale price: the
    literal reading, but it uses the answer, and a house that sold high
    is less likely to have an offer above its price.
    """
    return pd.DataFrame({"by_middle_estimate": linear_fair_price > limit,
                         "by_sale_price": houses["price"] > limit})


def readable_scores(scores):
    """The same scores as text, with the count next to every share.

    The names say what was counted. An offer below the sale price lost
    the house, so no column is a share of houses bought.
    """
    sales = scores["sales"].astype(int)
    return pd.DataFrame({
        "offer above the sale price": [f"{int(n):,} of {s:,} ({p:.1f}%)" for n, s, p in
                     zip(scores["overpaid_count"], sales, scores["overpaid_percent"])],
        "avg $ above, when above": scores["avg_dollars_over_when_overpaid"].map("{:,.0f}".format),
        "avg loss per house": scores["avg_loss_per_house"].map("{:,.0f}".format),
        "offer within 5% below the sale price": [f"{int(n):,} of {s:,} ({p:.1f}%)" for n, s, p in
                         zip(scores["close_count"], sales, scores["close_percent"])],
        "median offer, % of price": scores["median_offer_percent_of_price"].map("{:.1f}%".format),
    }, index=scores.index)


# ---------------------------------------------------------------- three methods side by side

def fit_three_methods(learn, levels=QUANTILE_LEVELS):
    """Fit the rule of thumb, the linear regression, and the quantile regression.

    Everything is learned from `learn` only: medians, coefficients, cut points.
    """
    medians = fit_zip_medians(learn)
    model = fit_model(learn)
    kind = learn["property_type"]
    return {"medians": medians,
            "baseline_cuts": fit_cut_points(learn["price"], baseline_fair_price(learn, medians), kind),
            "model": model,
            "model_cuts": fit_cut_points(learn["price"], model_fair_price(learn, model), kind),
            "qmodel": fit_quantile_model(learn, levels)}


def three_method_offers(fitted, houses, levels=OFFER_LEVELS):
    """The offers of the three methods for the same houses, one table each."""
    kind = houses["property_type"]
    rule = baseline_fair_price(houses, fitted["medians"])
    linear = model_fair_price(houses, fitted["model"])
    return {"rule of thumb": cut_point_offers(rule, kind, fitted["baseline_cuts"], levels),
            "linear regression": cut_point_offers(linear, kind, fitted["model_cuts"], levels),
            "quantile regression": quantile_offers(houses, fitted["qmodel"], levels)}


def compare_methods(offers, price):
    """Readable scores for every method at every comfort level, level by level."""
    tables = {name: readable_scores(score_offer_table(table, price)) for name, table in offers.items()}
    stacked = pd.concat(tables, names=["method"]).swaplevel()
    levels = next(iter(offers.values())).columns
    return stacked.loc[[(f"{level:.0%}", name) for level in levels for name in offers]]


def compare_groups(offers, price, groups, level=0.10):
    """Readable scores at one comfort level for every method, split by a grouping column."""
    tables = {name: readable_scores(score_offers_by_group(table[level], price, groups))
              for name, table in offers.items()}
    stacked = pd.concat(tables, names=["method", "group"]).swaplevel()
    return stacked.sort_index(level="group", sort_remaining=False)


def high_price_labels(marks, column, limit=HIGH_PRICE):
    """Turn one yes/no column of `high_price_marks` into group names for a table."""
    names = {True: f"above ${limit:,}", False: f"${limit:,} or less"}
    return marks[column].map(names)


def price_band_table(offers, price, property_type, linear_fair_price, level=0.10):
    """How often each method's offer was above the sale price, by type and price band.

    The band is by the linear model's middle estimate, which is known
    before the sale. This shows where the two discounts differ.
    """
    band = pd.cut(linear_fair_price, PRICE_BANDS, labels=PRICE_BAND_NAMES)
    keys = [property_type, band.rename("band")]
    table = pd.DataFrame({"sales": price.groupby(keys, observed=True).size()})
    for name, offer_table in offers.items():
        above = (offer_table[level] > price).groupby(keys, observed=True)
        table[name] = [f"{int(n)} ({100 * share:.1f}%)" for n, share in zip(above.sum(), above.mean())]
    return table


def quantile_coefficient_table(model, qmodel, levels=(0.10, 0.50, 0.90)):
    """The non-zip coefficients of the linear regression next to the quantile ones.

    A coefficient that is smaller at 10% than at 90% means the feature
    widens the range from the low to the high estimate.
    """
    table = pd.DataFrame({"linear (middle)": model["result"].params})
    for level in levels:
        table[f"quantile {level:.0%}"] = qmodel["fits"][level].params
    return table[~table.index.str.startswith("zip_")]


def low_middle_high(houses, fitted):
    """Low (10%), middle, and high (90%) estimates of both models for some houses."""
    kind = houses["property_type"]
    fair = model_fair_price(houses, fitted["model"])
    cuts, qmodel = fitted["model_cuts"], fitted["qmodel"]
    return pd.DataFrame({
        ("linear regression", "low 10%"): estimate_at_level(fair, kind, cuts, 0.10),
        ("linear regression", "middle"): fair,
        ("linear regression", "high 90%"): estimate_at_level(fair, kind, cuts, 0.90),
        ("quantile regression", "low 10%"): quantile_estimate(houses, qmodel, 0.10),
        ("quantile regression", "middle 50%"): quantile_estimate(houses, qmodel, 0.50),
        ("quantile regression", "high 90%"): quantile_estimate(houses, qmodel, 0.90),
    })


# ---------------------------------------------------------------- calibration, Beta ranges, noise

def beta_interval(successes, trials, mass=0.95):
    """Range for a true share after seeing `successes` out of `trials`.

    Start from a uniform prior, Beta(1, 1): every share from 0 to 1 is
    equally likely before the data. After the data it is
    Beta(1 + successes, 1 + failures). Returns the middle `mass` of it.
    I use the middle 95%, the most common choice.
    """
    tail = (1 - mass) / 2
    posterior = stats.beta(1 + successes, 1 + trials - successes)
    return posterior.ppf(tail), posterior.ppf(1 - tail)


def beta_range_table(counts, target=0.10):
    """One Beta range per row, from counts of yes out of all.

    `counts` maps a row name to (yes, all). The last column says whether
    the share I aimed at is inside the range. If it is outside, the gap
    is more than the luck of this sample.
    """
    rows = {}
    for name, (yes, total) in counts.items():
        low, high = beta_interval(yes, total)
        rows[name] = {"count": f"{yes:,} of {total:,}",
                      "share": f"{100 * yes / total:.1f}%",
                      "95% range": f"{100 * low:.1f}% to {100 * high:.1f}%",
                      f"{target:.0%} inside": "yes" if low <= target <= high else "no"}
    return pd.DataFrame(rows).T


def linear_estimates(houses, fitted, levels=QUANTILE_LEVELS):
    """The linear regression's estimates at several levels, from its cut points."""
    fair = model_fair_price(houses, fitted["model"])
    return cut_point_offers(fair, houses["property_type"], fitted["model_cuts"], levels)


def calibration_of_estimates(estimates, price, low=0.10, high=0.90):
    """How often the sale price was below each estimate, and inside the range.

    `estimates` has one column per level. A price below the estimate is
    the same event as "the offer is above the sale price", so the 10% row
    agrees with the scores. Honest estimates match their level.
    """
    rows = {}
    for level in estimates.columns:
        below = estimates[level] > price
        rows[f"price below the {level:.0%} estimate"] = {
            "should be": f"{level:.0%}", "count": int(below.sum()), "sales": len(price)}
    inside = (price >= estimates[low]) & (price <= estimates[high])
    rows[f"price from the {low:.0%} to the {high:.0%} estimate"] = {
        "should be": f"{high - low:.0%}", "count": int(inside.sum()), "sales": len(price)}
    return pd.DataFrame(rows).T


def calibration_side_by_side(tables):
    """Several calibration tables next to each other, as "count of sales (share)"."""
    first = next(iter(tables.values()))
    out = pd.DataFrame({"should be": first["should be"]})
    for name, table in tables.items():
        out[name] = [f"{int(n):,} of {int(s):,} ({100 * n / s:.1f}%)"
                     for n, s in zip(table["count"], table["sales"])]
    return out


def period_row(houses, middle, offer=None):
    """One period of sales: price level, and how the model sat against it.

    Price divided by the middle estimate compares each house with similar
    houses, so it does not move when the mix of houses sold changes. The
    median price per square foot does move with the mix.
    """
    row = {"sales": f"{len(houses):,}",
           "median $ per sq ft": f"{houses['price_per_sqft'].median():.0f}",
           "median price / middle estimate": f"{(houses['price'] / middle).median():.3f}",
           "offer above the sale price": ""}
    if offer is not None:
        above = offer > houses["price"]
        row["offer above the sale price"] = f"{int(above.sum())} ({100 * above.mean():.1f}%)"
    return row


def drift_table(window, test, qmodel, level=0.10):
    """The learning window by quarter, then each test month: did the price level move?

    The model has no term for the sale date. If prices sit above the
    window's level, real prices are above the middle estimate and my
    offers are above the sale price less often than I aimed for.
    """
    window_middle = quantile_estimate(window, qmodel, 0.50)
    rows = {"learning window, all": period_row(window, window_middle)}
    for quarter, part in window.groupby(window["sale_date"].dt.to_period("Q")):
        rows[f"learning window {quarter}"] = period_row(part, window_middle[part.index])
    middle = quantile_estimate(test, qmodel, 0.50)
    offer = quantile_estimate(test, qmodel, level)
    for month, part in test.groupby(test["sale_date"].dt.to_period("M")):
        rows[f"test {month}"] = period_row(part, middle[part.index], offer[part.index])
    rows["test, all months"] = period_row(test, middle, offer)
    return pd.DataFrame(rows).T


def monthly_ratio(window, test, qmodel):
    """Median of price / middle estimate for each month, window and test.

    Why by month: the plot of these values shows whether the gap between
    real prices and the model follows the season. One row per month.
    """
    parts = []
    for period, houses in [("learning window", window), ("test sales", test)]:
        ratio = houses["price"] / quantile_estimate(houses, qmodel, 0.50)
        month = houses["sale_date"].dt.to_period("M").dt.to_timestamp()
        table = ratio.groupby(month).agg(sales="size", median_ratio="median")
        table["period"] = period
        parts.append(table)
    return pd.concat(parts).rename_axis("month")


def zip_size_groups(houses, medians, few=100):
    """Label each house by how many learning window sales its zip code had.

    Why: an estimate for a zip code with few sales rests on less data.
    That is noise, and it should shrink with more sales.
    """
    window_sales = houses["zip"].map(medians["zip_sales"]).fillna(0)
    names = {True: f"zip codes with fewer than {few} window sales", False: f"zip codes with {few} or more"}
    return (window_sales < few).map(names)


def above_counts_by_group(offer, price, groups):
    """(offers above the sale price, all offers) for each group, for `beta_range_table`."""
    above = (offer > price).groupby(groups)
    return {name: (int(yes), int(total)) for name, yes, total in
            zip(above.sum().index, above.sum(), above.size())}


# ---------------------------------------------------------------- simulation check

SIMULATION_SEED = 600          # the seed for the fake prices, also in the notebook text


def simulate_prices(window, model, seed=SIMULATION_SEED):
    """Fake prices for the real houses, from a model whose numbers I know.

    Fake log price = the fitted sum for the house + bell-curve noise with
    the linear regression's error spread. Why: if I refit on these prices
    I know which coefficients I should get back.
    """
    result = model["result"]
    spread = np.sqrt(result.mse_resid)
    noise = np.random.default_rng(seed).normal(0.0, spread, len(window))
    fake = window.copy()
    fake["price"] = np.exp(result.fittedvalues + noise)
    return fake, spread


def low_line_shift(spread, level=0.10):
    """How far below the middle the true low line sits in the fake data.

    With bell-curve noise, 10% of values fall more than 1.2816 spreads
    below the middle. So the true 10% line is the middle line with its
    intercept lowered by 1.2816 x spread.
    """
    return stats.norm.ppf(level) * spread


def recovery_table(model, fake_model, fake_qmodel, spread, names, level=0.10):
    """True coefficients next to the ones the refits found on the fake prices."""
    truth = model["result"].params
    linear, low = fake_model["result"], fake_qmodel["fits"][level]
    true_low = truth.copy()
    true_low["intercept"] = truth["intercept"] + low_line_shift(spread, level)
    table = pd.DataFrame({
        "true, middle line": truth, "refit, linear": linear.params,
        "standard error": linear.bse,
        f"true, {level:.0%} line": true_low, f"refit, {level:.0%} quantile": low.params,
        "standard error ": low.bse})
    return table.loc[names]


def low_over_middle_by_band(low, middle):
    """Median of low estimate / middle estimate, by price band of the middle.

    Why: with one error spread for all houses this ratio is the same in
    every band. If it falls with price, prices spread more for expensive
    houses.
    """
    band = pd.cut(middle, PRICE_BANDS, labels=PRICE_BAND_NAMES)
    return (low / middle).groupby(band, observed=True).agg(houses="size", low_over_middle="median")


# ---------------------------------------------------------------- decision and limits

def offer_for(one_house, qmodel, level=0.10, **changes):
    """The offer for one house after changing some of its features.

    `changes` maps a column to a function of the old value, for example
    living_area_sqft=lambda area: 1.10 * area.
    """
    changed = one_house.copy()
    for column, change in changes.items():
        changed[column] = change(changed[column])
    return quantile_estimate(changed, qmodel, level).iloc[0]


def offer_moves(one_house, qmodel, cases):
    """How the offer for one house moves, one row per case.

    `cases` maps a row name to (level, changes). The first row is the
    reference the other rows are compared with.
    """
    offers = pd.Series({name: offer_for(one_house, qmodel, level, **changes)
                        for name, (level, changes) in cases.items()})
    start = offers.iloc[0]
    return pd.DataFrame({"offer_dollars": offers, "change_dollars": offers - start,
                         "change_percent": 100 * (offers / start - 1)})


def value_of_less_wrong(loss_per_house, mine="quantile regression"):
    """What the offer method is worth per house, in the units of my loss.

    The loss of another method minus the loss of mine. A perfect
    prediction has loss 0, so my own loss is the most a better model or
    more data could still be worth.
    """
    rows = {f"against the {name}": other - loss_per_house[mine]
            for name, other in loss_per_house.items() if name != mine}
    rows["still to gain (a perfect prediction has loss 0)"] = loss_per_house[mine]
    return pd.Series(rows, name="loss per house")


def recovered_count(true_params, refit, within=2.0):
    """How many refitted coefficients are within `within` standard errors of the truth.

    Why: with 50 coefficients a few land further away by chance alone.
    About 95 in 100 should be within two standard errors.
    """
    distance = ((refit.params - true_params) / refit.bse).abs()
    return int((distance <= within).sum()), len(distance)


# ---------------------------------------------------------------- live listings

LISTING_YEAR = 2026            # the year I looked at the listings, used for the age


def listing_houses(listings, year=LISTING_YEAR):
    """Give hand-typed listings the columns the methods need.

    A listing has no sale price, so there is no price per square foot.
    The age is counted to the year of the listing, as it is counted to
    the year of the sale for a real sale.
    """
    out = listings.copy()
    out["zip"] = out["zip"].astype(str)
    out["age"] = year - out["year_built"]
    return out


def value_listings(listings, fitted, level=0.10):
    """For each listing: the rule of thumb, my three estimates, and the flag.

    Flagged means the asking price is below my low estimate. The linear
    regression's low estimate is shown only for comparison.
    """
    houses = listing_houses(listings)
    medians, qmodel = fitted["medians"], fitted["qmodel"]
    kind = houses["property_type"]
    low = quantile_estimate(houses, qmodel, level)
    linear_low = estimate_at_level(model_fair_price(houses, fitted["model"]), kind,
                                   fitted["model_cuts"], level)
    table = pd.DataFrame({
        "asking_price": houses["asking_price"],
        "zip_median_per_sqft": houses["zip"].map(medians["zip_median"]).fillna(medians["county_median"]),
        "zip_window_sales": houses["zip"].map(medians["zip_sales"]).fillna(0).astype(int),
        "rule_of_thumb": baseline_fair_price(houses, medians),
        "low_10": low,
        "middle_50": quantile_estimate(houses, qmodel, 0.50),
        "high_90": quantile_estimate(houses, qmodel, 0.90),
        "linear_low_10": linear_low,
        "asking_over_low": houses["asking_price"] / low,
    })
    table["flagged"] = np.where(table["asking_price"] < table["low_10"], "yes", "no")
    return table
