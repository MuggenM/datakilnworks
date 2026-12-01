"""Which statements duckrun has to run. Only duckrun writes Delta tables: on a plain DuckDB cursor, CREATE TABLE ... AS makes a table in
the process's memory (it reports success, and the data is gone at the next restart). Used by the studio and the compute nodes alike."""

from typing import List, Optional

_SPECIAL = ("describe detail", "describe history", "restore table", "vacuum")


def _statements(sql: str) -> List[List[str]]:
    """The first words of every statement, upper case; comments are not words. [] when the text cannot be tokenized."""
    import sqlglot
    from sqlglot.tokens import TokenType
    try:
        tokens = sqlglot.tokenize(sql, read="duckdb")
    except Exception:
        return []
    out: List[List[str]] = [[]]
    for t in tokens:
        if t.token_type == TokenType.SEMICOLON:
            out.append([])
        elif len(out[-1]) < 6:
            out[-1].extend(t.text.upper().split())
    return [words for words in out if words]


def _kind(words: List[str]) -> Optional[str]:
    if words[0] in ("INSERT", "UPDATE", "DELETE", "MERGE"):
        return "dml"
    rest = words[1:]
    if words[0] == "CREATE" and rest[:2] == ["OR", "REPLACE"]:
        rest = rest[2:]
    return "ddl" if words[0] in ("CREATE", "DROP", "ALTER") and rest[:1] == ["TABLE"] else None      # TEMP TABLE, VIEW, ... stay with DuckDB


def table_ddl(sql: str) -> bool:
    """True when the SQL creates, drops or alters a (Delta) table."""
    return any(_kind(words) == "ddl" for words in _statements(sql))


def needs_duckrun(sql: str) -> bool:
    if any(k in sql.lower() for k in _SPECIAL):
        return True
    found = _statements(sql)
    return bool(found) and _kind(found[0]) is not None


def batch_problem(sql: str) -> Optional[str]:
    """Why this text cannot run as it is, or None."""
    if len(_statements(sql)) > 1 and table_ddl(sql):
        return "Run CREATE TABLE, DROP TABLE and ALTER TABLE one statement at a time (without USE before them; write the catalog in the name)."
    return None
