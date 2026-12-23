"""Grants that expire: an until date (`expires_at`, UTC text 'YYYY-MM-DD HH:MM:SS') on catalog grants (`catalog_permissions`) and on
table / schema / resource grants (`resource_grants`), both in auth.db.

A grant past its date gives nothing from that moment: every check and listing reads only rows matching `LIVE`. `tick()` (the loop in
`startup_event`, every 60 s) then deletes them and audits GRANT_EXPIRED, so the tables do not keep dead rows. Set through
`permissions.grant_catalog_permission(..., expires_at=)`, `groups.grant(..., expires_at=)`, SQL `GRANT ... UNTIL '<date>'`
(web/sql_grants.py) and the grant forms. Granting again replaces the date (no date = permanent). Column-level grants (masking-policy
exemptions, web/column_grants.py) and the portal's audience grants (managed by the portal) take no date."""
import asyncio
import datetime
import logging
import re
from typing import Optional

logger = logging.getLogger("localspark.grant_expiry")

LIVE = "(expires_at IS NULL OR expires_at > strftime('%Y-%m-%d %H:%M:%S','now'))"
MAX_YEARS = 10
_FORMAT = "%Y-%m-%d %H:%M:%S"
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?$")


def clean_expiry(value: Optional[str]) -> Optional[str]:
    """The stored form of an until date, or None for none. A date alone is valid through that day (UTC): it ends at the next day's
    00:00. A time without an offset is UTC. Raises ValueError for anything else, a moment that has passed, or more than MAX_YEARS ahead."""
    text = (value or "").strip()
    if not text:
        return None
    try:
        if _DATE.match(text):
            moment = datetime.datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=datetime.timezone.utc) + datetime.timedelta(days=1)
        elif _TIME.match(text):
            moment = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
            moment = moment.replace(tzinfo=datetime.timezone.utc) if moment.tzinfo is None else moment.astimezone(datetime.timezone.utc)
        else:
            raise ValueError
    except ValueError:
        raise ValueError("The until date must be a date (YYYY-MM-DD) or a time (YYYY-MM-DD HH:MM, UTC unless it carries an offset).") from None
    now = datetime.datetime.now(datetime.timezone.utc)
    if moment <= now:
        raise ValueError("The until date is in the past.")
    if moment > now + datetime.timedelta(days=365 * MAX_YEARS):
        raise ValueError(f"The until date is more than {MAX_YEARS} years ahead; leave it empty for a grant without an end.")
    return moment.strftime(_FORMAT)


def tick() -> int:
    """Deletes every grant past its date and audits each (GRANT_EXPIRED, actor `system`). Returns how many went."""
    from web.auth import get_db_connection
    conn = get_db_connection()
    gone = []
    try:
        with conn:
            for r in conn.execute(f"SELECT id, catalog_id, user_id, permission, expires_at FROM catalog_permissions WHERE NOT {LIVE}").fetchall():
                gone.append((f"catalog:{r['catalog_id']}", {"principal": r["user_id"], "permission": r["permission"], "expires_at": r["expires_at"]}))
                conn.execute("DELETE FROM catalog_permissions WHERE id = ?", (r["id"],))
            for r in conn.execute(f"SELECT id, resource_type, resource_id, principal_type, principal_id, permission, expires_at FROM resource_grants "
                                  f"WHERE NOT {LIVE}").fetchall():
                gone.append((f"{r['resource_type']}:{r['resource_id']}", {"principal": f"{r['principal_type']}:{r['principal_id']}",
                                                                          "permission": r["permission"], "expires_at": r["expires_at"]}))
                conn.execute("DELETE FROM resource_grants WHERE id = ?", (r["id"],))
    finally:
        conn.close()
    if gone:
        from web.governance import store
        store.init_governance_db()
        g = store.get_db()
        try:
            for obj, detail in gone:
                store.write_audit(g, "system", "GRANT_EXPIRED", obj, detail)
            g.commit()
        finally:
            g.close()
        logger.info("removed %d expired grant(s)", len(gone))
    return len(gone)


async def expiry_loop(interval: float = 60.0) -> None:
    while True:
        try:
            await asyncio.to_thread(tick)
        except Exception:
            logger.exception("grant expiry tick failed")
        await asyncio.sleep(interval)
