"""Download ACS 5-year detailed tables and keep the Arkansas state, county and place rows.

Run:  python etl/fetch_acs.py 2024      (2024 = the 2020-2024 five-year survey)
Writes data/raw/census/acs5_<year>.csv, one row per geography, with exactly the
figures build_db.py needs. The source is the Census "table-based summary file",
which needs no API key. Each national table is 20-200 MB; it is streamed and only
the Arkansas rows are kept.

The figures are computed the same way the Census data-profile tables (DP02, DP03,
DP05) compute them from these detailed tables.
"""
import csv, sys, urllib.request
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "data" / "raw" / "census"
URL = "https://www2.census.gov/programs-surveys/acs/summary_file/{y}/table-based-SF/data/5YRData/acsdt5y{y}-{t}.dat"
PREFIXES = ("0400000US05", "0500000US05", "1600000US05")   # state, counties, places
TABLES = ["b01001", "b01002", "b03002", "b15003", "b17001", "b19013", "b19301"]
UNDER18 = [3, 4, 5, 6, 27, 28, 29, 30]                      # B01001 male + female age groups
OVER65 = [20, 21, 22, 23, 24, 25, 44, 45, 46, 47, 48, 49]
COLUMNS = ["geoid", "total", "white", "black", "hisp", "asian", "median_age", "under18", "over65",
           "median_household_income", "per_capita_income", "poverty_rate", "pct_bachelors"]


def fetch(year, table):
    """{geoid: {cell number: estimate}} for the Arkansas rows of one table."""
    url = URL.format(y=year, t=table)
    print("fetching", url)
    rows = {}
    with urllib.request.urlopen(url, timeout=600) as r:
        lines = (line.decode("latin-1") for line in r)
        header = next(lines).rstrip("\r\n").split("|")
        cells = [(i, int(h.rsplit("E", 1)[1])) for i, h in enumerate(header) if "_E" in h]
        for line in lines:
            if line.startswith(PREFIXES):
                f = line.rstrip("\r\n").split("|")
                rows[f[0].split("US")[1]] = {n: num(f[i]) for i, n in cells}
    return rows


def num(text):
    """Blank or a negative Census code (e.g. -666666666, 'not available') -> None."""
    try:
        v = float(text)
    except ValueError:
        return None
    return v if v >= 0 else None


def total(row, cells):
    return sum(row[i] for i in cells) if row else None


def pct(part, whole):
    return round(100 * part / whole, 1) if whole and part is not None else None


def main(year):
    t = {name: fetch(year, name) for name in TABLES}
    out = []
    for geoid in sorted(t["b03002"]):
        # A table leaves out a place it publishes nothing for (e.g. income in the smallest towns).
        get = lambda name: t[name].get(geoid, {})
        age, race, edu, pov = get("b01001"), get("b03002"), get("b15003"), get("b17001")
        out.append([geoid, race[1], race[3], race[4], race[12], race[6],
                    get("b01002").get(1),
                    total(age, UNDER18), total(age, OVER65),
                    get("b19013").get(1), get("b19301").get(1),
                    pct(pov.get(2), pov.get(1)),
                    pct(total(edu, (22, 23, 24, 25)), edu.get(1))])
    path = OUT / f"acs5_{year}.csv"
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(COLUMNS)
        w.writerows([[("" if v is None else int(v) if isinstance(v, float) and v.is_integer() else v)
                      for v in row] for row in out])
    print(f"{len(out)} rows -> {path}")


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 2024)
