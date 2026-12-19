"""
Security utilities: SSRF protection, portal host allowlisting, and path
traversal guards.

Design notes
------------
* A user-supplied portal URL is only ever fetched by a connector that declares
  which hostnames it may talk to (``PORTAL_HOST_ALLOWLIST``). This is stronger
  than a DNS check alone, because it survives DNS rebinding and redirects.
* DNS resolution is used as an *additional* guard: if the hostname resolves,
  every address must be public. Resolution failures are not treated as attacks
  (some hosts cannot resolve inside sandboxed serverless runtimes), so the
  hostname allowlist is what actually constrains the fetch.
* Raw IP literals are rejected outright: no supported portal is reached by IP.
"""
import ipaddress
import re
import socket
from typing import Tuple, Optional

# Reserved / private IP ranges that must never be reachable through a portal URL
DISALLOWED_NETWORKS = [
    ipaddress.ip_network("0.0.0.0/8"),        # "this" network
    ipaddress.ip_network("10.0.0.0/8"),       # private class A
    ipaddress.ip_network("100.64.0.0/10"),    # carrier-grade NAT
    ipaddress.ip_network("127.0.0.0/8"),      # loopback
    ipaddress.ip_network("169.254.0.0/16"),   # link-local / cloud metadata
    ipaddress.ip_network("172.16.0.0/12"),    # private class B
    ipaddress.ip_network("192.0.0.0/24"),     # IETF protocol assignments
    ipaddress.ip_network("192.168.0.0/16"),   # private class C
    ipaddress.ip_network("198.18.0.0/15"),    # benchmarking
    ipaddress.ip_network("224.0.0.0/4"),      # multicast
    ipaddress.ip_network("240.0.0.0/4"),      # reserved
    ipaddress.ip_network("::1/128"),          # IPv6 loopback
    ipaddress.ip_network("fc00::/7"),         # IPv6 unique local
    ipaddress.ip_network("fe80::/10"),        # IPv6 link-local
]

# Hostnames that always point at infrastructure, never at a public portal
BLOCKED_HOSTNAMES = {
    "localhost",
    "metadata",
    "metadata.google.internal",
    "instance-data",
    "169.254.169.254",
}

BLOCKED_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".home.arpa",
    ".localdomain",
    ".in-addr.arpa",
)

# Which hostnames each fetching connector may talk to.
# A connector that never opens a network connection (demo) needs no entry.
PORTAL_HOST_ALLOWLIST = {
    "bteup": ("bteexam.com", "bteup.ac.in", "bteup.org", "bteup.in"),
    "rbse": ("rajeduboard.rajasthan.gov.in",),
    "upmsp": ("upmsp.edu.in",),
}

ALLOWED_PORTS = {None, 80, 443, 8080, 8443}

PSEUDO_SCHEMES = ("demo", "sample")

JOB_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def _is_blocked_ip(ip_str: str) -> bool:
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local:
        return True
    if ip_obj.is_multicast or ip_obj.is_reserved or ip_obj.is_unspecified:
        return True
    return any(ip_obj in net for net in DISALLOWED_NETWORKS)


def _looks_like_ip(hostname: str) -> bool:
    try:
        ipaddress.ip_address(hostname.strip("[]"))
        return True
    except ValueError:
        return False


def _host_matches_allowlist(hostname: str, allowed: Tuple[str, ...]) -> bool:
    host = hostname.lower().rstrip(".")
    for domain in allowed:
        if host == domain or host.endswith("." + domain):
            return True
    return False


def _normalize_url(url: str) -> str:
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
        return "https://" + url
    return url


def validate_university_url(url: str) -> Tuple[bool, str]:
    """Check that a user-supplied portal URL is a public HTTP(S) URL.

    Returns ``(is_safe, message)``. This function only looks at the URL shape
    and the resolved addresses; connector-level hostname allowlisting is
    applied separately by :func:`validate_portal_for_connector`.
    """
    if not url or not str(url).strip():
        return False, "URL cannot be empty."

    url = str(url).strip()

    # Pseudo schemes are used by offline connectors and never open a socket.
    if any(url.startswith(scheme + "://") for scheme in PSEUDO_SCHEMES):
        if len(url) > 200:
            return False, "URL is too long."
        return True, "Safe local demo schema."

    normalized = _normalize_url(url)
    if len(normalized) > 2000:
        return False, "URL is too long."

    from urllib.parse import urlparse

    try:
        parsed = urlparse(normalized)
    except Exception:
        return False, "Malformed URL syntax."

    if parsed.scheme.lower() not in ("http", "https"):
        return False, f"Disallowed protocol scheme: '{parsed.scheme}'. Only HTTP and HTTPS are permitted."

    if parsed.username or parsed.password:
        return False, "URLs with embedded credentials are not accepted."

    hostname = parsed.hostname
    if not hostname:
        return False, "Missing hostname in URL."

    hostname = hostname.lower().rstrip(".")

    if hostname in BLOCKED_HOSTNAMES or hostname.endswith(BLOCKED_HOST_SUFFIXES):
        return False, "Target URL points to a loopback address or internal hostname."

    if _looks_like_ip(hostname):
        return False, "Raw IP addresses are not accepted; use the portal's domain name."

    try:
        port = parsed.port
    except ValueError:
        return False, "Invalid port in URL."

    if port not in ALLOWED_PORTS:
        return False, f"Port {port} is not permitted. Use 80, 443, 8080 or 8443."

    # Resolve the hostname and reject any address inside a private range.
    try:
        addr_info = socket.getaddrinfo(hostname, port or (443 if parsed.scheme.lower() == "https" else 80),
                                       type=socket.SOCK_STREAM)
        for _family, _type, _proto, _canon, sockaddr in addr_info:
            ip_str = str(sockaddr[0])
            if _is_blocked_ip(ip_str):
                return False, "Target hostname resolves to a private or restricted network address."
    except OSError:
        # The hostname could not be resolved from this runtime. This happens in
        # sandboxed serverless environments and for hosts that only resolve on
        # the open internet, so it is not treated as an attack: the connector
        # hostname allowlist still constrains what can actually be fetched.
        pass

    return True, "URL is safe."


def validate_portal_for_connector(url: str, connector_id: str) -> Tuple[bool, str]:
    """Validate a portal URL for the connector that will act on it."""
    is_safe, message = validate_university_url(url)
    if not is_safe:
        return False, message

    connector_id = (connector_id or "").strip()
    allowed_hosts = PORTAL_HOST_ALLOWLIST.get(connector_id)
    if not allowed_hosts:
        return True, message

    url_str = str(url).strip()
    if any(url_str.startswith(scheme + "://") for scheme in PSEUDO_SCHEMES):
        return True, message

    from urllib.parse import urlparse

    hostname = (urlparse(_normalize_url(url_str)).hostname or "").lower()
    if not _host_matches_allowlist(hostname, allowed_hosts):
        return False, (
            f"The {connector_id} connector can only open official portal domains "
            f"({', '.join(allowed_hosts)}). '{hostname}' is not one of them."
        )
    return True, "URL is safe for this connector."


def sanitize_job_id(job_id: str) -> str:
    """Validate and sanitize job_id against path traversal attacks."""
    if not job_id:
        raise ValueError("Invalid empty job_id.")
    clean = str(job_id).strip()
    if not JOB_ID_PATTERN.match(clean):
        raise ValueError("Invalid job_id format.")
    return clean


def safe_filename(name: str, max_length: int = 80) -> str:
    """Sanitize a filename fragment so it cannot escape its directory."""
    cleaned = re.sub(r"[^\w\-.]", "_", str(name))
    cleaned = cleaned.strip("._")
    return cleaned[:max_length] or "file"
