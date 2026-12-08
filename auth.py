"""Authentication helpers for the MT5 EA and web control panel."""
import functools
import hmac

from flask import Response, request

import config


def verify_ea_key() -> bool:
    return hmac.compare_digest(request.headers.get("X-EA-Key", ""), config.EA_KEY or "")


def require_panel_auth(func):
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        au = request.authorization
        if not au or not (
            hmac.compare_digest(au.username or "", config.PANEL_USER or "")
            and hmac.compare_digest(au.password or "", config.PANEL_PASS or "")
        ):
            return Response("Login required", 401, {"WWW-Authenticate": 'Basic realm="SPX500"'})
        return func(*args, **kwargs)

    return wrapper
    
