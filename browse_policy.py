"""What Amy's browser is allowed to touch. Pure functions, so the rules can be tested without a browser.

The rules:
- Always: only http(s); never a private, loopback, link-local, or multicast address (her own Ollama and
  dashboard live on localhost, and a web page must not be able to reach them).
- Modes:
  * read_only (default): GET/HEAD/OPTIONS only, no form input or logins, skip images/media/fonts.
  * interactive_safe: allows typing, dropdowns, scrolling, WebSockets, and non-destructive interactions
    (search, filters, JS web apps), while blocking sensitive fields (passwords/cards) and high-impact
    actions (logins, purchases, posts, deletes).
  * write_gated: full interactive browsing, but pauses with NEEDS_APPROVAL before entering sensitive
    fields, clicking high-impact buttons, or submitting POST forms unless Brian explicitly approves.
"""
import ipaddress
import re
import socket
from urllib.parse import urlparse

MODES = ("read_only", "interactive_safe", "write_gated")
DEFAULT_MODE = "read_only"

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
INTERACTIVE_METHODS = {"GET", "HEAD", "OPTIONS", "POST"}
WRITE_METHODS = {"GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"}
SKIPPED_RESOURCES = {"image", "media", "font"}   # saves memory and bandwidth when reading text

_SENSITIVE_FIELD = re.compile(
    r"(?i)\b(?:pass(?:word|code|phrase)?|pwd|otp|2fa|mfa|pin|cvv|cvc|ssn|"
    r"credit[ _-]?card|card[ _-]?number|expir(?:y|ation)|routing[ _-]?number|"
    r"bank[ _-]?account|secret|api[ _-]?key|access[ _-]?token)\b"
)
_HIGH_IMPACT_ACTION = re.compile(
    r"(?i)\b(?:log[ _-]?in|sign[ _-]?in|sign[ _-]?up|register|create account|"
    r"checkout|pay(?: now)?|purchase|buy(?: now)?|place order|confirm order|"
    r"submit payment|transfer|withdraw|delete|remove account|deactivate|"
    r"publish|post(?: now| reply| comment)?|tweet|send(?: message| email)?)\b"
)


def normalize_mode(mode: str | None) -> str:
    m = (mode or "").strip().lower()
    return m if m in MODES else DEFAULT_MODE


def allows_websockets(mode: str = DEFAULT_MODE) -> bool:
    return normalize_mode(mode) != "read_only"


def _is_public(ip: str) -> bool:
    addr = ipaddress.ip_address(ip.split("%")[0])
    if getattr(addr, "ipv4_mapped", None):
        addr = addr.ipv4_mapped
    return addr.is_global and not addr.is_multicast


def check_url(url: str, resolve=socket.getaddrinfo, allow_private: bool = False):
    """(ok, reason). Resolves the host itself, so decimal/hex IP tricks and hostnames that point
    at a private address are caught too."""
    try:
        parts = urlparse(url)
        host = parts.hostname
    except ValueError:
        return False, "not a valid URL"
    if parts.scheme not in ("http", "https"):
        return False, f"only http and https pages are allowed, not '{parts.scheme or 'none'}'"
    if not host:
        return False, "no host in the URL"
    if allow_private:
        return True, ""
    try:
        addresses = {info[4][0] for info in resolve(host, None)}
    except OSError:
        return False, f"can't resolve '{host}'"
    if not addresses:
        return False, f"can't resolve '{host}'"
    bad = [a for a in addresses if not _is_public(a)]
    if bad:
        return False, f"'{host}' points at a private or local address ({bad[0]}); not allowed"
    return True, ""


def block_reason(method: str, url: str, resource_type: str, resolve=socket.getaddrinfo,
                 allow_private: bool = False, mode: str = DEFAULT_MODE, allow_images: bool = False):
    """Why a browser request must be blocked, or None to let it through."""
    m = (method or "GET").upper()
    mode = normalize_mode(mode)
    if mode == "read_only":
        if m not in SAFE_METHODS:
            return f"{m} is blocked: read-only browsing, no forms or logins"
    elif mode == "interactive_safe":
        if m not in INTERACTIVE_METHODS:
            return f"{m} is blocked in interactive_safe mode"
    else:
        if m not in WRITE_METHODS:
            return f"{m} is blocked"

    skipped = {"media"} if allow_images else SKIPPED_RESOURCES
    if resource_type in skipped:
        return f"{resource_type} skipped"
    ok, reason = check_url(url, resolve, allow_private)
    return None if ok else reason


def is_sensitive_field(meta: dict | None) -> bool:
    """True if an input element looks like a password, 2FA code, payment card, or secret."""
    if not meta:
        return False
    if str(meta.get("input_type", "")).lower() == "password":
        return True
    if str(meta.get("kind", "")).lower() == "password":
        return True
    blob = " ".join(str(meta.get(k) or "") for k in ("label", "name", "placeholder", "autocomplete"))
    return bool(_SENSITIVE_FIELD.search(blob))


def is_high_impact_element(meta: dict | None) -> bool:
    """True if clicking/submitting this element looks like auth, payment, posting, or deletion."""
    if not meta:
        return False
    blob = " ".join(str(meta.get(k) or "") for k in ("label", "name", "href"))
    return bool(_HIGH_IMPACT_ACTION.search(blob))


def _describe(meta: dict | None) -> str:
    if not meta:
        return "element"
    kind = meta.get("kind") or meta.get("tag") or "element"
    label = (meta.get("label") or meta.get("name") or "").strip()[:60]
    return f'{kind} "{label}"' if label else str(kind)


def check_action(action: str, meta: dict | None = None, url: str = "",
                 mode: str = DEFAULT_MODE, approved: bool = False,
                 submit: bool = False, key: str = "") -> tuple[str, str]:
    """Deterministic gate before an interactive browser action executes.

    Returns (decision, reason) where decision is one of:
      - "allow": execute immediately
      - "block": refuse in this mode
      - "needs_approval": pause and ask Brian before retrying with approved=True
    """
    act = (action or "").strip().lower()
    mode = normalize_mode(mode)
    meta = meta or {}
    desc = _describe(meta)
    where = f" on {url}" if url else ""
    form_method = str(meta.get("form_method") or "").lower()
    is_submit = bool(meta.get("is_submit"))

    if mode == "read_only":
        if act in ("fill", "type", "select", "press"):
            return "block", (f"{act} is blocked: read-only browsing, no form input "
                             "(use mode=interactive_safe or write_gated)")
        return "allow", ""

    sensitive = is_sensitive_field(meta)
    high_impact = is_high_impact_element(meta)
    submits_post = form_method == "post" and (submit or is_submit or (act == "press" and key.lower() == "enter"))

    if act in ("fill", "type"):
        if sensitive:
            if mode == "interactive_safe":
                return "block", (f"sensitive field ({desc}) is blocked in interactive_safe mode; "
                                 "use mode=write_gated and ask Brian for approval")
            if not approved:
                return "needs_approval", f"typing into sensitive field {desc}{where}"
        if submits_post:
            if mode == "interactive_safe" and high_impact:
                return "block", (f"submitting {desc} is blocked in interactive_safe mode; "
                                 "use mode=write_gated and ask Brian for approval")
            if mode == "write_gated" and not approved:
                return "needs_approval", f"submitting POST form from {desc}{where}"
        return "allow", ""

    if act == "select":
        if sensitive:
            if mode == "interactive_safe":
                return "block", f"sensitive field ({desc}) is blocked in interactive_safe mode"
            if not approved:
                return "needs_approval", f"changing sensitive field {desc}{where}"
        return "allow", ""

    if act == "press":
        if submits_post:
            if mode == "interactive_safe" and (sensitive or high_impact):
                return "block", f"submitting {desc} via {key} is blocked in interactive_safe mode"
            if mode == "write_gated" and not approved:
                return "needs_approval", f"submitting POST form with {key} on {desc}{where}"
        return "allow", ""

    if act == "click":
        if high_impact:
            if mode == "interactive_safe":
                return "block", (f"high-impact action ({desc}) is blocked in interactive_safe mode; "
                                 "use mode=write_gated and ask Brian for approval")
            if mode == "write_gated" and not approved:
                return "needs_approval", f"clicking {desc}{where}"
        elif submits_post:
            if mode == "write_gated" and not approved:
                return "needs_approval", f"submitting POST form via {desc}{where}"
        return "allow", ""

    return "allow", ""
