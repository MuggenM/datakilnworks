"""A table was created outside the SQL editor (a file ingestion pipeline, a stream): the studio's shared duckrun connection and
the Ray actors only list a warehouse's tables when they connect or refresh, so a table made by a background writer stayed
"does not exist" in the editor until a restart or some table DDL. Writers call `mark()` when they CREATE a table (never on an
append: frequent small loads must not each cost a refresh); `app.get_duckrun_conn` refreshes the shared connection on the next
hand-out (`take()`), on the thread that uses it, never from the writer's thread, and a Ray actor refreshes when the
`generation()` it last saw has moved."""
import threading

_LOCK = threading.Lock()
_generation = 0
_taken = 0


def mark() -> None:
    """A table was created (or dropped) by a background writer."""
    global _generation
    with _LOCK:
        _generation += 1


def generation() -> int:
    with _LOCK:
        return _generation


def take() -> bool:
    """True once per change (or burst of changes) since the last take: the caller refreshes the shared connection."""
    global _taken
    with _LOCK:
        if _taken == _generation:
            return False
        _taken = _generation
        return True
