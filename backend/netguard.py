"""Where connections may point, so they cannot be used to probe the app's own network.

- Cloud metadata and other link-local, multicast and unspecified addresses are always refused.
- Private, loopback and other internal addresses are refused unless an admin marks the
  connection as internal (for example a MinIO or Ozone endpoint inside the cluster), or the
  host is listed in IMPORTFLOW_CONNECTION_HOSTS.
- Connections that are not internal must use a usual port (IMPORTFLOW_CONNECTION_PORTS) and TLS.

The check runs when a connection is saved, tested and used.
"""

import ipaddress
import socket
from urllib.parse import urlsplit

from backend.errors import BadRequest
from backend.settings import env

DEFAULT_PORTS = "443,8443,9000,9020,9021,9878,10000,10001,21050,28000"


def _listed(host: str) -> bool:
    host = host.lower().rstrip(".")
    for entry in env("CONNECTION_HOSTS").split(","):
        entry = entry.strip().lower().removeprefix("*").strip(".")
        if entry and (host == entry or host.endswith("." + entry)):
            return True
    return False


def _addresses(host: str, port: int) -> list[ipaddress._BaseAddress]:
    try:
        found = {item[4][0] for item in socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)}
    except (OSError, UnicodeError):
        raise BadRequest(f"The host {host} could not be found.") from None
    out = []
    for text in found:
        ip = ipaddress.ip_address(text.split("%", 1)[0])
        out.append(ip.ipv4_mapped if ip.version == 6 and ip.ipv4_mapped else ip)
    if not out:
        raise BadRequest(f"The host {host} could not be found.")
    return out


def check_host(host: str, port: int, internal: bool) -> None:
    host = str(host or "").strip()
    if not host or "/" in host or "@" in host or " " in host:
        raise BadRequest("Enter a host name such as coordinator.example.cloudera.site, without a scheme or path.")
    if not 1 <= int(port) <= 65535:
        raise BadRequest("The port must be between 1 and 65535.")
    listed = _listed(host)
    if not internal and not listed:
        ports = {p.strip() for p in (env("CONNECTION_PORTS") or DEFAULT_PORTS).split(",") if p.strip()}
        if str(port) not in ports:
            raise BadRequest(f"Port {port} is not a usual port for a data service ({', '.join(sorted(ports, key=int))}). Mark the connection internal if it is.")
    for ip in _addresses(host, port):
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            raise BadRequest(f"{host} resolves to {ip}, a link-local or metadata address, which is never allowed.")
        if not ip.is_global and not (internal or listed):
            raise BadRequest(
                f"{host} resolves to the internal address {ip}. If this is an object store or warehouse inside your network, "
                "mark the connection as internal (admins only), or list the host in IMPORTFLOW_CONNECTION_HOSTS."
            )


def check_url(url: str, internal: bool, schemes: tuple[str, ...] = ("https",)) -> str:
    """A validated endpoint URL. Plain http is accepted only for internal connections."""
    text = str(url or "").strip().rstrip("/")
    parts = urlsplit(text)
    allowed = schemes + (("http",) if internal and "https" in schemes else ())
    if parts.scheme not in allowed:
        raise BadRequest(f"The endpoint must start with {' or '.join(s + '://' for s in allowed)}.")
    if not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise BadRequest("The endpoint must be scheme://host[:port] with no user name, query or fragment.")
    default = {"https": 443, "http": 80, "thrift": 9083}.get(parts.scheme, 443)
    check_host(parts.hostname, parts.port or default, internal)
    return text
