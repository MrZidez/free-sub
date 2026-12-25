#!/usr/bin/env python3
"""
VPN Parser & Country Grouper for Happ / INCY (Xray-core)  —  v6
Supports: VLESS, VMess, Trojan, Hysteria2 (hysteria2:// / hy2://)
Outputs:
  OUTPUT_FILE     — Xray JSON array (one profile per country group, leastPing balancer)
  URI_OUTPUT_FILE — plain URI list with Happ '#profile-title' / '#announce' meta lines
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import html
import ipaddress
import json
import logging
import os
import re
import socket
import sys
import threading
import time
import traceback
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:
    import requests
    from dotenv import load_dotenv
except ImportError as e:
    print(f"Missing dependency: {e}. Install: pip install requests python-dotenv")
    sys.exit(1)

logger = logging.getLogger("vpn-parser")


# ============================================================
#  CONFIG
# ============================================================
def _env(key: str, default: Any) -> Any:
    raw = os.getenv(key)
    if raw is None or raw.strip() == "":
        return default
    raw = raw.strip()
    if isinstance(default, bool):
        return raw.lower() in ("true", "1", "yes", "on")
    if isinstance(default, (int, float)):
        try:
            return type(default)(float(raw)) if isinstance(default, int) else float(raw)
        except ValueError:
            logger.warning("Bad value for %s=%r, using default %r", key, raw, default)
            return default
    return raw


@dataclass(frozen=True)
class Config:
    user_agent: str
    source_file: str
    output_file: str
    pinned_keys_file: str
    pinned_remark: str
    remark_suffix: str
    max_keys_per_group: int
    max_groups_per_country: int
    timeout: float
    max_workers: int
    max_response_bytes: int
    cache_enabled: bool
    cache_ttl: int
    cache_dir: str
    retry_count: int
    retry_delay: float
    tcp_check: bool
    tcp_timeout: float
    tcp_workers: int
    dedup: bool
    balancer: bool
    probe_url: str
    min_servers: int
    compress_output: bool
    logging_enabled: bool
    log_level: str
    log_dir: str
    tg_token: str
    tg_chat_id: str
    tg_on_success: bool
    tg_on_error: bool
    uri_output_file: str
    pinned_keys_env: str
    sub_title: str
    sub_update_interval: int
    sub_support_url: str
    sub_web_url: str
    sub_announce: str
    bypass_keywords: Tuple[str, ...]
    bypass_title: str
    bypass_max_groups: int

    @property
    def tg_enabled(self) -> bool:
        return bool(self.tg_token and self.tg_chat_id)


def load_config() -> Config:
    load_dotenv()
    return Config(
        user_agent=_env("USER_AGENT", "happ"),
        source_file=_env("SOURCE_FILE", "source"),
        output_file=_env("OUTPUT_FILE", "FREE-VPN-FROM-KIRILL.json"),
        pinned_keys_file=_env("PINNED_KEYS_FILE", "pinned_keys"),
        pinned_remark=_env("PINNED_REMARK", "Telegram"),
        remark_suffix=_env("REMARK_SUFFIX", " - "), """ | @TourFromKirill """
        max_keys_per_group=max(1, _env("MAX_KEYS_PER_GROUP", 8)),
        max_groups_per_country=max(1, _env("MAX_GROUPS_PER_COUNTRY", 5)),
        timeout=_env("TIMEOUT", 15.0),
        max_workers=max(1, _env("MAX_WORKERS", 100)),
        max_response_bytes=_env("MAX_RESPONSE_MB", 20) * 1024 * 1024,
        cache_enabled=_env("CACHE_ENABLED", False),
        cache_ttl=_env("CACHE_TTL", 3600),
        cache_dir=_env("CACHE_DIR", "cache"),
        retry_count=max(1, _env("RETRY_COUNT", 3)) if _env("RETRY_ENABLED", True) else 1,
        retry_delay=_env("RETRY_DELAY", 2.0),
        tcp_check=_env("ENABLE_TCP_CHECK", False),
        tcp_timeout=_env("TCP_CHECK_TIMEOUT", 3.0),
        tcp_workers=max(1, _env("TCP_CHECK_WORKERS", 64)),
        dedup=_env("ENABLE_DEDUP", True),
        balancer=_env("ENABLE_BALANCER", True),
        probe_url=_env("PROBE_URL", "https://www.gstatic.com/generate_204"),
        min_servers=_env("MIN_SERVERS", 1),
        compress_output=_env("COMPRESS_OUTPUT", False),
        logging_enabled=_env("ENABLE_LOGGING", True),
        log_level=_env("LOG_LEVEL", "INFO"),
        log_dir=_env("LOG_DIR", "logs"),
        tg_token=_env("TG_BOT_TOKEN", ""),
        tg_chat_id=_env("TG_CHAT_ID", ""),
        tg_on_success=_env("TG_NOTIFY_ON_SUCCESS", True),
        tg_on_error=_env("TG_NOTIFY_ON_ERROR", True),
        uri_output_file=_env("URI_OUTPUT_FILE", "sub.txt"),
        pinned_keys_env=_env("PINNED_KEYS", ""),
        sub_title=_env("SUB_TITLE", "FREE VPN | Kirill")[:25],
        sub_update_interval=max(1, _env("SUB_UPDATE_INTERVAL", 3)),
        sub_support_url=_env("SUB_SUPPORT_URL", "https://t.me/TourFromKirill"),
        sub_web_url=_env("SUB_WEB_URL", ""),
        sub_announce=_env("SUB_ANNOUNCE", "")[:200],
        bypass_keywords=tuple(
            k.strip() for k in _env("BYPASS_KEYWORDS", DEFAULT_BYPASS_KEYWORDS).split(",") if k.strip()
        ),
        bypass_title=_env("BYPASS_TITLE", "Обходы"),
        bypass_max_groups=max(1, _env("BYPASS_MAX_GROUPS", 2)),
    )


DEFAULT_BYPASS_KEYWORDS = (
    "обход,бс,обход глушилок,белые списки,белый список,lte,cidr,все операторы,white list,whitelist,wl"
)


def build_bypass_regex(keywords: Iterable[str]) -> Optional[re.Pattern]:
    """Case-insensitive match on word start. Short keywords (бс, lte, wl) must be whole words,
    longer ones also match word forms: 'обход' -> 'Обходы', 'обходной'."""
    parts = []
    for kw in sorted({k.lower() for k in keywords}, key=len, reverse=True):
        esc = re.escape(kw).replace(r"\ ", r"[\s_\-]+")
        parts.append(esc + (r"(?![^\W_])" if len(kw) <= 3 else ""))
    if not parts:
        return None
    return re.compile(r"(?<![^\W_])(?:" + "|".join(parts) + ")", re.IGNORECASE)


def setup_logging(cfg: Config) -> None:
    if not cfg.logging_enabled:
        logging.basicConfig(handlers=[logging.NullHandler()])
        return
    Path(cfg.log_dir).mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s - %(levelname)s - %(message)s",
        handlers=[
            logging.FileHandler(Path(cfg.log_dir) / "vpn-parser.log", encoding="utf-8"),
            logging.StreamHandler(),
        ],
    )


# ============================================================
#  COUNTRIES
# ============================================================
COUNTRY_NAMES: Dict[str, str] = {
    "RU": "Россия", "US": "США", "GB": "Великобритания", "DE": "Германия",
    "FR": "Франция", "NL": "Нидерланды", "CA": "Канада", "AU": "Австралия",
    "JP": "Япония", "CN": "Китай", "SG": "Сингапур", "KR": "Южная Корея",
    "BR": "Бразилия", "IN": "Индия", "IT": "Италия", "ES": "Испания",
    "CH": "Швейцария", "SE": "Швеция", "NO": "Норвегия", "FI": "Финляндия",
    "DK": "Дания", "PL": "Польша", "UA": "Украина", "KZ": "Казахстан",
    "LV": "Латвия", "EE": "Эстония", "LT": "Литва", "BY": "Беларусь",
    "TR": "Турция", "AE": "ОАЭ", "IL": "Израиль", "ZA": "ЮАР",
    "AR": "Аргентина", "MX": "Мексика",
}
NAME_TO_CODE = {name.lower(): code for code, name in COUNTRY_NAMES.items()}

FLAG_RE = re.compile(r"[\U0001F1E6-\U0001F1FF]{2}")
CODE_RE = re.compile(r"(?<![A-Za-z0-9])(" + "|".join(COUNTRY_NAMES) + r")(?![A-Za-z0-9])")
CC_TLDS = {code.lower(): code for code in COUNTRY_NAMES} | {"uk": "GB"}


def code_to_flag(code: str) -> str:
    return "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in code.upper())


def flag_to_code(flag: str) -> str:
    return "".join(chr(ord(c) - 0x1F1E6 + ord("A")) for c in flag)


def detect_country(remark: str, host: str) -> Optional[str]:
    """Returns ISO code. Priority: flag emoji -> country name -> 2-letter code -> ccTLD."""
    for flag in FLAG_RE.findall(remark):
        code = flag_to_code(flag)
        if code in COUNTRY_NAMES:
            return code
    low = remark.lower()
    for name, code in NAME_TO_CODE.items():
        if name in low:
            return code
    m = CODE_RE.search(remark)
    if m:
        return m.group(1)
    tld = host.rsplit(".", 1)[-1].lower() if "." in host else ""
    return CC_TLDS.get(tld)


# ============================================================
#  HOST FILTER
# ============================================================
BAD_DOMAINS = {
    "localhost", "example.com", "example.net", "example.org",
    "github.com", "github.io", "githubusercontent.com", "gist.github.com",
    "ngrok.io", "ngrok-free.app", "serveo.net",
    "duckdns.org", "no-ip.org", "no-ip.com", "ddns.net", "dyndns.org",
}
BAD_TLDS = {"tk", "ml", "ga", "cf", "gq", "test", "invalid", "local"}


def is_bad_host(host: str) -> bool:
    if not host:
        return True
    h = host.lower().rstrip(".")
    try:
        ip = ipaddress.ip_address(h)
        return ip.is_private or ip.is_loopback or ip.is_unspecified or ip.is_reserved or ip.is_multicast
    except ValueError:
        pass
    if "." not in h:
        return True
    if h.rsplit(".", 1)[1] in BAD_TLDS:
        return True
    return any(h == d or h.endswith("." + d) for d in BAD_DOMAINS)


# ============================================================
#  PARSING
# ============================================================
@dataclass
class Server:
    raw: str
    proto: str
    host: str
    port: int
    remark: str
    outbound: Dict[str, Any]
    country: Optional[str] = None
    bypass: bool = False
    fingerprint: str = field(default="", repr=False)

    def __post_init__(self) -> None:
        self.fingerprint = hashlib.sha1(
            json.dumps(self.outbound, sort_keys=True).encode(), usedforsecurity=False
        ).hexdigest()

    def renamed_uri(self, name: str) -> str:
        if self.proto == "vmess":
            data = json.loads(_b64decode(self.raw[len("vmess://"):].split("#", 1)[0]).decode("utf-8"))
            data["ps"] = name
            return "vmess://" + base64.b64encode(json.dumps(data, ensure_ascii=False).encode()).decode()
        return self.raw.split("#", 1)[0] + "#" + urllib.parse.quote(name)


def _b64decode(data: str) -> bytes:
    data = data.strip().replace("\n", "").replace("\r", "")
    data += "=" * (-len(data) % 4)
    try:
        return base64.b64decode(data, validate=False)
    except (binascii.Error, ValueError):
        return base64.urlsafe_b64decode(data)


def _port(value: Any) -> Optional[int]:
    try:
        p = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return p if 0 < p < 65536 else None


def _flat_query(query: str) -> Dict[str, str]:
    return {k: v[0] for k, v in urllib.parse.parse_qs(query, keep_blank_values=False).items()}


def _split_netloc(netloc: str) -> Tuple[str, str, str]:
    """Returns (userinfo, host, port_part). Handles IPv6 and hy2 port ranges."""
    userinfo, _, hostport = netloc.rpartition("@")
    if hostport.startswith("["):
        host, _, rest = hostport[1:].partition("]")
        port_part = rest[1:] if rest.startswith(":") else ""
    elif ":" in hostport:
        host, port_part = hostport.rsplit(":", 1)
    else:
        host, port_part = hostport, ""
    return urllib.parse.unquote(userinfo), host.lower(), port_part


def build_stream(p: Dict[str, str], host: str, default_security: str = "none") -> Dict[str, Any]:
    network = (p.get("type") or "tcp").lower()
    network = {"splithttp": "xhttp", "h2": "http", "raw": "tcp"}.get(network, network)
    security = (p.get("security") or default_security).lower()
    if security in ("", "0", "false"):
        security = "none"
    stream: Dict[str, Any] = {"network": network, "security": security}

    path = p.get("path", "/")
    req_host = p.get("host", "")

    if network == "ws":
        ws: Dict[str, Any] = {"path": path}
        if req_host:
            ws["headers"] = {"Host": req_host}
        stream["wsSettings"] = ws
    elif network == "grpc":
        stream["grpcSettings"] = {
            "serviceName": p.get("serviceName", ""),
            "multiMode": p.get("mode", "gun") == "multi",
        }
    elif network == "httpupgrade":
        stream["httpupgradeSettings"] = {"path": path, "host": req_host}
    elif network == "xhttp":
        stream["xhttpSettings"] = {"path": path, "host": req_host, "mode": p.get("mode", "auto")}
    elif network == "http":
        stream["httpSettings"] = {"path": path, "host": [req_host] if req_host else []}
    elif network == "tcp" and p.get("headerType") == "http":
        stream["tcpSettings"] = {"header": {
            "type": "http",
            "request": {"path": [path], "headers": {"Host": [req_host]} if req_host else {}},
        }}

    sni = p.get("sni") or p.get("peer") or req_host or host
    fp = p.get("fp", "chrome")
    if security == "tls":
        tls: Dict[str, Any] = {
            "serverName": sni,
            "fingerprint": fp,
            "allowInsecure": p.get("allowInsecure", p.get("insecure", "0")) in ("1", "true"),
        }
        if p.get("alpn"):
            tls["alpn"] = [a for a in p["alpn"].split(",") if a]
        stream["tlsSettings"] = tls
    elif security == "reality":
        reality: Dict[str, Any] = {"serverName": sni, "fingerprint": fp, "publicKey": p.get("pbk", "")}
        if p.get("sid"):
            reality["shortId"] = p["sid"]
        if p.get("spx"):
            reality["spiderX"] = p["spx"]
        stream["realitySettings"] = reality
    return stream


def parse_vless(raw: str) -> Optional[Server]:
    u = urllib.parse.urlsplit(raw)
    uid, host, port_part = _split_netloc(u.netloc)
    port = _port(port_part or 443)
    if not uid or not host or not port:
        return None
    p = _flat_query(u.query)
    if (p.get("security") == "reality") and not p.get("pbk"):
        return None
    user: Dict[str, Any] = {"id": uid, "encryption": p.get("encryption", "none"), "level": 0}
    if p.get("flow"):
        user["flow"] = p["flow"]
    outbound = {
        "protocol": "vless",
        "settings": {"vnext": [{"address": host, "port": port, "users": [user]}]},
        "streamSettings": build_stream(p, host),
    }
    return Server(raw, "vless", host, port, urllib.parse.unquote(u.fragment), outbound)


def parse_trojan(raw: str) -> Optional[Server]:
    u = urllib.parse.urlsplit(raw)
    password, host, port_part = _split_netloc(u.netloc)
    port = _port(port_part or 443)
    if not password or not host or not port:
        return None
    p = _flat_query(u.query)
    outbound = {
        "protocol": "trojan",
        "settings": {"servers": [{"address": host, "port": port, "password": password}]},
        "streamSettings": build_stream(p, host, default_security="tls"),
    }
    return Server(raw, "trojan", host, port, urllib.parse.unquote(u.fragment), outbound)


def parse_vmess(raw: str) -> Optional[Server]:
    payload = raw[len("vmess://"):].split("#", 1)[0]
    try:
        data = json.loads(_b64decode(payload).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, binascii.Error):
        return None
    if not isinstance(data, dict):
        return None
    host = str(data.get("add", "")).strip().lower()
    port = _port(data.get("port", 443))
    uid = str(data.get("id", "")).strip()
    if not host or not port or not uid:
        return None
    net = str(data.get("net") or "tcp")
    p = {
        "type": net,
        "security": str(data.get("tls") or "none"),
        "sni": str(data.get("sni") or ""),
        "fp": str(data.get("fp") or "chrome"),
        "alpn": str(data.get("alpn") or ""),
        "host": str(data.get("host") or ""),
        "path": str(data.get("path") or "/"),
        "headerType": str(data.get("type") or "none"),
        "serviceName": str(data.get("path") or "") if net == "grpc" else "",
        "pbk": str(data.get("pbk") or ""),
        "sid": str(data.get("sid") or ""),
    }
    p = {k: v for k, v in p.items() if v}
    try:
        alter_id = int(data.get("aid", 0) or 0)
    except (TypeError, ValueError):
        alter_id = 0
    outbound = {
        "protocol": "vmess",
        "settings": {"vnext": [{"address": host, "port": port, "users": [{
            "id": uid, "security": str(data.get("scy") or "auto"), "alterId": alter_id,
        }]}]},
        "streamSettings": build_stream(p, host),
    }
    return Server(raw, "vmess", host, port, str(data.get("ps", "")), outbound)


def parse_hysteria2(raw: str) -> Optional[Server]:
    # urlsplit().port raises on "443,20000-30000", so the netloc is parsed by hand.
    u = urllib.parse.urlsplit(raw)
    auth, host, port_part = _split_netloc(u.netloc)
    port_range = port_part if ("," in port_part or "-" in port_part) else ""
    port = _port(re.split(r"[,-]", port_part)[0] if port_part else 443)
    if not host or not port:
        return None
    p = _flat_query(u.query)
    server: Dict[str, Any] = {"address": host, "port": port, "password": auth}
    if port_range:
        server["ports"] = port_range
    if p.get("obfs"):
        server["obfs"] = p["obfs"]
        if p.get("obfs-password"):
            server["obfsPassword"] = p["obfs-password"]
    if p.get("upmbps"):
        server["up"] = p["upmbps"]
    if p.get("downmbps"):
        server["down"] = p["downmbps"]
    outbound = {
        "protocol": "hysteria2",
        "settings": {"servers": [server]},
        "streamSettings": {
            "network": "hysteria2",
            "security": "tls",
            "tlsSettings": {
                "serverName": p.get("sni", host),
                "allowInsecure": p.get("insecure", "0") in ("1", "true"),
            },
        },
    }
    return Server(raw, "hysteria2", host, port, urllib.parse.unquote(u.fragment), outbound)


PARSERS = {
    "vless": parse_vless,
    "trojan": parse_trojan,
    "vmess": parse_vmess,
    "hysteria2": parse_hysteria2,
    "hy2": parse_hysteria2,
}


def parse_key(raw: str, bypass_re: Optional[re.Pattern] = None) -> Optional[Server]:
    raw = raw.strip()
    scheme, sep, _ = raw.partition("://")
    parser = PARSERS.get(scheme.lower()) if sep else None
    if not parser or len(raw) < 20:
        return None
    try:
        srv = parser(raw)
    except Exception as e:  # malformed input must never kill the run
        logger.debug("Parse error %s: %s", scheme, e)
        return None
    if not srv or is_bad_host(srv.host):
        return None
    srv.country = detect_country(srv.remark, srv.host)
    srv.bypass = bool(bypass_re and bypass_re.search(srv.remark))
    return srv


# ============================================================
#  FETCH
# ============================================================
_thread_local = threading.local()


def _session(cfg: Config) -> requests.Session:
    s = getattr(_thread_local, "session", None)
    if s is None:
        s = requests.Session()
        if cfg.user_agent:
            s.headers["User-Agent"] = cfg.user_agent
        _thread_local.session = s
    return s


def _cache_path(cfg: Config, url: str) -> Path:
    return Path(cfg.cache_dir) / f"{hashlib.sha1(url.encode(), usedforsecurity=False).hexdigest()}.json"


def _read_cache(cfg: Config, url: str) -> Optional[List[str]]:
    if not cfg.cache_enabled:
        return None
    p = _cache_path(cfg, url)
    try:
        if time.time() - p.stat().st_mtime > cfg.cache_ttl:
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else None
    except (OSError, ValueError):
        return None


def _write_cache(cfg: Config, url: str, lines: List[str]) -> None:
    if not cfg.cache_enabled:
        return
    try:
        Path(cfg.cache_dir).mkdir(parents=True, exist_ok=True)
        atomic_write(_cache_path(cfg, url), json.dumps(lines, ensure_ascii=False))
    except OSError as e:
        logger.warning("Cache save failed: %s", e)


def _download(cfg: Config, url: str) -> Optional[bytes]:
    for attempt in range(cfg.retry_count):
        retryable = True
        try:
            with _session(cfg).get(url, timeout=cfg.timeout, stream=True) as r:
                if r.status_code == 200:
                    chunks, size = [], 0
                    for chunk in r.iter_content(64 * 1024):
                        size += len(chunk)
                        if size > cfg.max_response_bytes:
                            logger.warning("Response too large, truncated: %s", url[:60])
                            break
                        chunks.append(chunk)
                    return b"".join(chunks)
                retryable = r.status_code == 429 or r.status_code >= 500
                reason = f"HTTP {r.status_code}"
        except requests.RequestException as e:
            reason = type(e).__name__
        if not retryable or attempt == cfg.retry_count - 1:
            logger.error("Failed %s: %s", url[:60], reason)
            return None
        wait = cfg.retry_delay * (2 ** attempt)
        logger.warning("Retry %d/%d %s (%s), wait %.1fs", attempt + 1, cfg.retry_count, url[:60], reason, wait)
        time.sleep(wait)
    return None


def extract_lines(body: bytes) -> List[str]:
    # Decode as UTF-8 explicitly: requests falls back to ISO-8859-1 for text/plain,
    # which corrupts flag emoji in remarks.
    text = body.decode("utf-8", errors="replace").lstrip("\ufeff")
    if "://" not in text:
        try:
            decoded = _b64decode(text).decode("utf-8", errors="replace")
            if "://" in decoded:
                text = decoded
        except (binascii.Error, ValueError):
            pass
    return [ln.strip() for ln in text.splitlines() if "://" in ln and not ln.lstrip().startswith("#")]


def fetch_source(cfg: Config, url: str) -> List[str]:
    cached = _read_cache(cfg, url)
    if cached is not None:
        return cached
    body = _download(cfg, url)
    if body is None:
        raise RuntimeError("download failed")
    lines = extract_lines(body)
    _write_cache(cfg, url, lines)
    return lines


def load_sources(path: str, required: bool = True) -> List[str]:
    p = Path(path)
    if not p.exists():
        if required:
            logger.error("Source file %s not found", path)
        return []
    seen: Dict[str, None] = {}
    for ln in p.read_text(encoding="utf-8").splitlines():
        ln = ln.strip()
        if ln and not ln.startswith("#"):
            seen.setdefault(ln, None)
    return list(seen)


# ============================================================
#  LIVENESS
# ============================================================
def tcp_alive(host: str, port: int, timeout: float) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def filter_alive(cfg: Config, servers: List[Server]) -> List[Server]:
    # Hysteria2 runs over UDP/QUIC: a TCP probe would always fail, so it is skipped.
    to_check = [s for s in servers if s.proto != "hysteria2"]
    endpoints = {(s.host, s.port) for s in to_check}
    logger.info("TCP-check: %d endpoints (hysteria2 skipped)", len(endpoints))
    with ThreadPoolExecutor(max_workers=cfg.tcp_workers) as ex:
        results = dict(zip(endpoints, ex.map(lambda hp: tcp_alive(*hp, cfg.tcp_timeout), endpoints)))
    alive = [s for s in servers if s.proto == "hysteria2" or results.get((s.host, s.port))]
    logger.info("TCP-check: %d/%d alive", len(alive), len(servers))
    return alive


# ============================================================
#  OUTPUT
# ============================================================
BASE_DNS = {"servers": ["1.1.1.1", "1.0.0.1"], "queryStrategy": "UseIP"}
BASE_INBOUNDS = [
    {
        "tag": "socks", "port": 10808, "listen": "127.0.0.1", "protocol": "socks",
        "settings": {"udp": True, "auth": "noauth"},
        "sniffing": {"enabled": True, "routeOnly": False, "destOverride": ["http", "tls", "quic"]},
    },
    {
        "tag": "http", "port": 10809, "listen": "127.0.0.1", "protocol": "http",
        "settings": {"allowTransparent": False},
        "sniffing": {"enabled": True, "routeOnly": False, "destOverride": ["http", "tls", "quic"]},
    },
]
EXTRA_OUTBOUNDS = [{"tag": "direct", "protocol": "freedom"}, {"tag": "block", "protocol": "blackhole"}]


def build_profile(cfg: Config, remark: str, servers: List[Server]) -> Dict[str, Any]:
    outbounds = []
    for i, s in enumerate(servers, 1):
        ob = json.loads(json.dumps(s.outbound))
        ob["tag"] = f"proxy-{i}"
        outbounds.append(ob)

    rules: List[Dict[str, Any]] = [
        {"type": "field", "protocol": ["bittorrent"], "outboundTag": "direct"},
        {"type": "field", "ip": ["geoip:private"], "outboundTag": "direct"},
    ]
    profile: Dict[str, Any] = {
        "remarks": remark,
        "dns": BASE_DNS,
        "inbounds": BASE_INBOUNDS,
        "outbounds": outbounds + EXTRA_OUTBOUNDS,
        "routing": {"domainMatcher": "hybrid", "domainStrategy": "IPIfNonMatch", "rules": rules},
    }

    # Without a balancer Xray only ever uses the first outbound; the rest of the group is dead weight.
    if cfg.balancer and len(servers) > 1:
        rules.append({"type": "field", "network": "tcp,udp", "balancerTag": "auto"})
        profile["routing"]["balancers"] = [{
            "tag": "auto",
            "selector": ["proxy-"],
            "strategy": {"type": "leastPing"},
            "fallbackTag": "proxy-1",
        }]
        profile["observatory"] = {
            "subjectSelector": ["proxy-"],
            "probeURL": cfg.probe_url,
            "probeInterval": "1m",
            "enableConcurrency": True,
        }
    return profile


def chunk(items: List[Server], size: int, limit: int) -> Iterable[List[Server]]:
    for i in range(0, min(len(items), size * limit), size):
        yield items[i:i + size]


def atomic_write(path: Path, content: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


# ============================================================
#  TELEGRAM
# ============================================================
def send_telegram(cfg: Config, message: str, is_error: bool = False) -> None:
    if not cfg.tg_enabled or (is_error and not cfg.tg_on_error) or (not is_error and not cfg.tg_on_success):
        return
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{cfg.tg_token}/sendMessage",
            json={"chat_id": cfg.tg_chat_id, "text": message[:4000],
                  "parse_mode": "HTML", "disable_web_page_preview": True},
            timeout=10,
        )
        if r.ok:
            logger.info("Telegram notification sent")
        else:
            logger.error("Telegram error: HTTP %s", r.status_code)
    except requests.RequestException as e:
        # The exception text contains the request URL, which embeds the bot token.
        logger.error("Telegram send failed: %s", str(e).replace(cfg.tg_token, "***"))


# ============================================================
#  MAIN
# ============================================================
def run(cfg: Config) -> Tuple[int, str]:
    start = time.time()
    urls = load_sources(cfg.source_file)
    if not urls:
        return 1, "No sources"
    logger.info("Sources: %d | keys/group: %d | groups/country: %d",
                len(urls), cfg.max_keys_per_group, cfg.max_groups_per_country)

    raw_keys: Dict[str, None] = {}
    errors = 0
    with ThreadPoolExecutor(max_workers=cfg.max_workers) as ex:
        futures = [(u, ex.submit(fetch_source, cfg, u)) for u in urls]
        for i, (url, fut) in enumerate(futures, 1):
            try:
                lines = fut.result()
                for ln in lines:
                    raw_keys.setdefault(ln, None)
                logger.info("  [%d/%d] OK %s -> %d lines", i, len(urls), url[:60], len(lines))
            except Exception as e:
                errors += 1
                logger.error("  [%d/%d] FAIL %s: %s", i, len(urls), url[:60], e)

    bypass_re = build_bypass_regex(cfg.bypass_keywords)
    parsed = [s for s in (parse_key(k, bypass_re) for k in raw_keys) if s]
    # Bypass keys often have no flag in the name, so they don't need a country.
    servers = [s for s in parsed if s.country or s.bypass]
    logger.info("Raw: %d | parsed: %d | bypass: %d | dropped (no country): %d",
                len(raw_keys), len(parsed), sum(s.bypass for s in parsed), len(parsed) - len(servers))

    if cfg.dedup:
        unique: Dict[str, Server] = {}
        for s in servers:
            prev = unique.get(s.fingerprint)
            # Same server listed both as bypass and as a country: the bypass copy wins.
            if prev is None or (s.bypass and not prev.bypass):
                unique[s.fingerprint] = s
        logger.info("Dedup: removed %d", len(servers) - len(unique))
        servers = list(unique.values())

    if cfg.tcp_check:
        servers = filter_alive(cfg, servers)

    bypass = [s for s in servers if s.bypass]
    by_country: Dict[str, List[Server]] = {}
    for s in servers:
        if not s.bypass:
            by_country.setdefault(s.country, []).append(s)  # type: ignore[arg-type]

    output: List[Dict[str, Any]] = []
    uri_lines: List[str] = []
    pinned_raw = re.split(r"\s+", cfg.pinned_keys_env.strip()) if cfg.pinned_keys_env.strip() else []
    pinned_raw += load_sources(cfg.pinned_keys_file, required=False)
    pinned = [s for s in map(parse_key_pinned, dict.fromkeys(pinned_raw)) if s]
    if pinned:
        output.append(build_profile(cfg, f"{cfg.pinned_remark}{cfg.remark_suffix}", pinned))
        uri_lines += [s.renamed_uri(f"{cfg.pinned_remark} {i}") for i, s in enumerate(pinned, 1)]

    country_stats: List[Tuple[str, int, int]] = []
    if bypass:
        groups = list(chunk(bypass, cfg.max_keys_per_group, cfg.bypass_max_groups))
        for gi, group in enumerate(groups, 1):
            suffix = f" #{gi}" if len(groups) > 1 else ""
            output.append(build_profile(cfg, f"{cfg.bypass_title}{suffix}{cfg.remark_suffix}", group))
        used = [s for g in groups for s in g]
        uri_lines += [
            s.renamed_uri(f"{code_to_flag(s.country) + ' ' if s.country else ''}{cfg.bypass_title} {i}")
            for i, s in enumerate(used, 1)
        ]
        country_stats.append((cfg.bypass_title, len(bypass), len(groups)))
        logger.info("  %s: %d servers, %d profiles", cfg.bypass_title, len(bypass), len(groups))

    for code in sorted(by_country, key=lambda c: (-len(by_country[c]), c)):
        keys = by_country[code]
        groups = list(chunk(keys, cfg.max_keys_per_group, cfg.max_groups_per_country))
        name = f"{code_to_flag(code)} {COUNTRY_NAMES[code]}"
        for gi, group in enumerate(groups, 1):
            suffix = f" #{gi}" if len(groups) > 1 else ""
            output.append(build_profile(cfg, f"{name}{suffix}{cfg.remark_suffix}", group))
        used = [s for g in groups for s in g]
        uri_lines += [s.renamed_uri(f"{name} {i}") for i, s in enumerate(used, 1)]
        country_stats.append((name, len(keys), len(groups)))
        logger.info("  %s: %d servers, %d profiles", name, len(keys), len(groups))

    scraped_servers = sum(len(p["outbounds"]) - len(EXTRA_OUTBOUNDS) for p in output) - len(pinned)
    if scraped_servers < cfg.min_servers:
        return 1, f"Only {scraped_servers} servers (< MIN_SERVERS={cfg.min_servers}), previous output kept"

    out = Path(cfg.output_file)
    content = json.dumps(output, ensure_ascii=False,
                         **({"separators": (",", ":")} if cfg.compress_output else {"indent": 2}))
    atomic_write(out, content + "\n")
    if cfg.uri_output_file:
        atomic_write(Path(cfg.uri_output_file), "\n".join(happ_meta_lines(cfg) + uri_lines) + "\n")
    elapsed = time.time() - start
    logger.info("Saved %d profiles / %d servers to %s (%d bytes) in %.1fs",
                len(output), scraped_servers, out, out.stat().st_size, elapsed)
    write_github_summary(len(urls), errors, scraped_servers, len(output), country_stats, elapsed)

    status = "OK" if errors == 0 else f"Partial ({errors} errors)"
    send_telegram(cfg, (
        f"<b>VPN Parser</b>\n{status}\n\n"
        f"Sources: {len(urls)}\nServers: {scraped_servers}\nBypass: {len(bypass)}\n"
        f"Countries: {len(by_country)}\n"
        f"Profiles: {len(output)}\nErrors: {errors}\n\n"
        f"{elapsed:.1f}s · {datetime.now():%Y-%m-%d %H:%M:%S}"
    ), is_error=errors > 0)
    return 0, "ok"


def happ_meta_lines(cfg: Config) -> List[str]:
    """Happ reads '#key: value' lines from the subscription body (GitHub raw can't send custom headers)."""
    lines = [f"#profile-title: {cfg.sub_title}", f"#profile-update-interval: {cfg.sub_update_interval}"]
    if cfg.sub_support_url:
        lines.append(f"#support-url: {cfg.sub_support_url}")
    if cfg.sub_web_url:
        lines.append(f"#profile-web-page-url: {cfg.sub_web_url}")
    if cfg.sub_announce:
        # base64 keeps emoji/newlines intact
        lines.append("#announce: base64:" + base64.b64encode(cfg.sub_announce.encode()).decode())
    return lines


def write_github_summary(sources: int, errors: int, servers: int, profiles: int,
                         stats: List[Tuple[str, int, int]], elapsed: float) -> None:
    path = os.getenv("GITHUB_STEP_SUMMARY")
    if not path:
        return
    rows = "\n".join(f"| {n} | {c} | {g} |" for n, c, g in stats)
    md = (
        f"### VPN Parser\n\n"
        f"Sources: **{sources}** (errors: {errors}) · Servers: **{servers}** · "
        f"Profiles: **{profiles}** · {elapsed:.1f}s\n\n"
        f"| Country | Servers | Profiles |\n|---|---|---|\n{rows}\n"
    )
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(md)
    except OSError:
        pass


def parse_key_pinned(raw: str) -> Optional[Server]:
    """Pinned keys skip country detection and the host blocklist."""
    scheme = raw.partition("://")[0].lower()
    parser = PARSERS.get(scheme)
    try:
        return parser(raw.strip()) if parser else None
    except Exception:
        return None


def main() -> None:
    cfg = load_config()
    setup_logging(cfg)
    logger.info("VPN Parser v6 | Python %s | output=%s | tcp-check=%s | balancer=%s",
                sys.version.split()[0], cfg.output_file, cfg.tcp_check, cfg.balancer)
    try:
        code, msg = run(cfg)
    except Exception as e:
        logger.error("Fatal: %s\n%s", e, traceback.format_exc())
        send_telegram(cfg, f"<b>FATAL</b>\n<code>{html.escape(str(e))}</code>", is_error=True)
        sys.exit(1)
    if code:
        logger.error(msg)
        send_telegram(cfg, f"<b>VPN Parser</b>\n{html.escape(msg)}", is_error=True)
    sys.exit(code)


if __name__ == "__main__":
    main()
