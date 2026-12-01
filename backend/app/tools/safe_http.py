"""Fetching web pages on behalf of a user without letting them reach OUR network (SSRF protection).

A user can paste any URL, and a search result can point anywhere, so every request is checked three times:
  1. the URL itself: http/https only, no user:password@, only a few ports, no IP literal that is private
  2. every DNS answer (SafeResolver): if a name resolves to a private, loopback, link-local (cloud metadata 169.254.x.x),
     multicast or otherwise non-public address, the connection is refused. aiohttp connects to the address WE validated,
     so DNS rebinding between "check" and "connect" cannot happen
  3. every redirect hop is followed by us (not by the HTTP library), and each hop goes through 1 and 2 again

The body is read in chunks and cut at WEB_MAX_BYTES, so a huge or "zip bomb" response cannot exhaust memory.
"""
import asyncio, ipaddress, re, socket
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit, urldefrag
import aiohttp
from aiohttp.abc import AbstractResolver
from app.tools import settings as S

MAX_REDIRECTS = 4
ACCEPT = "text/html,application/xhtml+xml,text/plain;q=0.9,application/pdf;q=0.8,*/*;q=0.1"
TEXT_TYPES = ("text/html", "application/xhtml+xml", "text/plain", "text/markdown", "application/pdf")
NUMERIC_HOST = re.compile(r"(0x[0-9a-f]+|[0-9]+)(\.(0x[0-9a-f]+|[0-9]+))*")  # 127.1, 2130706433, 0x7f.1 ... (legal IPv4 spellings)
BLOCKED_SUFFIXES = (".local", ".localhost", ".internal", ".localdomain", ".lan", ".home.arpa")


class FetchError(Exception):
    """A readable reason the page could not be fetched (safe to show to the user). `status` is the HTTP status, if there was one."""
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def ip_is_public(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr.split("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:  # ::ffff:127.0.0.1 is really 127.0.0.1
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def check_url(url: str) -> str:
    """Returns the normalised URL (fragment removed) or raises FetchError."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        raise FetchError("That doesn't look like a valid web address.")
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise FetchError("Only http:// and https:// addresses can be read.")
    if parts.username or parts.password:
        raise FetchError("Addresses with a username or password are not allowed.")
    if len(url) > 2000:
        raise FetchError("That web address is too long.")
    if not S.WEB_ALLOW_PRIVATE_NETWORKS:
        host = parts.hostname.lower().rstrip(".")
        if host == "localhost" or host.endswith(BLOCKED_SUFFIXES):
            raise FetchError("Local and private addresses can't be read.")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            if NUMERIC_HOST.fullmatch(host):  # an IPv4 written in an unusual way: never a real website
                raise FetchError("Local and private addresses can't be read.")
            # otherwise a name: the resolver checks what it points to
        else:
            if not ip_is_public(host):  # an IP literal skips DNS, so it is checked here
                raise FetchError("Local and private addresses can't be read.")
        if (port or (443 if parts.scheme == "https" else 80)) not in S.WEB_ALLOWED_PORTS:
            raise FetchError("That port is not allowed.")
    return urldefrag(parts.geturl())[0]


class SafeResolver(AbstractResolver):
    async def resolve(self, host, port=0, family=socket.AF_INET):
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(host, port, family=family, type=socket.SOCK_STREAM)
        out = []
        for fam, _type, proto, _canon, sockaddr in infos:
            addr = sockaddr[0]
            if S.WEB_ALLOW_PRIVATE_NETWORKS or ip_is_public(addr):
                out.append({"hostname": host, "host": addr, "port": port, "family": fam, "proto": proto, "flags": socket.AI_NUMERICHOST})
        if not out:
            raise OSError(f"{host} resolves only to non-public addresses")
        return out

    async def close(self):
        pass


@dataclass
class Page:
    url: str            # the address that was asked for
    final_url: str      # after redirects
    status: int
    content_type: str   # lower-case, without parameters
    body: bytes
    truncated: bool


def new_session(timeout: float | None = None) -> aiohttp.ClientSession:
    """One session can be reused for many requests (the crawler does that)."""
    connector = aiohttp.TCPConnector(resolver=SafeResolver(), use_dns_cache=False, limit=8, limit_per_host=2, ttl_dns_cache=0)
    return aiohttp.ClientSession(connector=connector, trust_env=False, auto_decompress=True,
                                 timeout=aiohttp.ClientTimeout(total=timeout or S.WEB_FETCH_TIMEOUT_S, connect=min(5, timeout or 5)),
                                 headers={"User-Agent": S.WEB_USER_AGENT, "Accept": ACCEPT, "Accept-Language": "en;q=0.9,*;q=0.5"})


async def fetch(session: aiohttp.ClientSession, url: str, max_bytes: int | None = None, allow_any_type: bool = False) -> Page:
    """GET `url`. Raises FetchError with a readable reason. Redirects are followed here, each one re-checked."""
    max_bytes = max_bytes or S.WEB_MAX_BYTES
    current = check_url(url)
    for _hop in range(MAX_REDIRECTS + 1):
        try:
            async with session.get(current, allow_redirects=False) as resp:
                if resp.status in (301, 302, 303, 307, 308) and resp.headers.get("Location"):
                    current = check_url(urljoin(current, resp.headers["Location"]))
                    continue
                ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if resp.status >= 400:
                    raise FetchError(f"The site answered with an error (HTTP {resp.status}).", resp.status)
                if not allow_any_type and ctype and not ctype.startswith(TEXT_TYPES):
                    raise FetchError(f"That address is not a web page ({ctype}).")
                declared = resp.headers.get("Content-Length")
                if declared and declared.isdigit() and int(declared) > max_bytes * 8:
                    raise FetchError("That page is too large to read.")
                chunks, size, truncated = [], 0, False
                async for chunk in resp.content.iter_chunked(32768):
                    size += len(chunk)
                    if size > max_bytes:
                        chunks.append(chunk[: max(0, len(chunk) - (size - max_bytes))])
                        truncated = True
                        break
                    chunks.append(chunk)
                return Page(url, current, resp.status, ctype or "text/html", b"".join(chunks), truncated)
        except FetchError:
            raise
        except asyncio.TimeoutError:
            raise FetchError("The site took too long to answer.")
        except (aiohttp.ClientError, OSError) as e:
            blocked = "non-public" in str(e)
            raise FetchError("Local and private addresses can't be read." if blocked else "The site could not be reached.")
    raise FetchError("Too many redirects.")