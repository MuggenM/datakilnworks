"""Quality checks while loading (design docs/superpowers/specs/2026-12-25-quality-checks-while-loading-design.md).

A file ingestion pipeline passes each batch it reads through `BatchCheck.check` before the batch reaches the Delta commit. The rules
are the table's row-level rules with `on_load` warn / skip / stop (`quality.load_rules`); each becomes a per-row expression
(`quality.row_fails_sql`) evaluated by a private in-memory DuckDB on the batch alone. The batch is the file's own data, not a read
of a table, so no governance applies here; the rejected rows' table gets the target's tags (autoloader).

Strictest wins on a row: a failing `stop` rule raises `LoadStopped` (nothing of the file is written), a failing `skip` rule sends the
row to the rejected rows, a failing `warn` rule only counts it. A rule that cannot be checked on the batch (its column is missing, the
condition fails on the data) fails every row of that batch. Messages carry rule texts and counts, never a value of the data.
"""
import logging
from typing import Any, Dict, List, Optional, Tuple

import duckdb
import pyarrow as pa

from web import quality

logger = logging.getLogger("localspark.quality_load")

ROW_COLUMN = "__dkw_row"
FAILED_RULES_COLUMN = "_failed_rules"


class LoadStopped(Exception):
    """A `stop` rule failed (or could not be checked): the file is not loaded. The message is safe to show."""


class BatchCheck:
    """The load check of one file: call `check` for every batch, then `results` for the per-rule outcome."""

    def __init__(self, rules: List[Dict[str, Any]]):
        self.rules = [r for r in rules if r.get("on_load") in ("warn", "skip", "stop")]
        self.con = duckdb.connect(":memory:")
        self.con.execute("SET threads = 1")
        self.failed = {r["id"]: 0 for r in self.rules}
        self.errors: Dict[str, str] = {}
        self.rows_warned = 0
        self.rows_skipped = 0

    def close(self) -> None:
        try:
            self.con.close()
        except Exception:
            pass

    def _failing_rows(self, rule: Dict[str, Any], names: List[str], types: Dict[str, str], n: int) -> Optional[set]:
        """Row numbers of the batch that fail the rule; None when it could not be checked (then every row fails)."""
        col = rule.get("column")
        if col and col.lower() not in {x.lower() for x in names}:
            self.errors[rule["id"]] = f"the file has no column {col}"
            return None
        try:
            expr = quality.row_fails_sql(rule, types)
            return {r[0] for r in self.con.execute(f"SELECT {ROW_COLUMN} FROM b WHERE {expr}").fetchall()}
        except Exception as e:                          # the engine's text can quote a value: keep only its kind
            logger.info("quality_load: rule %s could not be checked: %s", rule["id"], e)
            self.errors[rule["id"]] = f"the rule could not be checked on the data ({type(e).__name__})"
            return None

    def check(self, batch: pa.RecordBatch) -> Tuple[Optional[pa.RecordBatch], Optional[pa.RecordBatch]]:
        """(good rows, rejected rows with `_failed_rules`) of the batch; None for an empty part. Raises LoadStopped."""
        n = batch.num_rows
        if not self.rules or n == 0:
            return (batch if n else None), None
        table = pa.Table.from_batches([batch]).append_column(ROW_COLUMN, pa.array(range(n), pa.int64()))
        self.con.register("b", table)
        try:
            types = {r[0]: r[1] for r in self.con.execute("DESCRIBE b").fetchall()}
            failing: Dict[int, List[Dict[str, Any]]] = {}
            for rule in self.rules:
                rows = self._failing_rows(rule, batch.schema.names, types, n)
                if rows is None:
                    rows = set(range(n))
                self.failed[rule["id"]] += len(rows)
                if rows and rule["on_load"] == "stop":
                    why = self.errors.get(rule["id"])
                    raise LoadStopped(f"stopped by the quality rule '{rule.get('text') or quality.describe_rule(rule)}': "
                                      + (why if why else f"{len(rows)} row(s) failed"))
                for i in rows:
                    failing.setdefault(i, []).append(rule)
        finally:
            self.con.unregister("b")
        rejected_rows = sorted(i for i, rs in failing.items() if any(r["on_load"] == "skip" for r in rs))
        warned = sum(1 for i, rs in failing.items() if all(r["on_load"] == "warn" for r in rs))
        self.rows_warned += warned
        self.rows_skipped += len(rejected_rows)
        if not rejected_rows:
            return batch, None
        drop = set(rejected_rows)
        good_idx = [i for i in range(n) if i not in drop]
        good = batch.take(pa.array(good_idx, pa.int64())) if good_idx else None
        bad = batch.take(pa.array(rejected_rows, pa.int64()))
        texts = ["; ".join(r.get("text") or quality.describe_rule(r) for r in failing[i]) for i in rejected_rows]
        bad = pa.RecordBatch.from_arrays(bad.columns + [pa.array(texts, pa.string())],
                                         names=bad.schema.names + [FAILED_RULES_COLUMN])
        return good, bad

    def results(self) -> List[Dict[str, Any]]:
        """Per rule: status PASS / FAIL / ERROR, value = failing rows over all batches, message (why it could not be checked)."""
        out = []
        for r in self.rules:
            err = self.errors.get(r["id"])
            status = "ERROR" if err else ("FAIL" if self.failed[r["id"]] else "PASS")
            out.append({"rule_id": r["id"], "status": status, "value": self.failed[r["id"]], "message": err})
        return out
