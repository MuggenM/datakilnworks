#!/usr/bin/env python3
"""A throwaway studio + Postgres gateway for the gateway tests (scratch/test_pg_wire.py in-process, scratch/test_pg_clients.py from the
host through `python scratch/_pg_serve.py`, which prints one JSON line with the ports and tokens and serves until killed).

Warehouse: dbo.people (id redacted by a masking policy on tag pii=email, a row filter on region: alice sees EU only), dbo.big (3000 rows),
catalog sales with orders (bob has a table grant) and secret_plan (nobody but admin). Users alice, bob, carol (user role) with a token each.
The studio runs uvicorn in a thread of this process; each gateway is `python -I pg_gateway/gateway.py` as a subprocess."""
import json, os, socket, subprocess, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, ".."))
# The gateway as the image carries it (CI tests the image as built; ci/run_test.sh with CI_MOUNT_SOURCES mounts the working copy there).
GATEWAY_DIR = os.getenv("PG_GATEWAY_DIR") or "/opt/pg_gateway"
ADMIN_HASH = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def own_address() -> str:
    """A non-loopback address of this machine (the gateway sees clients from it, so address rules apply as they do in production)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))                     # no packet is sent
        ip = s.getsockname()[0]
        s.close()
        if not ip.startswith("127."):
            return ip
    except OSError:
        pass
    ip = socket.gethostbyname(socket.gethostname())
    return ip


def setup_studio():
    tmp = tempfile.mkdtemp(prefix="pgw_")
    wh = os.path.join(tmp, "warehouse")
    os.makedirs(wh)
    os.environ["WAREHOUSE_DIR"] = wh
    os.environ["INIT_ADMIN_USERNAME"] = "admin"
    os.environ["INIT_ADMIN_PASSWORD_HASH"] = ADMIN_HASH
    for v in ("JWT_SECRET_KEY", "IP_ALLOWLIST_OVERRIDE", "TRUSTED_PROXIES", "DKW_SECRETS_DIR", "PG_WIRE_TOKEN_FILE"):
        os.environ.pop(v, None)
    os.environ.update({"PG_WIRE": "on", "GOVERNANCE_REQUIRE_AUTH": "true",
                       "WH_STARTER_ENDPOINT": "http://127.0.0.1:9", "WH_ANALYTICS_PRO_ENDPOINT": "http://127.0.0.1:9",
                       "WH_ETL_BATCH_ENDPOINT": "http://127.0.0.1:9", "CONTROLLER_URL": "http://127.0.0.1:9"})
    sys.path.insert(0, REPO)
    import pyarrow as pa
    from deltalake import write_deltalake
    write_deltalake(os.path.join(wh, "dbo", "people"), pa.table({
        "id": [1, 2, 3], "name": ["Ann", "Ben", "Cas"], "email": ["a@x.test", "b@x.test", "c@x.test"], "region": ["EU", "US", "EU"]}))
    write_deltalake(os.path.join(wh, "dbo", "big"), pa.table({"id": list(range(3000)), "label": [f"row {i}" for i in range(3000)]}))
    write_deltalake(os.path.join(wh, "catalogs", "sales", "dbo", "orders"), pa.table({"id": [10, 11], "amount": [5.5, 7.25]}))
    write_deltalake(os.path.join(wh, "catalogs", "sales", "dbo", "secret_plan"), pa.table({"hidden_col": [1]}))

    import sqlite3
    from web import app as app_module, auth, access_tokens, warehouses, groups, secrets_store
    from web.governance import tags, policies, row_filters
    db = sqlite3.connect(secrets_store.secret_path("auth.db"))
    db.execute("UPDATE users SET must_change_password = 0")
    db.commit()
    db.close()
    users = {n: auth.create_user(n, f"{n}password123", n.title(), role="user") for n in ("alice", "bob", "carol")}
    warehouses.create_catalog("Sales", "sales")
    groups.grant("table", "sales.dbo.orders", "user:bob", "SELECT", "admin")
    if "pii" not in [t["tag_key"] for t in tags.list_definitions()]:
        tags.create_definition("pii", "personal")
    tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="people", column_name="email", tag_key="pii", tag_value="email")
    policies.create_policy({"name": "Redact pii", "tag_key": "pii", "mask_type": "redact", "except_roles": ["admin"]}, "admin")
    tags.create_definition("regional", "row scope")
    tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="people", tag_key="regional", tag_value="")
    row_filters.create_row_policy({"name": "Region", "tag_key": "regional", "filter_column": "region", "filter_mode": "attribute",
                                   "attribute_key": "region", "except_roles": ["admin"]})
    row_filters.set_attribute_values("user", "alice", "region", ["EU"])
    for n in ("bob", "carol"):
        row_filters.set_attribute_values("user", n, "region", ["EU", "US"])
    tokens = {n: access_tokens.create(u, "test", 30)[0] for n, u in users.items()}

    import uvicorn
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app_module.app, host="127.0.0.1", port=port, log_level="warning", proxy_headers=False))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(300):
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    from web import pg_wire
    # The studio's own start must write the gateway's token: the gateway sends none while the file is missing, and the studio made it
    # only when a request carried one (never, on a fresh install). Never create it here.
    if not os.path.exists(pg_wire.token_path()):
        raise SystemExit("  [FAIL] the studio started without writing the Postgres gateway's token file")
    return {"tmp": tmp, "wh": wh, "studio_port": port, "tokens": tokens, "users": users, "token_file": pg_wire.token_path()}


def start_gateway(info, **env):
    """Starts one gateway subprocess; returns (process, port, tls_dir, log path)."""
    port = free_port()
    tls = tempfile.mkdtemp(prefix="pgtls_", dir=info["tmp"])
    log = os.path.join(info["tmp"], f"gateway-{port}.log")
    e = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PG_WIRE": "on", "PG_WIRE_STUDIO_URL": f"http://127.0.0.1:{info['studio_port']}",
         "PG_WIRE_TOKEN_FILE": info["token_file"], "PG_WIRE_LISTEN": "0.0.0.0", "PG_WIRE_LISTEN_PORT": str(port), "PG_WIRE_TLS_DIR": tls}
    e.update({k: str(v) for k, v in env.items()})
    proc = subprocess.Popen([sys.executable, "-I", os.path.join(GATEWAY_DIR, "gateway.py")], env=e,
                            stdout=open(log, "wb"), stderr=subprocess.STDOUT)
    for _ in range(150):
        if proc.poll() is not None:
            break
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            return proc, port, tls, log
        except OSError:
            time.sleep(0.1)
    raise RuntimeError(f"the gateway did not start: {open(log).read()[-2000:]}")


if __name__ == "__main__":
    info = setup_studio()
    proc, port, tls, log = start_gateway(info)
    print(json.dumps({"gateway_port": port, "cert": os.path.join(tls, "server.crt"), "tokens": info["tokens"]}), flush=True)
    try:
        proc.wait()
    finally:
        proc.terminate()
