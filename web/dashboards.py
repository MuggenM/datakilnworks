import os
import re
import json
import time
import uuid
import hashlib
import logging
import duckdb
from typing import Dict, Any, List, Optional
from web.audit import log_query

logger = logging.getLogger("localspark.dashboards")

# Query result cache: {cache_key: {result, timestamp, ttl}}
QUERY_CACHE = {}
CACHE_TTL_SECONDS = 300  # 5 minutes default
MAX_CACHE_SIZE = 100  # Maximum number of cached queries

WAREHOUSE_DIR = os.getenv("WAREHOUSE_DIR", "/workspace/warehouse")
if not os.path.exists(WAREHOUSE_DIR):
    local_alt = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "warehouse"))
    if os.path.exists(local_alt):
        WAREHOUSE_DIR = local_alt
METADATA_DIR = os.path.join(WAREHOUSE_DIR, ".metadata")
DASHBOARDS_FILE = os.path.join(METADATA_DIR, "dashboards.json")
DASHBOARD_SHARES_FILE = os.path.join(METADATA_DIR, "dashboard_shares.json")
os.makedirs(METADATA_DIR, exist_ok=True)

# Dashboard shares: {share_token: {dashboard_id, created_at, created_by, expires_at, access_count}}
DASHBOARD_SHARES = {}

# The seeded sample dashboard brings its own made-up DEMO data (range()-generated, like the app samples in
# web/dashboard_apps.py), so it runs on any warehouse. Older versions seeded it on demo tables that only a development
# warehouse had; an untouched copy of that version (recognised by the fingerprint of its widget ids and queries) is
# replaced at load, a copy somebody changed is kept.
_DEMO_EMPLOYEES = (
    "WITH employees AS (SELECT i AS employee_id, 'Employee ' || i AS full_name, "
    "(['Engineering','Sales','Finance','Operations','People'])[1 + (i % 5)] AS department, CAST(1 + (i % 4) AS INTEGER) AS rank, "
    "CAST(52000 + ((i * 7919) % 98000) AS INTEGER) AS salary, "
    "CAST(ROUND((52000 + ((i * 7919) % 98000)) * (0.05 + (i % 7) / 100.0), 0) AS INTEGER) AS bonus_estimate, "
    "DATE '2019-01-01' + CAST((i * 97) % 2500 AS INTEGER) AS hire_date FROM range(1, 121) AS t(i)), "
    "f AS (SELECT * FROM employees WHERE (:department IS NULL OR department = :department) "
    "AND (:from_date IS NULL OR hire_date >= :from_date) AND (:to_date IS NULL OR hire_date <= :to_date)) "
)
_DEMO_TICKERS = (
    "WITH tickers AS (SELECT 'Demo Company ' || i AS company, 'DMO' || i AS ticker, "
    "(['Technology','Energy','Health','Finance','Industrials'])[1 + (i % 5)] AS sector, "
    "ROUND(5 + ((i * 37) % 400) + (i % 10) / 10.0, 1) AS market_cap_b, ROUND(8 + ((i * 13) % 40) + (i % 7) / 7.0, 1) AS pe_ratio "
    "FROM range(1, 41) AS t(i)), "
    "f AS (SELECT * FROM tickers WHERE (:sector IS NULL OR sector = :sector)) "
)
_DEMO_PRODUCTS = (
    "WITH products AS (SELECT i AS product_id, (['Kilns','Glazes','Clay','Tools'])[1 + (i % 4)] AS category, "
    "ROUND(5.99 + ((i * 29) % 495), 2) AS price, CAST((i * 37) % 300 AS INTEGER) AS stock_qty FROM range(1, 61) AS t(i)), "
    "f AS (SELECT * FROM products WHERE (:category IS NULL OR category = :category)) "
)
_DEMO_CUSTOMERS = (
    "WITH f AS (SELECT 'Customer ' || i AS full_name, (['Enterprise','Mid-Market','SMB'])[1 + (i % 3)] AS segment, "
    "CAST(20000 + ((i * 4111) % 110000) AS INTEGER) AS annual_spend, DATE '2020-01-01' + CAST((i * 53) % 2100 AS INTEGER) AS join_date "
    "FROM range(1, 201) AS t(i)) "
)

OLD_SEEDED_FINGERPRINTS = {
    # sha256 of json.dumps([[widget id, query], ...]) of the dashboard as versions before 2026-12-06 seeded it
    "dash_executive_lakehouse": "2d8fa5c3db43f414f873978935198d29460c0bd4f4c0f263b5475436548e68f7",
}

DEFAULT_DASHBOARDS = [
    {
        "id": "dash_executive_lakehouse",
        "name": "DEMO: Executive Lakehouse Overview",
        "description": "A sample dashboard on made-up DEMO data built into its queries (no tables needed): every chart type, "
                       "filters, and click-to-filter. Point the queries at your own tables, or clone a sample app.",
        "created_at": "2026-09-12 02:30:00",
        "auto_refresh_enabled": False,
        "auto_refresh_interval": 30,
        "filters": [],
        "parameters": [
            {"id": "department", "type": "select", "label": "Department",
             "options": ["Engineering", "Sales", "Finance", "Operations", "People"], "default": None},
            {"id": "sector", "type": "select", "label": "Market sector",
             "options": ["Technology", "Energy", "Health", "Finance", "Industrials"], "default": None},
            {"id": "category", "type": "select", "label": "Product category", "options": ["Kilns", "Glazes", "Clay", "Tools"], "default": None},
            {"id": "from_date", "type": "date", "label": "Hired from", "default": None},
            {"id": "to_date", "type": "date", "label": "Hired until", "default": None},
        ],
        "widgets": [
            {"id": "w_about", "title": "About this dashboard", "type": "text", "width": "col-span-4", "query": "",
             "markdown": "**DEMO data.** Every number here is made up inside the widget's own query, so this dashboard runs on any "
                         "warehouse. Use the filters above, or click a bar or slice to filter by it."},
            {"id": "w_kpi_1", "title": "Total Workforce", "type": "kpi", "unit": "employees", "width": "col-span-1",
             "query": _DEMO_EMPLOYEES + "SELECT COUNT(*) AS value FROM f",
             "thresholds": {"enabled": True, "critical_low": 10, "warning_low": 20, "warning_high": None, "critical_high": None}},
            {"id": "w_kpi_2", "title": "Annual Payroll", "type": "kpi", "unit": "$", "width": "col-span-1",
             "query": _DEMO_EMPLOYEES + "SELECT COALESCE(SUM(salary), 0) AS value FROM f",
             "thresholds": {"enabled": True, "critical_low": None, "warning_low": None, "warning_high": 12000000, "critical_high": 13000000}},
            {"id": "w_kpi_3", "title": "Total Market Cap", "type": "kpi", "unit": "$B", "width": "col-span-1",
             "query": _DEMO_TICKERS + "SELECT ROUND(COALESCE(SUM(market_cap_b), 0), 1) AS value FROM f"},
            {"id": "w_kpi_4", "title": "Total Inventory Value", "type": "kpi", "unit": "$", "width": "col-span-1",
             "query": _DEMO_PRODUCTS + "SELECT ROUND(COALESCE(SUM(price * stock_qty), 0), 2) AS value FROM f"},
            {"id": "w_chart_1", "title": "Average Salary by Department", "type": "bar", "filter_dimension": "department",
             "unit": "$", "width": "col-span-2", "x_col": "department", "y_col": "avg_salary",
             "query": _DEMO_EMPLOYEES + "SELECT department, ROUND(AVG(salary), 2) AS avg_salary FROM f GROUP BY department ORDER BY avg_salary DESC"},
            {"id": "w_chart_2", "title": "Market Cap by Sector", "type": "pie", "filter_dimension": "sector",
             "unit": "$B", "width": "col-span-2", "x_col": "sector", "y_col": "total_mcap",
             "query": _DEMO_TICKERS + "SELECT sector, ROUND(SUM(market_cap_b), 1) AS total_mcap FROM f GROUP BY sector ORDER BY sector"},
            {"id": "w_chart_3", "title": "Inventory Valuation by Category", "type": "bar", "filter_dimension": "category",
             "unit": "$", "width": "col-span-2", "x_col": "category", "y_col": "total_val",
             "query": _DEMO_PRODUCTS + "SELECT category, ROUND(SUM(price * stock_qty), 2) AS total_val FROM f GROUP BY category ORDER BY total_val DESC"},
            {"id": "w_table_1", "title": "Top Accounts", "type": "table", "width": "col-span-2",
             "query": _DEMO_CUSTOMERS + "SELECT full_name, segment, annual_spend, join_date FROM f ORDER BY annual_spend DESC, full_name LIMIT 10"},
            {"id": "w_trend_1", "title": "Compensation Momentum", "type": "big_number_trendline", "unit": "$", "width": "col-span-1",
             "x_col": "hire_year", "y_col": "avg_comp",
             "query": _DEMO_EMPLOYEES + "SELECT CAST(year(hire_date) AS VARCHAR) AS hire_year, ROUND(AVG(salary), 0) AS avg_comp FROM f GROUP BY 1 ORDER BY 1"},
            {"id": "w_gauge_1", "title": "Customer Quota Target", "type": "gauge", "unit": "%", "width": "col-span-1",
             "x_col": "", "y_col": "quota_pct",
             "query": _DEMO_CUSTOMERS + "SELECT ROUND(AVG(annual_spend) / 1000, 1) AS quota_pct FROM f"},
            {"id": "w_area_1", "title": "Workforce Comp Trajectory", "type": "area", "unit": "$", "width": "col-span-2",
             "x_col": "hire_year", "y_col": "total_comp",
             "query": _DEMO_EMPLOYEES + "SELECT CAST(year(hire_date) AS VARCHAR) AS hire_year, SUM(salary) AS total_comp FROM f GROUP BY 1 ORDER BY 1"},
            {"id": "w_treemap_1", "title": "Market Cap Treemap", "type": "treemap", "unit": "$B", "width": "col-span-2",
             "x_col": "company", "y_col": "market_cap",
             "query": _DEMO_TICKERS + "SELECT company, market_cap_b AS market_cap FROM f ORDER BY market_cap DESC LIMIT 15"},
            {"id": "w_radar_1", "title": "Department Comp Radar", "type": "radar", "unit": "k", "width": "col-span-2",
             "x_col": "department", "y_col": "comp_k",
             "query": _DEMO_EMPLOYEES + "SELECT department, ROUND(AVG(salary) / 1000, 1) AS comp_k FROM f GROUP BY department ORDER BY department"},
            {"id": "w_funnel_1", "title": "Account Segment Funnel", "type": "funnel", "width": "col-span-2",
             "x_col": "segment", "y_col": "accounts",
             "query": _DEMO_CUSTOMERS + "SELECT segment, COUNT(*) AS accounts FROM f GROUP BY segment ORDER BY accounts DESC"},
            {"id": "w_pivot_1", "title": "Workforce Headcount Pivot Table", "type": "pivot_table", "width": "col-span-2",
             "x_col": "department", "y_col": "headcount", "z_col": "rank",
             "query": _DEMO_EMPLOYEES + "SELECT department, rank, COUNT(*) AS headcount FROM f GROUP BY department, rank ORDER BY department, rank"},
            {"id": "w_scatter_1", "title": "Salary vs Bonus", "type": "scatter", "unit": "$", "width": "col-span-2",
             "x_col": "salary", "y_col": "bonus_estimate",
             "query": _DEMO_EMPLOYEES + "SELECT employee_id, full_name, salary, bonus_estimate, department FROM f"},
            {"id": "w_scatter_2", "title": "Market Cap vs P/E Ratio", "type": "scatter", "unit": "", "width": "col-span-2",
             "x_col": "market_cap_b", "y_col": "pe_ratio",
             "query": _DEMO_TICKERS + "SELECT market_cap_b, pe_ratio FROM f"},
            {"id": "w_scatter_3", "title": "Employee Rank vs Compensation", "type": "scatter", "unit": "$", "width": "col-span-2",
             "x_col": "rank", "y_col": "salary",
             "query": _DEMO_EMPLOYEES + "SELECT rank, salary FROM f"},
            {"id": "w_heatmap_1", "title": "Department vs Rank Headcount Matrix", "type": "heatmap", "unit": "employees", "width": "col-span-2",
             "x_col": "department", "y_col": "headcount", "z_col": "rank_level",
             "query": _DEMO_EMPLOYEES + "SELECT department, CAST(rank AS VARCHAR) AS rank_level, COUNT(*) AS headcount FROM f "
                                        "GROUP BY department, rank ORDER BY department, rank"},
            {"id": "w_heatmap_2", "title": "Product Category Inventory Heatmap", "type": "heatmap", "unit": "$", "width": "col-span-2",
             "x_col": "category", "y_col": "total_value", "z_col": "stock_level",
             "query": _DEMO_PRODUCTS + "SELECT category, CASE WHEN stock_qty < 50 THEN 'Low' WHEN stock_qty < 150 THEN 'Medium' ELSE 'High' END "
                                       "AS stock_level, ROUND(SUM(price * stock_qty), 2) AS total_value FROM f GROUP BY 1, 2 ORDER BY 1, 2"},
            {"id": "w_heatmap_3", "title": "Customer Segment vs Spending Tier", "type": "heatmap", "unit": "customers", "width": "col-span-2",
             "x_col": "segment", "y_col": "customer_count", "z_col": "spend_tier",
             "query": _DEMO_CUSTOMERS + "SELECT segment, CASE WHEN annual_spend < 50000 THEN 'Tier 1' WHEN annual_spend < 80000 THEN 'Tier 2' "
                                        "ELSE 'Tier 3' END AS spend_tier, COUNT(*) AS customer_count FROM f GROUP BY 1, 2 ORDER BY 1, 2"},
        ]
    }
]


def _seeded_fingerprint(widgets: List[Dict[str, Any]]) -> str:
    return hashlib.sha256(json.dumps([[w.get("id"), w.get("query")] for w in widgets]).encode()).hexdigest()


def _replace_untouched_seeds(dashboards: List[Dict[str, Any]]) -> bool:
    """Swaps an old seeded dashboard nobody changed for the current DEMO one (same id, so links and grants still apply)."""
    changed = False
    for i, d in enumerate(dashboards):
        old = OLD_SEEDED_FINGERPRINTS.get(d.get("id"))
        if old and _seeded_fingerprint(d.get("widgets") or []) == old:
            fresh = next(x for x in DEFAULT_DASHBOARDS if x["id"] == d["id"])
            dashboards[i] = json.loads(json.dumps(fresh))
            changed = True
            logger.info("Replaced the old sample dashboard %s by its DEMO version", d["id"])
    return changed


def load_dashboards_store() -> List[Dict[str, Any]]:
    if not os.path.exists(DASHBOARDS_FILE):
        save_dashboards_store(DEFAULT_DASHBOARDS)
        return DEFAULT_DASHBOARDS
    try:
        with open(DASHBOARDS_FILE, "r") as f:
            data = json.load(f)
            dashboards = data.get("dashboards", DEFAULT_DASHBOARDS)
            if _replace_untouched_seeds(dashboards):
                save_dashboards_store(dashboards)
            # Ensure filters list is present
            for d in dashboards:
                if "filters" not in d:
                    matching_def = next((x for x in DEFAULT_DASHBOARDS if x["id"] == d["id"]), None)
                    d["filters"] = matching_def.get("filters", []) if matching_def else []
            return dashboards
    except Exception as e:
        logger.warning(f"Error loading dashboards file: {e}")
        return DEFAULT_DASHBOARDS

def save_dashboards_store(dashboards: List[Dict[str, Any]]):
    with open(DASHBOARDS_FILE, "w") as f:
        json.dump({"dashboards": dashboards}, f, indent=2)

def resolve_query_parameters(query: str, params: Optional[Dict[str, Any]] = None) -> str:
    """
    Substitutes named :param and {{param}} placeholders in query strings.
    If param is missing, None, or 'ALL', it is replaced with NULL.
    """
    if not query:
        return ""
    if params is None:
        params = {}

    resolved = query

    # Find all :identifier parameters
    named_params = set(re.findall(r':([a-zA-Z_][a-zA-Z0-9_]*)', resolved))
    # Find all {{identifier}} parameters
    mustache_params = set(re.findall(r'\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}', resolved))
    all_param_keys = named_params.union(mustache_params)

    for key in all_param_keys:
        val = params.get(key)
        if val is None or val == "" or str(val).upper() == "ALL":
            replacement = "NULL"
        else:
            escaped = str(val).replace("'", "''")
            replacement = f"'{escaped}'"

        # Replace :key (word boundary)
        resolved = re.sub(rf':{key}\b', replacement, resolved)
        # Replace {{key}}
        resolved = re.sub(rf'\{{\{{\s*{key}\s*\}}\}}', replacement, resolved)

    return resolved

def get_dashboard_filter_options(conn, dashboard_id: str, principal=None) -> Dict[str, Any]:
    """
    Returns available filter configurations and dynamic dropdown options
    queried from the active Lakehouse tables.
    """
    dashboards = load_dashboards_store()
    target = next((d for d in dashboards if d["id"] == dashboard_id), None)
    if not target and dashboards:
        target = dashboards[0]

    filter_defs = target.get("filters", []) if target else []
    options: Dict[str, List[str]] = {}

    for f in filter_defs:
        key = f["key"]
        table = f.get("table")
        dimension = f.get("dimension")
        if table and dimension:
            try:
                from web.governance import gateway
                option_sql = gateway.governed_sql_or_raise(
                    f"SELECT DISTINCT {dimension} FROM {table} WHERE {dimension} IS NOT NULL ORDER BY 1 LIMIT 50",
                    principal, client="dashboard-filter")
                res = conn.sql(option_sql).df()
                vals = ["ALL"] + [str(v) for v in res[dimension].tolist() if v is not None]
                options[key] = vals
            except Exception as e:
                # The sample dashboard's filters read demo tables that an empty warehouse (every test studio) does not have:
                # expected, the filter just offers "ALL". Anything else is still worth a warning.
                missing = isinstance(e, duckdb.CatalogException) and "does not exist" in str(e)
                (logger.debug if missing else logger.warning)(f"Could not load options for {key} from {table}: {e}")
                options[key] = ["ALL"]
        else:
            options[key] = ["ALL"]

    return {
        "filters": filter_defs,
        "options": options
    }

def json_serializable_row(row: Dict[str, Any]) -> Dict[str, Any]:
    new_row = {}
    for k, v in row.items():
        if v is None:
            new_row[k] = None
        elif isinstance(v, float) and (v != v):  # NaN
            new_row[k] = None
        elif hasattr(v, "isoformat") and v != v:  # pandas NaT (an empty date / timestamp): its isoformat() is the text "NaT"
            new_row[k] = None
        elif hasattr(v, "isoformat"):
            new_row[k] = v.isoformat()
        else:
            new_row[k] = v
    return new_row

_JS_SAFE_INT = 2 ** 53 - 1


def exact_value(v: Any) -> Any:
    """A query value as JSON that a browser reads back EXACTLY (an editable table sends its rows back as `before`): a whole number
    beyond 2^53 - 1 and a decimal as text, NaN / Infinity as those texts (JSON has neither), times as ISO text."""
    import datetime as _dt, decimal as _dec, math as _math
    if v is None or isinstance(v, (bool, str)):
        return v
    if isinstance(v, int):
        return v if abs(v) <= _JS_SAFE_INT else str(v)
    if isinstance(v, _dec.Decimal):
        return format(v, "f") if v.is_finite() else str(v)
    if isinstance(v, float):
        if v != v:
            return "NaN"
        if _math.isinf(v):
            return "Infinity" if v > 0 else "-Infinity"
        return v
    if isinstance(v, (_dt.datetime, _dt.date, _dt.time)):
        return v.isoformat()
    if isinstance(v, (list, tuple)):
        return [exact_value(x) for x in v]
    if isinstance(v, dict):
        return {str(k): exact_value(x) for k, x in v.items()}
    if isinstance(v, (bytes, bytearray, memoryview)):
        return bytes(v).hex()
    return str(v)


def get_cache_key(query: str, params: Optional[Dict[str, Any]] = None, mask_fingerprint: str = "") -> str:
    """Generate a unique cache key from query, parameters and the masks the result was computed under."""
    cache_str = query + json.dumps(params or {}, sort_keys=True) + "|masks:" + mask_fingerprint
    return hashlib.md5(cache_str.encode()).hexdigest()

def get_cached_result(cache_key: str) -> Optional[Dict[str, Any]]:
    """Retrieve cached query result if still valid."""
    if cache_key in QUERY_CACHE:
        entry = QUERY_CACHE[cache_key]
        age = time.time() - entry['timestamp']
        if age < entry['ttl']:
            logger.info(f"Cache HIT for key {cache_key[:8]}... (age: {age:.1f}s)")
            return entry['result']
        else:
            logger.info(f"Cache EXPIRED for key {cache_key[:8]}... (age: {age:.1f}s)")
            del QUERY_CACHE[cache_key]
    return None

def drop_cached_for(table_ref: str) -> int:
    """Drops every cached result whose query names this table (an app form just wrote to it). Matches the table's own name as a
    word, so `finance.budget` drops `... FROM warehouse.finance.budget` and keeps `... other_budget_table`."""
    import re as _re
    name = (table_ref or "").split(".")[-1].lower()
    if not name:
        return 0
    pat = _re.compile(r"(?<![A-Za-z0-9_])" + _re.escape(name) + r"(?![A-Za-z0-9_])")
    gone = [k for k, v in list(QUERY_CACHE.items()) if pat.search((v.get("query") or "").lower())]
    for k in gone:
        QUERY_CACHE.pop(k, None)
    return len(gone)


def cache_result(cache_key: str, result: Dict[str, Any], ttl: int = CACHE_TTL_SECONDS, query: Optional[str] = None):
    """Store query result in cache with TTL."""
    # Evict oldest entries if cache is full
    if len(QUERY_CACHE) >= MAX_CACHE_SIZE:
        oldest_key = min(QUERY_CACHE.keys(), key=lambda k: QUERY_CACHE[k]['timestamp'])
        del QUERY_CACHE[oldest_key]
        logger.info(f"Cache EVICTED oldest entry {oldest_key[:8]}...")

    QUERY_CACHE[cache_key] = {
        'result': result,
        'timestamp': time.time(),
        'ttl': ttl,
        'query': query or "",
    }
    logger.info(f"Cache STORED key {cache_key[:8]}... (entries: {len(QUERY_CACHE)})")

def clear_query_cache():
    """Clear all cached query results."""
    QUERY_CACHE.clear()
    logger.info("Query cache cleared")

def load_dashboard_shares() -> Dict[str, Any]:
    """Load dashboard shares from file."""
    global DASHBOARD_SHARES
    if os.path.exists(DASHBOARD_SHARES_FILE):
        try:
            with open(DASHBOARD_SHARES_FILE, "r") as f:
                DASHBOARD_SHARES = json.load(f)
        except Exception as e:
            logger.warning(f"Error loading dashboard shares: {e}")
            DASHBOARD_SHARES = {}
    return DASHBOARD_SHARES

def save_dashboard_shares():
    """Save dashboard shares to file."""
    try:
        with open(DASHBOARD_SHARES_FILE, "w") as f:
            json.dump(DASHBOARD_SHARES, f, indent=2)
    except Exception as e:
        logger.error(f"Error saving dashboard shares: {e}")

def create_dashboard_share(dashboard_id: str, created_by: str, expires_in_days: int = 30) -> str:
    """Create a shareable link token for a dashboard."""
    load_dashboard_shares()

    # Generate unique share token
    share_token = hashlib.md5(f"{dashboard_id}{time.time()}{uuid.uuid4()}".encode()).hexdigest()[:12]

    created_at = time.strftime("%Y-%m-%d %H:%M:%S")
    expires_at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() + expires_in_days * 86400))

    DASHBOARD_SHARES[share_token] = {
        "dashboard_id": dashboard_id,
        "created_at": created_at,
        "created_by": created_by,
        "expires_at": expires_at,
        "expires_in_days": expires_in_days,
        "access_count": 0
    }

    save_dashboard_shares()
    logger.info(f"Created share token {share_token} for dashboard {dashboard_id}")
    return share_token

def get_dashboard_by_share_token(share_token: str) -> Optional[Dict[str, Any]]:
    """Get dashboard by share token if valid."""
    load_dashboard_shares()

    if share_token not in DASHBOARD_SHARES:
        return None

    share = DASHBOARD_SHARES[share_token]

    # Check if expired
    expires_at = time.mktime(time.strptime(share["expires_at"], "%Y-%m-%d %H:%M:%S"))
    if time.time() > expires_at:
        logger.info(f"Share token {share_token} has expired")
        return None

    # Increment access count
    share["access_count"] = share.get("access_count", 0) + 1
    save_dashboard_shares()

    # Get the dashboard
    dashboards = load_dashboards_store()
    dashboard = next((d for d in dashboards if d["id"] == share["dashboard_id"]), None)

    if dashboard:
        logger.info(f"Share token {share_token} accessed (count: {share['access_count']})")

    return dashboard

def revoke_dashboard_share(share_token: str) -> bool:
    """Revoke a dashboard share token."""
    load_dashboard_shares()

    if share_token in DASHBOARD_SHARES:
        del DASHBOARD_SHARES[share_token]
        save_dashboard_shares()
        logger.info(f"Revoked share token {share_token}")
        return True

    return False

def list_dashboard_shares(dashboard_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """List all dashboard shares, optionally filtered by dashboard_id."""
    load_dashboard_shares()

    shares = []
    for token, share in DASHBOARD_SHARES.items():
        if dashboard_id is None or share["dashboard_id"] == dashboard_id:
            shares.append({
                "token": token,
                **share
            })

    return sorted(shares, key=lambda x: x["created_at"], reverse=True)

def execute_widget_query(conn, query: str, params: Optional[Dict[str, Any]] = None, principal=None, bound: bool = False,
                         use_cache: bool = True, exact: bool = False) -> Dict[str, Any]:
    """
    Runs a widget query for `principal` (a user dict or Principal). A missing principal means least privilege, never
    admin. The result cache is keyed by the set of masks the query ran under, so a result computed for an exempt
    viewer is never served to a masked one (and vice versa).

    `bound=True` means `query` already had its parameters substituted by web/dashboard_apps.py (typed, validated
    literals): the legacy `:name` regex pass is skipped, because it would also rewrite a `:word` inside a value.
    A viewer is also held to the catalog / table ACLs here, exactly like the SQL editor (a dashboard author's widget
    must not read a catalog the viewer cannot).
    """
    from web.governance import gateway
    if not (query or "").strip():
        return {"success": True, "query_id": None, "query_executed": "", "columns": [], "rows": [], "row_count": 0,
                "elapsed_ms": 0, "error": None, "from_cache": False, "masked_columns": []}
    resolved_query = query if bound else resolve_query_parameters(query, params)
    if isinstance(principal, dict) and principal.get("role"):
        try:
            from web.permissions import enforce_sql_permissions
            enforce_sql_permissions(resolved_query, principal, action="READ")
        except Exception as e:  # HTTPException(403) -> a normal failed widget, not a failed page
            detail = getattr(e, "detail", None) or str(e)
            return {"success": False, "query_id": None, "query_executed": resolved_query, "columns": [], "rows": [], "row_count": 0,
                    "elapsed_ms": 0, "error": detail, "governance_blocked": True, "from_cache": False, "masked_columns": []}
    gov = gateway.govern_sql(resolved_query, principal, client="dashboard")
    if gov.blocked:
        return {"success": False, "query_id": None, "query_executed": resolved_query, "columns": [], "rows": [], "row_count": 0,
                "elapsed_ms": 0, "error": gov.blocked, "governance_blocked": gov.blocked_by_policy, "from_cache": False, "masked_columns": []}
    cache_key = get_cache_key(query, params, gateway.fingerprint(gov))
    cached = get_cached_result(cache_key) if use_cache else None
    if cached:
        cached['from_cache'] = True
        return cached

    start = time.perf_counter()
    try:
        res = conn.sql(gov.sql)
        if exact:      # an editable table: values as DuckDB gives them (pandas makes a decimal a float, a big integer with NULLs a float)
            names = list(res.columns)
            columns = [{"name": n, "type": str(t)} for n, t in zip(names, res.types)]
            rows = [{n: exact_value(v) for n, v in zip(names, r)} for r in res.fetchall()]
        else:
            df = res.df()
            columns = [{"name": col, "type": str(df[col].dtype)} for col in df.columns]
            rows = [json_serializable_row(r) for r in df.to_dict(orient="records")]
        elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
        qid = log_query(query_text=resolved_query, duration_ms=elapsed_ms, rows_produced=len(rows), status="SUCCESS", client="DASHBOARD")

        result = {
            "success": True,
            "query_id": qid,
            "query_executed": resolved_query,
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
            "elapsed_ms": elapsed_ms,
            "error": None,
            "from_cache": False,
            "masked_columns": gateway.masked_columns_payload(gov)
        }

        # Cache the result (an editable table never is: a stale row would make the next edit a false conflict)
        if use_cache:
            cache_result(cache_key, result, query=resolved_query)
        return result
    except Exception as e:
        elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
        qid = log_query(query_text=resolved_query, duration_ms=elapsed_ms, rows_produced=0, status="FAILED", error_message=str(e), client="DASHBOARD")
        return {
            "success": False,
            "query_id": qid,
            "query_executed": resolved_query,
            "columns": [],
            "rows": [],
            "row_count": 0,
            "elapsed_ms": elapsed_ms,
            "error": str(e)
        }
