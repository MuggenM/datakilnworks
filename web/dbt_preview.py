"""Evaluates a dbt preview for web/dbt_launch.py, as the dbt account (`python -I`, so nothing from the working folder is imported).

stdin: {"db": path, "sql": query, "count_sql": query or null, "limit": n, "setup": [statements]}; stdout: one JSON line
{columns, rows, row_count, error}. The database is opened read-only; values that JSON cannot hold are given as text."""
import datetime
import decimal
import json
import math
import sys


def _plain(v):
    if v is None or isinstance(v, (bool, int, str)):
        return v
    if isinstance(v, float):
        return None if math.isnan(v) or math.isinf(v) else v
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, (datetime.date, datetime.datetime, datetime.time)):
        return v.isoformat()
    return str(v)


def main() -> None:
    job = json.loads(sys.stdin.read())
    out = {"columns": [], "rows": [], "row_count": 0, "error": None}
    con = None
    try:
        import duckdb
        con = duckdb.connect(job["db"], read_only=True)
        for stmt in job.get("setup") or []:
            con.execute(stmt)
        cur = con.execute(job["sql"])
        cols = [d[0] for d in cur.description or []]
        rows = cur.fetchmany(int(job.get("limit") or 50))
        out["columns"] = cols
        out["rows"] = [{c: _plain(v) for c, v in zip(cols, r)} for r in rows]
        out["row_count"] = con.execute(job["count_sql"]).fetchone()[0] if job.get("count_sql") else len(rows)
    except Exception as exc:                                   # the message only: never a traceback with paths
        out = {"columns": [], "rows": [], "row_count": 0, "error": str(exc)[:500]}
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
    print(json.dumps(out))


if __name__ == "__main__":
    main()
