"""Outbound transports for administrator-approved ntfy and browser push providers."""
import asyncio
import base64
import hashlib
import ipaddress
import json
import re
import socket
import ssl
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import SplitResult, urlsplit, urlunsplit

import httpx

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from py_vapid import Vapid
from pywebpush import WebPusher


_PUSH_HOSTS = {"fcm.googleapis.com", "updates.push.services.mozilla.com", "web.push.apple.com",
               "wns.notify.windows.com"}
_TAILSCALE = ipaddress.ip_network("100.64.0.0/10")
_PRIVATE = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")]
_TOKEN = re.compile(r"[\x21-\x7e]{1,4096}")
_NAME = re.compile(r"[a-zA-Z0-9_-]{1,64}")


def url(value, schemes=("https",)):
    if len(value) > 2048 or re.search(r"[^\x21-\x7e]|\\", value):
        raise ValueError("無効なURLです")
    u = urlsplit(value)
    if (u.scheme not in schemes or not u.hostname or u.username is not None or u.password is not None
            or u.fragment or u.port == 0 or "%" in u.netloc):
        raise ValueError("無効なURLです")
    return u


def external_origin(value):
    if not value:
        return ""
    u = url(value)
    if (u.path not in ("", "/") or "?" in value or "#" in value or u.netloc.endswith(":")
            or u.hostname == "localhost" or u.hostname.endswith(".localhost")
            or _loopback(u.hostname)):
        raise ValueError("外部閲覧用URLには HTTPS のオリジンを指定してください")
    # Browser Origin serialisation lowercases DNS names and omits default ports.
    host = f"[{u.hostname}]" if ":" in u.hostname else u.hostname
    return "https://" + host + (f":{u.port}" if u.port and u.port != 443 else "")


def _loopback(host):
    try:
        address = ipaddress.ip_address(host)
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        return address.is_loopback or address.is_unspecified
    except ValueError:
        if host == "localhost":
            return True
        try:
            address = ipaddress.ip_address(socket.inet_aton(host))
            return address.is_loopback or address.is_unspecified
        except OSError:
            return False


def push_url(value):
    u = url(value)
    host = u.hostname
    if (u.port not in (None, 443) or not u.path.startswith("/") or len(u.path) < 2
            or not (host in _PUSH_HOSTS or host.endswith(".push.apple.com")
                    or host.endswith(".notify.windows.com"))):
        raise ValueError("対応しているブラウザーの購読先を使用してください")
    return u


def decode_key(value):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("無効な購読鍵です")
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except ValueError:
        raise ValueError("無効な購読鍵です") from None
    if encode_key(raw) != value:
        raise ValueError("無効な購読鍵です")
    return raw


def encode_key(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def validate_subscription(endpoint, public_key, auth):
    push_url(endpoint)
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), decode_key(public_key))
        if len(decode_key(public_key)) != 65 or len(decode_key(auth)) != 16:
            raise ValueError
    except ValueError:
        raise ValueError("無効な購読鍵です") from None


def generate_vapid():
    key = Vapid()
    key.generate_keys()
    return encode_key(key.private_key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                                                    serialization.NoEncryption()))


def public_vapid(private):
    key = Vapid.from_der(private.encode("ascii"))
    return encode_key(key.public_key.public_bytes(serialization.Encoding.X962,
                                                   serialization.PublicFormat.UncompressedPoint))


@dataclass(frozen=True)
class Target:
    url: SplitResult
    token_file: str


def ntfy_targets(raw):
    try:
        definitions = json.loads(raw or "{}")
        if not isinstance(definitions, dict) or len(definitions) > 30:
            raise ValueError
        result = {}
        for name, entry in definitions.items():
            if not _NAME.fullmatch(name) or not _NAME.fullmatch(entry["topic"]):
                raise ValueError
            u = url(entry["url"], ("http", "https"))
            token_file = entry.get("token_file", "")
            if (u.query or not isinstance(token_file, str)
                    or (token_file and not Path(token_file).is_absolute())
                    or (u.scheme == "http" and token_file and not _loopback(u.hostname))):
                raise ValueError
            result[name] = Target(u._replace(path=u.path.rstrip("/") + "/" + entry["topic"]), token_file)
        return result
    except (ValueError, TypeError, AttributeError, KeyError):
        raise ValueError("CODEX_GUI_NTFY_TARGETS の構成が無効です") from None


def target_revision(target):
    """A changed administrator definition needs new opt-in. Never expose this identifier."""
    return hashlib.sha256(repr(target).encode()).hexdigest()


def allowed_ip(address, push, insecure):
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_unspecified or ip.is_multicast or ip.is_link_local or ip.is_reserved:
        return False
    if push:
        return ip.is_global
    private = ip.is_loopback or ip in _TAILSCALE or any(ip in network for network in _PRIVATE)
    return private or (ip.is_global and not insecure)


async def _post(u, address, headers, data):
    host = f"[{address}]" if ":" in address else address
    if u.port:
        host += f":{u.port}"
    pinned = urlunsplit((u.scheme, host, u.path or "/", u.query, ""))
    # Connect to the address just validated above. Preserve the approved Host
    # and TLS identity, and use the transport directly so request URLs aren't
    # written to HTTPX's request log. There is no redirect or proxy handling.
    headers = {**headers, "Host": u.netloc}
    extensions = {"sni_hostname": u.hostname, "timeout": dict(connect=4, read=5, write=5, pool=4)}
    request = httpx.Request("POST", pinned, headers=headers, content=data, extensions=extensions)
    async with httpx.AsyncHTTPTransport(trust_env=False) as transport:
        response = await transport.handle_async_request(request)
        try:
            return response.status_code, response.headers.get("retry-after")
        finally:
            await response.aclose()


class DeliveryError(Exception):
    def __init__(self, code, *, retry=False, expires=False, ambiguous=False, delay=0):
        super().__init__(code)
        self.code, self.retry, self.expires, self.ambiguous, self.delay = code, retry, expires, ambiguous, delay


def retry_after(value, now):
    if not value:
        return 0
    try:
        try:
            seconds = int(value)
        except ValueError:
            d = parsedate_to_datetime(value)
            seconds = d.replace(tzinfo=d.tzinfo or timezone.utc).timestamp() - now
        return max(0, min(2**31 - 1, int(seconds)))
    except (ValueError, OverflowError, TypeError):
        return 0


class Outbound:
    def __init__(self, post=_post, resolve=None):
        self.post = post
        self.resolve = resolve

    async def send(self, channel, destination, payload, private, subject, now):
        push = channel == "push"
        try:
            if push:
                u = push_url(destination["endpoint"])
                data = WebPusher({"endpoint": u.geturl(), "keys": {"p256dh": destination["public_key"],
                                 "auth": destination["auth"]}}).encode(json.dumps(payload, ensure_ascii=False).encode())["body"]
                headers = {"Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream",
                           "TTL": "3600", "Urgency": "high" if payload["urgent"] else "normal"}
                headers.update(Vapid.from_der(private.encode("ascii")).sign(
                    {"aud": f"{u.scheme}://{u.hostname}", "sub": subject, "exp": now + 3600}))
            else:
                u = destination.url
                headers = {"Content-Type": "text/plain; charset=utf-8", "Title": "Codex GUI",
                           "Priority": "high" if payload["urgent"] else "default"}
                if payload.get("url"):
                    headers["Click"] = payload["url"]
                data = payload["body"].encode()
                if destination.token_file:
                    with open(destination.token_file, encoding="ascii") as f:
                        token = f.read(4097).strip()
                    if not _TOKEN.fullmatch(token):
                        raise ValueError
                    headers["Authorization"] = "Bearer " + token
        except (ValueError, OSError, UnicodeError):
            raise DeliveryError("configuration") from None

        resolver = self.resolve or asyncio.get_running_loop().getaddrinfo
        try:
            resolved = await asyncio.wait_for(resolver(u.hostname, u.port or (443 if u.scheme == "https" else 80),
                                                       type=socket.SOCK_STREAM), 4)
        except (OSError, asyncio.TimeoutError):
            raise DeliveryError("dns", retry=True) from None
        addresses = list(dict.fromkeys(row[4][0] for row in resolved))
        if not addresses or not all(allowed_ip(a, push, u.scheme == "http") for a in addresses):
            raise DeliveryError("destination_rejected")
        if not push and u.scheme == "http" and destination.token_file and not all(_loopback(a) for a in addresses):
            raise DeliveryError("destination_rejected")
        try:
            status, delay = await asyncio.wait_for(self.post(
                u, addresses[(now // 10) % len(addresses)], headers, data), timeout=8)
        except httpx.ConnectError as error:
            cause = error
            while cause.__cause__ is not None:
                cause = cause.__cause__
            if isinstance(cause, ssl.SSLCertVerificationError):
                raise DeliveryError("tls_certificate") from None
            raise DeliveryError("connect_failed", retry=True) from None
        except httpx.ConnectTimeout:
            raise DeliveryError("connect_timeout", retry=True) from None
        except (OSError, httpx.TransportError, asyncio.TimeoutError):
            # A reply may have been lost after the publishing server accepted the request.
            raise DeliveryError("response_unknown", retry=True, ambiguous=True) from None
        if 200 <= status < 300:
            return
        if status in (404, 410) and push:
            raise DeliveryError("subscription_expired", expires=True)
        if status in (401, 403):
            raise DeliveryError("authentication")
        if status in (408, 425, 429) or 500 <= status < 600:
            raise DeliveryError(f"http_{status}", retry=True, delay=retry_after(delay, now))
        raise DeliveryError(f"http_{status}")
