"""Corrections to sqlglot for SQL the studio parses and writes back (governance rewrites, masking, row filters).

sqlglot reads `predict(<model>, <features>)` as BigQuery's ML.PREDICT and writes it back as `PREDICT(MODEL <model>, ...)`, which DuckDB
rejects ("Type with name MODEL does not exist"): every rewritten query with the model function predict() failed (a masked user in the
SQL editor, a sandboxed notebook's query sent to the studio). In DuckDB it is the studio's own function (web/ai_sql.py): it is written
back as the plain call it was. The correction lives in web/kernel_model_functions.py (kernels need it too and cannot import the studio's
code); imported by web/governance/__init__.py, which every governed path imports."""
from web.kernel_model_functions import plain_predict_in_sqlglot

plain_predict_in_sqlglot()
