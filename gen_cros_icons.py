#!/usr/bin/env python3
"""Generate CrosIcons and CrosIcons-Dark FreeDesktop icon themes from ChromeOS sources.

Pure Python 3 stdlib. Transpiles Skia .icon vector files to SVG, imports
authentic file_manager/webui assets, creates FreeDesktop symlink mappings,
emits index.theme files, and validates output.
"""
from __future__ import annotations

import argparse
import logging
import os
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

LOG = logging.getLogger("gen_cros_icons")

# ---------------------------------------------------------------------------
# Skia .icon parser / transpiler
# ---------------------------------------------------------------------------

FLOAT_RE = re.compile(r"[-+]?(?:\d*\.\d+|\d+)(?:[eE][-+]?\d+)?f?")


def _num(token: str) -> float:
    token = token.strip().rstrip(",")
    if token.lower().endswith("f") and not token.lower().startswith("0x"):
        # trailing float suffix like 1.5f, but not hex
        try:
            return float(token[:-1])
        except ValueError:
            pass
    if token.lower().startswith("0x") or token.lower().startswith("-0x"):
        return float(int(token, 16))
    return float(token)


def _fmt(value: float) -> str:
    if abs(value - round(value)) < 1e-6:
        return str(int(round(value)))
    s = f"{value:.4f}".rstrip("0").rstrip(".")
    return s if s else "0"


@dataclass
class PathCmd:
    op: str
    args: list[float] = field(default_factory=list)


@dataclass
class IconPath:
    commands: list[PathCmd] = field(default_factory=list)
    color_argb: tuple[int, int, int, int] | None = None  # a,r,g,b
    stroke_width: float | None = None
    fill_rule_nonzero: bool = False
    path_mode_clear: bool = False
    cap_square: bool = False
    flips_in_rtl: bool = False


@dataclass
class IconSize:
    canvas: float
    paths: list[IconPath] = field(default_factory=list)
    flips_in_rtl: bool = False


@dataclass
class IconDef:
    name: str
    sizes: list[IconSize] = field(default_factory=list)
    source: Path | None = None


CMD_ARITY = {
    "CANVAS_DIMENSIONS": 1,
    "NEW_PATH": 0,
    "CLOSE": 0,
    "MOVE_TO": 2,
    "R_MOVE_TO": 2,
    "LINE_TO": 2,
    "R_LINE_TO": 2,
    "H_LINE_TO": 1,
    "R_H_LINE_TO": 1,
    "V_LINE_TO": 1,
    "R_V_LINE_TO": 1,
    "CUBIC_TO": 6,
    "R_CUBIC_TO": 6,
    "CUBIC_TO_SHORTHAND": 4,
    "R_CUBIC_TO_SHORTHAND": 4,
    "QUADRATIC_TO": 4,
    "R_QUADRATIC_TO": 4,
    "QUADRATIC_TO_SHORTHAND": 2,
    "R_QUADRATIC_TO_SHORTHAND": 2,
    "ARC_TO": 7,
    "R_ARC_TO": 7,
    "CIRCLE": 3,
    "ROUND_RECT": 5,
    "OVAL": 4,
    "PATH_COLOR_ARGB": 4,
    "PATH_COLOR_ALPHA": 1,
    "STROKE": 1,
    "CAP_SQUARE": 0,
    "FILL_RULE_NONZERO": 0,
    "PATH_MODE_CLEAR": 0,
    "FLIPS_IN_RTL": 0,
    "CLIP": 0,
    "DISABLE_AA": 0,
    "ENDS_AT": 2,
}

PATH_DRAW_OPS = {
    "MOVE_TO", "R_MOVE_TO", "LINE_TO", "R_LINE_TO", "H_LINE_TO", "R_H_LINE_TO",
    "V_LINE_TO", "R_V_LINE_TO", "CUBIC_TO", "R_CUBIC_TO", "CUBIC_TO_SHORTHAND",
    "R_CUBIC_TO_SHORTHAND", "QUADRATIC_TO", "R_QUADRATIC_TO",
    "QUADRATIC_TO_SHORTHAND", "R_QUADRATIC_TO_SHORTHAND", "ARC_TO", "R_ARC_TO",
    "CIRCLE", "ROUND_RECT", "OVAL", "CLOSE",
}

SKIP_CMDS = {"CLIP", "DISABLE_AA", "ENDS_AT"}


def parse_icon_file(path: Path) -> IconDef | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        LOG.warning("Failed to read %s: %s", path, exc)
        return None

    # Strip // comments
    lines = []
    for line in text.splitlines():
        if "//" in line:
            line = line.split("//", 1)[0]
        lines.append(line)
    clean = "\n".join(lines)
    # Tokenize: commands and numbers/identifiers separated by commas/whitespace
    tokens = [t for t in re.split(r"[,\s]+", clean) if t]
    if not tokens:
        return None

    icon = IconDef(name=path.stem, source=path)
    i = 0
    cur_size: IconSize | None = None
    cur_path: IconPath | None = None
    in_clip = False
    clip_depth = 0

    def ensure_size() -> IconSize:
        nonlocal cur_size, cur_path
        if cur_size is None:
            cur_size = IconSize(canvas=48)
            icon.sizes.append(cur_size)
            cur_path = None
        return cur_size

    def ensure_path() -> IconPath:
        nonlocal cur_path
        sz = ensure_size()
        if cur_path is None:
            cur_path = IconPath(flips_in_rtl=sz.flips_in_rtl)
            sz.paths.append(cur_path)
        return cur_path

    def start_new_path() -> IconPath:
        nonlocal cur_path
        sz = ensure_size()
        cur_path = IconPath(flips_in_rtl=sz.flips_in_rtl)
        sz.paths.append(cur_path)
        return cur_path

    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if not tok:
            continue
        cmd = tok.upper()

        if cmd == "CANVAS_DIMENSIONS":
            if i >= len(tokens):
                break
            canvas = _num(tokens[i]); i += 1
            cur_size = IconSize(canvas=canvas)
            icon.sizes.append(cur_size)
            cur_path = None
            in_clip = False
            clip_depth = 0
            continue

        if cmd not in CMD_ARITY:
            # unknown token; maybe stray number or unknown cmd - skip
            if FLOAT_RE.fullmatch(tok):
                continue
            LOG.debug("Unknown cmd %s in %s", cmd, path)
            continue

        arity = CMD_ARITY[cmd]
        args: list[float] = []
        ok = True
        for _ in range(arity):
            if i >= len(tokens):
                ok = False
                break
            try:
                args.append(_num(tokens[i]))
            except ValueError:
                ok = False
                break
            i += 1
        if not ok:
            LOG.debug("Bad args for %s in %s", cmd, path)
            continue

        if cmd == "FLIPS_IN_RTL":
            sz = ensure_size()
            sz.flips_in_rtl = True
            if cur_path:
                cur_path.flips_in_rtl = True
            continue

        if cmd == "NEW_PATH":
            if in_clip:
                # End of clip path; resume normal drawing with a fresh path.
                in_clip = False
                clip_depth = 0
                start_new_path()
                continue
            start_new_path()
            continue

        if cmd == "CLIP":
            # CLIP marks current path as clip. Skip clip path commands until NEW_PATH.
            in_clip = True
            clip_depth += 1
            continue

        if cmd in SKIP_CMDS:
            continue

        if cmd == "PATH_COLOR_ARGB":
            p = ensure_path()
            a, r, g, b = [int(max(0, min(255, round(v)))) for v in args]
            p.color_argb = (a, r, g, b)
            continue

        if cmd == "PATH_COLOR_ALPHA":
            p = ensure_path()
            a = int(max(0, min(255, round(args[0]))))
            if p.color_argb:
                _, r, g, b = p.color_argb
                p.color_argb = (a, r, g, b)
            else:
                p.color_argb = (a, 0, 0, 0)
            continue

        if cmd == "STROKE":
            p = ensure_path()
            p.stroke_width = args[0]
            continue

        if cmd == "CAP_SQUARE":
            p = ensure_path()
            p.cap_square = True
            continue

        if cmd == "FILL_RULE_NONZERO":
            p = ensure_path()
            p.fill_rule_nonzero = True
            continue

        if cmd == "PATH_MODE_CLEAR":
            p = ensure_path()
            p.path_mode_clear = True
            continue

        if cmd in PATH_DRAW_OPS:
            if in_clip:
                # skip drawing commands inside CLIP region
                # CLIP ends implicitly? In Skia format, CLIP applies to subsequent paths
                # until NEW_PATH? We'll exit clip on next non-clip NEW_PATH handled above.
                # Some icons use CLIP as a path then continue; safest to skip draw ops until NEW_PATH.
                continue
            p = ensure_path()
            p.commands.append(PathCmd(cmd, args))
            continue

    # Filter empty sizes/paths
    icon.sizes = [s for s in icon.sizes if any(p.commands for p in s.paths)]
    for sz in icon.sizes:
        sz.paths = [p for p in sz.paths if p.commands]
    if not icon.sizes:
        return None
    return icon


# ---------------------------------------------------------------------------
# SVG transpilation
# ---------------------------------------------------------------------------

@dataclass
class RenderState:
    x: float = 0.0
    y: float = 0.0
    subpath_start_x: float = 0.0
    subpath_start_y: float = 0.0
    last_cubic_ctrl_x: float | None = None
    last_cubic_ctrl_y: float | None = None
    last_quad_ctrl_x: float | None = None
    last_quad_ctrl_y: float | None = None
    last_cmd: str = ""


def _reflect(px: float | None, py: float | None, cx: float, cy: float) -> tuple[float, float]:
    if px is None or py is None:
        return cx, cy
    return 2 * cx - px, 2 * cy - py


def path_cmds_to_d(commands: list[PathCmd]) -> str:
    st = RenderState()
    parts: list[str] = []

    def emit(op: str, *vals: float) -> None:
        parts.append(op + " ".join(_fmt(v) for v in vals))

    for cmd in commands:
        op = cmd.op
        a = cmd.args
        prev = st.last_cmd

        if op == "MOVE_TO":
            x, y = a[0], a[1]
            emit("M", x, y)
            st.x, st.y = x, y
            st.subpath_start_x, st.subpath_start_y = x, y
            st.last_cubic_ctrl_x = st.last_cubic_ctrl_y = None
            st.last_quad_ctrl_x = st.last_quad_ctrl_y = None
        elif op == "R_MOVE_TO":
            x, y = st.x + a[0], st.y + a[1]
            emit("m", a[0], a[1])
            st.x, st.y = x, y
            st.subpath_start_x, st.subpath_start_y = x, y
            st.last_cubic_ctrl_x = st.last_cubic_ctrl_y = None
            st.last_quad_ctrl_x = st.last_quad_ctrl_y = None
        elif op == "LINE_TO":
            x, y = a[0], a[1]
            emit("L", x, y)
            st.x, st.y = x, y
            st.last_cubic_ctrl_x = st.last_cubic_ctrl_y = None
            st.last_quad_ctrl_x = st.last_quad_ctrl_y = None
        elif op == "R_LINE_TO":
            emit("l", a[0], a[1])
            st.x, st.y = st.x + a[0], st.y + a[1]
            st.last_cubic_ctrl_x = st.last_cubic_ctrl_y = None
            st.last_quad_ctrl_x = st.last_quad_ctrl_y = None
        elif op == "H_LINE_TO":
            x = a[0]
            emit("H", x)
            st.x = x
            st.last_cubic_ctrl_x = st.last_cubic_ctrl_y = None
            st.last_quad_ctrl_x = st.last_quad_ctrl_y = None
        elif op == "R_H_LINE_TO":
            emit("h", a[0])
            st.x += a[0]
            st.last_cubic_ctrl_x = st.last_cubic_ctrl_y = None
            st.last_quad_ctrl_x = st.last_quad_ctrl_y = None
        elif op == "V_LINE_TO":
            y = a[0]
            emit("V", y)
            st.y = y
            st.last_cubic_ctrl_x = st.last_cubic_ctrl_y = None
            st.last_quad_ctrl_x = st.last_quad_ctrl_y = None
        elif op == "R_V_LINE_TO":
            emit("v", a[0])
            st.y += a[0]
            st.last_cubic_ctrl_x = st.last_cubic_ctrl_y = None
            st.last_quad_ctrl_x = st.last_quad_ctrl_y = None
        elif op == "CUBIC_TO":
            x1, y1, x2, y2, x, y = a
            emit("C", x1, y1, x2, y2, x, y)
            st.x, st.y = x, y
            st.last_cubic_ctrl_x, st.last_cubic_ctrl_y = x2, y2
            st.last_quad_ctrl_x = st.last_quad_ctrl_y = None
        elif op == "R_CUBIC_TO":
            dx1, dy1, dx2, dy2, dx, dy = a
            emit("c", dx1, dy1, dx2, dy2, dx, dy)
            st.last_cubic_ctrl_x, st.last_cubic_ctrl_y = st.x + dx2, st.y + dy2
            st.x, st.y = st.x + dx, st.y + dy
            st.last_quad_ctrl_x = st.last_quad_ctrl_y = None
        elif op == "CUBIC_TO_SHORTHAND":
            x2, y2, x, y = a
            if prev in {"CUBIC_TO", "R_CUBIC_TO", "CUBIC_TO_SHORTHAND", "R_CUBIC_TO_SHORTHAND"}:
                x1, y1 = _reflect(st.last_cubic_ctrl_x, st.last_cubic_ctrl_y, st.x, st.y)
            else:
                x1, y1 = st.x, st.y
            emit("C", x1, y1, x2, y2, x, y)
            st.x, st.y = x, y
            st.last_cubic_ctrl_x, st.last_cubic_ctrl_y = x2, y2
            st.last_quad_ctrl_x = st.last_quad_ctrl_y = None
        elif op == "R_CUBIC_TO_SHORTHAND":
            dx2, dy2, dx, dy = a
            if prev in {"CUBIC_TO", "R_CUBIC_TO", "CUBIC_TO_SHORTHAND", "R_CUBIC_TO_SHORTHAND"}:
                x1, y1 = _reflect(st.last_cubic_ctrl_x, st.last_cubic_ctrl_y, st.x, st.y)
            else:
                x1, y1 = st.x, st.y
            x2, y2, x, y = st.x + dx2, st.y + dy2, st.x + dx, st.y + dy
            emit("C", x1, y1, x2, y2, x, y)
            st.x, st.y = x, y
            st.last_cubic_ctrl_x, st.last_cubic_ctrl_y = x2, y2
            st.last_quad_ctrl_x = st.last_quad_ctrl_y = None
        elif op == "QUADRATIC_TO":
            x1, y1, x, y = a
            emit("Q", x1, y1, x, y)
            st.x, st.y = x, y
            st.last_quad_ctrl_x, st.last_quad_ctrl_y = x1, y1
            st.last_cubic_ctrl_x = st.last_cubic_ctrl_y = None
        elif op == "R_QUADRATIC_TO":
            dx1, dy1, dx, dy = a
            emit("q", dx1, dy1, dx, dy)
            st.last_quad_ctrl_x, st.last_quad_ctrl_y = st.x + dx1, st.y + dy1
            st.x, st.y = st.x + dx, st.y + dy
            st.last_cubic_ctrl_x = st.last_cubic_ctrl_y = None
        elif op == "QUADRATIC_TO_SHORTHAND":
            x, y = a
            if prev in {"QUADRATIC_TO", "R_QUADRATIC_TO", "QUADRATIC_TO_SHORTHAND", "R_QUADRATIC_TO_SHORTHAND"}:
                x1, y1 = _reflect(st.last_quad_ctrl_x, st.last_quad_ctrl_y, st.x, st.y)
            else:
                x1, y1 = st.x, st.y
            emit("Q", x1, y1, x, y)
            st.x, st.y = x, y
            st.last_quad_ctrl_x, st.last_quad_ctrl_y = x1, y1
            st.last_cubic_ctrl_x = st.last_cubic_ctrl_y = None
        elif op == "R_QUADRATIC_TO_SHORTHAND":
            dx, dy = a
            if prev in {"QUADRATIC_TO", "R_QUADRATIC_TO", "QUADRATIC_TO_SHORTHAND", "R_QUADRATIC_TO_SHORTHAND"}:
                x1, y1 = _reflect(st.last_quad_ctrl_x, st.last_quad_ctrl_y, st.x, st.y)
            else:
                x1, y1 = st.x, st.y
            x, y = st.x + dx, st.y + dy
            emit("Q", x1, y1, x, y)
            st.x, st.y = x, y
            st.last_quad_ctrl_x, st.last_quad_ctrl_y = x1, y1
            st.last_cubic_ctrl_x = st.last_cubic_ctrl_y = None
        elif op == "ARC_TO":
            rx, ry, rot, large, sweep, x, y = a
            emit("A", rx, ry, rot, int(large), int(sweep), x, y)
            st.x, st.y = x, y
            st.last_cubic_ctrl_x = st.last_cubic_ctrl_y = None
            st.last_quad_ctrl_x = st.last_quad_ctrl_y = None
        elif op == "R_ARC_TO":
            rx, ry, rot, large, sweep, dx, dy = a
            emit("a", rx, ry, rot, int(large), int(sweep), dx, dy)
            st.x, st.y = st.x + dx, st.y + dy
            st.last_cubic_ctrl_x = st.last_cubic_ctrl_y = None
            st.last_quad_ctrl_x = st.last_quad_ctrl_y = None
        elif op == "CLOSE":
            emit("Z")
            st.x, st.y = st.subpath_start_x, st.subpath_start_y
            st.last_cubic_ctrl_x = st.last_cubic_ctrl_y = None
            st.last_quad_ctrl_x = st.last_quad_ctrl_y = None
        elif op == "CIRCLE":
            cx, cy, r = a
            # Two arcs to make a circle
            emit("M", cx - r, cy)
            emit("a", r, r, 0, 1, 0, 2 * r, 0)
            emit("a", r, r, 0, 1, 0, -2 * r, 0)
            st.x, st.y = cx - r, cy
            st.subpath_start_x, st.subpath_start_y = st.x, st.y
            st.last_cubic_ctrl_x = st.last_cubic_ctrl_y = None
            st.last_quad_ctrl_x = st.last_quad_ctrl_y = None
        elif op == "OVAL":
            ox, oy, w, h = a
            rx, ry = w / 2, h / 2
            cx, cy = ox + rx, oy + ry
            emit("M", cx - rx, cy)
            emit("a", rx, ry, 0, 1, 0, w, 0)
            emit("a", rx, ry, 0, 1, 0, -w, 0)
            st.x, st.y = cx - rx, cy
            st.subpath_start_x, st.subpath_start_y = st.x, st.y
            st.last_cubic_ctrl_x = st.last_cubic_ctrl_y = None
            st.last_quad_ctrl_x = st.last_quad_ctrl_y = None
        elif op == "ROUND_RECT":
            x, y, w, h, r = a
            r = min(r, w / 2, h / 2)
            if r <= 0:
                emit("M", x, y)
                emit("h", w)
                emit("v", h)
                emit("h", -w)
                emit("Z")
            else:
                emit("M", x + r, y)
                emit("h", w - 2 * r)
                emit("a", r, r, 0, 0, 1, r, r)
                emit("v", h - 2 * r)
                emit("a", r, r, 0, 0, 1, -r, r)
                emit("h", -(w - 2 * r))
                emit("a", r, r, 0, 0, 1, -r, -r)
                emit("v", -(h - 2 * r))
                emit("a", r, r, 0, 0, 1, r, -r)
                emit("Z")
            st.x, st.y = x + r, y
            st.subpath_start_x, st.subpath_start_y = st.x, st.y
            st.last_cubic_ctrl_x = st.last_cubic_ctrl_y = None
            st.last_quad_ctrl_x = st.last_quad_ctrl_y = None
        else:
            # Unknown draw op - skip
            continue
        st.last_cmd = op

    return " ".join(parts)


def _argb_to_hex(argb: tuple[int, int, int, int]) -> str:
    a, r, g, b = argb
    return f"#{r:02x}{g:02x}{b:02x}"


def _argb_alpha(argb: tuple[int, int, int, int]) -> float:
    return argb[0] / 255.0


def _is_multicolor(paths: list[IconPath]) -> bool:
    colors = set()
    for p in paths:
        if p.path_mode_clear:
            continue
        if p.color_argb is None:
            colors.add("default")
        else:
            a, r, g, b = p.color_argb
            if a == 0:
                continue
            colors.add((r, g, b))
    # If more than one explicit color, or explicit + default mixed in a meaningful way?
    # files_app has multiple explicit colors - multicolor.
    explicit = {c for c in colors if c != "default"}
    return len(explicit) > 1


def _path_style_attrs(p: IconPath, symbolic: bool, multicolor_preserve: bool) -> dict[str, str]:
    attrs: dict[str, str] = {}
    is_clear = p.path_mode_clear
    if is_clear:
        # Will be handled in mask; default black
        attrs["fill"] = "black"
        if p.stroke_width is not None:
            attrs["fill"] = "none"
            attrs["stroke"] = "black"
            attrs["stroke-width"] = _fmt(p.stroke_width)
            if p.cap_square:
                attrs["stroke-linecap"] = "square"
        return attrs

    if p.stroke_width is not None:
        attrs["fill"] = "none"
        if symbolic or not (multicolor_preserve and p.color_argb is not None):
            attrs["stroke"] = "currentColor"
            attrs["class"] = "ColorScheme-Text"
        else:
            attrs["stroke"] = _argb_to_hex(p.color_argb)
            alpha = _argb_alpha(p.color_argb)
            if alpha < 0.999:
                attrs["stroke-opacity"] = _fmt(alpha)
        attrs["stroke-width"] = _fmt(p.stroke_width)
        if p.cap_square:
            attrs["stroke-linecap"] = "square"
        attrs["stroke-linejoin"] = "round"
    else:
        if symbolic or not (multicolor_preserve and p.color_argb is not None):
            attrs["fill"] = "currentColor"
            attrs["class"] = "ColorScheme-Text"
        else:
            attrs["fill"] = _argb_to_hex(p.color_argb)
            alpha = _argb_alpha(p.color_argb)
            if alpha < 0.999:
                attrs["fill-opacity"] = _fmt(alpha)
    if p.fill_rule_nonzero:
        attrs["fill-rule"] = "nonzero"
    return attrs


def render_icon_size_to_svg(size: IconSize, symbolic: bool, dark: bool) -> str:
    canvas = size.canvas
    multicolor = _is_multicolor(size.paths)
    multicolor_preserve = multicolor and not symbolic

    has_clear = any(p.path_mode_clear for p in size.paths)
    lines: list[str] = []
    lines.append(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {_fmt(canvas)} {_fmt(canvas)}">')

    if not symbolic:
        text_color = "#e3e3e3" if dark else "#1f1f1f"
        highlight = "#8ab4f8" if dark else "#1a73e8"
        lines.append(
            f'  <style id="current-color-scheme">'
            f'.ColorScheme-Text {{ color:{text_color}; }} '
            f'.ColorScheme-Highlight {{ color:{highlight}; }}'
            f'</style>'
        )

    def emit_path_element(p: IconPath, indent: str, mask_mode: bool = False) -> list[str]:
        d = path_cmds_to_d(p.commands)
        if not d:
            return []
        if mask_mode:
            attrs = _path_style_attrs(p, symbolic=True, multicolor_preserve=False)
            attrs.pop("class", None)
            # In mask: white = visible, black = hidden
            if p.path_mode_clear:
                if p.stroke_width is not None:
                    attrs["fill"] = "none"
                    attrs["stroke"] = "black"
                    attrs["stroke-width"] = _fmt(p.stroke_width)
                    if p.cap_square:
                        attrs["stroke-linecap"] = "square"
                else:
                    attrs["fill"] = "black"
                    attrs.pop("stroke", None)
                    attrs.pop("stroke-width", None)
            else:
                if p.stroke_width is not None:
                    attrs["fill"] = "none"
                    attrs["stroke"] = "white"
                    attrs["stroke-width"] = _fmt(p.stroke_width)
                    if p.cap_square:
                        attrs["stroke-linecap"] = "square"
                else:
                    attrs["fill"] = "white"
                    attrs.pop("stroke", None)
                    attrs.pop("stroke-width", None)
        else:
            attrs = _path_style_attrs(p, symbolic=symbolic, multicolor_preserve=multicolor_preserve)

        attr_str = " ".join(f'{k}="{v}"' for k, v in attrs.items())
        return [f'{indent}<path d="{d}" {attr_str}/>']

    if has_clear:
        lines.append('  <defs>')
        lines.append('    <mask id="icon-mask">')
        lines.append(f'      <rect x="0" y="0" width="{_fmt(canvas)}" height="{_fmt(canvas)}" fill="white"/>')
        for p in size.paths:
            for el in emit_path_element(p, "      ", mask_mode=True):
                lines.append(el)
        lines.append('    </mask>')
        lines.append('  </defs>')
        lines.append('  <g mask="url(#icon-mask)">')
        for p in size.paths:
            if p.path_mode_clear:
                continue
            for el in emit_path_element(p, "    "):
                lines.append(el)
        lines.append('  </g>')
    else:
        for p in size.paths:
            for el in emit_path_element(p, "  "):
                lines.append(el)

    lines.append("</svg>")
    return "\n".join(lines) + "\n"


def pick_canonical_size(icon: IconDef) -> IconSize | None:
    if not icon.sizes:
        return None
    # Prefer largest canvas
    return max(icon.sizes, key=lambda s: s.canvas)


# ---------------------------------------------------------------------------
# Theme generation
# ---------------------------------------------------------------------------

THEME_LIGHT = "CrosIcons"
THEME_DARK = "CrosIcons-Dark"

# Standard scalable categories we may emit
SCALABLE_CATEGORIES = [
    "actions", "apps", "devices", "emblems", "mimetypes", "places", "status",
]
FIXED_SIZES = [16, 22, 24, 32, 48, 64, 96, 128, 192, 256]


def ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def write_text(path: Path, content: str) -> None:
    ensure_dir(path.parent)
    path.write_text(content, encoding="utf-8")


def copy_file(src: Path, dst: Path) -> None:
    ensure_dir(dst.parent)
    shutil.copy2(src, dst)


def safe_rel_symlink(target: Path, link: Path) -> bool:
    """Create relative symlink at link pointing to target. Returns False on failure."""
    try:
        ensure_dir(link.parent)
        if link.exists() or link.is_symlink():
            if link.is_dir() and not link.is_symlink():
                return False
            link.unlink()
        rel = os.path.relpath(target, link.parent)
        link.symlink_to(rel)
        return True
    except OSError as exc:
        LOG.warning("Failed symlink %s -> %s: %s", link, target, exc)
        return False


def sanitize_svg_content(content: str, dark: bool, force_symbolic_style: bool = False) -> str | None:
    """Parse and lightly sanitize SVG; return normalized string or None if invalid."""
    try:
        # Basic XML parse check
        ET.fromstring(content)
    except ET.ParseError:
        # Try to wrap if it's fragment? unlikely
        return None

    if not force_symbolic_style:
        return content if content.endswith("\n") else content + "\n"

    # For monochrome symbolic sanitization, inject ColorScheme style if missing
    # and replace common hardcoded fills with currentColor when it's a single-color icon.
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return None
    # If it already has currentColor, just ensure style exists
    has_current = "currentColor" in content
    if not has_current:
        if "<linearGradient" in content or "<radialGradient" in content or "<image" in content:
            return content if content.endswith("\n") else content + "\n"

        def recolor_tag(m: re.Match) -> str:
            tag = m.group(0)
            orig = tag
            # Replace explicit fill/stroke colors with currentColor
            tag = re.sub(r'\bfill="(?!none|currentColor)[^"]+"', 'fill="currentColor"', tag)
            tag = re.sub(r"\bfill='(?!none|currentColor)[^']+'", "fill='currentColor'", tag)
            tag = re.sub(r'\bstroke="(?!none|currentColor)[^"]+"', 'stroke="currentColor"', tag)
            tag = re.sub(r"\bstroke='(?!none|currentColor)[^']+'", "stroke='currentColor'", tag)
            if tag != orig:
                if 'class=' not in tag:
                    tag = tag[:-1] + ' class="ColorScheme-Text">'
                return tag
            # No explicit colors: add fill for shape elements if missing fill/stroke
            if re.match(r"<(path|circle|rect|ellipse|polygon|polyline)\b", tag):
                if 'fill=' not in tag and 'stroke=' not in tag:
                    tag = tag[:-1] + ' fill="currentColor"'
                    if 'class=' not in tag:
                        tag = tag[:-1] + ' class="ColorScheme-Text">'
                    return tag
            return tag

        content2 = re.sub(r"<(path|circle|rect|ellipse|polygon|polyline|g|svg)[^>]*>", recolor_tag, content)
        if content2 != content:
            content = content2
            has_current = "currentColor" in content
    if has_current and "current-color-scheme" not in content:
        style = (
            '<style id="current-color-scheme">'
            f'.ColorScheme-Text {{ color:{"#e3e3e3" if dark else "#1f1f1f"}; }} '
            f'.ColorScheme-Highlight {{ color:{"#8ab4f8" if dark else "#1a73e8"}; }}'
            '</style>'
        )
        content = re.sub(r"(<svg[^>]*>)", r"\1\n  " + style, content, count=1)
    return content if content.endswith("\n") else content + "\n"


class ThemeBuilder:
    def __init__(self, out_root: Path, src_root: Path):
        self.out_root = out_root
        self.src_root = src_root
        self.light = out_root / THEME_LIGHT
        self.dark = out_root / THEME_DARK
        self.stats: dict[str, int] = {
            "icon_files_parsed": 0,
            "icon_files_generated": 0,
            "icon_parse_failures": 0,
            "file_manager_svgs": 0,
            "webui_assets": 0,
            "symlinks": 0,
            "symlink_failures": 0,
            "skipped_commands": 0,
        }
        self.skipped: list[str] = []
        self.generated_names: set[str] = set()  # base icon names without .svg
        self.all_icon_paths: list[Path] = []  # generated files for validation stats

    def theme_dirs(self) -> list[Path]:
        return [self.light, self.dark]

    def build(self) -> None:
        for d in self.theme_dirs():
            if d.exists():
                shutil.rmtree(d)
            ensure_dir(d)

        self._generate_from_vector_icons()
        self._import_file_manager()
        self._import_webui_icons()
        self._create_fd_symlinks()
        self._write_index_themes()

    def _write_icon_variants(self, base_name: str, categories: list[str], svg_light: str, svg_dark: str, svg_sym_light: str, svg_sym_dark: str) -> None:
        for theme_dir, svg, svg_sym in [
            (self.light, svg_light, svg_sym_light),
            (self.dark, svg_dark, svg_sym_dark),
        ]:
            for cat in categories:
                out = theme_dir / "scalable" / cat / f"{base_name}.svg"
                write_text(out, svg)
                self.all_icon_paths.append(out)
                out_sym = theme_dir / "scalable" / cat / f"{base_name}-symbolic.svg"
                write_text(out_sym, svg_sym)
                self.all_icon_paths.append(out_sym)
        self.generated_names.add(base_name)
        self.generated_names.add(base_name + "-symbolic")
        self.stats["icon_files_generated"] += 1

    def _generate_from_vector_icons(self) -> None:
        src_dirs = [
            self.src_root / "ash/resources/vector_icons",
            self.src_root / "chromeos/ui/vector_icons",
        ]
        icon_files: list[Path] = []
        for d in src_dirs:
            if d.is_dir():
                icon_files.extend(sorted(d.glob("*.icon")))
        seen: set[str] = set()
        for icon_path in icon_files:
            icon = parse_icon_file(icon_path)
            if icon is None:
                self.stats["icon_parse_failures"] += 1
                self.skipped.append(f"parse:{icon_path}")
                continue
            self.stats["icon_files_parsed"] += 1
            size = pick_canonical_size(icon)
            if size is None:
                self.stats["icon_parse_failures"] += 1
                continue
            try:
                svg_light = render_icon_size_to_svg(size, symbolic=False, dark=False)
                svg_dark = render_icon_size_to_svg(size, symbolic=False, dark=True)
                svg_sym_light = render_icon_size_to_svg(size, symbolic=True, dark=False)
                svg_sym_dark = render_icon_size_to_svg(size, symbolic=True, dark=True)
            except Exception as exc:
                LOG.warning("Render failed for %s: %s", icon_path, exc)
                self.stats["icon_parse_failures"] += 1
                self.skipped.append(f"render:{icon_path}:{exc}")
                continue

            base = icon.name
            # Avoid duplicates from overlapping dirs (prefer first seen)
            if base in seen:
                base = f"{base}_{icon_path.parent.parent.name}"  # unlikely
            seen.add(base)

            # Write into scalable/actions and scalable/status, and cros- aliases
            cats = ["actions", "status"]
            self._write_icon_variants(base, cats, svg_light, svg_dark, svg_sym_light, svg_sym_dark)
            cros_base = base if base.startswith("cros-") else f"cros-{base}"
            if cros_base != base:
                self._write_icon_variants(cros_base, cats, svg_light, svg_dark, svg_sym_light, svg_sym_dark)

    def _is_brand_svg(self, content: str) -> bool:
        if re.search(r"<(linearGradient|radialGradient|image|pattern)\b", content):
            return True
        # Collect explicit fill/stroke colors
        colors = set()
        for m in re.finditer(r'(?:fill|stroke)="(#[0-9a-fA-F]{3,8}|rgb\([^)]+\)|[a-zA-Z]+)"', content):
            c = m.group(1).lower()
            if c in {"none", "currentcolor", "transparent", "inherit"}:
                continue
            colors.add(c)
        # Normalize hex
        norm = set()
        for c in colors:
            if c.startswith("#"):
                h = c[1:]
                if len(h) == 3:
                    h = "".join(ch * 2 for ch in h)
                if len(h) >= 6:
                    norm.add(h[:6])
            else:
                norm.add(c)
        if len(norm) <= 1:
            return False
        # If all colors are grayscale-ish, treat as monochrome
        def is_gray(h: str) -> bool:
            if len(h) != 6 or not all(ch in "0123456789abcdef" for ch in h):
                return False
            r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
            return max(r, g, b) - min(r, g, b) < 15
        if all(is_gray(h) for h in norm):
            return False
        return True

    def _sanitize_and_write_svg(self, src: Path, rel_name: str, categories: list[str]) -> None:
        try:
            content = src.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            LOG.warning("Failed to read %s: %s", src, exc)
            return
        try:
            ET.fromstring(content)
        except ET.ParseError as exc:
            LOG.warning("Invalid SVG %s: %s", src, exc)
            self.skipped.append(f"invalid-svg:{src}")
            return

        brand = self._is_brand_svg(content)
        # Ensure xml namespace exists
        if "<svg" in content and "xmlns=" not in content:
            content = content.replace("<svg", '<svg xmlns="http://www.w3.org/2000/svg"', 1)

        for theme_dir, dark in [(self.light, False), (self.dark, True)]:
            out_content = content
            if not brand:
                out_content = sanitize_svg_content(content, dark=dark, force_symbolic_style=True) or content
            if not out_content.endswith("\n"):
                out_content += "\n"
            for cat in categories:
                out = theme_dir / "scalable" / cat / rel_name
                write_text(out, out_content)
                self.all_icon_paths.append(out)
                # also symbolic variant if not already symbolic name
                if not rel_name.endswith("-symbolic.svg"):
                    sym_name = rel_name[:-4] + "-symbolic.svg"
                    sym_content = sanitize_svg_content(content, dark=dark, force_symbolic_style=True) or out_content
                    if not sym_content.endswith("\n"):
                        sym_content += "\n"
                    out_sym = theme_dir / "scalable" / cat / sym_name
                    write_text(out_sym, sym_content)
                    self.all_icon_paths.append(out_sym)
        self.stats["file_manager_svgs"] += 1

    def _import_file_manager(self) -> None:
        fm = self.src_root / "ui/file_manager/file_manager/foreground/images"
        if not fm.is_dir():
            LOG.warning("file_manager images not found: %s", fm)
            return

        mapping = {
            "filetype": ["mimetypes"],
            "volumes": ["devices", "places"],
            "files/ui": ["status", "actions", "places"],
            "common": ["actions"],
        }
        for sub, cats in mapping.items():
            subdir = fm / sub
            if not subdir.is_dir():
                continue
            for svg in sorted(subdir.rglob("*.svg")):
                rel = svg.relative_to(subdir)
                name = rel.name
                # Keep original name; also add cros-fm- prefix alias? Not required, but keep native.
                self._sanitize_and_write_svg(svg, name, cats)
                # Also preserve under cros- name for traceability
                cros_name = name if name.startswith("cros-") else f"cros-fm-{name}"
                if cros_name != name:
                    self._sanitize_and_write_svg(svg, cros_name, cats)

    def _import_webui_icons(self) -> None:
        webui = self.src_root / "ash/webui"
        if not webui.is_dir():
            return

        # Specific known locations + generic scan
        candidates: list[Path] = []
        explicit_dirs = [
            webui / "camera_app_ui/resources/images",
            webui / "media_app_ui/resources/assets",
            webui / "diagnostics_ui/resources",
            webui / "connectivity_diagnostics/resources",
            webui / "firmware_update_ui/resources",
            webui / "help_app_ui/resources",
            webui / "print_management/resources",
            webui / "graduation/resources",
            webui / "scanning/resources",
        ]
        for d in explicit_dirs:
            if d.is_dir():
                candidates.extend(d.rglob("*"))

        # Generic app icon scan
        for p in webui.rglob("app_icon*.png"):
            candidates.append(p)
        for p in webui.rglob("app_icon*.svg"):
            candidates.append(p)

        seen: set[Path] = set()
        for src in sorted(set(candidates)):
            if src in seen or not src.is_file():
                continue
            seen.add(src)
            ext = src.suffix.lower()
            if ext == ".svg":
                self._import_webui_svg(src)
            elif ext == ".png":
                self._import_webui_png(src)
            elif ext == ".html" and src.name == "icons.html":
                self._import_icons_html(src)

    def _app_name_from_webui_path(self, src: Path) -> str:
        # derive a stable app name from path under ash/webui
        try:
            rel = src.relative_to(self.src_root / "ash/webui")
            app_dir = rel.parts[0]
        except Exception:
            app_dir = src.parent.name
        name = app_dir.replace("_ui", "").replace("_app", "").replace("_", "-")
        # clean common suffixes
        name = re.sub(r"-resources$", "", name)
        return name or src.stem

    def _import_webui_svg(self, src: Path) -> None:
        try:
            content = src.read_text(encoding="utf-8", errors="replace")
            ET.fromstring(content)
        except Exception as exc:
            LOG.warning("Skipping webui SVG %s: %s", src, exc)
            return

        app = self._app_name_from_webui_path(src)
        base = src.stem
        # Normalize names
        if base.startswith("app_icon"):
            out_name = f"{app}.svg"
        else:
            out_name = f"{app}-{base}.svg" if not base.startswith(app) else f"{base}.svg"
        out_name = re.sub(r"[^a-zA-Z0-9._+-]", "-", out_name)

        brand = self._is_brand_svg(content)
        if "<svg" in content and "xmlns=" not in content:
            content = content.replace("<svg", '<svg xmlns="http://www.w3.org/2000/svg"', 1)

        for theme_dir, dark in [(self.light, False), (self.dark, True)]:
            out_content = content
            if not brand:
                out_content = sanitize_svg_content(content, dark=dark, force_symbolic_style=True) or content
            if not out_content.endswith("\n"):
                out_content += "\n"
            out = theme_dir / "scalable/apps" / out_name
            write_text(out, out_content)
            self.all_icon_paths.append(out)
            if not out_name.endswith("-symbolic.svg"):
                sym_name = out_name[:-4] + "-symbolic.svg"
                sym_content = sanitize_svg_content(content, dark=dark, force_symbolic_style=True) or out_content
                out_sym = theme_dir / "scalable/apps" / sym_name
                write_text(out_sym, sym_content)
                self.all_icon_paths.append(out_sym)
        self.stats["webui_assets"] += 1

    def _import_webui_png(self, src: Path) -> None:
        app = self._app_name_from_webui_path(src)
        base = src.stem
        # Try to infer size from name like app_icon_192, icon128, camera_app_icons_48
        m = re.search(r"(\d{2,4})", base)
        size = int(m.group(1)) if m else None
        if base.startswith("app_icon") or "app_icon" in base or base.startswith("icon"):
            out_name = f"{app}.png"
        else:
            out_name = f"{app}-{base}.png" if not base.startswith(app) else f"{base}.png"
        out_name = re.sub(r"[^a-zA-Z0-9._+-]", "-", out_name)

        target_sizes = [size] if size in FIXED_SIZES else []
        if not target_sizes:
            # pick nearest standard size or keep in all common sizes? Better keep in inferred or 48
            if size:
                # snap to nearest standard
                nearest = min(FIXED_SIZES, key=lambda s: abs(s - size))
                target_sizes = [nearest]
            else:
                target_sizes = [48]

        for theme_dir in self.theme_dirs():
            for sz in target_sizes:
                out = theme_dir / f"{sz}x{sz}" / "apps" / out_name
                copy_file(src, out)
                self.all_icon_paths.append(out)
        self.stats["webui_assets"] += 1

    def _import_icons_html(self, src: Path) -> None:
        # Best-effort: extract inline <svg>...</svg> blocks
        try:
            content = src.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        svgs = re.findall(r"(<svg\b[\s\S]*?</svg>)", content, re.IGNORECASE)
        app = self._app_name_from_webui_path(src)
        for idx, svg in enumerate(svgs):
            try:
                ET.fromstring(svg)
            except ET.ParseError:
                continue
            name = f"{app}-icon-{idx}.svg"
            brand = self._is_brand_svg(svg)
            if "<svg" in svg and "xmlns=" not in svg:
                svg = svg.replace("<svg", '<svg xmlns="http://www.w3.org/2000/svg"', 1)
            for theme_dir, dark in [(self.light, False), (self.dark, True)]:
                out_content = svg if brand else (sanitize_svg_content(svg, dark=dark, force_symbolic_style=True) or svg)
                if not out_content.endswith("\n"):
                    out_content += "\n"
                out = theme_dir / "scalable/apps" / name
                write_text(out, out_content)
                self.all_icon_paths.append(out)
            self.stats["webui_assets"] += 1

    def _index_theme_files(self, theme_dir: Path) -> dict[str, list[Path]]:
        """Map basename (without ext) -> list of paths."""
        idx: dict[str, list[Path]] = {}
        for p in theme_dir.rglob("*"):
            if not p.is_file():
                continue
            if p.suffix.lower() not in {".svg", ".png"}:
                continue
            key = p.stem.lower()
            idx.setdefault(key, []).append(p)
        return idx

    def _pick_target(self, idx: dict[str, list[Path]], candidates: list[str], prefer_category: str | None = None, ext: str | None = None) -> Path | None:
        for c in candidates:
            paths = idx.get(c.lower(), [])
            if not paths:
                continue
            if ext:
                paths = [p for p in paths if p.suffix.lower() == ext.lower()]
                if not paths:
                    continue
            if prefer_category:
                for p in paths:
                    ps = str(p).replace(os.sep, "/")
                    if f"/scalable/{prefer_category}/" in ps or f"/{prefer_category}/" in ps:
                        return p
            # prefer scalable svg
            for p in paths:
                if "/scalable/" in str(p).replace(os.sep, "/"):
                    return p
            return paths[0]
        return None

    def _create_fd_symlinks(self) -> None:
        # Mapping: (fd_name, category, [candidate source basenames])
        # Candidates are checked in order; we try with and without cros-/cros-fm- prefixes.
        mappings: list[tuple[str, str, list[str]]] = [
            ("folder", "places", ["filetype_folder", "cros-fm-filetype_folder", "folder_icon", "folder"]),
            ("folder-download", "places", ["downloads", "cros-fm-downloads", "folder_downloads"]),
            ("folder-documents", "places", ["my_files", "cros-fm-my_files", "folder_documents"]),
            ("folder-pictures", "places", ["filetype_image", "folder_pictures"]),
            ("folder-music", "places", ["filetype_audio", "folder_music"]),
            ("folder-videos", "places", ["filetype_video", "folder_videos"]),
            ("user-home", "places", ["my_files", "cros-fm-my_files", "home"]),
            ("user-trash", "places", ["trash", "delete", "cros-delete", "files_trash"]),
            ("user-desktop", "places", ["my_files", "desktop"]),
            ("drive-harddisk", "devices", ["hard_drive", "cros-fm-hard_drive", "drive-harddisk"]),
            ("drive-removable-media-usb", "devices", ["usb", "cros-fm-usb"]),
            ("media-flash", "devices", ["sd", "cros-fm-sd", "usb", "cros-fm-usb"]),
            ("network-wireless", "status", ["unified_menu_wifi_100_percent", "notification_wifi", "network_wifi_enabled", "system_tray_wifi_enabled"]),
            ("network-wireless-connected", "status", ["unified_menu_wifi_100_percent", "notification_wifi", "network_wifi_enabled"]),
            ("network-wireless-disconnected", "status", ["unified_menu_wifi_no_connection", "notification_wifi_off"]),
            ("network-wired", "status", ["network_ethernet", "system_tray_network_ethernet", "cros-network_ethernet"]),
            ("network-vpn", "status", ["network_vpn", "unified_menu_vpn", "vpn"]),
            ("bluetooth", "status", ["system_menu_bluetooth", "unified_menu_bluetooth", "notification_bluetooth", "cros-bluetooth"]),
            ("bluetooth-active", "status", ["system_menu_bluetooth", "unified_menu_bluetooth_connected", "bluetooth"]),
            ("bluetooth-disabled", "status", ["system_menu_bluetooth_disabled", "unified_menu_bluetooth_disabled", "bluetooth_disabled"]),
            ("audio-volume-high", "status", ["system_menu_volume_high", "unified_menu_volume_high", "volume_high"]),
            ("audio-volume-medium", "status", ["unified_menu_volume_medium", "system_menu_volume_medium", "volume_medium"]),
            ("audio-volume-low", "status", ["unified_menu_volume_medium", "ksv_volume_down", "volume_low"]),
            ("audio-volume-muted", "status", ["unified_menu_volume_mute", "system_menu_volume_mute", "volume_mute", "ksv_mute"]),
            ("battery", "status", ["battery", "unified_menu_battery", "system_tray_battery_full"]),
            ("battery-full", "status", ["system_tray_battery_full", "battery_full", "unified_menu_battery"]),
            ("battery-good", "status", ["system_tray_battery_medium", "battery_medium"]),
            ("battery-low", "status", ["system_tray_battery_low", "battery_low"]),
            ("battery-caution", "status", ["system_tray_battery_alert", "battery_alert"]),
            ("battery-missing", "status", ["system_tray_battery_unknown", "battery_unknown"]),
            ("display-brightness", "status", ["unified_menu_brightness", "system_menu_brightness", "brightness"]),
            ("display-brightness-high", "status", ["unified_menu_brightness_high", "system_menu_brightness", "brightness"]),
            ("display-brightness-medium", "status", ["unified_menu_brightness", "system_menu_brightness", "brightness"]),
            ("display-brightness-low", "status", ["unified_menu_brightness_low", "system_menu_brightness", "brightness"]),
            ("preferences-system", "apps", ["settings", "cros-settings", "system_menu_settings"]),
            ("system-search", "actions", ["search", "cros-fm-search", "system_menu_search"]),
            ("system-lock-screen", "actions", ["system_power_button_menu_lock_screen", "lock_screen_arrow", "system_menu_lock", "lock"]),
            ("system-log-out", "actions", ["shelf_logout", "system_power_button_menu_sign_out", "logout"]),
            ("system-shutdown", "actions", ["shelf_shutdown_button", "system_power_button_menu_power_off", "shutdown"]),
            ("system-reboot", "actions", ["system_power_button_menu_restart", "restart"]),
            ("system-file-manager", "apps", ["files_app", "cros-files_app", "file_manager"]),
            ("utilities-terminal", "apps", ["terminal_ssh", "terminal", "crostini_mascot"]),
            ("camera-photo", "devices", ["camera", "cros-camera", "camera_app_ui-camera"]),
            ("multimedia-player", "apps", ["global_media_controls", "ks_media_play", "media_app_ui-app_icon", "player"]),
            ("help-browser", "apps", ["system_menu_help", "notification_help_app", "help"]),
            ("edit-copy", "actions", ["copy", "switch_access_copy", "content_copy"]),
            ("edit-cut", "actions", ["switch_access_cut", "cut", "content_cut"]),
            ("edit-paste", "actions", ["switch_access_paste", "paste", "content_paste"]),
            ("edit-delete", "actions", ["delete", "cros-fm-delete", "trash"]),
            ("edit-find", "actions", ["search", "cros-fm-search", "find"]),
            ("edit-undo", "actions", ["autocorrect_undo", "undo"]),
            ("edit-redo", "actions", ["redo", "autocorrect_undo"]),
            ("edit-select-all", "actions", ["select_all", "ic_selected", "cros-fm-ic_selected", "select_to_speak_select"]),
            ("go-previous", "actions", ["eche_arrow_back", "arrow_back", "back"]),
            ("go-next", "actions", ["ksv_browser_forward", "arrow_forward", "forward"]),
            ("go-up", "actions", ["ksv_arrow_up", "arrow_up", "up"]),
            ("go-down", "actions", ["ksv_arrow_down", "arrow_down", "down"]),
            ("go-home", "actions", ["ksv_browser_home", "home", "user-home"]),
            ("window-close", "actions", ["close_small", "close_button", "close", "cancel"]),
            ("window-minimize", "actions", ["eche_minimize", "minimize"]),
            ("window-maximize", "actions", ["maximize", "ksv_fullscreen", "capture_mode_fullscreen"]),
            ("window-restore", "actions", ["restore", "window-restore"]),
            ("view-refresh", "actions", ["refresh", "overview_refresh", "reload"]),
            ("view-fullscreen", "actions", ["ksv_fullscreen", "capture_mode_fullscreen", "fullscreen"]),
            ("list-add", "actions", ["game_controls_add", "glanceables_tasks_add_new_task", "add", "plus"]),
            ("list-remove", "actions", ["remove_outline", "remove", "minus"]),
            ("document-open", "actions", ["coral_open", "open", "folder_open"]),
            ("document-save", "actions", ["save_desk_for_later", "save_desk_as_template", "save"]),
            ("document-print", "actions", ["notification_printing", "print"]),
            ("document-new", "actions", ["game_controls_add", "desks_new_desk_button", "add", "new"]),
            ("dialog-information", "status", ["info", "system_menu_info", "unified_menu_info", "information"]),
            ("dialog-warning", "status", ["warning", "cros-fm-warning", "error_banner_icon"]),
            ("dialog-error", "status", ["error", "cros-fm-error", "cloud_error"]),
            ("dialog-question", "status", ["system_menu_help", "help", "question"]),
            ("application-pdf", "mimetypes", ["filetype_pdf", "cros-fm-filetype_pdf"]),
            ("text-x-generic", "mimetypes", ["filetype_generic", "cros-fm-filetype_generic", "filetype_placeholder_generic"]),
            ("image-x-generic", "mimetypes", ["filetype_image", "cros-fm-filetype_image"]),
            ("audio-x-generic", "mimetypes", ["filetype_audio", "cros-fm-filetype_audio"]),
            ("video-x-generic", "mimetypes", ["filetype_video", "cros-fm-filetype_video"]),
            ("package-x-generic", "mimetypes", ["filetype_archive", "cros-fm-filetype_archive"]),
        ]

        for theme_dir in self.theme_dirs():
            idx = self._index_theme_files(theme_dir)
            for fd_name, cat, candidates in mappings:
                self._symlink_fd_name(theme_dir, idx, fd_name, cat, candidates)

    def _symlink_fd_name(self, theme_dir: Path, idx: dict[str, list[Path]], fd_name: str, cat: str, candidates: list[str]) -> None:
        # Expand candidates with common prefixes/suffixes
        expanded: list[str] = []
        for c in candidates:
            expanded.extend([c, f"cros-{c}", f"cros-fm-{c}"])
            if c.endswith(".svg"):
                expanded.append(c[:-4])
        # Deduplicate preserving order
        seen_c = set()
        uniq = []
        for c in expanded:
            cl = c.lower()
            if cl not in seen_c:
                seen_c.add(cl)
                uniq.append(c)

        # Try to find target for normal and symbolic
        for suffix, sym in [(".svg", False), ("-symbolic.svg", True)]:
            cands = [c + ("-symbolic" if sym else "") for c in uniq]
            target = self._pick_target(idx, cands, prefer_category=None, ext=".svg")
            if target is None and sym:
                target = self._pick_target(idx, [c for c in uniq], prefer_category=None, ext=".svg")
                if target is not None:
                    try:
                        txt = target.read_text(encoding="utf-8", errors="ignore")
                    except OSError:
                        target = None
                    else:
                        if "currentColor" not in txt and "ColorScheme-Text" not in txt:
                            target = None
            if target is None:
                continue
            link = theme_dir / "scalable" / cat / f"{fd_name}{suffix}"
            if link.exists() and not link.is_symlink():
                continue
            if safe_rel_symlink(target, link):
                self.stats["symlinks"] += 1
            else:
                self.stats["symlink_failures"] += 1

    def _write_index_themes(self) -> None:
        self._write_index_theme(self.light, THEME_LIGHT, "ChromeOS icon theme", "Papirus,Adwaita,breeze,hicolor")
        self._write_index_theme(self.dark, THEME_DARK, "ChromeOS icon theme (dark)", f"{THEME_LIGHT},Papirus-Dark,Adwaita,breeze-dark,hicolor")

    def _write_index_theme(self, theme_dir: Path, name: str, comment: str, inherits: str) -> None:
        dirs = []
        for p in sorted(theme_dir.rglob("*")):
            if not p.is_dir():
                continue
            rel = p.relative_to(theme_dir).as_posix()
            # only include directories that directly contain icon files or symlinks
            has_icons = any(c.is_file() or c.is_symlink() for c in p.iterdir() if c.suffix.lower() in {".svg", ".png"})
            if has_icons:
                dirs.append(rel)
        # Deduplicate and sort
        dirs = sorted(set(dirs))

        lines = [
            "[Icon Theme]",
            f"Name={name}",
            f"Comment={comment}",
            f"Inherits={inherits}",
            "Directories=" + ",".join(dirs),
            "",
        ]

        ctx_map = {
            "actions": "Actions",
            "apps": "Applications",
            "devices": "Devices",
            "emblems": "Emblems",
            "mimetypes": "MimeTypes",
            "places": "Places",
            "status": "Status",
            "animations": "Animations",
            "panel": "Panel",
        }

        for rel in dirs:
            parts = rel.split("/")
            lines.append(f"[{rel}]")
            if parts[0] == "scalable":
                cat = parts[1] if len(parts) > 1 else "actions"
                lines.append("Size=48")
                lines.append("MinSize=8")
                lines.append("MaxSize=512")
                lines.append("Type=Scalable")
                lines.append(f"Context={ctx_map.get(cat, cat.title())}")
            else:
                # fixed size like 48x48/apps
                m = re.match(r"(\d+)x(\d+)", parts[0])
                size = int(m.group(1)) if m else 48
                cat = parts[1] if len(parts) > 1 else "apps"
                lines.append(f"Size={size}")
                if "@" in parts[0]:
                    # e.g. 22x22@2x
                    scale = 2
                    sm = re.match(r"(\d+)x(\d+)@(\d+)x", parts[0])
                    if sm:
                        size = int(sm.group(1))
                        scale = int(sm.group(3))
                    lines[-1] = f"Size={size}"
                    lines.append(f"Scale={scale}")
                    lines.append("Type=Fixed")
                else:
                    lines.append("Type=Fixed")
                lines.append(f"Context={ctx_map.get(cat, cat.title())}")
            lines.append("")

        write_text(theme_dir / "index.theme", "\n".join(lines))


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def validate_themes(theme_dirs: list[Path]) -> int:
    errors: list[str] = []
    warnings: list[str] = []

    for theme_dir in theme_dirs:
        if not theme_dir.is_dir():
            errors.append(f"Missing theme dir: {theme_dir}")
            continue

        # XML validation for all SVGs
        svg_files = sorted(theme_dir.rglob("*.svg"))
        for svg in svg_files:
            try:
                ET.parse(svg)
            except ET.ParseError as exc:
                errors.append(f"Malformed SVG: {svg}: {exc}")

        # Symlink validation
        for p in sorted(theme_dir.rglob("*")):
            if p.is_symlink():
                target = p.resolve()
                if not target.exists():
                    # check relative
                    try:
                        resolved = (p.parent / os.readlink(p)).resolve()
                    except OSError:
                        resolved = target
                    if not resolved.exists():
                        errors.append(f"Broken symlink: {p} -> {os.readlink(p)}")

        # index.theme validation
        index = theme_dir / "index.theme"
        if not index.is_file():
            errors.append(f"Missing index.theme: {index}")
        else:
            try:
                content = index.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                errors.append(f"Cannot read {index}: {exc}")
                content = ""
            m = re.search(r"^Directories=(.*)$", content, re.MULTILINE)
            listed = []
            if m:
                listed = [d.strip() for d in m.group(1).split(",") if d.strip()]
            else:
                errors.append(f"No Directories= in {index}")

            # Check listed dirs exist
            for d in listed:
                dp = theme_dir / d
                if not dp.is_dir():
                    errors.append(f"index.theme lists missing dir: {theme_dir.name}/{d}")

            # Check actual dirs with icons are listed
            actual = set()
            for p in theme_dir.rglob("*"):
                if not p.is_dir():
                    continue
                rel = p.relative_to(theme_dir).as_posix()
                has_icons = any(c.is_file() or c.is_symlink() for c in p.iterdir() if c.suffix.lower() in {".svg", ".png"})
                if has_icons:
                    actual.add(rel)
            listed_set = set(listed)
            for d in sorted(actual - listed_set):
                errors.append(f"Dir with icons not in index.theme: {theme_dir.name}/{d}")
            for d in sorted(listed_set - actual):
                warnings.append(f"index.theme lists dir with no icons: {theme_dir.name}/{d}")

        # gtk-update-icon-cache
        gtk = shutil.which("gtk-update-icon-cache")
        if gtk:
            r = subprocess.run([gtk, "-f", "-t", str(theme_dir)], capture_output=True, text=True)
            if r.returncode != 0:
                errors.append(f"gtk-update-icon-cache failed for {theme_dir.name}: {r.returncode}\n{r.stdout}\n{r.stderr}")
            else:
                LOG.info("gtk-update-icon-cache ok for %s", theme_dir.name)
        else:
            warnings.append("gtk-update-icon-cache not found; skipped cache validation")

    print("== Validation ==")
    print(f"Themes: {', '.join(str(d) for d in theme_dirs)}")
    if warnings:
        print(f"Warnings ({len(warnings)}):")
        for w in warnings:
            print(f"  - {w}")
    if errors:
        print(f"Errors ({len(errors)}):")
        for e in errors:
            print(f"  - {e}")
        print("VALIDATION: FAIL")
        return 1
    print("Errors: 0")
    print("VALIDATION: PASS")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_themes(src_root: Path, out_root: Path) -> ThemeBuilder:
    builder = ThemeBuilder(out_root=out_root, src_root=src_root)
    builder.build()
    return builder


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate CrosIcons FreeDesktop themes from ChromeOS sources")
    parser.add_argument("--src", default=os.environ.get("CHROMIUM_SRC"), help="Path to chromium/src (or set CHROMIUM_SRC)")
    parser.add_argument("--out", help="Output directory for generated themes")
    parser.add_argument("--validate", nargs="+", help="Validate theme directories and exit")
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s: %(message)s")

    if args.validate:
        dirs = [Path(p) for p in args.validate]
        return validate_themes(dirs)

    if not args.src:
        parser.error("--src is required (or set CHROMIUM_SRC)")
    if not args.out:
        parser.error("--out is required")

    src_root = Path(args.src).resolve()
    out_root = Path(args.out).resolve()
    if not src_root.is_dir():
        LOG.error("Source dir not found: %s", src_root)
        return 2

    builder = build_themes(src_root, out_root)

    print("== Generation ==")
    for k, v in sorted(builder.stats.items()):
        print(f"{k}: {v}")
    if builder.skipped:
        print(f"skipped_items: {len(builder.skipped)}")
        for s in builder.skipped[:50]:
            print(f"  - {s}")
        if len(builder.skipped) > 50:
            print(f"  ... and {len(builder.skipped) - 50} more")

    # Auto-validate
    rc = validate_themes([builder.light, builder.dark])
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
