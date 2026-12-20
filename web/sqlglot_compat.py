"""Corrections to sqlglot's DuckDB dialect for SQL the studio parses and writes back (governance rewrites, masking, row filters).

sqlglot reads `predict(<model>, <features>)` as BigQuery's ML.PREDICT and writes it back as `PREDICT(MODEL <model>, ...)`, which DuckDB
rejects ("Type with name MODEL does not exist"): every rewritten query with the model function predict() failed (a masked user in the
SQL editor, a sandboxed notebook's query sent to the studio). In DuckDB it is the studio's own function (web/ai_sql.py): write it back
as the plain call it was. Imported by web/governance/__init__.py, which every governed path imports."""
from sqlglot import exp
from sqlglot.dialects.duckdb import DuckDB


def _plain_predict(self, e):
    return self.func("PREDICT", e.this, e.expression, e.args.get("params_struct"))


DuckDB.Generator.TRANSFORMS = {**DuckDB.Generator.TRANSFORMS, exp.Predict: _plain_predict}
