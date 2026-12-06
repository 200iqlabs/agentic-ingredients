"""Polite reading of public web pages and JSON endpoints for the web adapters (webharvest.py).

Rules it enforces (docs/contract.md -> Web sources):
- only public, unauthenticated GET requests, with a generic client name and no contact data;
- `robots.txt` of every domain is read first and obeyed (a disallowed URL is never requested);
- at most `web.per_domain_rps` requests per second per domain; 429 and 5xx wait (Retry-After or
  back-off) and retry, and after `web.retries` give up;
- a refusal (401/403/429 after retries, a bot challenge) raises `Refused` - the caller records it
  in the source record and never tries to get around it;
- only text and JSON are accepted; responses are kept in `.cache/web/<domain>/` so a re-run
  does not ask again.

Nothing fetched is executed: callers parse JSON, XML or HTML as data.
"""
from __future__ import annotations

import gzip
import http.client
import hashlib
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from .core import RegistryError, Repo

TEXT_TYPES = ("text/", "application/json", "application/xml", "application/rss", "application/atom",
              "application/ld+json", "application/x-ndjson", "application/javascript")
CHALLENGE_MARKS = ("cf-chl-", "challenge-platform", "Just a moment...", "captcha", "px-captcha",
                   "Attention Required! | Cloudflare")


class Refused(RegistryError):
    """The site said no (status, robots.txt, bot protection). Recorded, never worked around."""

    def __init__(self, url: str, reason: str):
        super().__init__(f"{url}: {reason}")
        self.url, self.reason = url, reason


class NotFound(RegistryError):
    """404/410 - the page does not exist."""


def domain_of(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


class Fetcher:
    """GET with robots.txt, a per-domain rate limit, retries on 429 and a cache on disk."""

    def __init__(self, repo: Repo, *, refresh: bool = False, log=None, sleep=time.sleep, clock=time.monotonic):
        cfg = repo.config.get("web") or {}
        self.user_agent = cfg.get("user_agent", "agentic-ingredients-registry/0.1")
        self.interval = 1.0 / float(cfg.get("per_domain_rps", 2))
        self.retries = int(cfg.get("retries", 4))
        self.timeout = int(cfg.get("timeout_s", 60))
        self.max_bytes = int(cfg.get("max_response_bytes", 50_000_000))
        self.cache_dir = repo.root / cfg.get("cache", ".cache/web")
        self.refresh = refresh
        self.log = log or (lambda *_: None)
        self.sleep, self.clock = sleep, clock
        self._last: dict[str, float] = {}
        self._robots: dict[str, Robots] = {}
        self.requests = 0
        self.cache_hits = 0

    # --- cache ------------------------------------------------------------------------
    def cache_path(self, url: str, kept: bool = False) -> Path:
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
        return self.cache_dir / domain_of(url) / f"{digest}{'.kept' if kept else ''}.txt"

    def cached(self, url: str, kept: bool = False) -> str | None:
        path = self.cache_path(url, kept)
        if path.exists():
            text = path.read_text(encoding="utf-8")
            # first line: the URL, so a cache file can be traced; the body follows
            first, _, body = text.partition("\n")
            if first == url:
                return body
        return None

    def _store(self, url: str, body: str, kept: bool = False) -> None:
        path = self.cache_path(url, kept)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(url + "\n" + body, encoding="utf-8")

    def forget(self, url: str) -> None:
        """Drop the cached copies of a page (an adapter found it empty: maybe a transient answer)."""
        for kept in (False, True):
            path = self.cache_path(url, kept)
            if path.exists():
                path.unlink()

    # --- robots.txt ---------------------------------------------------------------------
    def allowed(self, url: str) -> bool:
        parsed = urlparse(url)
        base = f"{parsed.scheme}://{parsed.netloc}"
        if base not in self._robots:
            try:
                rules = Robots(self._get(base + "/robots.txt", robots=True), self.user_agent)
            except NotFound:
                rules = Robots("", self.user_agent)  # no robots.txt: everything allowed
            except Refused as exc:
                # A robots.txt we may not read is treated as "disallow all" (RFC 9309 for 401/403).
                self.log(f"robots.txt of {base} refused ({exc.reason}) - treating the site as disallowed")
                rules = Robots("User-agent: *\nDisallow: /", self.user_agent)
            self._robots[base] = rules
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        return self._robots[base].allows(path)

    # --- requests -----------------------------------------------------------------------
    def _wait(self, domain: str) -> None:
        last = self._last.get(domain)
        if last is not None:
            gap = self.interval - (self.clock() - last)
            if gap > 0:
                self.sleep(gap)
        self._last[domain] = self.clock()

    def _get(self, url: str, robots: bool = False, keep=None) -> str:
        """`keep(body) -> str` trims a page to the part an adapter reads before it is cached
        (a 250 kB page whose data is a 20 kB script), so the cache stays small."""
        if not self.refresh:
            hit = self.cached(url, kept=keep is not None)
            if hit is not None:
                self.cache_hits += 1
                return hit
            if keep is not None:
                raw = self.cached(url)
                if raw is not None:  # a whole page cached earlier: trim it, no new request
                    self.cache_hits += 1
                    body = keep(raw)
                    self._store(url, body, kept=True)
                    return body
        domain = domain_of(url)
        delay = 2.0
        for attempt in range(self.retries + 1):
            self._wait(domain)
            req = urllib.request.Request(url, headers={"User-Agent": self.user_agent,
                                                       "Accept": "application/json, application/xml;q=0.9, text/*;q=0.8, */*;q=0.1",
                                                       "Accept-Encoding": "gzip"})
            self.requests += 1
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    ctype = resp.headers.get("Content-Type", "")
                    if ctype and not any(t in ctype for t in TEXT_TYPES):
                        raise Refused(url, f"not text or JSON ({ctype}) - not downloaded")
                    raw = resp.read(self.max_bytes + 1)
                    if len(raw) > self.max_bytes:
                        raise Refused(url, f"response larger than {self.max_bytes} bytes - not downloaded")
                    if resp.headers.get("Content-Encoding") == "gzip":
                        raw = gzip.decompress(raw)
                    body = raw.decode(resp.headers.get_content_charset() or "utf-8", "replace")
            except urllib.error.HTTPError as exc:
                if exc.code in (404, 410):
                    raise NotFound(f"{url}: {exc.code}") from None
                if exc.code in (429, 500, 502, 503, 504) and attempt < self.retries:
                    wait = _retry_after(exc.headers.get("Retry-After")) or delay
                    self.log(f"{domain}: {exc.code}, waiting {wait:.0f} s before retry {attempt + 1}")
                    self.sleep(min(wait, 300))
                    delay *= 2
                    continue
                body = ""
                try:
                    body = exc.read(4000).decode("utf-8", "replace")
                except Exception:
                    pass
                mark = next((m for m in CHALLENGE_MARKS if m in body), None)
                raise Refused(url, f"HTTP {exc.code}" + (f" (bot protection: {mark})" if mark else "")) from None
            except urllib.error.URLError as exc:
                if attempt < self.retries:
                    self.sleep(delay)
                    delay *= 2
                    continue
                raise RegistryError(f"{url}: {exc.reason}") from None
            except (http.client.HTTPException, ConnectionError, TimeoutError) as exc:
                # the connection dropped before or during the answer - transient, treated like an unreachable host
                if attempt < self.retries:
                    self.sleep(delay)
                    delay *= 2
                    continue
                raise RegistryError(f"{url}: {exc}") from None
            if not robots and any(m in body[:5000] for m in CHALLENGE_MARKS[:3]):
                raise Refused(url, "bot protection page instead of content")
            if keep is not None:
                body = keep(body)
            self._store(url, body, kept=keep is not None)
            return body
        raise Refused(url, "gave up after retries")

    def text(self, url: str, keep=None) -> str:
        if not self.allowed(url):
            raise Refused(url, "disallowed by robots.txt")
        return self._get(url, keep=keep)

    def json(self, url: str):
        body = self.text(url)
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise RegistryError(f"{url}: not JSON ({exc.msg})") from None


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        return None


class Robots:
    """robots.txt by RFC 9309: the group naming our product token, else `*`; the longest matching
    rule wins and Allow wins a tie (Python's urllib.robotparser takes the first match instead,
    which lets `Allow: /` before `Disallow: /api` open /api)."""

    def __init__(self, text: str, user_agent: str):
        token = user_agent.split("/")[0].lower()
        groups: list[tuple[list[str], list[tuple[bool, str]]]] = []
        agents: list[str] = []
        rules: list[tuple[bool, str]] = []
        last_was_agent = False
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            key, _, value = line.partition(":")
            key, value = key.strip().lower(), value.strip()
            if key == "user-agent":
                if not last_was_agent and (agents or rules):
                    groups.append((agents, rules))
                    agents, rules = [], []
                agents.append(value.lower())
                last_was_agent = True
            elif key in ("allow", "disallow"):
                last_was_agent = False
                if agents and (value or key == "allow"):
                    rules.append((key == "allow", value))
            else:
                last_was_agent = last_was_agent and key not in ("sitemap",)
        if agents or rules:
            groups.append((agents, rules))
        mine = [r for a, r in groups if any(x != "*" and x in token for x in a)]
        star = [r for a, r in groups if "*" in a]
        chosen = mine or star
        self.rules = [rule for g in chosen for rule in g]

    @staticmethod
    def _pattern(path: str) -> re.Pattern:
        anchored = path.endswith("$")
        body = re.escape(path[:-1] if anchored else path).replace(r"\*", ".*")
        return re.compile("^" + body + ("$" if anchored else ""))

    def allows(self, path: str) -> bool:
        best: tuple[int, bool] | None = None
        for allow, rule in self.rules:
            if not rule:
                continue
            if self._pattern(rule).match(path):
                key = (len(rule), allow)
                if best is None or key > best:
                    best = key
        return True if best is None else best[1]
