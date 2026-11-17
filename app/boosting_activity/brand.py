"""Wayfair visual identity for the boosting Active Creator Report (Pantone 527C)."""
from __future__ import annotations

import streamlit as st

# Wayfair Purple — Pantone 527C
WAYFAIR_PURPLE = "#7B189F"
WAYFAIR_PURPLE_DARK = "#5A1278"
WAYFAIR_PURPLE_MID = "#9B4DBF"
WAYFAIR_PURPLE_LIGHT = "#E8D4F0"
WAYFAIR_PURPLE_PALE = "#F6F0FA"

CHART_COLORS = {
    "posts": WAYFAIR_PURPLE,
    "links": WAYFAIR_PURPLE_MID,
    "transactions": WAYFAIR_PURPLE_DARK,
}


def apply_wayfair_brand() -> None:
    """Inject theme CSS (Streamlit widgets + layout accents)."""
    st.markdown(
        f"""
<style>
  /* Primary actions follow .streamlit/config.toml; these reinforce Wayfair Purple */
  [data-testid="stSidebar"] {{
      border-right: 4px solid {WAYFAIR_PURPLE};
      background-color: {WAYFAIR_PURPLE_PALE};
  }}
  [data-testid="stSidebar"] [data-testid="stMarkdownContainer"] h3 {{
      color: {WAYFAIR_PURPLE_DARK};
  }}
  .wayfair-header {{
      background: linear-gradient(105deg, {WAYFAIR_PURPLE} 0%, {WAYFAIR_PURPLE_DARK} 100%);
      color: #ffffff;
      padding: 1.15rem 1.4rem;
      border-radius: 10px;
      margin-bottom: 0.75rem;
      box-shadow: 0 4px 14px rgba(123, 24, 159, 0.25);
  }}
  .wayfair-header .wayfair-wordmark {{
      font-size: 0.75rem;
      font-weight: 700;
      letter-spacing: 0.14em;
      text-transform: uppercase;
      opacity: 0.92;
      margin: 0 0 0.35rem 0;
  }}
  .wayfair-header h1 {{
      color: #ffffff !important;
      font-size: 1.65rem !important;
      font-weight: 600 !important;
      margin: 0 !important;
      padding: 0 !important;
      border: none !important;
  }}
  .wayfair-header .subtitle {{
      color: rgba(255, 255, 255, 0.93);
      margin: 0.5rem 0 0 0;
      font-size: 0.98rem;
      line-height: 1.45;
  }}
  .wayfair-header .meta {{
      color: rgba(255, 255, 255, 0.8);
      margin: 0.45rem 0 0 0;
      font-size: 0.85rem;
  }}
  div[data-baseweb="tab-highlight"] {{
      background-color: {WAYFAIR_PURPLE} !important;
  }}
  button[data-baseweb="tab"][aria-selected="true"] {{
      color: {WAYFAIR_PURPLE} !important;
  }}
  [data-testid="stMetricValue"] {{
      color: {WAYFAIR_PURPLE_DARK};
  }}
</style>
""",
        unsafe_allow_html=True,
    )


def render_wayfair_page_header(*, title: str, subtitle: str, meta: str = "") -> None:
    meta_html = f'<p class="meta">{meta}</p>' if meta else ""
    st.markdown(
        f"""
<div class="wayfair-header">
  <p class="wayfair-wordmark">Wayfair · Internal</p>
  <h1>{title}</h1>
  <p class="subtitle">{subtitle}</p>
  {meta_html}
</div>
""",
        unsafe_allow_html=True,
    )