"""The glass material, pinned as source assertions.

jsdom has no compositor, so a rendered frontend test can never tell "frosted"
from "white rectangle" — and that regression already happened once:

  * the first cut used 12–18px blurs with 0.74-alpha fills, which reads as
    flat paper;
  * the dark-mode recipes keyed on `[data-theme='dark'][data-surface='glass']`
    while `data-theme` was only set on <body> and `data-surface` on <html>, so
    the selector could never match;
  * the footer menu / project picker (AntD Popover, Dropdown, Select) were not
    on the recipe at all and opened as opaque white slabs.

These checks read the stylesheet and the shell source directly, so a future
"tidy-up" that quietly undoes the material fails CI.
"""
from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_SRC = REPO_ROOT / "web" / "src"


def _read(rel: str) -> str:
    p = WEB_SRC / rel
    assert p.exists(), f"{p} does not exist"
    return p.read_text(encoding="utf-8")


CSS = _read("styles/glass.css")
MAIN = _read("main.tsx")
BACKDROP = _read("components/WallpaperLayer.tsx")
PALETTES = _read("styles/palettes.ts")
THEME = _read("styles/theme.ts")


def _px_var(name: str) -> int:
    m = re.search(rf"{name}:\s*(\d+)px", CSS)
    assert m, f"{name} is declared in glass.css"
    return int(m.group(1))


# ---------------------------------------------------------------------------
# Blur strength and material layers
# ---------------------------------------------------------------------------


def test_every_pane_blurs_hard_enough_to_smear_a_gradient():
    # Under ~20px a gradient backdrop shows no perceptible smearing; the
    # material only reads once the radius is in the 30px+ range.
    assert _px_var("--kc-blur-sheet") >= 30
    assert _px_var("--kc-blur-chrome") >= 30
    assert _px_var("--kc-blur-menu") >= 40


def test_panes_carry_a_sheen_and_a_colour_spill():
    assert "--kc-sheen" in CSS
    assert "--kc-spill" in CSS
    # Both are actually painted, not just declared.
    assert "background-image: var(--kc-sheen), var(--kc-spill)" in CSS


def test_sheets_are_lifted_with_a_two_part_shadow():
    m = re.search(r"--kc-shadow:\s*([^;]+);", CSS)
    assert m
    # Wide ambient + short contact: one alone reads as a drop-shadow sticker.
    assert len(m.group(1).split("),")) >= 2


# ---------------------------------------------------------------------------
# The floating surfaces (menus, popovers, selects)
# ---------------------------------------------------------------------------


def test_floating_surfaces_are_frosted_not_only_filled():
    for selector in (
        ".ant-popover-inner",
        ".ant-dropdown-menu",
        ".ant-select-dropdown",
        ".ant-menu",
        ".ant-tooltip-inner",
    ):
        assert selector in CSS, selector

    start = CSS.index(".ant-popover-inner")
    end = CSS.index("}", start)
    block = CSS[start:end]
    assert "backdrop-filter" in block
    assert "var(--kc-blur-menu)" in block
    assert "var(--kc-menu)" in block


def test_menu_rows_stay_transparent_so_the_pane_is_not_punched_through():
    start = CSS.index(".ant-dropdown-menu-item,")
    block = CSS[start:]
    assert "background: transparent !important" in block
    assert "--kc-item-hover" in block
    assert "--kc-item-active" in block


def test_menu_panels_get_a_deeper_shadow_than_cards():
    assert "--kc-shadow-menu" in CSS
    assert "box-shadow: var(--kc-shadow-menu)" in CSS


def test_tooltip_copy_uses_theme_text_not_antd_white():
    """The tooltip surface is light glass, so antd's white copy is invisible.

    Regression: the project row tooltip shows the work directory (the project
    description) and kept `colorTextLightSolid` — white on near-white glass.
    Recolouring the surface without recolouring the copy is the whole bug, so
    both the root and the inner card must set the theme text colour.
    """
    assert re.search(
        r"\[data-surface='glass'\] \.ant-tooltip,\s*"
        r"\[data-surface='glass'\] \.ant-tooltip-inner \{\s*"
        r"color: var\(--kc-text\) !important;",
        CSS,
    ), "tooltip text must follow the theme, not colourTextLightSolid"


def test_tooltip_arrow_is_recoloured_with_its_bubble():
    # It stays a dark wedge glued to a light card otherwise.
    assert ".ant-tooltip-arrow::before" in CSS
    start = CSS.index(".ant-tooltip-arrow::before")
    block = CSS[start:start + 200]
    assert "var(--kc-menu)" in block


def test_modal_mask_blurs_the_room_behind_it():
    start = CSS.index(".ant-modal-mask")
    block = CSS[start:start + 400]
    assert "backdrop-filter" in block


# ---------------------------------------------------------------------------
# Dark mode must be able to match
# ---------------------------------------------------------------------------


def test_dark_recipes_share_an_element_with_data_surface():
    assert "[data-theme='dark'][data-surface='glass']" in CSS
    # ...and the shell sets both attributes on <html>.
    assert re.search(r"root\.dataset\.theme\s*=\s*mode", MAIN)
    assert "root.dataset.surface = 'glass'" in MAIN


def test_palette_alphas_are_translucent_not_milky():
    """A 0.6–0.75 white fill turns the window back into white paper."""

    def alpha(key: str) -> float:
        m = re.search(rf"{key}: 'rgba\([^)]*?/\s*([\d.]+)\)'", THEME) or re.search(
            rf"{key}: 'rgba\([^,]+,[^,]+,[^,]+,\s*([\d.]+)\)'", THEME
        )
        assert m, f"{key} is an rgba() token"
        return float(m.group(1))

    for key in ("bgElevated", "bgLay1", "bgMenu"):
        assert alpha(key) <= 0.5, f"{key} must stay translucent"


# ---------------------------------------------------------------------------
# The room behind the glass
# ---------------------------------------------------------------------------


def test_backdrop_is_one_flat_colour_with_grain():
    # All five rooms share a single sheet colour, declared once at the top of
    # palettes.ts. The gradient mesh this test used to require (four colour
    # pools + a wash + a light streak) was removed on purpose: at window size
    # it read as drifting blobs and tinted the glass with colours that are not
    # actually there.
    assert "radial-gradient" not in PALETTES
    assert "PAGE_LIGHT" in PALETTES
    assert "PAGE_DARK" in PALETTES
    assert "feTurbulence" in BACKDROP  # the grain data URI
    assert "app-wallpaper-grain" in BACKDROP


def test_the_room_does_not_drift():
    # The 48s drift animation went with the gradient mesh: a flat colour has
    # nothing to move, and animating the whole sheet only cost compositor time.
    plain = re.sub(r"/\*.*?\*/", "", CSS, flags=re.S)
    assert ".kc-room" not in plain
