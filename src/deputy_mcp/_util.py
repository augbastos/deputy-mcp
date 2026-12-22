"""Leaf helpers shared by :mod:`deputy_mcp.config` and :mod:`deputy_mcp.oauth`.

This module imports **nothing** from the ``deputy_mcp`` package (stdlib only), so
both ``config`` and ``oauth`` can share ``normalize_base_url`` and the default
OAuth redirect port without importing each other. Previously ``oauth`` reached
into ``config._normalize_base_url`` (a private cross-module import) and the port
constant was duplicated in both modules; hoisting both here removes the private
import and single-sources the constant.
"""

from __future__ import annotations

from urllib.parse import urlsplit

#: Default OAuth loopback redirect port for the Authorization Code flow. Single
#: source of truth; both ``config`` and ``oauth`` import this name.
DEFAULT_REDIRECT_PORT = 8823


def normalize_base_url(raw: str) -> str:
    """Normalize a Deputy base URL to the bare install origin.

    Accepts the value with or without a scheme, and drops whatever follows the host
    (``/api/v1``, or the page a user copied from the browser), returning just
    ``https://{install}.{geo}.deputy.com``. A missing scheme defaults to ``https``.
    """
    url = raw.strip()
    if "://" not in url:
        url = f"https://{url}"
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


__all__ = ["DEFAULT_REDIRECT_PORT", "normalize_base_url"]
