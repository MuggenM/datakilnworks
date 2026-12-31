"""Dashboard widgets drawn as PNG pictures on the server, for scheduled reports by e-mail (design
docs/superpowers/specs/2027-01-01-report-chart-images-design.md).

render(widget, result, colors) draws a widget's rows as they were already computed (governed, as the export's creator: this module runs
no query and reads no file). Drawn: bar, line, area, pie / donut, scatter, kpi (its metric column, else the first number of the first row) and table (20 rows x 8 columns). Every other
type is not drawn (`reason` "not shown in e-mail"): a picture that looks unlike the dashboard would mislead. Values that are not numbers
are left out and counted in the caption, never drawn as 0. Users' text (titles, labels, cells) is drawn as plain text: every "$" is escaped,
so matplotlib's math text never runs, and control characters are removed. The object API with the Agg canvas is used (no pyplot state),
under one lock, so the scheduler's threads can draw at the same time."""
import io
import math
import re
import threading
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import matplotlib
matplotlib.use("Agg")
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure

DRAWN = ("bar", "line", "area", "pie", "donut", "doughnut", "scatter", "kpi", "table")
WIDTH_PX, HEIGHT_PX, DPI = 1000, 500, 100
MAX_CATEGORIES, MAX_POINTS, TABLE_ROWS, TABLE_COLS, LABEL_CHARS = 50, 2000, 20, 8, 40
NOT_SHOWN = "not shown in e-mail"
_HEX = re.compile(r"#[0-9a-fA-F]{6}")
_DEFAULT_ACCENT = "#6366f1"
_DEFAULT_PALETTE = ["#6366f1", "#38bdf8", "#34d399", "#f472b6", "#fbbf24", "#a78bfa", "#fb923c", "#2dd4bf"]
_LOCK = threading.Lock()


@dataclass
class Rendered:
    png: Optional[bytes]          # None = not drawn
    caption: str = ""             # what was left out, in words
    reason: Optional[str] = None  # why it was not drawn: "not shown in e-mail", "no rows", "no numbers to draw"


def _text(value: Any, limit: int = LABEL_CHARS) -> str:
    s = "" if value is None else str(value)
    s = "".join(ch for ch in s if ch >= " " or ch == "\n").replace("\n", " ")
    if len(s) > limit:
        s = s[:limit - 1] + "…"
    return s.replace("$", r"\$")


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(float(value)) else None
    try:
        f = float(str(value).strip()) if isinstance(value, str) and str(value).strip() else None
    except ValueError:
        return None
    return f if f is not None and math.isfinite(f) else None


def _colors(colors: Optional[Dict[str, Any]]) -> Tuple[str, List[str]]:
    accent = (colors or {}).get("accent")
    accent = accent if isinstance(accent, str) and _HEX.fullmatch(accent) else _DEFAULT_ACCENT
    pal = [c for c in ((colors or {}).get("palette") or []) if isinstance(c, str) and _HEX.fullmatch(c)]
    return accent, pal or list(_DEFAULT_PALETTE)


def _columns(widget: Dict[str, Any], result: Dict[str, Any]) -> Tuple[str, str]:
    names = [c.get("name") if isinstance(c, dict) else c for c in (result.get("columns") or [])]
    if not names and result.get("rows"):
        names = list(result["rows"][0].keys())
    x = widget.get("x_col") or (names[0] if names else "")
    y = widget.get("y_col") or (names[1] if len(names) > 1 else (names[0] if names else ""))
    return x, y


def _pairs(rows: List[Dict[str, Any]], x: str, y: str, limit: int) -> Tuple[List[Tuple[Any, float]], int, int]:
    """(label, number) pairs of at most `limit` rows, how many values were not numbers, and how many rows there were."""
    out, skipped = [], 0
    for r in rows[:limit]:
        v = _number(r.get(y))
        if v is None:
            skipped += 1
            continue
        out.append((r.get(x), v))
    return out, skipped, len(rows)


def _caption(parts: List[str]) -> str:
    return "; ".join(p for p in parts if p)


def _figure() -> Tuple[Figure, Any]:
    fig = Figure(figsize=(WIDTH_PX / DPI, HEIGHT_PX / DPI), dpi=DPI, facecolor="#ffffff")
    FigureCanvasAgg(fig)
    return fig, fig.add_subplot(1, 1, 1)


def _style_axes(ax) -> None:
    ax.set_facecolor("#ffffff")
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color("#cbd5e1")
    ax.tick_params(colors="#475569", labelsize=9)
    ax.grid(axis="y", color="#e2e8f0", linewidth=0.8)
    ax.set_axisbelow(True)


def _png(fig: Figure) -> bytes:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=DPI, facecolor=fig.get_facecolor())
    return buf.getvalue()


def render(widget: Dict[str, Any], result: Dict[str, Any], colors: Optional[Dict[str, Any]] = None) -> Rendered:
    wtype = str((widget or {}).get("type") or "")
    if wtype not in DRAWN:
        return Rendered(None, reason=NOT_SHOWN)
    rows = [r for r in (result or {}).get("rows") or [] if isinstance(r, dict)]
    if not rows:
        return Rendered(None, reason="no rows")
    accent, palette = _colors(colors)
    title = _text(widget.get("title") or "", 80)
    with _LOCK:
        if wtype == "kpi":
            return _kpi(rows, widget.get("y_col"), title, accent)
        if wtype == "table":
            return _table(rows, result, title, accent)
        x, y = _columns(widget, result)
        limit = MAX_POINTS if wtype == "scatter" else MAX_CATEGORIES
        pairs, skipped, total = _pairs(rows, x, y, limit)
        if not pairs:
            return Rendered(None, reason="no numbers to draw")
        cap = [f"first {limit} of {total} rows" if total > limit else "",
               f"{skipped} values that are not numbers left out" if skipped else ""]
        fig, ax = _figure()
        if title:
            fig.suptitle(title, fontsize=13, color="#0f172a", x=0.02, ha="left")
        labels = [_text(p[0], 24) for p in pairs]
        values = [p[1] for p in pairs]
        if wtype in ("pie", "donut", "doughnut"):
            fig.delaxes(ax)
            ax = fig.add_subplot(1, 1, 1)
            if any(v < 0 for v in values):
                return Rendered(None, reason="no numbers to draw", caption="a pie cannot show negative values")
            wedge = {"width": 0.45} if wtype != "pie" else None
            ax.pie(values, labels=labels, colors=[palette[i % len(palette)] for i in range(len(values))],
                   wedgeprops=wedge, textprops={"fontsize": 9, "color": "#334155"}, startangle=90, counterclock=False)
            ax.set_aspect("equal")
        else:
            _style_axes(ax)
            if wtype == "scatter":
                xs = [_number(p[0]) for p in pairs]
                if any(v is None for v in xs):
                    return Rendered(None, reason="no numbers to draw", caption="a scatter needs numbers on both axes")
                ax.scatter(xs, values, s=14, color=accent, alpha=0.75)
                ax.set_xlabel(_text(x), color="#475569")
            else:
                pos = list(range(len(values)))
                if wtype == "bar":
                    ax.bar(pos, values, color=accent)
                else:
                    ax.plot(pos, values, color=accent, linewidth=2)
                    if wtype == "area":
                        ax.fill_between(pos, values, color=accent, alpha=0.25)
                step = max(1, len(pos) // 20)
                ax.set_xticks(pos[::step])
                ax.set_xticklabels(labels[::step], rotation=30 if len(pos) > 6 else 0, ha="right" if len(pos) > 6 else "center")
            ax.set_ylabel(_text(y), color="#475569")
        fig.tight_layout(rect=(0, 0, 1, 0.93) if title else None)
        return Rendered(_png(fig), _caption(cap))


def _kpi(rows: List[Dict[str, Any]], column: Optional[str], title: str, accent: str) -> Rendered:
    """The widget's metric column of the first row, else the first number in it."""
    v = _number(rows[0].get(column)) if column else next((n for n in map(_number, rows[0].values()) if n is not None), None)
    if v is None:
        return Rendered(None, reason="no numbers to draw")
    text = f"{int(v):,}" if v.is_integer() else f"{v:,.2f}"
    fig = Figure(figsize=(WIDTH_PX / DPI, HEIGHT_PX / DPI), dpi=DPI, facecolor="#ffffff")
    FigureCanvasAgg(fig)
    fig.text(0.5, 0.55, text, ha="center", va="center", fontsize=60, color=accent, fontweight="bold")
    if title:
        fig.text(0.5, 0.22, title, ha="center", va="center", fontsize=16, color="#475569")
    return Rendered(_png(fig))


def _table(rows: List[Dict[str, Any]], result: Dict[str, Any], title: str, accent: str) -> Rendered:
    names = [c.get("name") if isinstance(c, dict) else c for c in (result.get("columns") or [])] or list(rows[0].keys())
    shown_cols, shown_rows = names[:TABLE_COLS], rows[:TABLE_ROWS]
    cap = [f"{TABLE_ROWS} of {len(rows)} rows" if len(rows) > TABLE_ROWS else "",
           f"{TABLE_COLS} of {len(names)} columns" if len(names) > TABLE_COLS else ""]
    fig = Figure(figsize=(WIDTH_PX / DPI, HEIGHT_PX / DPI), dpi=DPI, facecolor="#ffffff")
    FigureCanvasAgg(fig)
    ax = fig.add_subplot(1, 1, 1)
    ax.axis("off")
    if title:
        fig.suptitle(title, fontsize=13, color="#0f172a", x=0.02, ha="left")
    cells = [[_text(r.get(c), 22) for c in shown_cols] for r in shown_rows]
    t = ax.table(cellText=cells, colLabels=[_text(c, 22) for c in shown_cols], loc="upper center", cellLoc="left")
    t.auto_set_font_size(False)
    t.set_fontsize(8)
    t.scale(1, 1.15)
    for (r, _c), cell in t.get_celld().items():
        cell.set_edgecolor("#e2e8f0")
        if r == 0:
            cell.set_facecolor(accent)
            cell.get_text().set_color("#ffffff")
    return Rendered(_png(fig), _caption(cap))
