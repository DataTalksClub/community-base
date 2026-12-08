"""Shared CLI device login for community-base sites.

The start, prompt and poll loop is ``dtc_device_login`` from
DataTalksClub/auth (package ``dtc-shared-auth``), the same module the
DataOps and Dapier CLIs use. This module only adapts it to a
requests/httpx-style HTTP object, so every site CLI (``dtc``, ``asl``)
gets the same prompt, the same concrete error messages and the same
transient-network retry. Site CLIs store the returned credential with
``storage.save_private_json`` or their own profile.

The CLI prints the verification URL and the user code; the device code is
never printed.
"""

from __future__ import annotations

import time
from collections.abc import Callable

import requests
from dtc_device_login import DeviceLoginError, describe_error
from dtc_device_login import device_login as shared_device_login

__all__ = ["DeviceLoginError", "default_label", "describe_error", "device_login"]

REQUEST_TIMEOUT = 30.0


def _transient_errors() -> tuple[type[BaseException], ...]:
    errors: list[type[BaseException]] = [requests.ConnectionError, requests.Timeout, OSError]
    try:
        import httpx
    except ImportError:
        pass
    else:
        errors.append(httpx.TransportError)
    return tuple(errors)


TRANSIENT_ERRORS = _transient_errors()


def default_label(fallback: str = "CLI") -> str:
    try:
        import getpass

        user = getpass.getuser()
    except Exception:
        user = ""
    try:
        import socket

        host = socket.gethostname().split(".")[0]
    except Exception:
        host = ""
    label = f"{user}@{host}".strip("@")
    return label[:80] or fallback


def _poster(http) -> Callable[[str, dict], tuple[int, dict]]:
    def post(url: str, body: dict) -> tuple[int, dict]:
        response = http.post(url, json=body, timeout=REQUEST_TIMEOUT)
        try:
            data = response.json()
        except ValueError:
            data = {}
        return response.status_code, data if isinstance(data, dict) else {}

    return post


def _line_printer(say: Callable[[str], None]) -> Callable[[str], None]:
    def prompt(text: str) -> None:
        for line in text.rstrip("\n").split("\n"):
            say(line)

    return prompt


def device_login(
    base_url: str,
    *,
    label: str | None = None,
    timeout: float = 600,
    printer: Callable[[str], None] | None = None,
    opener: Callable[[str], None] | None = None,
    session: requests.Session | None = None,
    client: object | None = None,
    sleeper: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
) -> dict:
    """Run the shared device login against ``base_url`` and return the credential.

    ``client``/``session`` is any object with ``post(url, json=, timeout=)``
    returning a response with ``status_code`` and ``json()`` (requests or
    httpx). The returned credential must carry a ``token``.
    """
    http = client or session or requests.Session()

    def present(uri: str) -> str:
        if opener is not None:
            try:
                opener(uri)
            except Exception:
                pass
        return uri

    credential = shared_device_login(
        base_url,
        _poster(http),
        start_body={"label": label or default_label()},
        prompt=_line_printer(printer or print),
        present_uri=present,
        sleeper=sleeper,
        clock=clock,
        timeout=int(timeout) if timeout is not None else None,
        transient=TRANSIENT_ERRORS,
    )
    if not credential.get("token"):
        raise DeviceLoginError("Login completed with an invalid response.", "invalid_response")
    return credential
