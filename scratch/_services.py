"""Reachability of an outside service a test needs (lldap, Gitea, Redpanda, ...), shared by the tests that use the CI services stack.

Run by hand without the service, such a test skips (exit 0) so it never blocks unrelated work. In CI, where ci/run_test.sh sets
REQUIRE_SERVICES=1 whenever CI_SERVICES is set, a missing service is a FAILURE: a green job must mean the test really ran."""
import os
import socket
import sys
import urllib.parse


def require_or_skip(name: str, host: str, port: int, timeout: float = 2.0, probe=None) -> bool:
    """True when host:port accepts a TCP connection. Otherwise: with REQUIRE_SERVICES=1 print a [FAIL] line and exit 1,
    else print why the test is skipping and return False (the caller then exits 0). `probe(host, port, timeout) -> bool`
    replaces the local TCP connect (a browser script on the host checks a service from inside its studio container).
    An empty `host` (the test's host variable is not set) is never connected to: tests have no default host, because a
    default name such as `lldap` can resolve to someone's own server on a shared network, which these tests would modify."""
    if host:
        try:
            if probe is not None:                   # reachability seen from elsewhere (e.g. inside a container on the stack's network)
                if probe(host, port, timeout):
                    return True
                raise OSError("probe failed")
            socket.create_connection((host, port), timeout=timeout).close()
            return True
        except OSError:
            why = f"not reachable at {host}:{port}"
    else:
        why = "host not set (ci/run_test.sh with CI_SERVICES sets it from the stack)"
    if os.environ.get("REQUIRE_SERVICES") == "1":
        print(f"  [FAIL] {name} {why} (REQUIRE_SERVICES=1: a missing service fails the test)")
        sys.stdout.flush()
        os._exit(1)
    print(f"{name} {why} -- skipping (start it with ci/services/up.sh, or set the test's host variable).")
    return False


def host_port(value: str, default_port: int) -> tuple:
    """`host:port`, a bare `host` or a URL (`http://host:port/...`) -> (host, port). An empty value stays empty."""
    if "://" in value:
        u = urllib.parse.urlsplit(value)
        return u.hostname or "", u.port or {"https": 443, "http": 80}.get(u.scheme, default_port)
    host, sep, port = value.rpartition(":")
    return (host, int(port)) if sep else (value, default_port)
