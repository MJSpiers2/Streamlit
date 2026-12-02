from pathlib import Path
import streamlit as st

# Path to logo files
LOGO_PATH = str(Path(__file__).parent / "images/D11_logo.png")
WIDE_LOGO_PATH = str(Path(__file__).parent / "images/D11_logo_wide.png")

def render_header():
    col1, col2, col3 = st.columns([1, 2, 1])
    with col2:
        st.image(WIDE_LOGO_PATH, width=1000)

def render_logo():
    col1, col2, col3 = st.columns([1, 2, 1])
    with col2:
        st.logo(LOGO_PATH, size="large")