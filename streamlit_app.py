# NOAA (api.weather.gov) forecast viewer for Colorado cities
import csv
import io
import json
import os
import re
import ssl
import urllib.request
import uuid

import pandas as pd
import polars as pl
import pydeck as pdk
import streamlit as st
from rapidfuzz import fuzz, process

try:
    # usaddress depends on python-crfsuite, a C++ extension that needs the MSVC runtime on Windows
    import usaddress
except ImportError:
    usaddress = None

# Fallback when usaddress is unavailable: trim trailing unit/suite designators with a regex
UNIT_PATTERN = re.compile(r"\s*,?\s*(?:\b(?:APT|UNIT|STE|SUITE|BLDG|RM|ROOM|FL|FLOOR)\b\.?|#)\s*\S*\d\S*$", re.IGNORECASE)


NOAA_BASE = "https://api.weather.gov"
# NOAA requires a User-Agent identifying the application
HEADERS = {"User-Agent": "closure_alert-streamlit (snowflake)", "Accept": "application/geo+json"}
ZONES = ("COZ081", "COZ084", "COZ085")  # NOAA public forecast zones
LOCAL_TZ = "America/Denver"
DATETIME_FMT = "%m/%d/%Y %H:%M:%S"

st.set_page_config(page_title="Colorado Weather Forecast", layout="wide")
st.title(f"School Closure Prediction — NOAA Zones {', '.join(ZONES)}")
st.caption("Source: NOAA National Weather Service (api.weather.gov)")

SCHOOLS_SQL = """
    SELECT
        SCHOOL_NUMBER AS "School #",
        NAME          AS "School",
        ABBREVIATION  AS "Abbreviation",
        SCHOOLADDRESS AS "Address",
        SCHOOLCITY    AS "City",
        SCHOOLSTATE   AS "State",
        SCHOOLZIP     AS "Zip",
        SCHOOLPHONE   AS "Phone"
    FROM PD_COLORADOSPRINGSD11USCO.PSSIS.SCHOOLS
    WHERE SCHOOL_NUMBER <> 999999
      AND NULLIF(TRIM(SCHOOLADDRESS), '') IS NOT NULL
    ORDER BY NAME
"""


DEFAULT_STATE = "CO"
# Common abbreviations in district address data, expanded before fuzzy city matching
CITY_ABBREV = {"SPGS": "SPRINGS", "SPG": "SPRINGS", "COLO": "COLORADO", "FT": "FORT", "MT": "MOUNT"}
# usaddress labels kept for the street line sent to Census; unit/suite labels are dropped
STREET_LABELS = (
    "AddressNumberPrefix", "AddressNumber", "AddressNumberSuffix",
    "StreetNamePreModifier", "StreetNamePreDirectional", "StreetNamePreType",
    "StreetName", "StreetNamePostType", "StreetNamePostDirectional", "StreetNamePostModifier",
    "USPSBoxType", "USPSBoxID",
)
CENSUS_MIN_SCORE = 85  # rapidfuzz token_set_ratio between our address and Census's matched address
CITY_MIN_SCORE = 90  # rapidfuzz WRatio for city name -> GeoNames place


def _norm_city(city: str | None) -> str:
    words = re.sub(r"[^A-Z0-9 ]", " ", str(city or "").upper()).split()
    return " ".join(CITY_ABBREV.get(w, w) for w in words)


def _parse_address(street: str | None, city: str | None, state: str | None, zip_: str | None) -> dict:
    # usaddress splits the address into components; unparseable input falls back to the raw values
    street, city, state, zip_ = (str(v or "").strip() for v in (street, city, state, zip_))
    tagged = {}
    if usaddress is not None:
        try:
            tagged, _ = usaddress.tag(", ".join(p for p in (street, city, state, zip_) if p))
        except usaddress.RepeatedLabelError:
            pass
    else:
        street = UNIT_PATTERN.sub("", street)
    zip5 = zip_[:5] if re.fullmatch(r"\d{5}", zip_[:5]) else str(tagged.get("ZipCode", ""))[:5]
    return {
        "STREET": re.sub(r"[.#]", "", " ".join(tagged[k] for k in STREET_LABELS if k in tagged) or street).upper(),
        "CITY": _norm_city(city or tagged.get("PlaceName")),
        "STATE": (state or tagged.get("StateName") or DEFAULT_STATE).upper()[:2],
        "ZIP": zip5 if re.fullmatch(r"\d{5}", zip5) else "",
    }


def _prep_geo(df: pl.DataFrame) -> pl.DataFrame:
    # Normalize ZIP/CITY/STATE and make sure LAT/LON exist as floats
    for c in ("LAT", "LON"):
        if c not in df.columns:
            df = df.with_columns(pl.lit(None, dtype=pl.Float64).alias(c))
    zip5 = pl.col("ZIP").cast(pl.Utf8).fill_null("").str.strip_chars().str.slice(0, 5)
    state = pl.col("STATE").cast(pl.Utf8).fill_null("").str.strip_chars().str.to_uppercase()
    return df.with_columns(
        pl.when(zip5.str.contains(r"^\d{5}$")).then(zip5).otherwise(pl.lit("")).alias("ZIP"),
        pl.col("CITY").cast(pl.Utf8).fill_null("").map_elements(_norm_city, return_dtype=pl.Utf8).alias("CITY"),
        pl.when(state == "").then(pl.lit(DEFAULT_STATE)).otherwise(state).alias("STATE"),
        pl.col("LAT").cast(pl.Float64),
        pl.col("LON").cast(pl.Float64),
    )


@st.cache_resource(show_spinner=False)
def _geonames() -> tuple[pl.DataFrame, pl.DataFrame]:
    # pgeocode only downloads and caches the GeoNames US postal file; all lookups are polars joins
    import pgeocode

    # pgeocode calls urllib.request.urlopen() without an SSL context; route it through
    # the same CA bundle used for NOAA so the GeoNames download verifies in Docker
    urllib.request.install_opener(
        urllib.request.build_opener(urllib.request.HTTPSHandler(context=SSL_CTX))
    )
    raw = pl.from_pandas(
        pgeocode.Nominatim("us")._data[["postal_code", "place_name", "state_code", "latitude", "longitude"]]
    ).drop_nulls(["latitude", "longitude"])
    raw = raw.with_columns(
        pl.col("postal_code").cast(pl.Utf8).str.zfill(5).alias("ZIP"),
        pl.col("state_code").cast(pl.Utf8).str.to_uppercase().alias("STATE"),
        pl.col("place_name").cast(pl.Utf8).map_elements(_norm_city, return_dtype=pl.Utf8).alias("CITY"),
    )
    zips = raw.group_by("ZIP").agg(
        pl.col("latitude").mean().alias("REF_LAT"), pl.col("longitude").mean().alias("REF_LON")
    )
    places = raw.group_by("STATE", "CITY").agg(
        pl.col("latitude").mean().alias("REF_LAT"), pl.col("longitude").mean().alias("REF_LON")
    )
    return zips, places


def _coalesce_ref(df: pl.DataFrame, ref: pl.DataFrame, on: list[str], source: str) -> pl.DataFrame:
    # Left-join reference coordinates and use them only where LAT/LON is still missing
    filled = pl.col("LAT").is_null() & pl.col("REF_LAT").is_not_null()
    return (
        df.join(ref, on=on, how="left")
        .with_columns(
            pl.when(filled).then(pl.lit(source)).otherwise(pl.col("GEO_SOURCE")).alias("GEO_SOURCE"),
            pl.coalesce("LAT", "REF_LAT").alias("LAT"),
            pl.coalesce("LON", "REF_LON").alias("LON"),
        )
        .drop("REF_LAT", "REF_LON")
    )


def _fill_from_reference(df: pl.DataFrame) -> pl.DataFrame:
    # Expects normalized ZIP/CITY/STATE plus LAT/LON/GEO_SOURCE. Fallbacks: zip centroid, then fuzzy city match
    zips, places = _geonames()
    df = _coalesce_ref(df, zips, ["ZIP"], "Zip centroid")

    need = df.filter(pl.col("LAT").is_null() & (pl.col("CITY") != "")).select("STATE", "CITY").unique()
    matches = []
    for state, city in need.iter_rows():
        cand = places.filter(pl.col("STATE") == state)
        hit = process.extractOne(city, cand["CITY"].to_list(), scorer=fuzz.WRatio, score_cutoff=CITY_MIN_SCORE)
        if hit:
            matches.append((state, city, cand["REF_LAT"][hit[2]], cand["REF_LON"][hit[2]]))
    if matches:
        ref = pl.DataFrame(matches, schema=["STATE", "CITY", "REF_LAT", "REF_LON"], orient="row")
        df = _coalesce_ref(df, ref, ["STATE", "CITY"], "City match")
    return df


CENSUS_BATCH_URL = "https://geocoding.geo.census.gov/geocoder/locations/addressbatch"


@st.cache_data(ttl=86400, show_spinner=False)
def _census_geocode(rows: tuple[tuple[str, str, str, str, str], ...]) -> pl.DataFrame:
    # US Census batch geocoder (free, no key): one POST of "id,street,city,state,zip" rows
    buf = io.StringIO()
    csv.writer(buf).writerows(rows)
    boundary = uuid.uuid4().hex
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"benchmark\"\r\n\r\nPublic_AR_Current\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"addressFile\"; filename=\"schools.csv\"\r\n"
        f"Content-Type: text/csv\r\n\r\n{buf.getvalue()}\r\n--{boundary}--\r\n"
    ).encode("utf-8")
    req = urllib.request.Request(
        CENSUS_BATCH_URL,
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}", "User-Agent": HEADERS["User-Agent"]},
    )
    with urllib.request.urlopen(req, timeout=120, context=SSL_CTX) as resp:
        text = resp.read().decode("utf-8", errors="replace")
    # Response columns: id, input address, Match/No_Match/Tie, match type, matched address, "lon,lat", ...
    recs = [
        (int(r[0]), r[4], float(r[5].split(",", 1)[1]), float(r[5].split(",", 1)[0]))
        for r in csv.reader(io.StringIO(text))
        if len(r) >= 6 and r[2] == "Match" and "," in r[5]
    ]
    return pl.DataFrame(
        recs, schema={"ROW_ID": pl.Int64, "MATCHED": pl.Utf8, "C_LAT": pl.Float64, "C_LON": pl.Float64}, orient="row"
    )


def _match_score(r: dict) -> float | None:
    if not r["MATCHED"]:
        return None
    ours = f"{r['STREET']} {r['CITY']} {r['STATE']} {r['ZIP']}"
    return fuzz.token_set_ratio(ours, r["MATCHED"].replace(",", " ").upper())


CENSUS_BATCH_MAX = 9000  # Census batch geocoder accepts up to 10,000 rows per request


def _geocode_addresses(df: pl.DataFrame, street: str, city: str, state: str, zip_: str, label: str) -> pl.DataFrame:
    # usaddress-parse the address columns, geocode the street line with the Census batch geocoder
    # (accepted only when rapidfuzz agrees the matched address is ours), then fall back to zip/city.
    # Adds ROW_ID, STREET, CITY, STATE, ZIP, LAT, LON, GEO_SOURCE.
    df = df.with_row_index("ROW_ID").with_columns(pl.col("ROW_ID").cast(pl.Int64))
    parsed = pl.DataFrame(
        [_parse_address(*r) for r in df.select(street, city, state, zip_).cast(pl.Utf8).iter_rows()],
        schema={"STREET": pl.Utf8, "CITY": pl.Utf8, "STATE": pl.Utf8, "ZIP": pl.Utf8},
    )
    df = pl.concat([df, parsed], how="horizontal").with_columns(
        pl.lit(None, dtype=pl.Float64).alias("LAT"),
        pl.lit(None, dtype=pl.Float64).alias("LON"),
        pl.lit(None, dtype=pl.Utf8).alias("GEO_SOURCE"),
    )

    # 1) Street-address geocoding via the Census batch geocoder
    try:
        rows = tuple(
            (str(i), s, c, stt, z)
            for i, s, c, stt, z in df.filter(pl.col("STREET") != "").select("ROW_ID", "STREET", "CITY", "STATE", "ZIP").iter_rows()
        )
        census = pl.concat(
            [_census_geocode(rows[i : i + CENSUS_BATCH_MAX]) for i in range(0, len(rows), CENSUS_BATCH_MAX)]
            or [pl.DataFrame(schema={"ROW_ID": pl.Int64, "MATCHED": pl.Utf8, "C_LAT": pl.Float64, "C_LON": pl.Float64})]
        )
        df = df.join(census, on="ROW_ID", how="left")
        score = pl.struct("STREET", "CITY", "STATE", "ZIP", "MATCHED").map_elements(_match_score, return_dtype=pl.Float64)
        ok = score >= CENSUS_MIN_SCORE
        df = df.with_columns(
            pl.when(ok).then(pl.col("C_LAT")).alias("LAT"),
            pl.when(ok).then(pl.col("C_LON")).alias("LON"),
            pl.when(ok).then(pl.lit("Address")).alias("GEO_SOURCE"),
        ).drop("MATCHED", "C_LAT", "C_LON")
    except Exception as e:
        st.warning(f"{label} address lat/lon lookup (Census geocoder) failed: {e}")

    # 2) Zip-centroid, then fuzzy city-name fallback for anything Census didn't confidently match
    try:
        df = _fill_from_reference(df)
    except Exception as e:
        st.warning(f"{label} zip/city lat/lon fallback (GeoNames) failed: {e}")
    return df


@st.cache_data(ttl=3600, show_spinner=False)
def get_schools() -> pl.DataFrame:
    df = _geocode_addresses(
        pl.from_pandas(conn.query(SCHOOLS_SQL, ttl=3600)), "Address", "City", "State", "Zip", "School"
    )
    return df.rename({"LAT": "Lat", "LON": "Lon", "GEO_SOURCE": "Geo Source"}).select(
        "School #", "School", "Abbreviation", "Address", "City", "State", "Zip", "Phone", "Lat", "Lon", "Geo Source"
    )


# Active students' Home-address coordinates already geocoded by PowerSchool (PERSONADDRESS).
# Returns only LAT/LON/ZIP/CITY/STATE: no student IDs, names, or street addresses reach the app.
STUDENT_POINTS_SQL = """
    SELECT LAT, LON, ZIP, CITY, STATE
    FROM (
        SELECT
            s.DCID,
            IFF(pa.GEOCODELATITUDE <> 0 AND pa.GEOCODELONGITUDE <> 0, pa.GEOCODELATITUDE, NULL)::FLOAT AS LAT,
            IFF(pa.GEOCODELATITUDE <> 0 AND pa.GEOCODELONGITUDE <> 0, pa.GEOCODELONGITUDE, NULL)::FLOAT AS LON,
            LEFT(TRIM(s.ZIP), 5) AS ZIP,
            TRIM(s.CITY) AS CITY,
            TRIM(s.STATE) AS STATE
        FROM PD_COLORADOSPRINGSD11USCO.PSSIS.STUDENTS s
        LEFT JOIN PD_COLORADOSPRINGSD11USCO.PSSIS.PERSONADDRESSASSOC paa
            ON paa.PERSONID = s.PERSON_ID AND paa.ADDRESSTYPECODESETID = 19  -- Home
        LEFT JOIN PD_COLORADOSPRINGSD11USCO.PSSIS.PERSONADDRESS pa
            ON pa.PERSONADDRESSID = paa.PERSONADDRESSID
        WHERE s.ENROLL_STATUS = 0
        QUALIFY ROW_NUMBER() OVER (
            PARTITION BY s.DCID ORDER BY (LAT IS NULL), paa.ADDRESSPRIORITYORDER NULLS LAST
        ) = 1
    )
"""


@st.cache_data(ttl=3600, show_spinner=False)
def get_student_points() -> pl.DataFrame:
    df = pl.from_pandas(conn.query(STUDENT_POINTS_SQL, ttl=3600))
    df = _prep_geo(df.rename({c: c.upper() for c in df.columns}))
    df = df.with_columns(pl.when(pl.col("LAT").is_not_null()).then(pl.lit("PowerSchool")).alias("GEO_SOURCE"))
    try:
        # Zip-centroid / city fallbacks are local lookups (no addresses leave the app)
        df = _fill_from_reference(df)
    except Exception as e:
        st.warning(f"Student zip/city lat/lon fallback (GeoNames) failed: {e}")
    return df.drop_nulls(["LAT", "LON"]).select("LAT", "LON", pl.col("GEO_SOURCE").alias("Geo Source"))


# Active employees (HR_STATUS 'A') from the BusinessPlus HR master. HR_EMPMSTR has no geocodes, so
# home addresses (ST_1) are geocoded via Census; rows are de-duplicated per address with a headcount and
# no IDs or names are selected. Only aggregated coordinates + headcounts are returned from the loader.
EMPLOYEE_ADDR_SQL = """
    SELECT TRIM(ST_1) AS STREET, TRIM(CITY) AS CITY, TRIM(STATE) AS STATE, LEFT(TRIM(ZIP), 5) AS ZIP, COUNT(*) AS N
    FROM PD_COLORADOSPRINGSD11USCO.BP.HR_EMPMSTR
    WHERE HR_STATUS = 'A'
    GROUP BY 1, 2, 3, 4
"""


@st.cache_data(ttl=3600, show_spinner=False)
def get_employee_points() -> pl.DataFrame:
    df = pl.from_pandas(conn.query(EMPLOYEE_ADDR_SQL, ttl=3600))
    df = df.rename({c: c.upper() for c in df.columns}).rename(
        {"STREET": "RAW_STREET", "CITY": "RAW_CITY", "STATE": "RAW_STATE", "ZIP": "RAW_ZIP"}
    )
    df = _geocode_addresses(df, "RAW_STREET", "RAW_CITY", "RAW_STATE", "RAW_ZIP", "Employee")
    # Drop addresses: only coordinates, how they were placed, and headcount leave this function
    return (
        df.drop_nulls(["LAT", "LON"])
        .group_by("LAT", "LON", "GEO_SOURCE")
        .agg(pl.col("N").sum())
        .rename({"GEO_SOURCE": "Geo Source"})
    )


def _is_docker() -> bool:
    # secrets.toml local_development = "false" means Docker (certificate auth).
    # Inside Snowflake there is no secrets.toml, so any lookup failure means Snowflake.
    try:
        return str(st.secrets.get("local_development", "")).strip().lower() == "false"
    except Exception:
        return False


def get_connection():
    if _is_docker():
        # Imported lazily: this module reads Azure/cert secrets at import time
        import app.snowflake_client as snowflake_client

        return snowflake_client.get_snowflake_connection()
    return st.connection("snowflake", ttl=os.getenv("SNOWFLAKE_CONNECTION_TTL"))


conn = get_connection()


def _ssl_context() -> ssl.SSLContext:
    # Containers often lack system CA certs; prefer an explicit bundle when available
    ca_file = os.getenv("SSL_CERT_FILE") or os.getenv("REQUESTS_CA_BUNDLE")
    if not ca_file:
        try:
            import certifi

            ca_file = certifi.where()
        except ImportError:
            ca_file = None
    return ssl.create_default_context(cafile=ca_file)


SSL_CTX = _ssl_context()


def _get_json(url: str) -> dict:
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=20, context=SSL_CTX) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _to_local(values: list) -> pd.Series:
    # Convert NOAA ISO-8601 timestamps to Colorado local time (handles MST/MDT) as MM/DD/YYYY HH24:MI:SS
    ts = pd.to_datetime(pd.Series(values, dtype="object"), utc=True, errors="coerce")
    return ts.dt.tz_convert(LOCAL_TZ).dt.strftime(DATETIME_FMT)


@st.cache_data(ttl=1800, show_spinner=False)
def get_forecast(lat: float, lon: float) -> tuple[pd.DataFrame, str, dict, dict]:
    points_json = _get_json(f"{NOAA_BASE}/points/{lat:.4f},{lon:.4f}")
    points = points_json["properties"]
    forecast_url = points["forecastHourly"]
    forecast_json = _get_json(forecast_url)
    periods = forecast_json["properties"]["periods"]
    df = pd.DataFrame(
        {
            "Start": _to_local([p["startTime"] for p in periods]),
            "End": _to_local([p["endTime"] for p in periods]),
            "Temp (°F)": [p.get("temperature") for p in periods],
            "Wind": [f"{p.get('windSpeed', '')} {p.get('windDirection', '')}".strip() for p in periods],
            "Precip %": [(p.get("probabilityOfPrecipitation") or {}).get("value") for p in periods],
            "Short Forecast": [p.get("shortForecast") for p in periods],
        }
    )
    office = f"{points.get('gridId')} {points.get('gridX')},{points.get('gridY')}"
    return df, office, points_json, forecast_json


def _ring_center(geometry: dict | None) -> tuple[float, float] | None:
    # Vertex average of the largest outer ring; used as the zone's point for the hourly forecast
    rings = _outer_rings(geometry)
    if not rings:
        return None
    ring = max(rings, key=len)
    if len(ring) > 1 and ring[0] == ring[-1]:
        ring = ring[:-1]  # GeoJSON rings repeat the first vertex at the end
    return (sum(c[1] for c in ring) / len(ring), sum(c[0] for c in ring) / len(ring))


@st.cache_data(ttl=86400, show_spinner=False)
def get_zone(zone: str) -> dict:
    # Zone metadata: name + outline geometry
    return _get_json(f"{NOAA_BASE}/zones/forecast/{zone}")


@st.cache_data(ttl=1800, show_spinner=False)
def get_zone_text_forecast(zone: str) -> tuple[pd.DataFrame, dict]:
    zf_json = _get_json(f"{NOAA_BASE}/zones/forecast/{zone}/forecast")
    periods = (zf_json.get("properties") or {}).get("periods", [])
    df = pd.DataFrame(
        {
            "Period": [p.get("name") for p in periods],
            "Forecast": [p.get("detailedForecast") for p in periods],
        }
    )
    return df, zf_json


@st.cache_data(ttl=300, show_spinner=False)
def get_alerts(zones: tuple[str, ...]) -> tuple[pd.DataFrame, dict]:
    alerts_json = _get_json(f"{NOAA_BASE}/alerts/active?zone={','.join(zones)}")
    rows = [f.get("properties", {}) for f in alerts_json.get("features", [])]
    df = pd.DataFrame(
        {
            "Zone": [
                ", ".join(z for z in zones if any(u.endswith(f"/{z}") for u in a.get("affectedZones", [])))
                for a in rows
            ],
            "Event": [a.get("event") for a in rows],
            "Severity": [a.get("severity") for a in rows],
            "Urgency": [a.get("urgency") for a in rows],
            "Certainty": [a.get("certainty") for a in rows],
            "Effective": _to_local([a.get("effective") for a in rows]),
            "Expires": _to_local([a.get("expires") for a in rows]),
            "Headline": [a.get("headline") for a in rows],
            "Area": [a.get("areaDesc") for a in rows],
            "Description": [a.get("description") for a in rows],
            "Instruction": [a.get("instruction") for a in rows],
        }
    )
    return df, alerts_json


WINTER_PATTERN = re.compile(r"\b(snow|flurries|ice|freezing)\b", re.IGNORECASE)


def _outer_rings(geometry: dict | None) -> list:
    # GeoJSON Polygon / MultiPolygon -> list of outer rings ([[lon, lat], ...]); zone-based alerts have no geometry
    if not geometry:
        return []
    coords = geometry.get("coordinates") or []
    if geometry.get("type") == "Polygon":
        return coords[:1]
    if geometry.get("type") == "MultiPolygon":
        return [poly[0] for poly in coords if poly]
    return []


def highlight_winter(row: pd.Series, threshold: int) -> list[str]:
    style = ""
    if WINTER_PATTERN.search(str(row.get("Short Forecast") or "")):
        precip = row.get("Precip %")
        precip = 0 if pd.isna(precip) else precip
        # Red = winter weather above the school alert threshold
        color = "#ff4b4b" if precip > threshold else "#ff00ff"
        style = f"background-color: {color}; color: white"
    return [style] * len(row)


col1, _ = st.columns([1, 2])
precip_threshold = col1.number_input(
    "School alert precip %",
    min_value=0,
    max_value=100,
    value=60,
    step=5,
    help="Winter-weather hours with precipitation chance above this are highlighted red.",
)

# Load schools up front so their locations can be plotted on the map
schools_df, schools_error = None, None
try:
    with st.spinner("Loading schools..."):
        schools_df = get_schools()
except Exception as e:
    schools_error = e

students_df, students_error = None, None
try:
    with st.spinner("Loading student locations..."):
        students_df = get_student_points()
except Exception as e:
    students_error = e

employees_df, employees_error = None, None
try:
    with st.spinner("Loading employee locations..."):
        employees_df = get_employee_points()
except Exception as e:
    employees_error = e

map_slot = st.empty()
zone_info, alerts_json = {}, None

tabs = st.tabs(list(ZONES))
for zone, tab in zip(ZONES, tabs):
    with tab:
        try:
            with st.spinner(f"Fetching NOAA zone {zone}..."):
                zone_json = get_zone(zone)
            props = zone_json.get("properties") or {}
            center = _ring_center(zone_json.get("geometry"))
            zone_info[zone] = {"name": props.get("name") or zone, "geometry": zone_json.get("geometry"), "center": center}
            st.subheader(f"{zone} — {zone_info[zone]['name']}")

            if center is None:
                st.warning(f"NOAA returned no outline for {zone}, so an hourly forecast can't be located.")
            else:
                zlat, zlon = center
                with st.spinner(f"Fetching NOAA hourly forecast for {zone}..."):
                    df, office, points_json, forecast_json = get_forecast(zlat, zlon)
                st.caption(f"Hourly forecast at zone center {zlat:.4f}, {zlon:.4f} · NWS grid {office}")
                st.dataframe(
                    df.style.apply(highlight_winter, axis=1, threshold=precip_threshold),
                    width="stretch",
                    hide_index=True,
                )

            st.markdown("**Zone text forecast**")
            with st.spinner(f"Fetching NOAA zone text forecast for {zone}..."):
                zf_df, zf_json = get_zone_text_forecast(zone)
            st.dataframe(zf_df, width="stretch", hide_index=True)
        except Exception as e:
            st.error(
                f"Could not retrieve NOAA data for {zone}: {e}\n\n"
                "If this is a network/DNS error, attach an External Access Integration "
                "allowing api.weather.gov:443 in App Settings."
            )

st.subheader("Active Alerts")
try:
    with st.spinner("Fetching active NOAA alerts..."):
        alerts_df, alerts_json = get_alerts(ZONES)
    if alerts_df.empty:
        st.success(f"No active alerts for {', '.join(ZONES)}.")
    else:
        st.warning(f"{len(alerts_df)} active alert(s) for {', '.join(ZONES)}.")
        st.dataframe(alerts_df, width="stretch", hide_index=True)
except Exception as e:
    st.error(f"Could not retrieve NOAA alerts: {e}")


# Map: zone outlines, alert polygons, and schools
centers = [z["center"] for z in zone_info.values() if z["center"]]
view_lat = sum(c[0] for c in centers) / len(centers) if centers else 38.8339
view_lon = sum(c[1] for c in centers) / len(centers) if centers else -104.8214

polygon_rows = []
for zone, z in zone_info.items():
    polygon_rows += [
        {"polygon": ring, "fill": [0, 128, 255, 40], "line": [0, 90, 200], "label": f"{zone} — {z['name']}"}
        for ring in _outer_rings(z["geometry"])
    ]
if alerts_json:
    for feat in alerts_json.get("features", []):
        event = (feat.get("properties") or {}).get("event", "Alert")
        polygon_rows += [
            {"polygon": ring, "fill": [255, 0, 0, 60], "line": [200, 0, 0], "label": event}
            for ring in _outer_rings(feat.get("geometry"))
        ]

point_rows = []
if schools_df is not None:
    for s in schools_df.drop_nulls(["Lat", "Lon"]).iter_rows(named=True):
        point_rows.append(
            {"lon": s["Lon"], "lat": s["Lat"], "color": [255, 140, 0, 200], "radius": 250, "label": s["School"]}
        )

layers = [
    # Very light green tint over the basemap; drawn first so zones, alerts and schools sit on top
    pdk.Layer(
        "PolygonLayer",
        data=pd.DataFrame([{"polygon": [[-180, -85], [180, -85], [180, 85], [-180, 85]]}]),
        get_polygon="polygon",
        get_fill_color=[232, 245, 233, 150],
        stroked=False,
        pickable=False,
    )
]
if polygon_rows:
    layers.append(
        pdk.Layer(
            "PolygonLayer",
            data=pd.DataFrame(polygon_rows),
            get_polygon="polygon",
            get_fill_color="fill",
            get_line_color="line",
            line_width_min_pixels=2,
            pickable=True,
        )
    )
if students_df is not None and not students_df.is_empty():
    # Student density (purple range); not pickable, so no per-student detail is exposed
    layers.append(
        pdk.Layer(
            "HeatmapLayer",
            data=students_df.select(pl.col("LAT").alias("lat"), pl.col("LON").alias("lon")).to_pandas(),
            get_position="[lon, lat]",
            get_weight=1,
            radius_pixels=30,
            intensity=1,
            threshold=0.05,
            opacity=0.6,
            color_range=[
                [243, 229, 245],
                [206, 147, 216],
                [171, 71, 188],
                [142, 36, 170],
                [106, 27, 154],
                [74, 20, 140],
            ],
        )
    )
if employees_df is not None and not employees_df.is_empty():
    # Employee density (teal range), weighted by headcount per zip centroid; not pickable
    layers.append(
        pdk.Layer(
            "HeatmapLayer",
            data=employees_df.select(pl.col("LAT").alias("lat"), pl.col("LON").alias("lon"), pl.col("N").alias("n")).to_pandas(),
            get_position="[lon, lat]",
            get_weight="n",
            radius_pixels=30,
            intensity=1,
            threshold=0.05,
            opacity=0.6,
            color_range=[
                [224, 242, 241],
                [128, 203, 196],
                [38, 166, 154],
                [0, 137, 123],
                [0, 105, 92],
                [0, 77, 64],
            ],
        )
    )
if point_rows:
    # Heat map of school density
    layers.append(
        pdk.Layer(
            "HeatmapLayer",
            data=pd.DataFrame(point_rows),
            get_position="[lon, lat]",
            get_weight=1,
            radius_pixels=40,
            intensity=1,
            threshold=0.05,
            opacity=0.7,
        )
    )
with map_slot.container():
    st.pydeck_chart(
        pdk.Deck(
            layers=layers,
            initial_view_state=pdk.ViewState(latitude=view_lat, longitude=view_lon, zoom=8),
            tooltip={"text": "{label}"},
        ),
        height=520,
    )
    st.caption("Blue = NOAA zones · Red = alert areas · Heat = school density · Purple = student density · Teal = employee density")

    def _src_counts(df: pl.DataFrame, weight: str | None = None) -> dict:
        agg = pl.col(weight).sum() if weight else pl.len()
        return dict(df.group_by("Geo Source").agg(agg.alias("n")).iter_rows())

    if schools_df is not None:
        src = _src_counts(schools_df.drop_nulls(["Lat", "Lon"]))
        st.caption(
            f"Schools: {sum(src.values()):,} of {len(schools_df):,} mapped "
            f"({src.get('Address', 0):,} address, {src.get('Zip centroid', 0):,} zip centroid, "
            f"{src.get('City match', 0):,} city match)"
        )
    if employees_df is not None:
        src = _src_counts(employees_df, "N")
        st.caption(
            f"Employees: {int(employees_df['N'].sum()):,} active mapped "
            f"({src.get('Address', 0):,} address, {src.get('Zip centroid', 0):,} zip centroid, "
            f"{src.get('City match', 0):,} city match)"
        )
    if students_df is not None:
        src = _src_counts(students_df)
        st.caption(
            f"Students: {len(students_df):,} mapped "
            f"({src.get('PowerSchool', 0):,} PowerSchool, {src.get('Zip centroid', 0):,} zip centroid, "
            f"{src.get('City match', 0):,} city match)"
        )

    # Combined table of mapped points; students/employees carry only coordinates (no names or IDs)
    frames = []
    if schools_df is not None:
        frames.append(
            schools_df.drop_nulls(["Lat", "Lon"]).select(
                pl.lit("School").alias("Type"), pl.col("School").alias("Name"), "Lat", "Lon", "Geo Source",
                pl.lit(1, dtype=pl.Int64).alias("Count"),
            )
        )
    if students_df is not None:
        frames.append(
            students_df.select(
                pl.lit("Student").alias("Type"), pl.lit(None, dtype=pl.Utf8).alias("Name"),
                pl.col("LAT").alias("Lat"), pl.col("LON").alias("Lon"), "Geo Source",
                pl.lit(1, dtype=pl.Int64).alias("Count"),
            )
        )
    if employees_df is not None:
        frames.append(
            employees_df.select(
                pl.lit("Employee").alias("Type"), pl.lit(None, dtype=pl.Utf8).alias("Name"),
                pl.col("LAT").alias("Lat"), pl.col("LON").alias("Lon"), "Geo Source",
                pl.col("N").cast(pl.Int64).alias("Count"),
            )
        )
    if frames:
        map_points_df: pd.DataFrame = pl.concat(frames, how="vertical_relaxed").to_pandas()
        st.markdown("**Mapped locations**")
        st.dataframe(map_points_df, width="stretch", hide_index=True)

if schools_error is not None:
    st.error(f"Could not load schools from Snowflake: {schools_error}")
if students_error is not None:
    st.error(f"Could not load student locations from Snowflake: {students_error}")
if employees_error is not None:
    st.error(f"Could not load employee locations from Snowflake: {employees_error}")
