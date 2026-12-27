"""Dashboard colours (design docs/superpowers/specs/2026-12-26-dashboard-colours-design.md).

A style is data, never CSS: {"preset": "<name>"} or {"accent": "#rrggbb", "palette": ["#rrggbb", ...]} (1..8 colours). A dashboard's own
style wins, else the organisation's (brand_config.json, key dashboard_style), else the built-in Default (the colours charts always had).
"""
import re
from typing import Any, Dict, List, Optional, Tuple

_HEX = re.compile(r"#[0-9a-fA-F]{6}")     # always .fullmatch: `$` also matches before a trailing newline
MAX_PALETTE = 8
LIGHT_BG, DARK_BG = "#ffffff", "#0f172a"
MIN_CONTRAST = 3.0

PRESETS: Dict[str, Dict[str, Any]] = {
    # what charts always used: the bar / line indigo and the pie list of renderChart
    "default": {"label": "Default", "accent": "#6366f1",
                "palette": ["#6366f1", "#38bdf8", "#34d399", "#f472b6", "#fbbf24", "#a78bfa", "#fb923c", "#2dd4bf", "#f87171", "#4ade80",
                            "#818cf8", "#60a5fa", "#a3e635", "#e879f9", "#f59e0b"]},
    # each colour at least 3:1 against both backgrounds
    "ocean": {"label": "Ocean", "accent": "#0284c7",
              "palette": ["#0284c7", "#0d9488", "#6366f1", "#0891b2", "#2563eb", "#3b82f6", "#0e7490", "#0f766e"]},
    "earth": {"label": "Earth", "accent": "#b45309",
              "palette": ["#b45309", "#4d7c0f", "#a16207", "#15803d", "#e11d48", "#78716c", "#c2410c", "#0f766e"]},
    # at least 3.5:1 against both backgrounds (no colour reaches 4.5:1 against white and #0f172a at once)
    "high_contrast": {"label": "High contrast", "accent": "#0284c7",
                      "palette": ["#0284c7", "#dc2626", "#15803d", "#c026d3", "#a16207", "#0891b2"]},
}
DEFAULT = PRESETS["default"]


def _luminance(hex_colour: str) -> float:
    def channel(v: float) -> float:
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    r, g, b = (int(hex_colour[i:i + 2], 16) / 255 for i in (1, 3, 5))
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def contrast(a: str, b: str) -> float:
    x, y = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (x + 0.05) / (y + 0.05)


def _colour(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _HEX.fullmatch(value):
        raise ValueError(f"{what} must be a colour written as #rrggbb")
    return value.lower()


def clean_style(value: Any) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """(stored style or None for "use the fallback", warnings about hard-to-read colours). Raises ValueError with a text for the user."""
    if value is None or value == {}:
        return None, []
    if not isinstance(value, dict):
        raise ValueError("Colours must be a preset or an accent colour with a palette")
    if "preset" in value:
        if set(value) != {"preset"} or not isinstance(value["preset"], str) or value["preset"] not in PRESETS:
            raise ValueError(f"Unknown preset; choose one of: {', '.join(PRESETS)}")
        return {"preset": value["preset"]}, []
    if set(value) != {"accent", "palette"}:
        raise ValueError("Own colours need exactly an accent colour and a palette")
    accent = _colour(value["accent"], "The accent colour")
    palette = value["palette"]
    if not isinstance(palette, list) or not 1 <= len(palette) <= MAX_PALETTE:
        raise ValueError(f"The palette needs 1 to {MAX_PALETTE} colours")
    palette = [_colour(c, "Each palette colour") for c in palette]
    warnings = []
    for c in dict.fromkeys([accent] + palette):
        hard = [name for name, bg in (("light", LIGHT_BG), ("dark", DARK_BG)) if contrast(c, bg) < MIN_CONTRAST]
        if hard:
            warnings.append(f"{c} is hard to read on a {' and a '.join(hard)} background (contrast below {MIN_CONTRAST:g}:1)")
    return {"accent": accent, "palette": palette}, warnings


def _colours(style: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    try:
        clean, _ = clean_style(style)
    except ValueError:
        return None                                   # a stored value that no longer validates counts as unset
    if clean is None:
        return None
    src = PRESETS[clean["preset"]] if "preset" in clean else clean
    return {"accent": src["accent"], "palette": list(src["palette"])}


def org_style() -> Optional[Dict[str, Any]]:
    from web.brand_customization import load_config
    return load_config().get("dashboard_style")


def set_org_style(value: Any) -> List[str]:
    from web.brand_customization import load_config, save_config
    clean, warnings = clean_style(value)
    config = load_config()
    if clean is None:
        config.pop("dashboard_style", None)
    else:
        config["dashboard_style"] = clean
    if not save_config(config):
        raise RuntimeError("the organisation colours could not be saved")
    return warnings


def resolve(dashboard: Dict[str, Any], org: Any = "unset") -> Dict[str, Any]:
    """{"accent", "palette", "source"}: the dashboard's own colours, else the organisation's, else the Default."""
    own = _colours(dashboard.get("style"))
    if own:
        return {**own, "source": "dashboard"}
    shared = _colours(org_style() if org == "unset" else org)
    if shared:
        return {**shared, "source": "organisation"}
    return {"accent": DEFAULT["accent"], "palette": list(DEFAULT["palette"]), "source": "default"}


def published_colours(style: Any) -> Optional[Dict[str, Any]]:
    """The colours of a published app ({accent, palette} as portal_publish wrote them, the Default's 15 included), hex values only;
    None when there are none. Never reads the organisation setting: the portal has no studio files."""
    if not isinstance(style, dict) or not isinstance(style.get("palette"), list):
        return None
    accent = style.get("accent")
    palette = [c.lower() for c in style["palette"] if isinstance(c, str) and _HEX.fullmatch(c)]
    if not (isinstance(accent, str) and _HEX.fullmatch(accent)) or not palette:
        return None
    return {"accent": accent.lower(), "palette": palette}


def presets_view() -> List[Dict[str, Any]]:
    return [{"id": k, "label": v["label"], "accent": v["accent"], "palette": list(v["palette"])} for k, v in PRESETS.items()]
