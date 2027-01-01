"""
Email Reports - Send dashboard reports via email.

Supports sending dashboard data as email attachments or inline HTML reports.
Integrates with scheduled exports for automated email delivery.
"""

import os
import json
import smtplib
import ssl
import time
from email.utils import formataddr
from html import escape as _esc
from urllib.parse import quote
import re
from email.mime.multipart import MIMEMultipart
from email.mime.image import MIMEImage
from email.mime.text import MIMEText
from email.mime.base import MIMEBase
from email import encoders
from typing import Tuple, Dict, Any, List, Optional
from datetime import datetime

WAREHOUSE_DIR = os.getenv("WAREHOUSE_DIR", "/workspace/warehouse")
METADATA_DIR = os.path.join(WAREHOUSE_DIR, ".metadata")
EMAIL_CONFIG_FILE = os.path.join(METADATA_DIR, "email_config.json")
EMAIL_HISTORY_FILE = os.path.join(METADATA_DIR, "email_history.json")

# Default email configuration
DEFAULT_EMAIL_CONFIG = {
    "smtp_server": "smtp.gmail.com",
    "smtp_port": 587,
    "use_tls": True,
    "sender_email": "",
    "sender_password": "",
    "sender_name": "Data Kiln Works",
    "enabled": False
}

# Email configuration
EMAIL_CONFIG = {}

# Email send history
EMAIL_HISTORY = []


def load_email_config():
    """Load email configuration from file."""
    global EMAIL_CONFIG
    if os.path.exists(EMAIL_CONFIG_FILE):
        try:
            with open(EMAIL_CONFIG_FILE, "r") as f:
                EMAIL_CONFIG = json.load(f)
        except Exception as e:
            print(f"Error loading email config: {e}")
            EMAIL_CONFIG = DEFAULT_EMAIL_CONFIG.copy()
    else:
        EMAIL_CONFIG = DEFAULT_EMAIL_CONFIG.copy()
    return EMAIL_CONFIG


def save_email_config():
    """Save email configuration to file."""
    try:
        tmp = EMAIL_CONFIG_FILE + ".tmp"
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:      # holds the SMTP password
            json.dump(EMAIL_CONFIG, f, indent=2)
        os.replace(tmp, EMAIL_CONFIG_FILE)
    except Exception as e:
        print(f"Error saving email config: {e}")


def load_email_history():
    """Load email send history from file."""
    global EMAIL_HISTORY
    if os.path.exists(EMAIL_HISTORY_FILE):
        try:
            with open(EMAIL_HISTORY_FILE, "r") as f:
                EMAIL_HISTORY = json.load(f)
        except Exception:
            EMAIL_HISTORY = []
    return EMAIL_HISTORY


def save_email_history():
    """Save email send history to file."""
    try:
        # Keep only last 100 entries
        history_to_save = EMAIL_HISTORY[-100:] if len(EMAIL_HISTORY) > 100 else EMAIL_HISTORY
        with open(EMAIL_HISTORY_FILE, "w") as f:
            json.dump(history_to_save, f, indent=2)
    except Exception as e:
        print(f"Error saving email history: {e}")


SECURITY_MODES = ("starttls", "ssl", "none")
CA_PEM_MAX = 64 * 1024


def _security(cfg: Dict[str, Any]) -> str:
    """starttls | ssl | none. Settings from before `security` existed carry `use_tls` (true = STARTTLS)."""
    s = cfg.get("security")
    if s in SECURITY_MODES:
        return s
    return "starttls" if cfg.get("use_tls", True) else "none"


def _login(cfg: Dict[str, Any]) -> bool:
    """Log in? Older settings always logged in, so there: whenever a password is stored."""
    v = cfg.get("smtp_login")
    return bool(cfg.get("sender_password")) if v is None else bool(v)


def _timeout() -> float:
    try:
        return max(1.0, float(os.getenv("SMTP_TIMEOUT", "30")))
    except ValueError:
        return 30.0


def _check_ca_pem(pem: str) -> None:
    if len(pem) > CA_PEM_MAX:
        raise ValueError("The CA certificate is too long (64 KB at most)")
    if "-----BEGIN CERTIFICATE-----" not in pem:
        raise ValueError("The CA certificate must be PEM text (-----BEGIN CERTIFICATE-----)")
    try:
        ssl.create_default_context(cadata=pem)
    except (ssl.SSLError, ValueError) as e:
        raise ValueError(f"The CA certificate cannot be read: {e}") from None


def _tls_context(cfg: Dict[str, Any]) -> ssl.SSLContext:
    """Always verified (certificate chain and host name): the system's roots, or only the pasted CA."""
    pem = (cfg.get("ca_cert_pem") or "").strip()
    return ssl.create_default_context(cadata=pem) if pem else ssl.create_default_context()


def config_problem(cfg: Dict[str, Any]) -> Optional[str]:
    """Why these settings cannot send, or None."""
    if not (cfg.get("smtp_server") or "").strip():
        return "No SMTP server configured"
    if not cfg.get("sender_email"):
        return "No sender address configured"
    if _login(cfg):
        if _security(cfg) == "none":
            return ("A login needs STARTTLS or SSL: the password would cross the network unencrypted. "
                    "Choose STARTTLS or SSL, or switch the login off")
        if not cfg.get("sender_password"):
            return "Email credentials not configured"
    return None


def _connect(cfg: Dict[str, Any]) -> smtplib.SMTP:
    """An open, (when configured) encrypted and logged-in connection, or an exception. Never sends a password unencrypted."""
    problem = config_problem(cfg)
    if problem:
        raise ValueError(problem)
    host, port, security = cfg["smtp_server"].strip(), int(cfg.get("smtp_port") or 587), _security(cfg)
    if security == "ssl":
        server = smtplib.SMTP_SSL(host, port, timeout=_timeout(), context=_tls_context(cfg))
    else:
        server = smtplib.SMTP(host, port, timeout=_timeout())
    try:
        server.ehlo()
        if security == "starttls":
            server.starttls(context=_tls_context(cfg))      # refuses when the server does not offer it: never falls back
            server.ehlo()
        if _login(cfg):
            server.login(cfg.get("smtp_username") or cfg["sender_email"], cfg["sender_password"])
    except BaseException:
        server.close()
        raise
    return server


def update_email_config(
    smtp_server: Optional[str] = None,
    smtp_port: Optional[int] = None,
    use_tls: Optional[bool] = None,
    sender_email: Optional[str] = None,
    sender_password: Optional[str] = None,
    sender_name: Optional[str] = None,
    enabled: Optional[bool] = None,
    security: Optional[str] = None,
    smtp_login: Optional[bool] = None,
    smtp_username: Optional[str] = None,
    ca_cert_pem: Optional[str] = None,
) -> bool:
    """Update email configuration. Raises ValueError (nothing saved) for a bad value or a login without encryption."""
    load_email_config()
    cfg = dict(EMAIL_CONFIG)
    cfg["security"] = _security(cfg)                                # settle older files before changing them
    cfg["smtp_login"] = _login(cfg)

    if security is not None:
        if security not in SECURITY_MODES:
            raise ValueError(f"security must be one of {', '.join(SECURITY_MODES)}")
        cfg["security"] = security
    elif use_tls is not None:
        cfg["security"] = "starttls" if use_tls else "none"
    cfg["use_tls"] = cfg["security"] != "none"                      # kept for older readers
    if smtp_server is not None:
        cfg["smtp_server"] = smtp_server.strip()
    if smtp_port is not None:
        cfg["smtp_port"] = smtp_port
    if sender_email is not None:
        cfg["sender_email"] = sender_email.strip()
    if smtp_username is not None:
        cfg["smtp_username"] = smtp_username.strip()
    if sender_password and set(sender_password) != {"*"}:         # empty or the mask the page got: keep the stored one
        cfg["sender_password"] = sender_password
    if smtp_login is not None:
        cfg["smtp_login"] = bool(smtp_login)
    if not cfg["smtp_login"]:
        cfg["sender_password"] = ""                                 # no login: no stored password either
    if ca_cert_pem is not None:
        pem = ca_cert_pem.strip()
        if pem:
            _check_ca_pem(pem)
        cfg["ca_cert_pem"] = pem
    if sender_name is not None:
        cfg["sender_name"] = sender_name
    if enabled is not None:
        cfg["enabled"] = enabled
    if cfg["smtp_login"] and cfg["security"] == "none":
        raise ValueError(config_problem({**cfg, "smtp_server": "x", "sender_email": "x"}))

    EMAIL_CONFIG.clear()
    EMAIL_CONFIG.update(cfg)
    save_email_config()
    return True


def get_email_config() -> Dict[str, Any]:
    """Get current email configuration (without password)."""
    load_email_config()
    config = EMAIL_CONFIG.copy()
    config["security"] = _security(config)
    config["smtp_login"] = _login(config)
    config.setdefault("smtp_username", "")
    config.setdefault("ca_cert_pem", "")
    # Don't expose password
    if "sender_password" in config:
        config["sender_password"] = "***" if config["sender_password"] else ""
    return config


def test_email_connection() -> Dict[str, Any]:
    """Test SMTP connection (encryption, certificate, login)."""
    load_email_config()

    if not EMAIL_CONFIG.get("enabled"):
        return {"success": False, "error": "Email is not enabled"}
    try:
        server = _connect(EMAIL_CONFIG)
        try:
            server.noop()
        finally:
            server.quit()
        return {"success": True, "message": "Email connection successful"}
    except Exception as e:
        return {"success": False, "error": str(e) or type(e).__name__}


_OLD_SENDER_NAMES = ("", "Databricks Local Studio")      # the old default counts as unset


def sender_name(cfg: Dict[str, Any]) -> str:
    name = (cfg.get("sender_name") or "").strip()
    return "Data Kiln Works" if name in _OLD_SENDER_NAMES else name


def send_email(
    recipients: List[str],
    subject: str,
    body_html: str,
    body_text: Optional[str] = None,
    attachments: Optional[List[str]] = None,
    cc: Optional[List[str]] = None,
    bcc: Optional[List[str]] = None,
    delivery: Optional[Dict[str, Any]] = None,
    inline_images: Optional[List[Tuple[str, str]]] = None
) -> Dict[str, Any]:
    """Send an email with optional attachments. `inline_images` = [(content id, PNG path)], shown in the HTML as <img src="cid:...">
    (multipart/related). Every attempt is one entry of the delivery history (web/deliveries.py): `delivery`
    says what it is for ({source, source_id, owner}); the subject and the text are never recorded."""
    from web import deliveries
    target = ", ".join(list(recipients or []) + list(cc or []) + list(bcc or []))

    def done(result: Dict[str, Any], reason: str = "") -> Dict[str, Any]:
        deliveries.record("email", target, delivery, bool(result.get("success")), reason)
        return result

    load_email_config()

    if not EMAIL_CONFIG.get("enabled"):
        return done({"success": False, "error": "Email is not enabled"}, deliveries.NOT_CONFIGURED)

    problem = config_problem(EMAIL_CONFIG)
    if problem:
        return done({"success": False, "error": problem}, deliveries.NOT_CONFIGURED)

    if not recipients:
        return done({"success": False, "error": "No recipients specified"}, deliveries.NOT_CONFIGURED)

    try:
        # Create message
        body = MIMEMultipart('alternative')
        if inline_images:
            msg = MIMEMultipart('mixed')
            related = MIMEMultipart('related')
            related.attach(body)
            for cid, path in inline_images:
                with open(path, 'rb') as f:
                    img = MIMEImage(f.read(), 'png')
                img.add_header('Content-ID', f'<{cid}>')
                img.add_header('Content-Disposition', 'inline', filename=os.path.basename(path))
                related.attach(img)
            msg.attach(related)
        else:
            msg = body
        msg['From'] = formataddr((sender_name(EMAIL_CONFIG), EMAIL_CONFIG['sender_email']))
        msg['To'] = ', '.join(recipients)
        msg['Subject'] = subject
        msg['Date'] = datetime.now().strftime("%a, %d %b %Y %H:%M:%S %z")

        if cc:
            msg['Cc'] = ', '.join(cc)

        # Add text and HTML parts
        if body_text:
            body.attach(MIMEText(body_text, 'plain'))
        body.attach(MIMEText(body_html, 'html'))

        # Add attachments
        if attachments:
            for filepath in attachments:
                if os.path.exists(filepath):
                    with open(filepath, 'rb') as f:
                        part = MIMEBase('application', 'octet-stream')
                        part.set_payload(f.read())
                        encoders.encode_base64(part)
                        filename = os.path.basename(filepath)
                        part.add_header('Content-Disposition', 'attachment', filename=filename)
                        msg.attach(part)

        # Send email
        all_recipients = recipients + (cc or []) + (bcc or [])
        server = _connect(EMAIL_CONFIG)
        try:
            server.sendmail(EMAIL_CONFIG["sender_email"], all_recipients, msg.as_string())
        finally:
            try:
                server.quit()
            except Exception:  # noqa: BLE001
                server.close()

        return done({"success": True, "message": f"Email sent to {len(all_recipients)} recipient(s)"})

    except Exception as e:
        return done({"success": False, "error": str(e) or type(e).__name__}, deliveries.reason_of(e))


def send_dashboard_report(
    dashboard_id: str,
    dashboard_name: str,
    recipients: List[str],
    include_attachments: bool = True,
    attachment_format: str = "csv",
    export_dir: Optional[str] = None,
    custom_message: Optional[str] = None,
    cc: Optional[List[str]] = None,
    bcc: Optional[List[str]] = None,
    attachments: Optional[List[str]] = None,
    delivery: Optional[Dict[str, Any]] = None,
    charts: Optional[List[Dict[str, Any]]] = None,
    not_shown: Optional[List[str]] = None,
    failed: Optional[List[str]] = None,
    accent: Optional[str] = None,
) -> Dict[str, Any]:
    """Send a dashboard report email. Files: `attachments`, else every file in `export_dir`. The name and the message are escaped in
    the HTML (they are users' text); the mail mentions attachments only when there are some. `charts` = [{title, path, caption}] in the
    dashboard's order: shown inline (cid) and attached; `not_shown` / `failed` = widget titles listed below them; `accent` = the
    dashboard's colour (#rrggbb) for the header. A link to the dashboard when STUDIO_PUBLIC_URL is set."""
    files = list(attachments or [])
    if include_attachments and not files and export_dir and os.path.exists(export_dir):
        files = [os.path.join(export_dir, f) for f in sorted(os.listdir(export_dir)) if os.path.isfile(os.path.join(export_dir, f))]
    if not include_attachments:
        files = []
    generated = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    name_html = _esc(dashboard_name or "Dashboard")
    message_html = _esc(custom_message).replace("\n", "<br>") if custom_message else ""
    fmt = _esc((attachment_format or "").upper())
    head = accent if isinstance(accent, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", accent) else "#6366f1"
    base = (os.getenv("STUDIO_PUBLIC_URL") or "").strip().rstrip("/")
    link = f"{base}/?dashboard={quote(str(dashboard_id or ''), safe='')}" if base and dashboard_id else ""
    inline = [(f"chart{i}@dkw", c["path"]) for i, c in enumerate(charts or []) if c.get("path")]
    chart_html = "".join(
        f'<div class="chart"><h3>{_esc(c.get("title") or "Chart")}</h3><img src="cid:{cid}" alt="{_esc(c.get("title") or "Chart")}" '
        f'width="600" style="max-width:100%;height:auto;border:1px solid #e2e8f0;border-radius:6px">'
        + (f'<p class="caption">{_esc(c["caption"])}</p>' if c.get("caption") else "") + "</div>"
        for (cid, _), c in zip(inline, [c for c in (charts or []) if c.get("path")]))
    lists_html = ""
    if not_shown:
        lists_html += ('<div class="info-box"><strong>These widgets are not shown in e-mail</strong> (open the dashboard to see them): '
                       + ", ".join(_esc(t) for t in not_shown) + "</div>")
    if failed:
        lists_html += ('<div class="info-box"><strong>These widgets could not run:</strong> '
                       + ", ".join(_esc(t) for t in failed) + "</div>")
    link_html = f'<p><a href="{_esc(link)}">Open the dashboard</a></p>' if link else ""
    if charts is not None:
        files = list(dict.fromkeys(files + [c["path"] for c in charts if c.get("path")]))

    subject = f"Dashboard Report: {dashboard_name}"

    # Build HTML email body
    body_html = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <style>
            body {{
                font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Oxygen, Ubuntu, sans-serif;
                color: #334155;
                line-height: 1.6;
                margin: 0;
                padding: 0;
            }}
            .container {{
                max-width: 600px;
                margin: 0 auto;
                padding: 20px;
            }}
            .header {{
                background: {head};
                color: white;
                padding: 30px 20px;
                border-radius: 8px 8px 0 0;
                text-align: center;
            }}
            .header h1 {{
                margin: 0;
                font-size: 24px;
                font-weight: 600;
            }}
            .content {{
                background: white;
                padding: 30px 20px;
                border: 1px solid #e2e8f0;
                border-top: none;
            }}
            .footer {{
                background: #f8fafc;
                padding: 20px;
                border-radius: 0 0 8px 8px;
                text-align: center;
                font-size: 12px;
                color: #64748b;
                border: 1px solid #e2e8f0;
                border-top: none;
            }}
            .message {{
                background: #f1f5f9;
                padding: 15px;
                border-radius: 6px;
                margin: 15px 0;
                border-left: 4px solid #6366f1;
            }}
            .info-box {{
                background: #fef3c7;
                padding: 15px;
                border-radius: 6px;
                margin: 15px 0;
                border-left: 4px solid #f59e0b;
            }}
            .timestamp {{
                color: #64748b;
                font-size: 14px;
                margin: 10px 0;
            }}
            .chart h3 {{ margin: 20px 0 6px; font-size: 15px; color: #1e293b; }}
            .caption {{ color: #64748b; font-size: 12px; margin: 4px 0 0; }}
            a {{
                color: #6366f1;
                text-decoration: none;
            }}
        </style>
    </head>
    <body>
        <div class="container">
            <div class="header">
                <h1>📊 Dashboard Report</h1>
            </div>
            <div class="content">
                <h2 style="margin-top: 0; color: #1e293b;">{name_html}</h2>
                <p class="timestamp">Generated: {generated}</p>

                {link_html}
                {f'<div class="message">{message_html}</div>' if message_html else ''}
                {chart_html}
                {lists_html}

                {f'''<div class="info-box">
                    <strong>📎 Data files:</strong> {len(files)} widget(s) in {fmt} format
                </div>''' if files else ''}
            </div>
            <div class="footer">
                Sent from <strong>Data Kiln Works</strong>
            </div>
        </div>
    </body>
    </html>
    """

    body_text = f"""
Dashboard Report: {dashboard_name}

Generated: {generated}

{custom_message if custom_message else ''}

{f'Data files: {len(files)} widget(s) in {(attachment_format or "").upper()} format' if files else ''}
{('Open the dashboard: ' + link) if link else ''}
{('These widgets are not shown in e-mail: ' + ', '.join(not_shown)) if not_shown else ''}
{('These widgets could not run: ' + ', '.join(failed)) if failed else ''}

---
Sent from Data Kiln Works
    """

    return send_email(
        recipients=recipients,
        subject=subject,
        body_html=body_html,
        body_text=body_text,
        attachments=files or None,
        cc=cc,
        bcc=bcc,
        delivery=delivery,
        inline_images=inline or None
    )


def get_email_history(limit: int = 50, user: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """The e-mail entries of the delivery history that `user` may see (their own; admins all), oldest first like the old file."""
    from web import deliveries
    rows = deliveries.list_for(user or {}, channel="email", limit=limit)
    return [{"timestamp": r["at"], "recipients": [a.strip() for a in r["target"].split(",") if a.strip()],
             "status": r["outcome"], "error": r["reason"] or None, "source": r["source"], "source_id": r["source_id"],
             "owner": r["owner"]} for r in reversed(rows)]
