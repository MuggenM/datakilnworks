"""
Who may execute notebook code in the Studio, and where (governance trust boundary).

Notebook kernels are ordinary Python processes: a local kernel (in the studio container, under its own uid, see
web/kernel_isolation.py) can read and write the files of every table in every catalog, so neither catalog grants nor column
masking can be enforced inside it. GOVERNANCE_NOTEBOOK_EXECUTION decides who gets one:

  admin_local (default)  only admins no masking policy applies to run locally; everyone else (power users, plain users and
                         masked admins) runs in the notebook sandbox (sandbox/worker.py), whose kernels reach data, MLflow and
                         volume files only through checked studio routes as their own user. When the sandbox is not running
                         they cannot execute (fail closed). Design: docs/superpowers/specs/2026-12-05-sandbox-for-non-admins-design.md
  sandbox                the earlier default: only principals a masking policy applies to run in the sandbox
  exempt                 only principals not subject to a masking policy may run cells / notebooks (all locally)
  all                    everyone runs locally (no masking and no catalog grants for notebook code; logged at start)

Roles other than admin, power_user and user (release_approver, external) never run notebook code.
"""

import os
from typing import Any, Dict, Optional

MODES = ("admin_local", "sandbox", "exempt", "all")
NOTEBOOK_ROLES = ("admin", "power_user", "user")
LOCAL, SANDBOX = "local", "sandbox"


def execution_mode() -> str:
    mode = os.getenv("GOVERNANCE_NOTEBOOK_EXECUTION", "admin_local").strip().lower()
    return mode if mode in MODES else "admin_local"


def may_run_notebooks(user: Optional[Dict[str, Any]]) -> bool:
    """Only the internal working roles run notebook code (an approver or a supplier never does)."""
    return bool(user) and (user.get("role") if isinstance(user, dict) else getattr(user, "role", None)) in NOTEBOOK_ROLES


def execution_route(user: Optional[Dict[str, Any]]) -> Optional[str]:
    """`local`, `sandbox`, or None when this user may not execute notebooks right now."""
    if not may_run_notebooks(user):
        return None
    mode = execution_mode()
    if mode == "all":
        return LOCAL
    from web.governance import gateway
    subject = gateway.is_subject(user)
    role = user.get("role") if isinstance(user, dict) else getattr(user, "role", None)
    if mode == "admin_local":
        if role == "admin" and not subject:
            return LOCAL
    elif not subject:
        return LOCAL
    if mode in ("sandbox", "admin_local"):
        from web import sandbox_client
        if sandbox_client.available():
            return SANDBOX
    return None


def execution_allowed(user: Optional[Dict[str, Any]]) -> bool:
    return execution_route(user) is not None


def execution_denied_message(user: Optional[Dict[str, Any]] = None) -> str:
    if user is not None and not may_run_notebooks(user):
        return "Your role cannot run notebook code. You can still open notebooks you have access to."
    if execution_mode() == "admin_local":
        return ("Running notebooks is not available right now: your notebook code runs in the notebook sandbox, and the "
                "sandbox is not running. Ask an administrator to start the notebook-sandbox service. You can still open "
                "and edit notebooks, and use the SQL editor.")
    if execution_mode() == "sandbox":
        return ("Running notebooks is not available right now: masking policies apply to you, so your code must run in the "
                "notebook sandbox, and the sandbox is not running. Ask an administrator to start the notebook-sandbox "
                "service. You can still open and edit notebooks, and use the SQL editor to query masked data.")
    return ("Running notebooks is not available while masking policies apply to you: notebook code can read the "
            "warehouse files directly, which masking cannot cover. You can still open and edit notebooks; use the SQL "
            "editor to query masked data.")
