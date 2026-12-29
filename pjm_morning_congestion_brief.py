"""
PJM Morning Congestion Brief  -  Wilkinson Solar LLC (Beaufort County, NC)
===========================================================================
Pulls hourly Day-Ahead and Real-Time LMPs (with the congestion and loss
components) for the plant's PJM node and for a reference hub, then writes a
one-page Morning Congestion Brief (PDF, HTML, Word) for the next operating day.

One command, every morning, no code edits:

    python pjm_morning_congestion_brief.py

Options:
    python pjm_morning_congestion_brief.py --date 2026-12-15     # brief for a specific operating day
    python pjm_morning_congestion_brief.py --days 45             # longer look-back (default 30)
    python pjm_morning_congestion_brief.py --csv-dir data/manual # use CSVs exported by hand from Data Miner 2
    python pjm_morning_congestion_brief.py --sample              # bundled real data, no key needed
    python pjm_morning_congestion_brief.py --demo                # synthetic data, to test the layout offline

Data access: prices come from the GridStatus API (https://www.gridstatus.io).
Put your key in the .env file next to this script as GRIDSTATUS_API_KEY=...
(open .env in VS Code, paste, save). See README.md.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import requests

# ============================================================
#  CONFIG  (change here, or override with environment variables)
# ============================================================
HERE = Path(__file__).resolve().parent

PLANT_LABEL       = "Wilkinson Solar"
PLANT_DESCRIPTION = "Wilkinson Solar LLC · Pantego, Beaufort Co., NC · EIA plant 58468 · DOM zone"
# Wilkinson's node, found in PJM's pnode list on 13 Dec 2026:
#   2156111889  "TERRA   34.5 KV WILKSNSP"  BUS / GEN / DOM, active since 19 May 2021
#   (it replaced 2156109185 "TERRA 13.8 KV WILKSNSP", retired the same day)
PLANT_PNODE_ID    = os.getenv("PLANT_PNODE_ID", "2156111889")     # empty it in .env to search by name instead
PLANT_NAME_SEARCH = os.getenv("PLANT_NAME_SEARCH", "WILKSNSP")    # PJM abbreviates Wilkinson Solar as WILKSNSP
PLANT_ZONE        = os.getenv("PLANT_ZONE", "DOM")                # Beaufort Co. NC sits in Dominion's zone

HUB_LABEL    = "Western Hub"
HUB_PNODE_ID = int(os.getenv("HUB_PNODE_ID", "51288"))            # PJM WESTERN HUB

PROXY_LABEL    = "Dominion Hub"                                   # used only if the plant node cannot be found
PROXY_NAME     = "DOMINION HUB"                                  # pnode 35010337

LOOKBACK_DAYS = 30
SOLAR_HE      = list(range(9, 18))    # hour-ending 9..17 EPT: the hours a December solar plant actually produces
ONPEAK_HE     = list(range(8, 24))    # PJM on-peak: HE8..HE23, weekdays
CONGESTED_THRESHOLD = 5.0             # $/MWh gap in congestion component that we call "congested"

OUT_DIR   = HERE / "output"
DATA_DIR  = Path(os.getenv("BRIEF_DATA_DIR", HERE / "data"))   # tests point this at a temp folder
NODE_CACHE = DATA_DIR / "nodes.json"

NAVY = "00214F"
GOLD = "BD8D40"
SALMON = "D9705F"      # byline
SHADE = "F4EEE3"       # alternate table rows
RISK_RED = "A33B2B"    # high-risk hours on the chart
FONT = "Calibri"
BYLINE = os.getenv("BRIEF_BYLINE", "Leonardo Quai for MN8 Energy")   # line under the title; empty it to hide

# ============================================================
#  CONSTANTS  (GridStatus API: https://docs.gridstatus.io)
# ============================================================
API_BASE  = os.getenv("GRIDSTATUS_API_BASE", "https://api.gridstatus.io/v1")
FEED_DA   = "pjm_lmp_day_ahead_hourly"   # PJM day-ahead hourly LMPs
FEED_RT   = "pjm_lmp_real_time_hourly"   # PJM real-time hourly LMPs (settlement-verified, lags a few days)
FEED_RT5  = "pjm_lmp_real_time_5_min"    # PJM real-time 5-minute LMPs: fills the last few days
# GridStatus Basic plan: 1 request/second, 30/minute. 2.1 s between calls stays under both.
MIN_SECONDS_BETWEEN_CALLS = float(os.getenv("GRIDSTATUS_MIN_INTERVAL", "2.1"))
ROWS_PER_PAGE = 50000
GS_COLUMNS = "interval_start_utc,location_id,location,lmp,energy,congestion,loss"

_last_call = [0.0]

# Data-quality ledger: filled while loading, printed to the console and summarised on the brief.
QA: dict = {}


def reset_qa() -> None:
    QA.clear()
    QA.update({"superseded_rows": 0, "duplicate_rows": 0, "notes": [], "rt_trimmed": []})


reset_qa()


# ============================================================
#  AUTH  (GridStatus: one API key, sent as the x-api-key header)
# ============================================================
PLACEHOLDER_KEYS = {"", "your_gridstatus_api_key", "paste_your_key_here"}


def load_dotenv(path: Path = HERE / ".env") -> None:
    """Tiny .env reader so you don't need python-dotenv."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def save_key_to_env(key: str, path: Path = HERE / ".env") -> None:
    """Write GRIDSTATUS_API_KEY into .env next to this script, replacing any old value."""
    lines = path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []
    lines = [l for l in lines if not l.strip().startswith("GRIDSTATUS_API_KEY=")]
    lines.append(f"GRIDSTATUS_API_KEY={key}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)   # readable only by you
    except OSError:
        pass


def get_api_key() -> str:
    key = os.getenv("GRIDSTATUS_API_KEY", "").strip()
    if key in PLACEHOLDER_KEYS and sys.stdin.isatty():
        # First run: ask once, then remember it in .env so later runs (and the scheduler) just work.
        print("\nNo GridStatus API key saved yet. Find it at https://www.gridstatus.io (Settings > API).")
        key = input("Paste your GridStatus API key and press Enter: ").strip().strip('"').strip("'")
        if key and key not in PLACEHOLDER_KEYS:
            save_key_to_env(key)
            os.environ["GRIDSTATUS_API_KEY"] = key
            print(f"Saved. You won't be asked again (key stored in {HERE / '.env'}).\n")
    if key in PLACEHOLDER_KEYS:
        sys.exit(
            "\nERROR: no GridStatus API key found.\n"
            "  1. Sign in at https://www.gridstatus.io and copy your API key (Settings > API).\n"
            "  2. In VS Code, open the file .env in this folder and paste it after GRIDSTATUS_API_KEY=\n"
            "     (no .env yet? copy .env.example to .env first). Save the file and run again.\n"
            "  Or, without a key: python pjm_morning_congestion_brief.py --sample\n"
        )
    return key


# ============================================================
#  DOWNLOAD
# ============================================================
class ApiError(Exception):
    pass


def gs_get(dataset: str, params: dict, key: str) -> list[dict]:
    """Query a GridStatus dataset, following cursor pages, retrying, and respecting the rate limit."""
    rows: list[dict] = []
    cursor = ""
    while True:
        p = dict(params, page_size=ROWS_PER_PAGE, cursor=cursor, return_format="json", json_schema="array-of-objects")
        for attempt in range(5):
            wait = MIN_SECONDS_BETWEEN_CALLS - (time.time() - _last_call[0])
            if wait > 0:
                time.sleep(wait)
            try:
                resp = requests.get(f"{API_BASE}/datasets/{dataset}/query", params=p, timeout=120,
                                    headers={"x-api-key": key, "Accept": "application/json"})
            except (requests.ConnectionError, requests.Timeout):
                _last_call[0] = time.time()
                if attempt == 4:
                    raise
                time.sleep(5 * (attempt + 1))
                continue
            _last_call[0] = time.time()
            if (resp.status_code == 429 or resp.status_code >= 500) and attempt < 4:
                time.sleep(5 * (attempt + 1))   # rate-limited or server-side error: back off and retry
                continue
            break
        if resp.status_code in (401, 403):
            raise ApiError(f"HTTP {resp.status_code}: GridStatus rejected the API key (wrong, expired, or this dataset "
                           f"is not on your plan). Check GRIDSTATUS_API_KEY in .env")
        if resp.status_code == 429:
            raise ApiError("HTTP 429: GridStatus rate limit or monthly row quota reached")
        resp.raise_for_status()
        body = resp.json()
        data = body.get("data", [])
        if data and isinstance(data[0], list):           # array-of-arrays fallback
            cols = [c["name"] if isinstance(c, dict) else c for c in body.get("meta", {}).get("columns", [])] or GS_COLUMNS.split(",")
            data = [dict(zip(cols, r)) for r in data]
        rows.extend(data)
        meta = body.get("meta") or {}
        cursor = meta.get("cursor")
        if not data or not meta.get("hasNextPage") or not cursor:
            return rows


def utc_range(d0: date, d1: date) -> tuple[str, str]:
    """Eastern operating days d0..d1 (inclusive) as a UTC [start, end) pair. Correct on 23- and 25-hour days."""
    a = pd.Timestamp(d0, tz="America/New_York").tz_convert("UTC")
    b = pd.Timestamp(d1 + timedelta(days=1), tz="America/New_York").tz_convert("UTC")
    return a.isoformat(), b.isoformat()


def _to_dataminer(rows: list[dict], market: str) -> list[dict]:
    """GridStatus column names -> the Data Miner names the rest of the pipeline (and the CSV exports) use."""
    sfx = "da" if market == "DA" else "rt"
    return [{
        "datetime_beginning_utc": r.get("interval_start_utc"),
        "pnode_id": r.get("location_id"),
        "pnode_name": r.get("location"),
        f"total_lmp_{sfx}": r.get("lmp"),
        f"system_energy_price_{sfx}": r.get("energy"),
        f"congestion_price_{sfx}": r.get("congestion"),
        f"marginal_loss_price_{sfx}": r.get("loss"),
    } for r in rows if r.get("location_id") is not None]


def gs_lmps(dataset: str, node_ids: list[int], d0: date, d1: date, key: str, market: str) -> list[dict]:
    start, end = utc_range(d0, d1)
    params = {"start_time": start, "end_time": end, "columns": GS_COLUMNS,
              "filter_column": "location_id", "filter_operator": "in",
              "filter_value": ",".join(str(int(n)) for n in node_ids)}
    return _to_dataminer(gs_get(dataset, params, key), market)


def resolve_plant_node(key: str, force_search: bool = False) -> dict:
    """Use the configured pnode id, or find it by name once and cache it in data/nodes.json."""
    if PLANT_PNODE_ID and not force_search:
        name = "TERRA 34.5 KV WILKSNSP" if str(PLANT_PNODE_ID) == "2156111889" else f"pnode {PLANT_PNODE_ID}"
        return {"pnode_id": int(PLANT_PNODE_ID), "pnode_name": name, "proxy": False}
    if NODE_CACHE.exists() and not force_search:
        cached = json.loads(NODE_CACHE.read_text())
        if cached.get("search") == PLANT_NAME_SEARCH:
            return cached["plant"]

    # GridStatus has no node-list endpoint for PJM, so read every node's price for one recent day-ahead hour
    # (about 12,000 rows, only on this rare path) and search the names.
    print(f"  Searching PJM node names for '{PLANT_NAME_SEARCH}' ...")
    probe = date.today() - timedelta(days=1)
    a = pd.Timestamp(probe, tz="America/New_York").tz_convert("UTC") + pd.Timedelta(hours=12)
    nodes = pd.DataFrame(gs_get(FEED_DA, {"start_time": a.isoformat(), "end_time": (a + pd.Timedelta(hours=1)).isoformat(),
                                          "columns": "location_id,location,location_short_name,location_type"}, key))
    if nodes.empty:
        sys.exit("Could not read the PJM node list from GridStatus. Set PLANT_PNODE_ID in .env.")
    nodes = nodes.drop_duplicates("location_id")
    names = (nodes["location"].astype(str) + " " + nodes.get("location_short_name", pd.Series("", index=nodes.index)).astype(str)).str.upper()
    hits = nodes[names.str.contains(PLANT_NAME_SEARCH.upper(), regex=False)]

    if len(hits):
        if len(hits) > 1:
            print("  More than one match; using the first. Set PLANT_PNODE_ID in .env to choose:")
            print(hits.to_string(index=False))
        row = hits.iloc[0]
        plant = {"pnode_id": int(row["location_id"]), "pnode_name": str(row["location"]), "proxy": False}
    else:
        proxy = nodes[nodes["location"].astype(str).str.upper() == PROXY_NAME]
        if proxy.empty:
            sys.exit(f"Could not find '{PLANT_NAME_SEARCH}' or '{PROXY_NAME}' in the node list. Set PLANT_PNODE_ID in .env.")
        row = proxy.iloc[0]
        print(f"  WARNING: no node matches '{PLANT_NAME_SEARCH}'. Using {PROXY_NAME} as a proxy for the plant.")
        plant = {"pnode_id": int(row["location_id"]), "pnode_name": str(row["location"]), "proxy": True}

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    NODE_CACHE.write_text(json.dumps({"search": PLANT_NAME_SEARCH, "plant": plant}, indent=2))
    return plant


def _tidy(rows: list[dict], market: str) -> pd.DataFrame:
    """Price rows -> one tidy frame: ts (hour beginning, EPT), pnode_id, market, lmp, energy, cong, loss."""
    if not rows:
        return pd.DataFrame(columns=["ts", "pnode_id", "market", "lmp", "energy", "cong", "loss"])
    df = pd.DataFrame(rows)
    sfx = "da" if market == "DA" else "rt"
    n_in = len(df)
    if "row_is_current" in df:
        df = df[df["row_is_current"].astype(str).str.lower().isin(["true", "1"])]
    QA["superseded_rows"] += n_in - len(df)
    # Always key on UTC. Eastern local time repeats 01:00 on the fall-back day, so it cannot be a key.
    utc = pd.to_datetime(df["datetime_beginning_utc"], utc=True, format="mixed")
    df = df.assign(_utc=utc)
    # Duplicates: same node, same UTC instant. Keep the highest version (PJM's revisions), then the last row read.
    if "version_nbr" in df:
        df = df.assign(_v=pd.to_numeric(df["version_nbr"], errors="coerce").fillna(0)).sort_values("_v", kind="stable")
    before = len(df)
    df = df.drop_duplicates(["_utc", "pnode_id"], keep="last")
    QA["duplicate_rows"] += before - len(df)
    out = pd.DataFrame({
        "ts": df["_utc"].dt.floor("h"),   # 5-minute rows -> hour, floored in UTC (safe on DST days)
        "pnode_id": df["pnode_id"].astype(int),
        "market": market,
        "lmp": pd.to_numeric(df[f"total_lmp_{sfx}"], errors="coerce"),
        "energy": pd.to_numeric(df.get(f"system_energy_price_{sfx}"), errors="coerce"),
        "cong": pd.to_numeric(df[f"congestion_price_{sfx}"], errors="coerce"),
        "loss": pd.to_numeric(df[f"marginal_loss_price_{sfx}"], errors="coerce"),
    })
    out = out.groupby(["ts", "pnode_id", "market"], as_index=False).mean(numeric_only=True)
    out["ts"] = out["ts"].dt.tz_convert("America/New_York")   # convert only after the UTC hour is fixed
    return out


def today_ept() -> date:
    """Today on PJM's clock (Eastern), whatever time zone this computer is in."""
    return pd.Timestamp.now(tz="America/New_York").date()


def trim_incomplete_rt(df: pd.DataFrame, node_ids: list[int]) -> tuple[pd.DataFrame, list[date]]:
    """Drop trailing RT days that are not complete for every node, so RT always ends on a full day."""
    dropped: list[date] = []
    rt = df["market"] == "RT"
    while rt.any():
        days = df.loc[rt, "ts"].dt.date
        last = days.max()
        on_last = df[rt & (df["ts"].dt.date == last)]
        full = all(int((on_last["pnode_id"] == n).sum()) >= expected_hours(last) for n in node_ids)
        if full:
            break
        dropped.append(last)
        df = df[~(rt & (df["ts"].dt.date == last))]
        rt = df["market"] == "RT"
    return df, dropped


def fetch_lmps(key: str, node_ids: list[int], d0: date, d1: date) -> pd.DataFrame:
    """DA and RT hourly LMPs for the given nodes from GridStatus.

    RT stops at the last full day: never today (only a few hours have happened), and not yesterday either
    if its last hours have not been published yet. The last days of verified RT are filled from 5-minute data.
    """
    frames = []
    ids = ", ".join(map(str, node_ids))
    print(f"  DA hourly LMPs  pnodes {ids} ...")
    frames.append(_tidy(gs_lmps(FEED_DA, node_ids, d0, d1, key, "DA"), "DA"))
    rt_end = min(d1, today_ept() - timedelta(days=1))        # yesterday at the latest
    print(f"  RT hourly LMPs  pnodes {ids}  through {rt_end} ...")
    rt = _tidy(gs_lmps(FEED_RT, node_ids, d0, rt_end, key, "RT"), "RT")
    frames.append(rt)
    # Verified RT hourly lags by a few days; fill the gap with 5-minute data, averaged to the hour.
    last_rt = rt["ts"].max().date() if len(rt) else d0 - timedelta(days=1)
    gap_start = last_rt + timedelta(days=1)
    if gap_start <= rt_end:
        print(f"  RT 5-min  pnodes {ids}  {gap_start}..{rt_end} ...")
        try:
            rows = gs_lmps(FEED_RT5, node_ids, gap_start, rt_end, key, "RT")
            frames.append(_tidy(rows, "RT").assign(unverified=True))
        except requests.HTTPError as e:
            print(f"    (skipped: {e})")
    df = pd.concat(frames, ignore_index=True)
    df["unverified"] = df["unverified"].eq(True) if "unverified" in df else False
    df, dropped = trim_incomplete_rt(df, node_ids)
    if dropped:
        QA["rt_trimmed"] = sorted(dropped)
        print(f"  RT for {', '.join(f'{d:%d %b}' for d in sorted(dropped))} not complete yet; left out (RT ends on the last full day)")
    return df


def load_manual_csvs(folder: Path) -> pd.DataFrame:
    """Read CSVs exported by hand from dataminer2.pjm.com (da_hrl_lmps / rt_hrl_lmps)."""
    by_market: dict[str, list] = {"DA": [], "RT": []}
    for f in sorted(folder.glob("*.csv")):
        raw = pd.read_csv(f)
        market = "DA" if "total_lmp_da" in raw.columns else "RT" if "total_lmp_rt" in raw.columns else None
        if market is None:
            print(f"  skipping {f.name}: no total_lmp_da / total_lmp_rt column")
            continue
        print(f"  {f.name}: {len(raw)} rows ({market})")
        by_market[market].append(raw)
    # Merge all files of one market first, so a file exported twice is caught as a duplicate.
    frames = [_tidy(pd.concat(v, ignore_index=True).to_dict("records"), mk) for mk, v in by_market.items() if v]
    if not frames:
        sys.exit(f"No usable CSVs in {folder}")
    df = pd.concat(frames, ignore_index=True)
    df["unverified"] = False
    return df


def make_demo_data(plant_id: int, hub_id: int, d0: date, d1: date) -> pd.DataFrame:
    """Synthetic prices with a realistic shape. Only for testing the layout. NOT market data."""
    rng = np.random.default_rng(7)
    hours = pd.date_range(pd.Timestamp(d0, tz="America/New_York"), pd.Timestamp(d1 + timedelta(days=1), tz="America/New_York"), freq="h", inclusive="left")
    rows = []
    for ts in hours:
        he = ts.hour + 1
        day_shape = 38 + 14 * np.exp(-((he - 8) ** 2) / 6) + 18 * np.exp(-((he - 19) ** 2) / 5)
        energy = day_shape + rng.normal(0, 3)
        solar = he in SOLAR_HE
        event = rng.random() < (0.30 if solar else 0.08)
        hub_cong = rng.normal(1.5, 1.5)
        plant_cong = rng.normal(-1.0, 1.5) - (rng.uniform(4, 18) if event else 0)
        for market, noise in (("DA", 0.0), ("RT", 1.0)):
            rt_extra = rng.normal(-2.5 if (solar and market == "RT") else 0, 4 * noise)
            for nid, cong, loss in ((hub_id, hub_cong, 0.6), (plant_id, plant_cong + rt_extra, -1.4)):
                e = energy + (rng.normal(0, 4) if market == "RT" else 0)
                rows.append({"ts": ts, "pnode_id": nid, "market": market, "energy": e, "cong": cong, "loss": loss, "lmp": e + cong + loss})
    df = pd.DataFrame(rows)
    df = df[~((df["market"] == "RT") & (df["ts"].dt.date > date.today() - timedelta(days=1)))]
    df["unverified"] = False
    return df


# ============================================================
#  COMPUTE
# ============================================================
def build_hourly(df: pd.DataFrame, plant_id: int, hub_id: int) -> pd.DataFrame:
    """One row per hour and market, with plant, hub and their spreads side by side."""
    p = df[df["pnode_id"] == plant_id].set_index(["ts", "market"])
    h = df[df["pnode_id"] == hub_id].set_index(["ts", "market"])
    j = p[["lmp", "energy", "cong", "loss", "unverified"]].merge(h[["lmp", "cong", "loss"]], left_index=True, right_index=True,
                                                                   suffixes=("_plant", "_hub"), how="inner").reset_index()
    j["basis"] = j["lmp_plant"] - j["lmp_hub"]           # what the plant earns vs the hub
    j["cong_spread"] = j["cong_plant"] - j["cong_hub"]   # the part of the basis that is congestion
    j["loss_spread"] = j["loss_plant"] - j["loss_hub"]   # the part that is losses
    j["date"] = j["ts"].dt.date
    j["he"] = j["ts"].dt.hour + 1   # hour ending, local clock. On the fall-back day HE2 occurs twice; on spring-forward HE3 never occurs.
    j["repeat_hour"] = j.groupby(["date", "market", "he"]).cumcount() > 0
    j["weekday"] = j["ts"].dt.day_of_week < 5
    j["solar"] = j["he"].isin(SOLAR_HE)
    j["onpeak"] = j["weekday"] & j["he"].isin(ONPEAK_HE)
    return j


def block_stats(x: pd.DataFrame, col: str) -> dict:
    return {
        "all": x[col].mean(),
        "solar": x.loc[x["solar"], col].mean(),
        "onpeak": x.loc[x["onpeak"], col].mean(),
    }


class InsufficientData(Exception):
    pass


def expected_hours(d: date) -> int:
    """Hours in a local Eastern day: 24, or 23 on spring-forward, or 25 on fall-back."""
    a = pd.Timestamp(d, tz="America/New_York")
    return int((pd.Timestamp(d + timedelta(days=1), tz="America/New_York") - a) / pd.Timedelta(hours=1))


def quality_check(raw: pd.DataFrame, hourly: pd.DataFrame, op_day: date, lookback: int,
                  plant_id: int, hub_id: int) -> dict:
    """Count what is late, missing, duplicated or DST-shaped in the data behind this brief."""
    notes, warn = [], False
    if QA.get("rt_trimmed"):
        notes.append(f"RT for {', '.join(f'{d:%d %b}' for d in QA['rt_trimmed'])} was not complete at download time and is left out")
    first = op_day - timedelta(days=lookback)
    win = raw[(raw["ts"].dt.date >= first) & (raw["ts"].dt.date < op_day)].copy()
    win["date"] = win["ts"].dt.date
    days = pd.date_range(first, op_day - timedelta(days=1), freq="D").date
    gaps = {}
    for (label, nid) in (("plant", plant_id), ("hub", hub_id)):
        for mk in ("DA", "RT"):
            sub = win[(win["pnode_id"] == nid) & (win["market"] == mk)]
            if sub.empty:
                gaps[(label, mk)] = None
                continue
            last = sub["date"].max()
            have = sub.groupby("date").size()
            short = {d: expected_hours(d) - int(have.get(d, 0)) for d in days if d <= last}
            short = {d: n for d, n in short.items() if n > 0}
            gaps[(label, mk)] = short
            if short:
                whole = [d for d, n in short.items() if n >= expected_hours(d)]
                part = {d: n for d, n in short.items() if d not in whole}
                if whole:
                    notes.append(f"{label} {mk}: {len(whole)} day(s) missing ({', '.join(f'{d:%d %b}' for d in whole[:4])}{'…' if len(whole) > 4 else ''})")
                if part:
                    notes.append(f"{label} {mk}: {sum(part.values())} hour(s) missing over {len(part)} day(s)"
                                 + (" (days under 20 hours are left out)" if any(expected_hours(d) - n < 20 for d, n in part.items()) else ""))
    for (label, mk), v in gaps.items():
        if v is None:
            notes.append(f"no {mk} data for the {label}" + ("; RT figures are blank" if mk == "RT" else ""))
            warn = warn or mk == "DA"
    plant_da = gaps.get(("plant", "DA"))
    if plant_da:
        missing_hours = sum(plant_da.values())
        if missing_hours > 0.2 * 24 * lookback:
            warn = True
            notes.append(f"plant DA is missing {missing_hours} of ~{24 * lookback} hours: treat every number with caution")
    dst = [d for d in days if expected_hours(d) != 24] + ([op_day] if expected_hours(op_day) != 24 else [])
    for d in dst:
        n = expected_hours(d)
        notes.append(f"{d:%d %b} is a {n}-hour day (clocks {'back' if n == 25 else 'forward'}); "
                     + ("its two 1 am hours are both kept, and averaged as HE2 on the chart" if n == 25 else "there is no HE3"))
    if QA["duplicate_rows"]:
        notes.append(f"{QA['duplicate_rows']} duplicate row(s) removed (same node and hour; highest PJM version kept)")
    if QA["superseded_rows"]:
        notes.append(f"{QA['superseded_rows']} superseded row(s) ignored (row_is_current = False)")
    pair = win[win["pnode_id"].isin([plant_id, hub_id])].groupby(["ts", "market"])["pnode_id"].nunique()
    unmatched = int((pair == 1).sum())
    if unmatched > 0:
        notes.append(f"~{unmatched} hour(s) had a price for only one of the two nodes and were left out")
    da_days = win.loc[(win["pnode_id"] == plant_id) & (win["market"] == "DA"), "date"]
    if len(da_days):
        stale = (op_day - da_days.max()).days - 1
        if stale >= 2:
            notes.append(f"latest prices are {stale} days old")
    summary = "clean: no gaps, duplicates or revisions" if not notes else "; ".join(notes[:3]) + (f"; +{len(notes) - 3} more (see console)" if len(notes) > 3 else "")
    QA["notes"] = notes
    return {"notes": notes, "summary": summary, "warn": warn}


def compute(hourly: pd.DataFrame, op_day: date, lookback: int, weight_7d: float = 0.6) -> dict:
    hist = hourly[hourly["date"] < op_day]
    # Drop partial days (e.g. an export that runs one hour into the next day) so they don't count as a full day.
    hours_per_day = hist.groupby(["date", "market"])["he"].transform("count")
    hist = hist[hours_per_day >= 20]
    da = hist[hist["market"] == "DA"]
    rt = hist[hist["market"] == "RT"]
    if da.empty or da["date"].nunique() < 7:
        raise InsufficientData(f"only {da['date'].nunique()} complete day-ahead days before {op_day}; at least 7 are needed")
    last_da_day = da["date"].max()
    last_rt_day = rt["date"].max() if len(rt) else None

    d30 = da[da["date"] > last_da_day - timedelta(days=lookback)]
    d7 = da[da["date"] > last_da_day - timedelta(days=7)]
    r30 = rt[rt["date"] > (last_rt_day or last_da_day) - timedelta(days=lookback)]
    r7 = rt[rt["date"] > (last_rt_day or last_da_day) - timedelta(days=7)]

    # RT minus DA at the plant node, same hours: did the day-ahead market price the congestion right?
    both = da.merge(rt, on=["ts", "he", "solar", "onpeak", "date"], suffixes=("_da", "_rt"))
    both["rt_minus_da_cong"] = both["cong_plant_rt"] - both["cong_plant_da"]
    both["rt_minus_da_basis"] = both["basis_rt"] - both["basis_da"]
    b7 = both[both["date"] > (last_rt_day or last_da_day) - timedelta(days=7)]
    b30 = both[both["date"] > (last_rt_day or last_da_day) - timedelta(days=lookback)]

    # Hour-of-day profiles
    prof = pd.DataFrame({
        "da30": d30.groupby("he")["basis"].mean(),
        "da7": d7.groupby("he")["basis"].mean(),
        "rt30": r30.groupby("he")["basis"].mean(),
        "p20": d30.groupby("he")["basis"].quantile(0.2),
        "p80": d30.groupby("he")["basis"].quantile(0.8),
        # The congestion part alone (node minus hub), for the hour-by-hour chart
        "gap30": d30.groupby("he")["cong_spread"].mean(),
        "gap7": d7.groupby("he")["cong_spread"].mean(),
        "rtgap7": r7.groupby("he")["cong_spread"].mean(),
        "gap_p20": d30.groupby("he")["cong_spread"].quantile(0.2),
        "gap_p80": d30.groupby("he")["cong_spread"].quantile(0.8),
    }).reindex(range(1, 25))

    # Tomorrow: real DA results if PJM has posted them (after ~1:30 pm EPT), otherwise an expectation
    tom = hourly[(hourly["date"] == op_day) & (hourly["market"] == "DA")]
    if len(tom) >= 20:
        # 25-hour day: the two HE2 hours are averaged into one slot. 23-hour day: HE3 stays empty.
        prof["tomorrow"] = tom.groupby("he")["basis"].mean().reindex(range(1, 25))
        tomorrow_source = "posted DA results"
    else:
        prof["tomorrow"] = (weight_7d * prof["da7"] + (1 - weight_7d) * prof["da30"])
        tomorrow_source = f"expectation ({weight_7d:.0%} last 7 days, {1 - weight_7d:.0%} last 30 days, by hour)"
    is_weekday = op_day.weekday() < 5
    tom_frame = pd.DataFrame({"he": range(1, 25), "basis": prof["tomorrow"].values})
    tom_frame["solar"] = tom_frame["he"].isin(SOLAR_HE)
    tom_frame["onpeak"] = is_weekday & tom_frame["he"].isin(ONPEAK_HE)

    congested = lambda x: (x["cong_spread"].abs() > CONGESTED_THRESHOLD).mean() if len(x) else np.nan
    days_neg_solar = (d30[d30["solar"]].groupby("date")["basis"].mean() < 0)

    worst = d30.nsmallest(1, "cong_spread")
    risk = congestion_risk(da, rt, tom, op_day, lookback, weight_7d)

    return {
        "op_day": op_day,
        "first_day": d30["date"].min(), "last_da_day": last_da_day, "last_rt_day": last_rt_day,
        "rt_unverified_from": rt.loc[rt["unverified"].astype(bool), "date"].min() if rt["unverified"].any() else None,
        "tomorrow_source": tomorrow_source,
        "tom": block_stats(tom_frame, "basis"),
        "da7": block_stats(d7, "basis"), "da30": block_stats(d30, "basis"),
        "rt7": block_stats(r7, "basis"), "rt30": block_stats(r30, "basis"),
        "cong7": block_stats(d7, "cong_spread"), "cong30": block_stats(d30, "cong_spread"),
        "loss30": d30["loss_spread"].mean(),
        "rtda7": block_stats(b7, "rt_minus_da_cong") if len(b7) else {"all": np.nan, "solar": np.nan, "onpeak": np.nan},
        "rtda30": block_stats(b30, "rt_minus_da_cong") if len(b30) else {"all": np.nan, "solar": np.nan, "onpeak": np.nan},
        "pct_cong7": congested(d7), "pct_cong30": congested(d30),
        "std_solar30": d30.loc[d30["solar"], "basis"].std(),
        "neg_solar_days": int(days_neg_solar.sum()), "n_days": int(days_neg_solar.size),
        "worst": worst.iloc[0].to_dict() if len(worst) else None,
        "profile": prof,
        "risk": risk, "tom_cong_solar": risk["table"].loc[SOLAR_HE, "gap"].mean(),
        "spread": da_rt_spread(da, rt),
        "is_weekday": is_weekday,
    }


# ============================================================
#  SCORE  (grade past calls against what happened, and retune)
# ============================================================
WEIGHT_GRID = [round(x * 0.1, 1) for x in range(11)]   # share of the last 7 days in the blend
DEFAULT_WEIGHT = 0.6
TUNE_WINDOW = 20      # retune on the most recent 20 scored days
TUNE_MIN_DAYS = 10    # below this, keep the default
RT_FLAG = -3.0        # $/MWh: the brief warns "RT harsher than DA" when last week's RT-DA congestion is below this
MODEL_FILE = DATA_DIR / "model.json"
LEDGER_FILE = DATA_DIR / "predictions_ledger.csv"


def _complete(x: pd.DataFrame) -> pd.DataFrame:
    n = x.groupby("date")["he"].transform("count")
    return x[n >= 20]


def backtest(hourly: pd.DataFrame, before: date, min_hist: int = 7) -> pd.DataFrame:
    """Replay the brief for every past operating day D, using only what a trader knew on the morning of D-1.

    Known that morning: DA prices up to and including D-1 (posted the afternoon of D-2), RT prices up to D-2.
    Scored against: the DA and RT basis that actually settled on D.
    """
    da = _complete(hourly[(hourly["market"] == "DA") & (hourly["date"] < before)])
    rt = _complete(hourly[(hourly["market"] == "RT") & (hourly["date"] < before)])
    if da.empty:
        return pd.DataFrame()
    prof = da.groupby(["date", "he"])["basis"].mean().unstack()               # date x HE (fall-back HE2 averaged)
    da_solar = da[da["solar"]].groupby("date")["basis"].mean()
    rt_solar = rt[rt["solar"]].groupby("date")["basis"].mean() if len(rt) else pd.Series(dtype=float)
    both = da.merge(rt, on=["ts", "date", "he", "solar"], suffixes=("_da", "_rt"))
    gap = (both[both["solar"]].assign(g=lambda x: x["cong_plant_rt"] - x["cong_plant_da"]).groupby("date")["g"].mean()
           if len(both) else pd.Series(dtype=float))
    solar_cols = [h for h in SOLAR_HE if h in prof.columns]
    days = sorted(prof.index)
    rows = []
    for i, d in enumerate(days):
        prior = [x for x in days[:i] if x < d]
        if len(prior) < min_hist:
            continue
        p7 = prof.loc[prior[-7:], solar_cols].mean()
        p30 = prof.loc[prior[-30:], solar_cols].mean()
        row = {"op_day": d, "actual_da": da_solar.get(d, np.nan), "actual_rt": rt_solar.get(d, np.nan),
               "naive_yesterday": da_solar.get(prior[-1], np.nan), "naive_30d": p30.mean()}
        for w in WEIGHT_GRID:
            row[f"pred_w{w}"] = (w * p7 + (1 - w) * p30).mean()
        band = da_solar.reindex(prior[-30:]).dropna()
        row["band_lo"], row["band_hi"] = band.quantile(0.2), band.quantile(0.8)
        known_rt = [x for x in gap.index if x < d - timedelta(days=1)][-7:]
        row["rt_flag"] = bool(len(known_rt) and gap.loc[known_rt].mean() <= RT_FLAG)
        row["rt_gap_actual"] = gap.get(d, np.nan)
        rows.append(row)
    return pd.DataFrame(rows)


def score(bt: pd.DataFrame, weight: float) -> dict:
    """How the brief's morning expectation, at this weight, did over the last TUNE_WINDOW scored days."""
    scored = bt.dropna(subset=["actual_da"]).tail(TUNE_WINDOW) if len(bt) else bt
    if len(scored) == 0:
        return {"n_days": 0}
    mae = {w: float((scored[f"pred_w{w}"] - scored["actual_da"]).abs().mean()) for w in WEIGHT_GRID}
    err = scored[f"pred_w{weight}"] - scored["actual_da"]
    inside = ((scored["actual_da"] >= scored["band_lo"]) & (scored["actual_da"] <= scored["band_hi"])).mean()
    flagged = scored[scored["rt_flag"] & scored["rt_gap_actual"].notna()]
    return {
        "n_days": int(len(scored)), "from": str(scored["op_day"].min()), "to": str(scored["op_day"].max()),
        "mae": float(err.abs().mean()), "bias": float(err.mean()),
        "best_weight_in_hindsight": min(mae, key=mae.get), "mae_by_weight": {str(k): round(v, 3) for k, v in mae.items()},
        "mae_naive_yesterday": float((scored["naive_yesterday"] - scored["actual_da"]).abs().mean()),
        "mae_naive_30d": float((scored["naive_30d"] - scored["actual_da"]).abs().mean()),
        "mae_vs_rt": float((scored[f"pred_w{weight}"] - scored["actual_rt"]).abs().mean()) if scored["actual_rt"].notna().any() else None,
        "band_hit_rate": float(inside),
        "rt_flag_days": int(len(flagged)), "rt_flag_hits": int((flagged["rt_gap_actual"] < 0).sum()),
        "rt_worse_base_rate": float((scored["rt_gap_actual"].dropna() < 0).mean()) if scored["rt_gap_actual"].notna().any() else None,
    }


def walk_forward(bt: pd.DataFrame) -> dict:
    """Out-of-sample test of the challenger: each day, move the weight at most 0.1 toward the best weight
    of the previous TUNE_WINDOW days (using only those days), then predict the next day."""
    bt = bt.dropna(subset=["actual_da"]).reset_index(drop=True)
    w, adaptive, fixed = DEFAULT_WEIGHT, [], []
    for i in range(len(bt)):
        past = bt.iloc[max(0, i - TUNE_WINDOW):i]
        if len(past) >= TUNE_MIN_DAYS:
            adaptive.append(abs(bt.loc[i, f"pred_w{w}"] - bt.loc[i, "actual_da"]))
            fixed.append(abs(bt.loc[i, f"pred_w{DEFAULT_WEIGHT}"] - bt.loc[i, "actual_da"]))
        upto = bt.iloc[max(0, i + 1 - TUNE_WINDOW):i + 1]
        if len(upto) >= TUNE_MIN_DAYS:
            best = score(upto, w)["best_weight_in_hindsight"]
            w = round(float(w + np.clip(best - w, -0.1, 0.1)), 1)
    return {"n_days": len(adaptive), "mae_challenger": float(np.mean(adaptive)) if adaptive else None,
            "mae_champion": float(np.mean(fixed)) if fixed else None, "challenger_weight": w}


PROMOTE_MIN_DAYS = 20     # out-of-sample days the challenger needs before it can take over
PROMOTE_MARGIN = 0.97     # and it must beat the champion by at least 3%


def choose_weight(bt: pd.DataFrame) -> dict:
    """Champion/challenger: keep the fixed blend unless the self-tuning version has proved itself out of sample."""
    wf = walk_forward(bt) if len(bt) else {"n_days": 0}
    promote = (wf["n_days"] >= PROMOTE_MIN_DAYS and wf["mae_challenger"] is not None
               and wf["mae_challenger"] < PROMOTE_MARGIN * wf["mae_champion"])
    weight = wf["challenger_weight"] if promote else DEFAULT_WEIGHT
    if wf["n_days"] < PROMOTE_MIN_DAYS:
        reason = f"challenger has {wf['n_days']} of {PROMOTE_MIN_DAYS} out-of-sample days needed; fixed blend kept"
    elif promote:
        reason = f"challenger beat the fixed blend out of sample (${wf['mae_challenger']:.2f} vs ${wf['mae_champion']:.2f}); promoted"
    else:
        reason = f"challenger did not beat the fixed blend out of sample (${wf['mae_challenger']:.2f} vs ${wf['mae_champion']:.2f}); fixed blend kept"
    model = {"weight_7d": weight, "promoted": bool(promote), "reason": reason, "walk_forward": wf,
             "score": score(bt, weight) if len(bt) else {"n_days": 0}, "updated": datetime.now().isoformat(timespec="seconds")}
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    MODEL_FILE.write_text(json.dumps(model, indent=2, default=str))
    return model


def log_prediction(m: dict, weight: float, source: str) -> None:
    """Append today's call to the ledger, so tomorrow's run can grade it against what really settled."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    row = pd.DataFrame([{"run_at": datetime.now().isoformat(timespec="seconds"), "op_day": str(m["op_day"]),
                         "kind": "posted" if m["tomorrow_source"].startswith("posted") else "expected",
                         "weight_7d": weight, "pred_solar": m["tom"]["solar"], "pred_all": m["tom"]["all"], "source": source}])
    old = pd.read_csv(LEDGER_FILE) if LEDGER_FILE.exists() else pd.DataFrame()
    pd.concat([old, row], ignore_index=True).to_csv(LEDGER_FILE, index=False)


def grade_ledger(hourly: pd.DataFrame) -> pd.DataFrame:
    """Live track record: every logged 'expected' call whose operating day has since settled."""
    if not LEDGER_FILE.exists():
        return pd.DataFrame()
    led = pd.read_csv(LEDGER_FILE)
    led = led[led["kind"] == "expected"].drop_duplicates("op_day", keep="last")
    da = _complete(hourly[hourly["market"] == "DA"])
    actual = da[da["solar"]].groupby("date")["basis"].mean()
    actual.index = actual.index.map(str)
    led["actual_da"] = led["op_day"].map(actual)
    led = led.dropna(subset=["actual_da"])
    led["miss"] = led["pred_solar"] - led["actual_da"]
    return led


# ============================================================
#  SIGNALS  (data health, negative-congestion risk, DA vs RT lean)
# ============================================================
RISK_HIGH, RISK_MEDIUM = 0.40, 0.20            # chance that the node's congestion price is below zero in that hour
RISK_WEIGHTS = (0.25, 0.35, 0.40)              # yesterday, last 7 days, last 30 days
LEAN_WIN_SHARE = 0.60                          # a market must pay more on at least this share of days before we lean to it
LEAN_MIN_DAYS = 15                             # settled DA/RT days needed before any lean is given


def negative_by_day(x: pd.DataFrame) -> pd.DataFrame:
    """Date x hour-ending table: 1 where the node's own congestion price was below zero, 0 where it was not."""
    return x.assign(neg=(x["cong_plant"] < 0).astype(float)).groupby(["date", "he"])["neg"].max().unstack().reindex(columns=range(1, 25))


def risk_probs(neg: pd.DataFrame, target: date, lookback: int = 30) -> pd.Series:
    """Chance of negative node congestion by hour on `target`, from days before it only."""
    past = neg[neg.index < target]
    w1, w7, w30 = RISK_WEIGHTS
    f7 = past[past.index >= target - timedelta(days=7)].mean()
    f30 = past[past.index >= target - timedelta(days=lookback)].mean()
    f7 = f7.fillna(f30)
    yday = target - timedelta(days=1)
    if yday in past.index:
        return w1 * past.loc[yday].fillna(f7) + w7 * f7 + w30 * f30
    return (w7 * f7 + w30 * f30) / (w7 + w30)      # yesterday not loaded: use the two averages only


def risk_level(p: float) -> str:
    return "n/a" if pd.isna(p) else "High" if p >= RISK_HIGH else "Medium" if p >= RISK_MEDIUM else "Low"


def risk_replay(neg: pd.DataFrame, before: date, min_hist: int = 14) -> dict:
    """How often hours rated High / Medium / Low really turned negative, replayed day by day without look-ahead."""
    days = [d for d in neg.index if d < before]
    got: dict = {"High": [], "Medium": [], "Low": []}
    for d in days[min_hist:]:
        p = risk_probs(neg, d)
        for he, actual in neg.loc[d].dropna().items():
            if not pd.isna(p[he]):
                got[risk_level(p[he])].append(actual)
    out = {k: {"n": len(v), "rate": float(np.mean(v)) if v else None} for k, v in got.items()}
    out["days"] = max(0, len(days) - min_hist)
    return out


def congestion_risk(da: pd.DataFrame, rt: pd.DataFrame, posted: pd.DataFrame, op_day: date, lookback: int, weight_7d: float) -> dict:
    """Which hours look at risk of negative congestion tomorrow, and the evidence for each block of hours."""
    neg_da = negative_by_day(da)
    neg_rt = negative_by_day(rt) if len(rt) else pd.DataFrame(columns=range(1, 25), dtype=float)
    is_posted = len(posted) >= 20
    last7, last30 = op_day - timedelta(days=7), op_day - timedelta(days=lookback)
    d7, d30 = da[da["date"] >= last7], da[da["date"] >= last30]
    blend = lambda c: (weight_7d * d7.groupby("he")[c].mean().reindex(range(1, 25)).fillna(d30.groupby("he")[c].mean())
                       + (1 - weight_7d) * d30.groupby("he")[c].mean().reindex(range(1, 25)))
    if is_posted:      # DA is known: show the cleared price; what is still open is real time, so rate that from RT history
        node, hub = (posted.groupby("he")[c].mean().reindex(range(1, 25)) for c in ("cong_plant", "cong_hub"))
        prob = risk_probs(neg_rt, op_day, lookback) if len(neg_rt) else pd.Series(np.nan, index=range(1, 25))
    else:
        node, hub = blend("cong_plant"), blend("cong_hub")
        prob = risk_probs(neg_da, op_day, lookback)
    tab = pd.DataFrame({"prob": prob, "node": node, "hub": hub})
    tab["gap"] = tab["node"] - tab["hub"]
    tab["level"] = tab["prob"].map(risk_level)
    if is_posted:
        tab.loc[tab["node"] < 0, "level"] = "Posted"

    neg = neg_rt if is_posted else neg_da
    n7, n30 = neg[neg.index >= last7], neg[neg.index >= last30]
    rt30 = neg_rt[neg_rt.index >= last30 - timedelta(days=1)] if len(neg_rt) else neg_rt
    blocks, start = [], None
    for he in range(1, 26):
        lev = tab["level"].get(he)
        if start is not None and lev != tab["level"][start]:
            hrs = list(range(start, he))
            blocks.append({
                "hours": hrs, "level": tab["level"][start], "prob": float(tab.loc[hrs, "prob"].mean()),
                "node": float(tab.loc[hrs, "node"].mean()), "hub": float(tab.loc[hrs, "hub"].mean()), "gap": float(tab.loc[hrs, "gap"].mean()),
                "hit7": int(n7[hrs].max(axis=1).sum()), "n7": len(n7), "hit30": int(n30[hrs].max(axis=1).sum()), "n30": len(n30),
                "yesterday": bool(neg.loc[op_day - timedelta(days=1), hrs].max() > 0) if (op_day - timedelta(days=1)) in neg.index else None,
                "rt_share": float(rt30[hrs].stack().mean()) if len(rt30) else np.nan,
            })
            start = None
        if start is None and lev in ("High", "Medium", "Posted"):
            start = he
    return {"posted": is_posted, "table": tab, "blocks": blocks,
            "replay": risk_replay(neg_da, op_day) if not is_posted else None}


def lean_from_history(daily: pd.Series) -> dict:
    """DA or RT? `daily` is RT minus DA at the node (solar-hour average, $/MWh), one value per settled day, oldest first."""
    x = daily.dropna().tail(30)
    n = len(x)
    if n < LEAN_MIN_DAYS:
        return {"side": None, "confidence": None, "n": n}
    mean30, med30, mean7 = float(x.mean()), float(x.median()), float(x.tail(7).mean())
    se = float(x.std(ddof=1) / np.sqrt(n))
    t = mean30 / se if se > 0 else 0.0
    da_wins = float((x < 0).mean())
    agree_da = da_wins >= LEAN_WIN_SHARE and max(mean30, med30, mean7) < 0
    agree_rt = (x > 0).mean() >= LEAN_WIN_SHARE and min(mean30, med30, mean7) > 0
    side = "DA" if agree_da else "RT" if agree_rt else "none"
    conf = None if side == "none" else "high" if abs(t) >= 2.5 and n >= 25 else "medium" if abs(t) >= 2 else "low"
    return {"side": side, "confidence": conf, "n": n, "mean30": mean30, "median30": med30, "mean7": mean7, "moe": 1.96 * se,
            "da_wins": da_wins, "da_win_days": int((x < 0).sum()), "extreme_day": x.abs().idxmax(), "extreme": float(x[x.abs().idxmax()]),
            "flip": float(-x.tail(6).sum())}     # next day's RT minus DA that would bring the 7-day average to zero


def lean_replay(daily: pd.Series) -> dict:
    """Give the lean for every past day from what was settled two days earlier, then see which market really paid more."""
    daily = daily.dropna()
    hits, gains, base = [], [], []
    for d in daily.index:
        s = lean_from_history(daily[daily.index < d - timedelta(days=1)])
        if s["side"] is None:
            continue
        base.append(daily[d] < 0)
        if s["side"] != "none":
            gain = -daily[d] if s["side"] == "DA" else daily[d]
            hits.append(gain > 0); gains.append(gain)
    return {"days": len(base), "calls": len(hits), "hits": int(sum(hits)), "gain": float(np.mean(gains)) if gains else np.nan,
            "da_base": float(np.mean(base)) if base else np.nan}


def da_rt_spread(da: pd.DataFrame, rt: pd.DataFrame) -> dict:
    """RT minus DA in the solar hours, day by day: the node's full price, its congestion part, and the basis to the hub."""
    both = da.merge(rt, on=["ts", "date", "he", "solar"], suffixes=("_da", "_rt"))
    both = both[both["solar"]]
    daily = pd.DataFrame({c: (both[f"{c}_rt"] - both[f"{c}_da"]).groupby(both["date"]).mean() for c in ("lmp_plant", "cong_plant", "basis")})
    out = lean_from_history(daily["lmp_plant"])
    out["rows"] = {}
    for c in daily:
        x = daily[c].tail(30)
        out["rows"][c] = {"d7": x.tail(7).mean(), "d30": x.mean(), "med": x.median(), "wins": int((x < 0).sum()), "n": len(x)}
    out["replay"] = lean_replay(daily["lmp_plant"])
    # The node's price and its basis to the hub can point opposite ways; then the lean is weak at best.
    b = out["rows"]["basis"]
    out["hub_disagrees"] = (out["side"] == "DA" and max(b["d7"], b["d30"]) > 0) or (out["side"] == "RT" and min(b["d7"], b["d30"]) < 0)
    if out["hub_disagrees"]:
        out["confidence"] = "low"
    # No proven record, no more than medium confidence.
    r = out["replay"]
    if out["confidence"] == "high" and (r["calls"] < 20 or r["hits"] / r["calls"] < 0.6):
        out["confidence"] = "medium"
    return out


def data_health(raw: pd.DataFrame, m: dict, op_day: date, lookback: int, plant_id: int, hub_id: int, banners: list) -> dict:
    """The line at the very top: what loaded, how fresh it is, what is missing. Never says GOOD if something is late or absent."""
    d = raw["ts"].dt.date
    loaded, fresh, missing, bad, warn = [], [], [], bool(banners), False
    for mk, lag in (("DA", 1), ("RT", 2)):                  # at 06:30, DA is out through today and RT through yesterday
        due = op_day - timedelta(days=lag)
        days = [due - timedelta(days=i) for i in range(lookback)]
        want = sum(expected_hours(x) for x in days)
        rows = raw[(raw["market"] == mk) & (d >= days[-1]) & (d <= due) & raw["lmp"].notna() & raw["cong"].notna()]
        n = rows[rows["pnode_id"].isin([plant_id, hub_id])].groupby("ts")["pnode_id"].nunique()
        have = int((n == 2).sum())
        loaded.append(f"{mk} {have} of {want} h")
        last = m["last_da_day"] if mk == "DA" else m["last_rt_day"]
        if last is None:
            fresh.append(f"{mk} none"); missing.append(f"all {mk}"); bad = True
            continue
        late = max(0, (due - last).days)
        fresh.append(f"{mk} to {last:%a %d %b}" + (f" ({late} day{'s' if late > 1 else ''} late)" if late else " (on time)"))
        if have < want:
            per_day = n[n == 2].groupby(n[n == 2].index.date).size()
            short = [x for x in reversed(days) if int(per_day.get(x, 0)) < expected_hours(x)]
            when = f"{short[0]:%d %b}" if len(short) == 1 else f"{short[0]:%d %b}–{short[-1]:%d %b}" if (short[-1] - short[0]).days == len(short) - 1 else f"{len(short)} days, {short[0]:%d %b} to {short[-1]:%d %b}"
            missing.append(f"{want - have} {mk} h ({when})")
            warn = True
        bad = bad or late >= 2 or have < 0.95 * want
    posted = m["tomorrow_source"].startswith("posted")
    miss = ", ".join(missing) if missing else "nothing"
    extra = []
    if m["rt_unverified_from"]:
        extra.append(f"RT from {m['rt_unverified_from']:%d %b} is unverified 5-minute data")
    if QA.get("duplicate_rows"):
        extra.append(f"{QA['duplicate_rows']} duplicate rows removed")
    extra.append(f"DA for {op_day:%a %d %b} " + ("is posted" if posted else "not loaded (PJM posts it about 13:30 EPT)"))
    return {"status": "POOR" if bad else "CAUTION" if warn else "GOOD",
            "text": f"Loaded, node and hub: {', '.join(loaded)}. Newest: {', '.join(fresh)}. Missing: {miss}. {'; '.join(extra)}."}


# ============================================================
#  WRITE  (plain-language text, chart, one-page PDF / HTML / Word)
# ============================================================
def money(v: float) -> str:
    if v is None or pd.isna(v):
        return "n/a"
    return f"{'-' if v < 0 else '+'}${abs(v):,.2f}"


def rel(v: float, ref: str = "the hub") -> str:
    if v is None or pd.isna(v):
        return "n/a"
    if abs(v) < 0.25:
        return f"roughly level with {ref}"
    return f"${abs(v):,.2f} {'below' if v < 0 else 'above'} {ref}"


def he_range(hrs: list[int]) -> str:
    return f"HE{hrs[0]}" if len(hrs) == 1 else f"HE{hrs[0]}–HE{hrs[-1]}"


def write_text(m: dict, plant_label: str) -> dict:
    t, d7, d30 = m["tom"], m["da7"], m["da30"]
    posted = m["tomorrow_source"].startswith("posted")
    risk, sp, prof = m["risk"], m["spread"], m["profile"]

    # ---- overview
    diff = d7["solar"] - d30["solar"]
    if abs(diff) < 1:
        trend = "in line with the 30-day average"
    else:
        trend = f"${abs(diff):.2f} {'below' if diff < 0 else 'above'} the 30-day average"
        if d7["solar"] < 0 and d30["solar"] < 0:
            trend += f", so the discount is {'growing' if diff < 0 else 'easing'}"
    lean = {"DA": "lean DA", "RT": "lean RT", "none": "no clear DA/RT edge", None: "no DA/RT call (too little settled data)"}[sp["side"]]
    if sp["confidence"]:
        lean += f" ({sp['confidence']} confidence)"
    top = next((g for lev in ("Posted", "High", "Medium") if (g := [b for b in risk["blocks"] if b["level"] == lev])), [])
    hrs = " and ".join(he_range(b["hours"]) for b in top[:2])
    risk_line = ((f"day-ahead cleared with negative congestion in {hrs}" if top[0]["level"] == "Posted" else
                  f"negative-congestion risk is highest in {hrs}") if top else "no hour stands out for negative congestion")
    overview = (f"Tomorrow ({m['op_day']:%a %d %b}) {plant_label} {'cleared day-ahead' if posted else 'is expected to settle'} {rel(t['solar'])} "
                f"in the solar hours ({he_range(SOLAR_HE)}) and {rel(t['all'])} across the day. Last week's solar-hour basis ran {trend}. "
                f"**Desk view: {lean}; {risk_line}.**")

    # ---- congestion trend by hour
    g7, g30 = prof["gap7"], prof["gap30"]
    weak = g7.nsmallest(3)
    he_move = int((g7 - g30).abs().idxmax())
    pct = (f"The gap was wider than ${CONGESTED_THRESHOLD:.0f} either way in {m['pct_cong7']:.0%} of hours this week, against {m['pct_cong30']:.0%} over 30 days.")
    trend_txt = (f"Weakest hours this week: {', '.join(f'HE{h} ({money(v)})' for h, v in weak.items())}. Biggest move: HE{he_move}, "
                 f"from {money(g30[he_move])} on the 30-day average to {money(g7[he_move])} this week. {pct}")
    if not m["is_weekday"]:
        trend_txt += " Tomorrow is a weekend day; lower load usually means fewer binding constraints."

    # ---- risk of negative congestion
    rows = []
    order = {"Posted": 0, "High": 1, "Medium": 2}
    shown = sorted(sorted(risk["blocks"], key=lambda b: (order[b["level"]], -b["prob"]))[:3], key=lambda b: b["hours"][0])
    for b in shown:
        mk = "RT" if risk["posted"] else "DA"
        why = f"{mk} negative on {b['hit7']} of last {b['n7']} days, {b['hit30']} of {b['n30']}"
        if b["yesterday"] is not None:
            why += ", also today" if b["yesterday"] else ", not today"
        if not risk["posted"] and not pd.isna(b["rt_share"]):
            why += f"; RT in {b['rt_share']:.0%} of hours"
        label = "Posted negative" if b["level"] == "Posted" else f"{b['level']} ({b['prob']:.0%})"
        rows.append([he_range(b["hours"]), label, money(b["node"]), money(b["gap"]), why + "."])
    if risk["blocks"]:
        inside = all(h in SOLAR_HE for b in risk["blocks"] for h in b["hours"])
        risk_txt = ("All the flagged hours are solar hours. That fits local solar output pushing against nearby line limits, but this data does not name the constraint. "
                    if inside else "Some flagged hours are outside the solar hours, so local solar output cannot be the only cause; this data does not name the constraint. ")
        if len(risk["blocks"]) > len(shown):
            risk_txt += f"{len(risk['blocks']) - len(shown)} smaller block(s) are on the chart only. "
    else:
        p = risk["table"]["prob"]
        risk_txt = ("No hour reaches a 20% chance of negative congestion at the node" + (f"; the highest is HE{int(p.idxmax())} at {p.max():.0%}. " if p.notna().any() else ". "))
    rp = risk["replay"]
    if rp and rp["High"]["n"] >= 20:
        rates = ", ".join(f"{k} {rp[k]['rate']:.0%}" for k in ("High", "Medium", "Low") if rp[k]["n"])
        risk_txt += f"Replayed over {rp['days']} days, hours turned negative this often by rating: {rates}."
    elif risk["posted"]:
        risk_txt += "Day-ahead is settled, so the percentages on the chart are the chance of negative congestion in real time."

    # ---- DA vs RT
    if sp["side"] is None:
        verdict = "**No call.**"
        sp_txt = f"Only {sp['n']} days have both DA and RT prices; at least {LEAN_MIN_DAYS} are needed."
    else:
        verdict = {"DA": "**Lean DA", "RT": "**Lean RT", "none": "**No clear edge"}[sp["side"]] + (f", {sp['confidence']} confidence.**" if sp["confidence"] else ".**")
        better = "DA" if sp["mean30"] < 0 else "RT"
        noise = abs(sp["mean30"]) < sp["moe"]
        sp_txt = (f"DA paid more on {sp['da_win_days']} of {sp['n']} days. On average {better} was ahead by ${abs(sp['mean30']):.2f}/MWh, "
                  f"give or take ${sp['moe']:.2f}, " + ("so the edge could be noise. " if noise else "so the edge is larger than the noise. "))
        if sp["extreme"] > 0:
            sp_txt += f"The danger in DA is a spike: on {sp['extreme_day']:%d %b} RT paid ${sp['extreme']:.2f} more. "
        else:
            sp_txt += f"The danger in RT is a collapse: on {sp['extreme_day']:%d %b} RT paid ${-sp['extreme']:.2f} less. "
        if sp["hub_disagrees"]:
            v = sp["rows"]["basis"]
            sp_txt += f"The basis to the hub does not back this up: RT minus DA averaged {money(v['d7'])} over 7 days and {money(v['d30'])} over 30. "
        r = sp["replay"]
        if sp["side"] != "none" and r["calls"] >= 5:
            base = r["da_base"] if sp["side"] == "DA" else 1 - r["da_base"]
            sp_txt += f"In replay, leans like this were right on {r['hits']} of {r['calls']} days; always picking {sp['side']} was right on {base:.0%}. "
        sp_txt += "Any DA sale must be bought back in RT if the sun falls short."
        if posted:
            sp_txt += " Tomorrow's DA has already cleared, so this applies to the next bid."
    label = {"lmp_plant": "Node price (full LMP)", "cong_plant": "…of which congestion", "basis": "Basis to the hub"}
    sp_rows = [[label[k], money(v["d7"]), money(v["d30"]), money(v["med"]), f"{v['wins']} of {v['n']}"] for k, v in sp["rows"].items()] if sp["n"] else []

    # ---- what would change my mind
    mind = []
    if not posted and risk["blocks"]:
        b = max(risk["blocks"], key=lambda b: b["prob"])
        mind.append(f"tomorrow's DA (about 13:30 EPT) settles the risk call: node congestion above zero in {he_range(b['hours'])} clears it, below zero confirms it")
    if sp["side"] == "DA":
        mind.append(f"the DA lean goes if RT beats DA by more than ${sp['flip']:.0f}/MWh on the next settled day, which would turn the 7-day average" if sp["flip"] > 0 else "the DA lean goes if the 7-day average turns in favor of RT")
    elif sp["side"] == "RT":
        mind.append(f"the RT lean goes if DA beats RT by more than ${-sp['flip']:.0f}/MWh on the next settled day, which would turn the 7-day average" if sp["flip"] < 0 else "the RT lean goes if the 7-day average turns in favor of DA")
    elif sp["side"] == "none":
        mind.append(f"a lean appears once one market wins {LEAN_WIN_SHARE:.0%} of days and the 7-day, 30-day and median spreads all agree (DA has won {sp['da_wins']:.0%})")
    mind.append("a transmission outage near the node or a cloudy forecast would override all of this; neither is in this data")
    change = "; ".join(mind) + "."
    return {"overview": overview, "trend": trend_txt, "risk_rows": rows, "risk": risk_txt, "verdict": verdict, "spread_rows": sp_rows,
            "spread": sp_txt, "change": change[0].upper() + change[1:]}


def make_chart(m: dict, path: Path) -> None:
    """Congestion gap (node minus hub) by hour, with the chance of negative node congestion in a strip underneath."""
    import logging
    import matplotlib
    matplotlib.use("Agg")
    logging.getLogger("matplotlib.font_manager").setLevel(logging.ERROR)     # quiet when a font in the list is not installed
    import matplotlib.pyplot as plt
    plt.rcParams.update({"font.family": [FONT, "Carlito", "Arial", "Liberation Sans", "DejaVu Sans"], "font.size": 9})
    prof, risk = m["profile"], m["risk"]
    x = prof.index.values
    fig, (ax, sx) = plt.subplots(2, 1, figsize=(7.1, 2.3), dpi=220, sharex=True, gridspec_kw={"height_ratios": [10, 1.15], "hspace": 0.06})
    ax.axvspan(SOLAR_HE[0] - 0.5, SOLAR_HE[-1] + 0.5, color=f"#{GOLD}", alpha=0.08, lw=0)
    ax.fill_between(x, prof["gap_p20"], prof["gap_p80"], color=f"#{NAVY}", alpha=0.10, lw=0, label="DA, 30-day range (20th–80th pct)")
    ax.axhline(0, color="#000000", lw=0.6)
    ax.plot(x, prof["gap30"], color=f"#{NAVY}", lw=1.5, label="DA, 30-day avg")
    ax.plot(x, prof["gap7"], color=f"#{GOLD}", lw=1.9, label="DA, last 7 days")
    ax.plot(x, prof["rtgap7"], color=f"#{NAVY}", lw=1.1, ls=(0, (3, 2)), label="RT, last 7 days")
    ax.plot(x, risk["table"]["gap"], color="#000000", lw=0, marker="o", ms=2.8, label="Tomorrow (" + ("posted DA" if risk["posted"] else "expected") + ")")
    ax.set_xlim(0.5, 24.5)
    ax.set_ylabel("$/MWh, node minus hub")
    ax.tick_params(axis="x", length=0)
    for s in ("top", "right", "bottom"):
        ax.spines[s].set_visible(False)
    ax.grid(axis="y", color="#000000", alpha=0.08, lw=0.5)
    ax.legend(loc="lower left", ncol=5, fontsize=7.4, frameon=False, bbox_to_anchor=(-0.02, 1.0), columnspacing=0.8, handlelength=1.4, handletextpad=0.5, borderaxespad=0.2)
    fill = {"High": f"#{RISK_RED}", "Posted": f"#{RISK_RED}", "Medium": "#E9D3A9"}
    for he, r in risk["table"].iterrows():
        dark = r["level"] in ("High", "Posted")
        sx.add_patch(plt.Rectangle((he - 0.47, 0), 0.94, 1, color=fill.get(r["level"], "#EEF0F3"), lw=0))
        sx.text(he, 0.46, "–" if pd.isna(r["prob"]) else f"{r['prob']:.0%}", ha="center", va="center", fontsize=7,
                color="white" if dark else "black", fontweight="bold" if dark else "normal")
    sx.set_ylim(0, 1); sx.set_yticks([0.5]); sx.set_yticklabels(["Risk"]); sx.tick_params(axis="both", length=0)
    for s in sx.spines.values():
        s.set_visible(False)
    sx.set_xticks(range(1, 25))
    sx.set_xlabel("Hour ending (EPT)  ·  shaded = solar hours  ·  Risk = chance of negative congestion at the node" + (" in RT" if risk["posted"] else ""))
    fig.subplots_adjust(left=0.075, right=0.995, top=0.905, bottom=0.185)
    fig.savefig(path)
    plt.close(fig)


def brief_content(m: dict, text: dict, plant: dict, demo: bool) -> dict:
    """Everything the brief says, built once as a list of blocks, so the PDF, HTML and Word versions can never disagree."""
    notes = list(m.get("banners", []))
    stale_days = (m["op_day"] - m["last_da_day"]).days - 1
    if stale_days >= 2:
        notes.append(f"The latest prices are from {m['last_da_day']:%a %d %b}, {stale_days} days before they should be. Read this as a recent pattern, not today's market.")
    if plant.get("proxy"):
        notes.append(f"Plant node not found; {PROXY_LABEL} is used as a proxy.")
    if demo:
        notes.append("DEMO RUN ON SYNTHETIC DATA. THESE ARE NOT MARKET PRICES.")
    raw_rows = [
        ("Day-ahead basis, solar hours", m["tom"]["solar"], m["da7"]["solar"], m["da30"]["solar"]),
        ("…of which congestion", m["tom_cong_solar"], m["cong7"]["solar"], m["cong30"]["solar"]),
        ("Day-ahead basis, all hours", m["tom"]["all"], m["da7"]["all"], m["da30"]["all"]),
        ("Day-ahead basis, on-peak", m["tom"]["onpeak"] if m["is_weekday"] else np.nan, m["da7"]["onpeak"], m["da30"]["onpeak"]),
        ("Real-time basis, solar hours", np.nan, m["rt7"]["solar"], m["rt30"]["solar"]),
    ]
    rows = [[lab, money(a) if not pd.isna(a) else "–", money(b), money(c)] for lab, a, b, c in raw_rows]
    tom_head = "Tomorrow (posted)" if m["tomorrow_source"].startswith("posted") else "Tomorrow (expected)"
    cov = f"Window: DA {m['first_day']:%d %b} – {m['last_da_day']:%d %b %Y}; " + (f"RT through {m['last_rt_day']:%d %b %Y}." if m["last_rt_day"] else "RT not available.")
    clocks = [n for n in (m.get("qa") or {}).get("notes", []) if "-hour day" in n]
    footer = (f"Node minus {HUB_LABEL}, $/MWh; basis = congestion + losses. Tomorrow = {m['tomorrow_source']}. "
              f"{he_range(SOLAR_HE)} solar; HE8–HE23 weekdays on-peak; times EPT. {cov} " + (f"{clocks[0]}. " if clocks else "")
              + f"Node: {plant['pnode_name']} ({plant['pnode_id']}). Source: {m.get('source', 'PJM')}.")
    blocks = [("h", "Overview:"), ("p", text["overview"]),
              ("h", "Basis:"), ("table", {"head": ["$/MWh, node minus hub", tom_head, "Last 7 days", "Last 30 days"], "rows": rows,
                                          "widths": [2.9, 1.5, 1.4, 1.4], "bold": 1, "left": [0]}),
              ("h", "Congestion by hour, node vs hub:"), ("img", None), ("p", text["trend"]),
              ("h", "Hours at risk of negative congestion tomorrow:")]
    if text["risk_rows"]:
        blocks.append(("table", {"head": ["Hours", "Risk", "Node cong.", "Gap to hub", "Why"], "rows": text["risk_rows"],
                                 "widths": [0.95, 1.05, 0.8, 0.8, 3.6], "bold": 1, "left": [0, 4]}))
    blocks += [("p", text["risk"]), ("h", "Day-ahead or real-time:")]
    if text["spread_rows"]:
        blocks.append(("table", {"head": ["RT minus DA, solar hours", "Last 7 days", "Last 30 days", "Median day", "Days DA paid more"], "rows": text["spread_rows"],
                                 "widths": [2.4, 1.15, 1.15, 1.15, 1.35], "bold": None, "left": [0]}))
    blocks += [("p", f"{text['verdict']} {text['spread']}"), ("h", "What would change my mind:"), ("p", text["change"])]
    return {"title": "Morning Congestion Brief", "date": f"{m['op_day'] - timedelta(days=1):%A %d %B %Y}", "byline": BYLINE,
            "health": m["health"], "notes": notes, "blocks": blocks, "footer": footer}


def _bold_parts(t: str) -> list[tuple[str, bool]]:
    """'a **b** c' -> [('a ', False), ('b', True), (' c', False)]"""
    return [(s, i % 2 == 1) for i, s in enumerate(t.split("**")) if s]


HEALTH_COLOR = {"GOOD": "2E7D4F", "CAUTION": "B26A00", "POOR": "B3362B"}


def _pdf_fonts() -> tuple[str, str, str]:
    """Calibri (or its metric twin Carlito) if this machine has it; otherwise the PDF's built-in Helvetica."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    mac = "/Applications/Microsoft Word.app/Contents/Resources/DFonts/"
    lin = "/usr/share/fonts/truetype/crosextra/Carlito-"
    for files in ([mac + f for f in ("Calibri.ttf", "Calibrib.ttf", "Calibrii.ttf")],
                  [f"C:/Windows/Fonts/{f}" for f in ("calibri.ttf", "calibrib.ttf", "calibrii.ttf")],
                  [lin + f for f in ("Regular.ttf", "Bold.ttf", "Italic.ttf")]):
        if all(Path(p).exists() for p in files):
            try:
                for name, p in zip(("BR", "BR-B", "BR-I"), files):
                    pdfmetrics.registerFont(TTFont(name, p))
                return "BR", "BR-B", "BR-I"
            except Exception:
                pass
    return "Helvetica", "Helvetica-Bold", "Helvetica-Oblique"


def write_pdf(c: dict, chart: Path, path: Path) -> int:
    """One-page PDF, built directly by the tool (reportlab). Returns the page count (always 1)."""
    from html import escape
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import inch
    from reportlab.platypus import Image, KeepInFrame, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    from reportlab.platypus.flowables import HRFlowable

    reg, bold, ital = _pdf_fonts()
    navy, shade = colors.HexColor(f"#{NAVY}"), colors.HexColor(f"#{SHADE}")
    S = lambda name, **kw: ParagraphStyle(name, fontName=kw.pop("font", reg), textColor=kw.pop("color", navy), **kw)
    body, head = S("b", fontSize=10, leading=11.8), S("h", font=bold, fontSize=10.5, leading=12.5, spaceBefore=5, spaceAfter=1.5)
    left, mid = S("cl", fontSize=9.3, leading=11), S("cm", fontSize=9.3, leading=11, alignment=1)
    hl, hm = (S(n, font=bold, color=colors.white, fontSize=9.3, leading=11, alignment=a) for n, a in (("hl", 0), ("hm", 1)))
    rich = lambda t: "".join(f'<font name="{bold}">{escape(s, quote=False)}</font>' if b else escape(s, quote=False) for s, b in _bold_parts(t))
    width = letter[0] - 1.3 * inch      # the 7.2 in the tables are laid out for

    h = c["health"]
    story = [Paragraph(f'<font name="{bold}" color="#{HEALTH_COLOR[h["status"]]}">Data health: {h["status"]}.</font> {rich(h["text"])}', S("dh", fontSize=8.8, leading=10.6)),
             HRFlowable(width="100%", thickness=0.8, color=navy, spaceBefore=3, spaceAfter=4),
             Paragraph(f'<font name="{bold}" color="#000000">{c["title"]} - </font><font name="{bold}" color="#{GOLD}">{c["date"]}</font>', S("t", fontSize=15, leading=18))]
    if c["byline"]:
        story.append(Paragraph(escape(c["byline"]), S("by", font=ital, fontSize=9.3, leading=11, color=colors.HexColor(f"#{SALMON}"))))
    story += [Paragraph("Note: " + escape(n), S("n", font=bold, fontSize=9.3, leading=11, color=colors.HexColor(f"#{HEALTH_COLOR['POOR']}"))) for n in c["notes"]]
    for kind, v in c["blocks"]:
        if kind == "h":
            story.append(Paragraph(escape(v), head))
        elif kind == "p":
            story.append(Paragraph(rich(v), body))
        elif kind == "img":
            img = Image(str(chart)); ratio = img.imageHeight / img.imageWidth
            img.drawWidth, img.drawHeight = width, width * ratio
            story += [img, Spacer(1, 2)]
        else:
            data = [[Paragraph(escape(x), hl if i in v["left"] else hm) for i, x in enumerate(v["head"])]]
            for r in v["rows"]:
                data.append([Paragraph(rich(f"**{x}**" if i == v["bold"] and x != "–" else x), left if i in v["left"] else mid) for i, x in enumerate(r)])
            t = Table(data, colWidths=[w * inch for w in v["widths"]], hAlign="LEFT")
            t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), navy), ("LINEBELOW", (0, -1), (-1, -1), 0.8, navy), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                                   ("TOPPADDING", (0, 0), (-1, -1), 1), ("BOTTOMPADDING", (0, 0), (-1, -1), 2)]
                                  + [("BACKGROUND", (0, i), (-1, i), shade) for i in range(2, len(data), 2)]))
            story += [t, Spacer(1, 2)]
    story += [HRFlowable(width="100%", thickness=0.6, color=navy, spaceBefore=5, spaceAfter=2),
              Paragraph(escape(c["footer"], quote=False), S("f", font=ital, fontSize=7.8, leading=9.2))]

    path.parent.mkdir(parents=True, exist_ok=True)
    doc = SimpleDocTemplate(str(path), pagesize=letter, leftMargin=0.65 * inch - 6, rightMargin=0.65 * inch - 6, topMargin=0.4 * inch, bottomMargin=0.35 * inch,
                            title=f"Morning Congestion Brief {c['date']}", author=c["byline"] or Path(__file__).name)
    pages = []
    doc.build([KeepInFrame(width, letter[1] - 0.75 * inch - 14, story, mode="shrink")],     # shrink-to-fit: always exactly one page
              onFirstPage=lambda cv, d: pages.append(1), onLaterPages=lambda cv, d: pages.append(1))
    return len(pages)


def write_html(c: dict, chart: Path, path: Path) -> None:
    """Self-contained one-page HTML (chart embedded), printable on one Letter page."""
    import base64
    from html import escape as e
    rich = lambda t: "".join(f"<b>{e(s, quote=False)}</b>" if b else e(s, quote=False) for s, b in _bold_parts(t))
    out = []
    for kind, v in c["blocks"]:
        if kind == "h":
            out.append(f"<h2>{e(v)}</h2>")
        elif kind == "p":
            out.append(f"<p>{rich(v)}</p>")
        elif kind == "img":
            out.append(f'<img alt="Congestion gap between node and hub by hour of day, with the risk of negative congestion" src="data:image/png;base64,{base64.b64encode(chart.read_bytes()).decode()}">')
        else:
            cls = lambda i: " class='l'" if i in v["left"] else ""
            total = sum(v["widths"])
            cols = "".join(f"<col style='width:{w / total:.1%}'>" for w in v["widths"])
            th = "".join(f"<th{cls(i)}>{e(x)}</th>" for i, x in enumerate(v["head"]))
            tr = "".join("<tr>" + "".join(f"<td{cls(i)}>{'<b>' + e(x) + '</b>' if i == v['bold'] and x != '–' else e(x)}</td>" for i, x in enumerate(r)) + "</tr>" for r in v["rows"])
            out.append(f"<div class='tw'><table><colgroup>{cols}</colgroup><thead><tr>{th}</tr></thead><tbody>{tr}</tbody></table></div>")
    h = c["health"]
    notes = "".join(f"<p class='note'>Note: {e(n)}</p>" for n in c["notes"])
    by = f"<p class='by'>{e(c['byline'])}</p>" if c["byline"] else ""
    html = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Morning Congestion Brief · {e(c['date'])}</title>
<style>
  @page {{ size: Letter; margin: 0.4in 0.65in 0.35in; }}
  body {{ font-family: Calibri, Carlito, Arial, sans-serif; color: #{NAVY}; background: #fff; max-width: 7.2in; margin: 0.4in auto; padding: 0 12px; font-size: 10.5pt; line-height: 1.22; }}
  @media print {{ body {{ margin: 0; padding: 0; font-size: 9.8pt; line-height: 1.17; }} }}
  p {{ margin: 0; }}
  .health {{ font-size: 0.9em; border-bottom: 1px solid #{NAVY}; padding-bottom: 4px; margin-bottom: 5px; }}
  h1 {{ font-size: 15pt; color: #000; margin: 0; }} h1 span {{ color: #{GOLD}; }}
  .by {{ font-style: italic; color: #{SALMON}; }}
  h2 {{ font-size: 10.5pt; margin: 6px 0 2px; }}
  .note {{ color: #{HEALTH_COLOR['POOR']}; font-weight: bold; }}
  .tw {{ overflow-x: auto; margin-bottom: 3px; }}
  table {{ border-collapse: collapse; width: 100%; font-size: 0.93em; border-bottom: 1px solid #{NAVY}; }}
  th {{ background: #{NAVY}; color: #fff; padding: 2px 6px; }} td {{ text-align: center; padding: 1.5px 6px; }} .l {{ text-align: left; }}
  tbody tr:nth-child(even) td {{ background: #{SHADE}; }}
  * {{ -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
  img {{ width: 100%; display: block; }}
  .foot {{ font-style: italic; font-size: 7.8pt; border-top: 1px solid #{NAVY}; margin-top: 6px; padding-top: 2px; }}
</style></head><body>
<p class="health"><b style="color:#{HEALTH_COLOR[h['status']]}">Data health: {h['status']}.</b> {e(h['text'])}</p>
<h1>{e(c['title'])} - <span>{e(c['date'])}</span></h1>
{by}{notes}
{''.join(out)}
<p class="foot">{e(c['footer'])}</p>
</body></html>"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(html, encoding="utf-8")


def write_docx(c: dict, chart: Path, path: Path) -> None:
    """Editable Word version of the same one-page brief."""
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Inches, Pt, RGBColor

    rgb = RGBColor.from_string
    navy = rgb(NAVY)
    doc = Document()
    sec = doc.sections[0]
    sec.page_width, sec.page_height = Inches(8.5), Inches(11)
    sec.left_margin = sec.right_margin = Inches(0.65)
    sec.top_margin, sec.bottom_margin = Inches(0.4), Inches(0.35)

    def style(name, size, color=navy, before=0, after=0, bold=None, keep=False):
        s = doc.styles[name]
        s.font.name, s.font.size, s.font.color.rgb, s.font.italic = FONT, Pt(size), color, False
        if bold is not None:
            s.font.bold = bold
        fonts = s.element.get_or_add_rPr().get_or_add_rFonts()
        for a in list(fonts.attrib):
            if a.endswith("Theme"):
                del fonts.attrib[a]
        for a in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
            fonts.set(qn(a), FONT)
        f = s.paragraph_format
        f.space_before, f.space_after, f.line_spacing, f.keep_with_next = Pt(before), Pt(after), 1.0, keep
    style("Normal", 10)
    style("Heading 1", 15, RGBColor(0, 0, 0), bold=True)
    style("Heading 2", 10.5, before=3, after=1, bold=True, keep=True)

    def rule(p, side="bottom", space=3):
        bdr = OxmlElement("w:pBdr"); b = OxmlElement(f"w:{side}")
        for k, v in (("val", "single"), ("sz", "6"), ("space", str(space)), ("color", NAVY)):
            b.set(qn(f"w:{k}"), v)
        bdr.append(b)
        ppr = p._p.get_or_add_pPr()
        ppr.insert_element_before(bdr, "w:shd", "w:tabs", "w:suppressAutoHyphens", "w:spacing", "w:ind", "w:jc", "w:rPr")

    def para(txt, size=None, italic=False, color=None, bold=False, style=None):
        p = doc.add_paragraph(style=style)
        for s, b in _bold_parts(txt):
            r = p.add_run(s)
            r.bold = True if (b or bold) else None
            r.italic = italic or None
            if size: r.font.size = Pt(size)
            if color: r.font.color.rgb = rgb(color)
        return p

    h = c["health"]
    p = para(f"**Data health: {h['status']}.** {h['text']}", size=8.8)
    p.runs[0].font.color.rgb = rgb(HEALTH_COLOR[h["status"]])
    p.paragraph_format.space_after = Pt(4)
    rule(p)
    p = para(f"{c['title']} - ", style="Heading 1")
    p.add_run(c["date"]).font.color.rgb = rgb(GOLD)
    if c["byline"]:
        para(c["byline"], size=9.3, italic=True, color=SALMON)
    for n in c["notes"]:
        para("Note: " + n, size=9.3, bold=True, color=HEALTH_COLOR["POOR"])

    def table(v):
        tbl = doc.add_table(rows=1 + len(v["rows"]), cols=len(v["head"]))
        tbl.autofit = False
        borders = OxmlElement("w:tblBorders"); b = OxmlElement("w:bottom")
        for k, x in (("val", "single"), ("sz", "6"), ("space", "0"), ("color", NAVY)):
            b.set(qn(f"w:{k}"), x)
        borders.append(b); tbl._tbl.tblPr.insert_element_before(borders, "w:shd", "w:tblLayout", "w:tblCellMar", "w:tblLook")
        ind = OxmlElement("w:tblInd"); ind.set(qn("w:w"), "115"); ind.set(qn("w:type"), "dxa")     # line the table up with the text
        tbl._tbl.tblPr.insert_element_before(ind, "w:tblBorders", "w:shd", "w:tblLayout", "w:tblCellMar", "w:tblLook")
        for i, w in enumerate(v["widths"]):
            tbl.columns[i].width = Inches(w)
        for ri, vals in enumerate([v["head"]] + v["rows"]):
            for ci, x in enumerate(vals):
                cell = tbl.rows[ri].cells[ci]
                cell.width = Inches(v["widths"][ci])
                fill = NAVY if ri == 0 else SHADE if ri % 2 == 0 else None
                if fill:
                    sh = OxmlElement("w:shd"); sh.set(qn("w:val"), "clear"); sh.set(qn("w:color"), "auto"); sh.set(qn("w:fill"), fill)
                    cell._tc.get_or_add_tcPr().append(sh)
                cp = cell.paragraphs[0]
                cp.alignment = WD_ALIGN_PARAGRAPH.LEFT if ci in v["left"] else WD_ALIGN_PARAGRAPH.CENTER
                r = cp.add_run(x); r.font.size = Pt(9.3)
                r.bold = True if ri == 0 or (ci == v["bold"] and x != "–") else None
                if ri == 0:
                    r.font.color.rgb = RGBColor(255, 255, 255)

    after_table = False
    for kind, v in c["blocks"]:
        if kind == "h":
            doc.add_paragraph(v, style="Heading 2")
        elif kind == "p":
            p = para(v)
            if after_table:
                p.paragraph_format.space_before = Pt(2)
        elif kind == "img":
            doc.add_picture(str(chart), width=Inches(7.0))
            doc.inline_shapes[-1]._inline.docPr.set("descr", "Congestion gap between node and hub by hour of day, with the risk of negative congestion")
        else:
            table(v)
        after_table = kind == "table"
    p = para(c["footer"], size=7.8, italic=True)
    p.paragraph_format.space_before = Pt(5)
    rule(p, "top")
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))


# ============================================================
#  MAIN
# ============================================================
def main() -> None:
    ap = argparse.ArgumentParser(description="PJM Morning Congestion Brief")
    ap.add_argument("--date", help="operating day YYYY-MM-DD (default: tomorrow)")
    ap.add_argument("--days", type=int, default=LOOKBACK_DAYS, help="look-back window in days (default 30)")
    ap.add_argument("--csv-dir", help="folder of CSVs exported by hand from dataminer2.pjm.com")
    ap.add_argument("--demo", action="store_true", help="synthetic data, for testing the layout offline")
    ap.add_argument("--sample", action="store_true",
                    help="no key needed: real PJM data bundled in tests/data (6 Oct - 10 Dec 2026), replayed as the 06:30 brief "
                         "for the day after the last sample day")
    ap.add_argument("--morning", action="store_true",
                    help="replay what the 06:30 brief would have known: hide the operating day's DA and the previous day's RT")
    ap.add_argument("--format", default="pdf,html,docx", help="output formats, comma-separated: pdf,html,docx (default all three)")
    ap.add_argument("--out", help="output folder (default ./output)")
    args = ap.parse_args()

    load_dotenv()
    if args.sample:
        args.csv_dir, args.morning = str(HERE / "tests" / "data"), True
    op_day = date.fromisoformat(args.date) if args.date else date.today() + timedelta(days=1)
    d0 = op_day - timedelta(days=args.days + 7)   # extra days so the window is full even with RT lag
    out_dir = Path(args.out) if args.out else OUT_DIR

    banners: list[str] = []      # shown in gold under the title; any banner makes the run "degraded" (exit code 2)
    reset_qa()
    if args.demo:
        plant = {"pnode_id": 1, "pnode_name": "DEMO NODE", "proxy": False}
        raw = make_demo_data(1, HUB_PNODE_ID, d0, op_day - timedelta(days=1))
    elif args.csv_dir:
        plant_id = int(PLANT_PNODE_ID) if PLANT_PNODE_ID else None
        if plant_id is None:
            sys.exit("With --csv-dir, PLANT_PNODE_ID must be set (default 2156111889).")
        plant = {"pnode_id": plant_id, "pnode_name": "TERRA 34.5 KV WILKSNSP" if plant_id == 2156111889 else f"pnode {plant_id}", "proxy": False}
        print(f"Reading {'bundled sample' if args.sample else 'manual'} exports from {args.csv_dir} ...")
        raw = load_manual_csvs(Path(args.csv_dir))
        if args.sample and not args.date:
            per_day = raw[(raw["market"] == "DA") & (raw["pnode_id"] == plant_id)].groupby(raw["ts"].dt.date).size()
            op_day = max(d for d, n in per_day.items() if n >= 23) + timedelta(days=1)
    else:
        plant, raw = fetch_with_safeguards(op_day, d0, banners)

    print(f"\nPJM Morning Congestion Brief  |  operating day {op_day}  |  look-back {args.days} days"
          + ("  |  06:30 replay" if args.morning else "") + "\n")
    if args.morning:
        # What a trader actually had at 06:30 on the day before: DA up to op_day-1, RT up to op_day-2.
        d = raw["ts"].dt.date
        raw = raw[~(((raw["market"] == "DA") & (d >= op_day)) | ((raw["market"] == "RT") & (d >= op_day - timedelta(days=1))))]
    if raw.empty or plant["pnode_id"] not in set(raw["pnode_id"]) or HUB_PNODE_ID not in set(raw["pnode_id"]):
        sys.exit("ERROR: no data for the plant node or the hub. Check the node ids and the date range.")

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tag = "demo" if args.demo else "pjm"
    if not any("last saved download" in b for b in banners):
        raw.sort_values(["pnode_id", "market", "ts"]).to_csv(DATA_DIR / f"lmps_{tag}_{op_day}.csv", index=False)

    print("Checking data ...")
    hourly = build_hourly(raw, plant["pnode_id"], HUB_PNODE_ID)
    qa = quality_check(raw, hourly, op_day, args.days, plant["pnode_id"], HUB_PNODE_ID)
    for n in qa["notes"] or ["clean: no gaps, duplicates or revisions"]:
        print(f"  - {n}")
    if qa["warn"]:
        banners.append("Data check failed: " + "; ".join(n for n in qa["notes"] if "caution" in n or n.startswith("no DA")))

    print("Scoring past calls ...")
    bt = backtest(hourly, op_day)
    model = choose_weight(bt) if not args.demo else {"weight_7d": DEFAULT_WEIGHT, "score": {"n_days": 0}, "reason": "demo"}
    sc = model["score"]
    if sc.get("n_days"):
        print(f"  last {sc['n_days']} days: average miss ${sc['mae']:.2f}/MWh (yesterday-only ${sc['mae_naive_yesterday']:.2f}, "
              f"30-day-only ${sc['mae_naive_30d']:.2f}); range hit rate {sc['band_hit_rate']:.0%}")
    print(f"  weight: {model['weight_7d']:.0%} last 7 days. {model['reason']}")
    live = grade_ledger(hourly) if not args.demo else pd.DataFrame()
    if len(live):
        print(f"  live record: {len(live)} logged call(s) graded, average miss ${live['miss'].abs().mean():.2f}")
    if len(bt) and not args.demo:
        bt.to_csv(DATA_DIR / f"scorecard_{op_day}.csv", index=False)

    print("Computing ...")
    try:
        m = compute(hourly, op_day, args.days, model["weight_7d"])
    except InsufficientData as e:
        sys.exit(f"ERROR: not enough history to write a brief: {e}.")
    m["source"] = ("synthetic demo data" if args.demo else
                   "bundled sample of PJM Data Miner 2 exports (da_hrl_lmps, rt_hrl_lmps)" if args.sample else
                   "PJM Data Miner 2 CSV exports (da_hrl_lmps, rt_hrl_lmps)" if args.csv_dir else
                   f"PJM prices via the GridStatus API ({FEED_DA}, {FEED_RT}, {FEED_RT5})")
    if args.morning:
        m["source"] += f", replayed as known at 06:30 EPT on {op_day - timedelta(days=1):%a %d %b %Y}"
    m["qa"], m["model"], m["banners"], m["live"] = qa, model, banners, live
    m["health"] = data_health(raw, m, op_day, args.days, plant["pnode_id"], HUB_PNODE_ID, banners)
    text = write_text(m, PLANT_LABEL)
    print(f"  data health: {m['health']['status']}. {m['health']['text']}")
    print(f"  DA vs RT: {text['verdict'].replace('**', '')}")
    if not args.demo and not args.sample:
        log_prediction(m, model["weight_7d"], m["source"])

    out_dir.mkdir(parents=True, exist_ok=True)
    chart = out_dir / f"chart_{op_day}.png"
    make_chart(m, chart)
    content = brief_content(m, text, plant, args.demo)
    stem = out_dir / f"Morning_Congestion_Brief_{op_day}{'_DEMO' if args.demo else ''}"
    formats = [f.strip().lower() for f in args.format.split(",") if f.strip()]
    written = []
    if "pdf" in formats:
        pages = write_pdf(content, chart, stem.with_suffix(".pdf"))
        written.append(f"{stem.with_suffix('.pdf')}  ({pages} page)")
    if "html" in formats:
        write_html(content, chart, stem.with_suffix(".html")); written.append(str(stem.with_suffix(".html")))
    if "docx" in formats:
        write_docx(content, chart, stem.with_suffix(".docx")); written.append(str(stem.with_suffix(".docx")))
    print("\nDone.\n  " + "\n  ".join(written))
    if banners:
        print("DEGRADED RUN (exit code 2): " + " | ".join(banners))
        sys.exit(2)


def fetch_with_safeguards(op_day: date, d0: date, banners: list) -> tuple[dict, pd.DataFrame]:
    """API pull with two safety nets: a renamed or retired plant node, and an API that is down or rejects the key."""
    try:
        key = get_api_key()
        print("Resolving nodes ...")
        plant = resolve_plant_node(key)
        print(f"  plant: {plant['pnode_name']} ({plant['pnode_id']})   hub: {HUB_LABEL} ({HUB_PNODE_ID})")
        print("Downloading LMPs ...")
        raw = fetch_lmps(key, [plant["pnode_id"], HUB_PNODE_ID], d0, op_day)
        plant_rows = int((raw["pnode_id"] == plant["pnode_id"]).sum()) if len(raw) else 0
        if plant_rows < 24:
            # Safety net 1: PJM retired or renamed the node (it already happened once, in May 2021).
            print(f"  WARNING: pnode {plant['pnode_id']} returned {plant_rows} rows. Searching the pnode list by name ...")
            found = resolve_plant_node(key, force_search=True)
            if found["pnode_id"] != plant["pnode_id"]:
                more = fetch_lmps(key, [found["pnode_id"]], d0, op_day)
                raw = pd.concat([raw[raw["pnode_id"] != plant["pnode_id"]], more], ignore_index=True)
                banners.append(f"Plant node {plant['pnode_id']} returned no data; switched to {found['pnode_name']} "
                               f"({found['pnode_id']}) found by name. Confirm and set PLANT_PNODE_ID.")
                plant = found
        return plant, raw
    except (requests.RequestException, ApiError) as e:
        # Safety net 2: API down, rate-limited or key rejected. Fall back to the newest cached pull.
        cached = sorted(DATA_DIR.glob("lmps_pjm_*.csv"))
        if not cached:
            sys.exit(f"ERROR: GridStatus API failed ({e}) and there is no cached data to fall back on.")
        f = cached[-1]
        print(f"  WARNING: GridStatus API failed ({e}). Using cached data {f.name}.")
        raw = pd.read_csv(f)
        raw["ts"] = pd.to_datetime(raw["ts"], utc=True).dt.tz_convert("America/New_York")
        raw["unverified"] = raw.get("unverified", False)
        pid = int(PLANT_PNODE_ID) if PLANT_PNODE_ID else int(raw.loc[raw["pnode_id"] != HUB_PNODE_ID, "pnode_id"].iloc[0])
        banners.append(f"GridStatus API unavailable ({e}); this brief uses the last saved download, with prices through {raw['ts'].max():%d %b %Y}.")
        return {"pnode_id": pid, "pnode_name": "TERRA 34.5 KV WILKSNSP" if pid == 2156111889 else f"pnode {pid}", "proxy": False}, raw


if __name__ == "__main__":
    main()
