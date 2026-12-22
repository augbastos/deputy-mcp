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


#: API path suffixes a user may paste along with a custom host.
_API_SUFFIXES = ("/api/v1", "/api/v2")


def normalize_base_url(raw: str) -> str:
    """Normalize a Deputy base URL to the install's root.

    Accepts the value with or without a scheme (``https`` by default). On a Deputy host
    whatever follows the host is dropped (``/api/v1``, or the page a user copied from the
    browser). A custom host may serve Deputy under a path, so only the API suffix goes.
    """
    url = raw.strip()
    if "://" not in url:
        url = f"https://{url}"
    parts = urlsplit(url)
    if (parts.hostname or "").endswith(".deputy.com"):
        return f"{parts.scheme}://{parts.netloc}"
    url = url.rstrip("/")
    for suffix in _API_SUFFIXES:
        if url.lower().endswith(suffix):
            url = url[: -len(suffix)]
            break
    return url.rstrip("/")


__all__ = ["DEFAULT_REDIRECT_PORT", "normalize_base_url"]
