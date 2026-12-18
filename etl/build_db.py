"""Build data/arkansas.duckdb from the files in data/raw/.

Run:  python etl/build_db.py

Tables
  places        one row per county or municipality
  population    geoid, year, population            (long)
  demographics  one row per place                  (shares are 0-100)
  elections     county_fips, year, dem, gop, total (presidential)
Views
  place_summary one row per place with the numbers the table and map need
"""
import csv
import json
from collections import defaultdict
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "data" / "raw"
CENSUS = RAW / "census"
DB = ROOT / "data" / "arkansas.duckdb"
KM2_TO_SQMI = 0.386102
EST_YEARS = [2020, 2021, 2022, 2023, 2024, 2025]
CHANGE_BASE_YEAR = 2020          # "population change" is measured from here for every place
ACS_YEAR = 2024                  # last year of the ACS 5-year survey (2024 = 2020-2024)

SCHEMA = """
CREATE TABLE places (
    geoid        VARCHAR PRIMARY KEY,   -- 5-digit county FIPS or 7-digit place FIPS
    name         VARCHAR NOT NULL,
    kind         VARCHAR NOT NULL,      -- 'county' | 'city' | 'town'
    county_fips  VARCHAR NOT NULL,      -- a county's own FIPS; for a municipality, the county holding most of its people
    county_name  VARCHAR NOT NULL,
    other_counties VARCHAR,             -- other counties a municipality extends into, if any
    lat DOUBLE, lon DOUBLE, land_sqmi DOUBLE
);
CREATE TABLE population (geoid VARCHAR, year INTEGER, population INTEGER, PRIMARY KEY (geoid, year));
CREATE TABLE demographics (
    geoid VARCHAR PRIMARY KEY,
    -- ACS 5-year (see ACS_YEAR). Race groups are non-Hispanic, so the five shares add to 100.
    pct_white DOUBLE, pct_black DOUBLE, pct_hispanic DOUBLE, pct_asian DOUBLE, pct_other DOUBLE,
    median_age DOUBLE, pct_under18 DOUBLE, pct_65plus DOUBLE,
    -- ACS 5-year: income, poverty, education
    median_household_income INTEGER, per_capita_income INTEGER, poverty_rate DOUBLE, pct_bachelors DOUBLE
);
CREATE TABLE elections (county_fips VARCHAR, year INTEGER, dem INTEGER, gop INTEGER, total INTEGER,
                        PRIMARY KEY (county_fips, year));
CREATE TABLE sources (topic VARCHAR, covers VARCHAR, source VARCHAR, url VARCHAR);
"""

SUMMARY_VIEW = f"""
CREATE VIEW place_summary AS
WITH pop AS (
    SELECT geoid,
           arg_max(population, year) AS population, max(year) AS pop_year,
           max(population) FILTER (year = {CHANGE_BASE_YEAR}) AS base_population
    FROM population GROUP BY geoid
), latest AS (
    SELECT county_fips, max(year) AS election_year,
           arg_max(100.0 * (gop - dem) / total, year) AS gop_margin,
           arg_max(100.0 * gop / total, year) AS gop_pct,
           arg_max(100.0 * dem / total, year) AS dem_pct
    FROM elections GROUP BY county_fips
)
SELECT p.*, pop.population, pop.pop_year, pop.base_population, {CHANGE_BASE_YEAR} AS base_year,
       round(100.0 * (pop.population - pop.base_population) / nullif(pop.base_population, 0), 1) AS pop_change_pct,
       round(pop.population / nullif(p.land_sqmi, 0), 1) AS density,
       d.* EXCLUDE (geoid),
       l.election_year, round(l.gop_margin, 1) AS gop_margin,
       round(l.gop_pct, 1) AS gop_pct, round(l.dem_pct, 1) AS dem_pct
FROM places p
LEFT JOIN pop USING (geoid)
LEFT JOIN demographics d USING (geoid)
LEFT JOIN latest l USING (county_fips);
"""


def to_num(text):
    """'16,773' -> 16773.0 ; Census placeholders like '-' or '(X)' -> None."""
    try:
        return float(str(text).replace(",", ""))
    except ValueError:
        return None


def demo_row(total, white, black, hisp, asian, median_age, under18, over65):
    """Turn DP05 counts into the percentage columns (None where nobody lives there)."""
    if not total:
        return [None] * 5 + [median_age, None, None]
    share = lambda n: round(100 * n / total, 1)
    other = max(0.0, total - white - black - hisp - asian)
    return [share(white), share(black), share(hisp), share(asian), share(other),
            median_age, share(under18), share(over65)]


# ---------- counties ----------
def load_counties(con):
    counties = json.loads((RAW / "ar_counties.json").read_text())
    shapes = {f["id"]: f["properties"] for f in
              json.loads((RAW / "ar_counties.geojson").read_text())["features"]}
    for c in counties:
        fips = c["fips"]
        name = shapes[fips]["name"] + " County"
        con.execute("INSERT INTO places VALUES (?,?,?,?,?,?,?,?,?)",
                    [fips, name, "county", fips, name, None, c["latitude (deg)"], c["longitude (deg)"],
                     round(c["land_area (km^2)"] * KM2_TO_SQMI, 1)])
        con.executemany("INSERT INTO population VALUES (?,?,?)",
                        [[fips, int(y), int(n)] for y, n in c["population"].items()])
    return len(counties)


# ---------- population estimates (counties 2020-25, every city and town) ----------
def load_estimates(con):
    with open(CENSUS / "sub-est2025_5.csv", encoding="latin-1", newline="") as f:
        rows = list(csv.DictReader(f))
    county_names = dict(con.execute("SELECT geoid, name FROM places WHERE kind = 'county'").fetchall())
    years = lambda r: [int(r[f"POPESTIMATE{y}"]) for y in EST_YEARS]

    # A place can straddle county lines: SUMLEV 157 rows give each county's share of it.
    parts = defaultdict(list)
    for r in rows:
        if r["SUMLEV"] == "157":
            parts[r["PLACE"]].append((int(r["POPESTIMATE2025"]), r["STATE"] + r["COUNTY"]))

    n = 0
    for r in rows:
        if r["SUMLEV"] == "050":
            geoid = r["STATE"] + r["COUNTY"]
        elif r["SUMLEV"] == "162":
            geoid = r["STATE"] + r["PLACE"]
            name, _, kind = r["NAME"].rpartition(" ")   # "Heber Springs city" -> name, kind
            ranked = [fips for _, fips in sorted(parts[r["PLACE"]], reverse=True)]
            home, others = ranked[0], ranked[1:]
            con.execute("INSERT INTO places VALUES (?,?,?,?,?,?,?,?,?)",
                        [geoid, name, kind, home, county_names[home],
                         ", ".join(county_names[c] for c in others) or None, None, None, None])
            n += 1
        else:
            continue
        con.executemany("INSERT INTO population VALUES (?,?,?)",
                        [[geoid, y, p] for y, p in zip(EST_YEARS, years(r))])
    return n


def load_acs(con):
    """Survey figures for counties, cities and towns, from the extract etl/fetch_acs.py writes."""
    known = {r[0] for r in con.execute("SELECT geoid FROM places").fetchall()}
    n = 0
    with open(CENSUS / f"acs5_{ACS_YEAR}.csv", newline="") as f:
        for r in csv.DictReader(f):
            if r["geoid"] not in known:                 # the state row, and unincorporated communities
                continue
            v = {k: to_num(x) for k, x in r.items()}
            con.execute("INSERT INTO demographics VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        [r["geoid"]]
                        + demo_row(v["total"], v["white"], v["black"], v["hisp"], v["asian"],
                                   v["median_age"], v["under18"], v["over65"])
                        + [v["median_household_income"], v["per_capita_income"],
                           v["poverty_rate"], v["pct_bachelors"]])
            n += 1
    return n


def load_place_geography(con):
    """Land area and a centre point for each municipality, from the boundary file."""
    shapes = json.loads((RAW / "ar_places.geojson").read_text())["features"]
    for f in shapes:
        p = f["properties"]
        con.execute("UPDATE places SET land_sqmi = ?, lat = ?, lon = ? WHERE geoid = ?",
                    [p["land_sqmi"], p["lat"], p["lon"], f["id"]])
    return len(shapes)


def main():
    DB.unlink(missing_ok=True)
    con = duckdb.connect(str(DB))
    con.execute(SCHEMA)
    n_counties = load_counties(con)
    n_places = load_estimates(con)
    n_demo = load_acs(con)
    n_shapes = load_place_geography(con)
    con.execute(f"INSERT INTO elections SELECT * FROM read_csv('{RAW / 'ar_president.csv'}', "
                "types={'county_fips': 'VARCHAR'})")
    gh, cb = "https://github.com/", "https://www.census.gov/"
    con.executemany("INSERT INTO sources VALUES (?,?,?,?)", [
        ["Population, 2020-2025", "counties, cities and towns; July 1 estimates",
         "Census Bureau, Vintage 2025 subcounty population estimates", cb + "programs-surveys/popest.html"],
        ["Population, 2010-2019", "counties only; July 1 estimates",
         "JsonOfCounties (Census Bureau estimates)", gh + "evangambit/JsonOfCounties"],
        ["Race, ethnicity and age", f"counties, cities and towns; {ACS_YEAR - 4}-{ACS_YEAR} average",
         "Census Bureau, American Community Survey 5-year, tables B01001, B01002, B03002", "https://www.census.gov/programs-surveys/acs/data/summary-file.html"],
        ["Income and poverty", f"counties, cities and towns; {ACS_YEAR - 4}-{ACS_YEAR} average, {ACS_YEAR} dollars",
         "Census Bureau, American Community Survey 5-year, tables B19013, B19301, B17001", "https://www.census.gov/programs-surveys/acs/data/summary-file.html"],
        ["Education", f"counties, cities and towns; adults 25 and over, {ACS_YEAR - 4}-{ACS_YEAR} average",
         "Census Bureau, American Community Survey 5-year, table B15003", "https://www.census.gov/programs-surveys/acs/data/summary-file.html"],
        ["City and town boundaries", "2023 outlines and land area",
         "Census Bureau cartographic boundary file cb_2023_05_place_500k", cb + "geographies/mapping-files/time-series/geo/cartographic-boundary.html"],
        ["Presidential results", "2008-2024, county level", "tonmcg county-level results",
         gh + "tonmcg/US_County_Level_Election_Results_08-24"],
        ["County boundaries", "generalised outlines", "plotly datasets (Census cartographic boundaries)",
         gh + "plotly/datasets"],
    ])
    con.execute(SUMMARY_VIEW)
    print(f"{n_counties} counties, {n_places} municipalities ({n_shapes} with boundaries), "
          f"{n_demo} places with ACS {ACS_YEAR - 4}-{ACS_YEAR} survey data")
    print(con.sql("SELECT kind, count(*) n, sum(population) pop FROM place_summary GROUP BY kind ORDER BY kind"))
    con.close()


if __name__ == "__main__":
    main()
