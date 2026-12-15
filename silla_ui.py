"""Shared university identity for the Streamlit screens."""

from base64 import b64encode
from html import escape
from pathlib import Path

import streamlit as st

ASSETS = Path(__file__).resolve().parent / "assets"
# https://silla.ac.kr/ko/index.php?pCode=logoui01
MARK = ASSETS / "silla-mark.png"
MARK_DATA = b64encode(MARK.read_bytes()).decode("ascii")


def heading(title: str) -> None:
    st.html(ASSETS / "silla.css")
    st.html(
        '<header class="silla-heading">'
        f'<img src="data:image/png;base64,{MARK_DATA}" width="48" height="46" alt="">'
        f"<h1>{escape(title)}</h1>"
        "</header>"
    )
