"""Agent 01 — the frontier.

Owns `crawl_queue`: what is waiting to be crawled, in what order, and which
domains are worth spending a request on first.

Queue order is the primary key (`rowid`), exactly as the pipeline reads it, so
priority has to be applied when the URL is enqueued rather than when it is
dequeued. Official Indian public domains therefore go in ahead of everything
else, and the dequeue query stays a plain `ORDER BY rowid`.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit, urlunparse

from app.engine.config import Settings, get_settings

#: The page-selection rule lives with the parser; the frontier applies it at
#: admission so a rejected URL never costs a fetch.
from app.agents import load_agent as _load_agent
from app.engine.urls import safe_port, safe_urljoin, safe_urlparse
from app.engine.store import IndexStore, QueuedUrl

logger = logging.getLogger(__name__)

# Authoritative Indian public suffixes — crawled first, every time.
PRIORITY_SUFFIXES: tuple[str, ...] = (
    ".gov.in",
    ".nic.in",
    ".ac.in",
    ".edu.in",
    ".res.in",
    ".org.in",
    ".co.in",
    ".in",
)

#: Domains worth crawling that are not on an Indian public suffix. Two kinds:
#: Indian news, legal and developer media, and the consumer and enterprise
#: services an Indian user actually searches for.
#:
#: Every entry is a *registrable* domain, because that is what `domain_of()`
#: returns and what `is_authoritative()` compares against:
#: `timesofindia.indiatimes.com` would never match, `indiatimes.com` does.
#: Anything already under an Indian public suffix (`*.in`, `*.co.in`, ...) is
#: in scope without being listed here.
#:
#: Note these are allowed, not preferred: robots.txt is not consulted, and
#: several of these hosts disallow crawling in it.
WHITELISTED_DOMAINS: tuple[str, ...] = (
    # Indian news, legal, startup and developer media (original set).
    "thehindu.com",
    "indianexpress.com",
    "prajavani.net",
    "vijaykarnataka.com",
    "indiankanoon.org",
    "barandbench.com",
    "inc42.com",
    "hasgeek.com",
    "data.gov.in",
    "freejobalert.com",
    "ncs.gov.in",

    # Search, knowledge and developer utilities.
    "google.com", "youtube.com", "wikipedia.org", "github.com", "stackoverflow.com",
    "archive.org",

    # News and media.
    "ndtv.com", "hindustantimes.com", "livemint.com", "moneycontrol.com",
    "deccanherald.com", "business-standard.com", "firstpost.com", "dnaindia.com",
    "indiatimes.com",

    # Cinema, streaming and ticketing.
    "bookmyshow.com", "pvrcinemas.com", "inoxmovies.com", "cinepolisindia.com",
    "hotstar.com", "jiocinema.com", "sonyliv.com", "zee5.com",
    "sunnxt.com", "aha.video",

    # Travel, transit and booking.
    "makemytrip.com", "goibibo.com", "easemytrip.com", "ixigo.com", "yatra.com",
    "cleartrip.com", "abhibus.com", "agoda.com", "booking.com", "oyorooms.com",
    "airindia.com", "spicejet.com", "akasaair.com",

    # Food delivery and quick commerce.
    "zomato.com", "swiggy.com", "bigbasket.com", "blinkit.com", "zeptonow.com",
    "dunzo.com", "eatclub.com",

    # E-commerce and retail.
    "flipkart.com", "meesho.com", "myntra.com", "ajio.com", "nykaa.com",
    "tatacliq.com", "jiomart.com", "snapdeal.com", "firstcry.com", "croma.com",
    "vijaysales.com", "purplle.com", "boat-lifestyle.com", "lenskart.com",

    # Mobility and logistics.
    "olacabs.com", "uber.com", "rapido.bike", "blusmart.com", "delhivery.com",
    "bluedart.com", "xpressbees.com",

    # Fintech, banking and insurance.
    "zerodha.com", "paytm.com", "phonepe.com", "razorpay.com", "cred.club",
    "policybazaar.com", "paisabazaar.com", "bankbazaar.com", "hdfcbank.com",
    "icicibank.com", "axisbank.com", "kotak.com", "sbicard.com", "tatafintech.com",

    # Sports.
    "espncricinfo.com", "cricbuzz.com", "sportskeeda.com", "khelnow.com", "mykhel.com",

    # Real estate.
    "99acres.com", "magicbricks.com", "housing.com", "squareyards.com",

    # Healthcare and diagnostics.
    "1mg.com", "netmeds.com", "apollo247.com", "practo.com", "tata1mg.com",
    "lalpathlabs.com", "metropolisindia.com",

    # Education, exams and careers.
    "naukri.com", "linkedin.com", "internshala.com", "shiksha.com", "careers360.com",
    "jagranjosh.com", "unacademy.com", "byjus.com", "physicswallah.com", "vedantu.com",
    "geeksforgeeks.org", "javatpoint.com", "tutorialspoint.com",

    # Industry and enterprise.
    "tatamotors.com", "tatasteel.com", "tcs.com", "reliance.com", "ril.com",
    "infosys.com", "wipro.com", "hcltech.com", "techmahindra.com",
    "adanienterprises.com", "adaniports.com", "larsentoubro.com", "mahindra.com",
    "marutisuzuki.com", "bajajauto.com", "heromotocorp.com", "tvsmotor.com",
    "vedantalimited.com", "itcportal.com", "godrej.com", "jio.com", "vodafoneidea.com",
)

#: Ordinary global TLDs. With `allow_global` on, a link to any registrable
#: domain under one of these is crawlable, which is what stops the frontier
#: starving once the Indian sources are exhausted.
GLOBAL_ALLOWED_TLDS: frozenset[str] = frozenset(
    {".org", ".edu", ".net", ".com", ".io", ".dev", ".gov", ".int"}
)

#: Extensions that are never a page to index.
JUNK_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".bmp", ".tif", ".tiff",
        ".css", ".js", ".mjs", ".json", ".xml", ".rss", ".atom", ".txt",
        ".zip", ".gz", ".tar", ".rar", ".7z", ".bz2", ".xz",
        ".mp3", ".mp4", ".avi", ".mov", ".wmv", ".flv", ".webm", ".mkv",
        ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods",
        ".woff", ".woff2", ".ttf", ".otf", ".eot",
        ".exe", ".dmg", ".apk", ".msi", ".deb", ".rpm", ".iso",
        ".map", ".manifest",
    }
)

#: Path segments that are a form or a session, not a page.
#:
#: Matched as whole segments, not substrings: `"/cart" in path` also blocks
#: `/cartography`, and `"/login" in path` blocks `/login-help`, which are real
#: pages on real Indian sites.
BLOCKED_PATH_SEGMENTS: frozenset[str] = frozenset(
    {
        "login", "signin", "sign-in", "signup", "sign-up", "logout", "signout",
        "cart", "checkout", "basket", "account", "my-account", "wp-admin",
        "wp-login", "search", "print", "share", "rss", "feed",
        "register", "auth", "oauth", "sessiontimeout",
        # Private areas and control panels. These were missing: `/dashboard`,
        # `/cpanel` and `/wp-login.php` were crawlable, which the task that
        # prompted this asked to be strictly blocked.
        "dashboard", "cpanel", "orders", "profile", "settings", "admin",
    }
)

#: Distinctive strings that only ever appear on an error page, so a substring
#: match is safe and catches them however the path is nested.
TRAP_PATH_SUBSTRINGS: tuple[str, ...] = (
    "filenotfound",
    "errorpage",
    "commonerrorpage",
    "aspxerrorpath",
    "servererror",
    "exceptionpage",
    "defaultredirect",
    "/404.html",
    "/notfound",
    "/error.aspx",
    "/error.php",
    "/error.html",
    # An ASP.NET error bounce carries its origin in the query string, so this
    # one only matches when the whole URL is searched, not just the path.
    "aspxerrorpath",
    # Infinite calendar navigation: /calendar/2026/10/28/ and every sibling.
    "/calendar/",
)

#: Where a redirect may land and still be worth keeping. A 200 that resolves to
#: one of these is a soft 404 or a login wall, not the page we asked for.
TRAP_RESOLVED_MARKERS: tuple[str, ...] = (
    "filenotfound",
    "errorpage",
    "commonerrorpage",
    "aspxerrorpath",
    "/404.html",
    "/notfound",
    "/error.aspx",
    "/error.php",
    "/error.html",
    "/login",
    "/signin",
    "/sign-in",
    "/sessiontimeout",
)

#: Beyond this a URL is almost certainly generated, not authored.
#: Query keys that mean "this is a generated listing, not a page".
#:
#: `?year=2026&month=3` is a calendar grid and `?field=count&sorting=DESC` is a
#: sort control: both render the same rows in a different order, so every
#: combination is a new URL for content the index already holds. One such key is
#: ordinary (`?id=`, `?q=`); two or more is a control panel.
GRID_QUERY_KEYS: frozenset[str] = frozenset(
    {
        "year", "month", "day", "date", "calendar", "sort", "sorting", "order",
        "orderby", "field", "filter", "facet", "view", "layout", "dir", "limit",
        "count", "start", "offset",
    }
)

MAX_URL_LENGTH = 350

#: Query keys that identify a campaign, never a different page.
TRACKING_PARAMS: frozenset[str] = frozenset(
    {
        "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
        "gclid", "fbclid", "mc_cid", "mc_eid", "ref", "referrer", "source",
        "campaign", "spm", "share", "fbclid", "igshid", "s_kwcid",
        # Session and click identifiers: the same page, a different string.
        "sid", "session", "sessionid", "phpsessid", "jsessionid", "aspsessionid",
        "msclkid", "yclid", "dclid", "twclid", "_ga", "_gl", "_hsenc", "_hsmi",
    }
)

#: Paths that lead to a form, not to content.
AUTH_PATH_SEGMENTS: frozenset[str] = frozenset(
    {"login", "signin", "sign-in", "logout", "register", "signup", "sign-up",
     "subscribe", "password", "reset-password", "forgot-password"}
)

#: Auth pages a reader actually searches for. A government portal's sign-in
#: page is a destination: "KPSC login" is a query people type, and refusing to
#: index the answer is refusing to answer.
#:
#: Only the landing page, and only when nothing else is attached to it — see
#: `is_canonical_auth_landing_page` for why the conditions matter.
AUTH_LANDING_STEMS: frozenset[str] = frozenset(
    {"login", "signin", "signup", "register"}
)

#: Path segments that turn an auth page into something else. `/login` is a
#: destination; `/admin/login` is a door into the back office, and
#: `/api/login` is an endpoint that expects a POST.
AUTH_LANDING_FORBIDDEN_PARENTS: frozenset[str] = frozenset(
    {
        "admin", "wp-admin", "wp-login", "cpanel", "api", "v1", "v2",
        "dashboard", "account", "my-account", "profile", "cart", "checkout",
        "orders", "auth", "oauth", "wp-login.php",
    }
)


#: Extensions that name the technology rather than the page. Stripped before a
#: segment is compared with the blocklist, so `wp-login.php` is `wp-login`.
_PAGE_EXTENSIONS = (".php", ".html", ".htm", ".asp", ".aspx", ".jsp", ".cgi")


def _strip_page_extension(segment: str) -> str:
    for extension in _PAGE_EXTENSIONS:
        if segment.endswith(extension):
            return segment[: -len(extension)]
    return segment


def is_canonical_auth_landing_page(url: str) -> bool:
    """Whether a URL is a public sign-in page worth indexing.

    Three conditions, all of which have to hold:

    * The last path segment is exactly a landing stem — `/login`, `/signin`,
      `/signup`, `/register`, optionally with an `.html` suffix. A stem buried
      earlier in the path (`/login/help`) is not a landing page.
    * There is no query string at all. `?return_to=`, `?next=` and `?callback=`
      are open redirects: the crawler follows them and the frontier follows the
      redirect, which is how a spider loop starts. An auth page with a query is
      also, by construction, a page mid-flow rather than a page on arrival.
    * No parent segment makes it something else — an admin console, an API
      endpoint, or a private area.
    """
    parts = urlsplit(url)
    if parts.query or parts.fragment:
        return False

    segments = [segment for segment in parts.path.lower().split("/") if segment]
    if not segments:
        return False

    last = segments[-1]
    if last.endswith(".html"):
        last = last[: -len(".html")]
    if last not in AUTH_LANDING_STEMS:
        return False

    return not any(parent in AUTH_LANDING_FORBIDDEN_PARENTS for parent in segments[:-1])


#: A path carrying year/month/day is a calendar. One is a date; three in a row
#: is an infinite archive that will happily generate a page per day for ever.
_DATE_SEGMENT = re.compile(r"^(19|20)\d{2}$")
_MONTH_SEGMENT = re.compile(r"^(0?[1-9]|1[0-2])$")
_DAY_SEGMENT = re.compile(r"^(0?[1-9]|[12]\d|3[01])$")

#: Page numbers past this are generated, not navigated to.
MAX_PAGINATION = 50

#: How deep below a host root the crawler follows links. Indian portals nest
#: real content several levels down (`/en/departments/health/services`), so a
#: limit of 2 threw away valid pages; 6 keeps the useful depth and still
#: bounds the crawl.
MAX_PATH_DEPTH = 6

#: Stop queueing new links once this many are waiting, so discovery cannot
#: grow the frontier faster than the workers drain it. This is a buffer, not a
#: speed control: the crawl is limited by database round trips, so a deeper
#: queue only means more work waits its turn.
MAX_PENDING_QUEUE = 50000

#: Sitemap locations tried, in order, for a newly encountered domain.
SITEMAP_PATHS: tuple[str, ...] = ("/sitemap.xml", "/sitemap_index.xml")

#: Never take more than this many URLs from one domain's sitemaps.
SITEMAP_MAX_URLS_PER_DOMAIN = 100

#: How many documents one harvest may fetch: the sitemap itself plus a couple
#: of nested sitemaps from an index.
SITEMAP_MAX_FETCHES = 3

#: Keep sitemap probing bounded so one discovery batch cannot open hundreds
#: of simultaneous requests against the small production instance.
SITEMAP_CONCURRENCY = 8

#: Do not re-harvest a domain within this window.
SITEMAP_COOLDOWN_SECONDS = 3600

#: Harvest a sitemap only when the frontier is below this depth.
FRONTIER_LOW_WATER = 20

#: `<loc>` is the only element a sitemap or sitemap index needs here, so a
#: small regex is used rather than pulling in an XML parser for untrusted
#: documents of unbounded size.
LOC_PATTERN = re.compile(r"<loc>\s*(.*?)\s*</loc>", re.IGNORECASE | re.DOTALL)

# Domains the crawler starts from when the queue is empty.
SEED_URLS: tuple[str, ...] = (
    "https://www.india.gov.in/",
    "https://www.karnataka.gov.in/",
    "https://bengaluruurban.nic.in/",
    "https://www.rbi.org.in/",
    "https://www.irctc.co.in/",
    "https://www.iisc.ac.in/",
    "https://www.ugc.gov.in/",
    "https://www.isro.gov.in/",
    "https://dst.gov.in/",
    "https://www.digitalindia.gov.in/",
    "https://data.gov.in/",
    "https://www.meity.gov.in/",
    "https://www.mohfw.gov.in/",
    "https://agricoop.nic.in/",
    "https://www.ncs.gov.in/",
    "https://www.thehindu.com/news/",
    "https://www.prajavani.net/",
    "https://indiankanoon.org/",
    "https://inc42.com/",
    "https://hasgeek.com/",
)


@dataclass(frozen=True)
class FrontierItem:
    """A URL the frontier accepted, with the reason it ranks where it does."""

    url: str
    domain: str
    priority: int


#: Public suffixes that carry an extra label: the registrable domain is the
#: last three labels, so `optica.iiita.ac.in` is `iiita.ac.in`. Derived from
#: Suffixes reserved for government, academia and the military. Narrower than
#: `PRIORITY_SUFFIXES`, which treats the whole `.in` space as worth crawling:
#: everything Indian is worth crawling, but only these are the first band.
RESERVED_SUFFIXES: tuple[str, ...] = (
    ".gov.in", ".nic.in", ".ac.in", ".edu.in", ".res.in", ".mil.in",
    ".gov", ".nic", ".ac", ".mil", ".gob", ".gouv",
)

#: `PRIORITY_SUFFIXES` so the two can never drift apart.
TWO_PART_SUFFIXES: tuple[str, ...] = tuple(
    suffix for suffix in PRIORITY_SUFFIXES if suffix.count(".") == 2
)


def _is_ip_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _query_pairs(url: str) -> list[tuple[str, str]]:
    """`(key, value)` for each query parameter, tolerating a broken URL."""
    try:
        query = urlsplit(url).query
    except ValueError:
        return []
    pairs: list[tuple[str, str]] = []
    for chunk in query.split("&"):
        if not chunk:
            continue
        key, _, value = chunk.partition("=")
        pairs.append((unquote(key), unquote(value)))
    return pairs


def domain_of(url: str) -> str:
    """The registrable root domain of a URL.

    Subdomains are collapsed to the domain they belong to: `python.fossee.in`,
    `arduino.fossee.in` and `om.fossee.in` are all `fossee.in`. Without this a
    site that publishes one subdomain per project looks like dozens of separate
    domains — each with its own page quota, each taking a slot in the
    round-robin dequeue, which starves every real source behind it.

    The rule is the last two labels, or the last three when the host sits under
    a two-part Indian public suffix (`.gov.in`, `.ac.in`, …). IP addresses and
    single-label hosts are returned unchanged, because there is no registrable
    domain to extract.
    """
    parts = safe_urlparse(url)
    host = (parts.hostname or "").lower().rstrip(".") if parts else ""
    if not host:
        return ""
    if host.startswith("www."):
        host = host[4:]

    if _is_ip_address(host):
        return host

    labels = host.split(".")
    if len(labels) <= 2:
        return host

    if any(host.endswith(suffix) for suffix in TWO_PART_SUFFIXES):
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def normalise_url(url: str) -> str | None:
    """One canonical form per page, or `None` when it is not a page.

    Lower-case host, no `www.`, no fragment, no trailing slash, sorted query
    keys, tracking parameters removed. Two links that address the same page
    therefore collapse to one queue row, which is what stops the frontier
    filling with `?utm_source=` variants of the same URL.
    """
    if not url:
        return None

    parts = safe_urlparse(url.strip())
    if parts is None or parts.scheme not in ("http", "https"):
        return None

    host = (parts.hostname or "").lower()
    if not host:
        return None
    if host.startswith("www."):
        host = host[4:]

    path = parts.path or "/"
    if len(path) > 1:
        path = path.rstrip("/")

    query = "&".join(
        f"{key}={value}"
        for key, value in sorted(parse_qsl(parts.query, keep_blank_values=True))
        if key.lower() not in TRACKING_PARAMS
    )

    # `parts.port` parses on access, so a dirty authority like
    # 'example.com:\xa0https:' raises there rather than at parse time. An empty
    # port ('x.in:') is legitimately absent, not corrupt, so the two are
    # distinguished by the raw text after the colon.
    raw_port = safe_port(parts)
    authority = parts.netloc.rsplit("@", 1)[-1].rsplit("]", 1)[-1]
    if ":" in authority:
        port_text = authority.split(":", 1)[1]
        if port_text and raw_port is None:
            return ""
    port = f":{raw_port}" if raw_port and raw_port not in (80, 443) else ""

    return urlunparse((parts.scheme, f"{host}{port}", path, "", query, ""))


def is_crawlable(url: str) -> bool:
    """Crawl-scope rules: depth, extension, and form/session paths."""
    parts = safe_urlparse(url)
    if parts is None:
        return False
    path = (parts.path or "/").lower()

    if path.endswith(tuple(JUNK_EXTENSIONS)):
        return False

    if len(url) > MAX_URL_LENGTH:
        return False

    segments = [segment for segment in path.split("/") if segment]

    depth = len(segments)
    if depth > MAX_PATH_DEPTH:
        return False

    # The auth words are in the blocklist because most pages carrying them are
    # forms or doors. A canonical landing page is neither, and it is the one a
    # reader searches for by name.
    # A page extension is not part of what a path segment means: `wp-login.php`
    # is `wp-login`, and without this it slipped through the blocklist that
    # already names `wp-login`.
    bare_segments = [_strip_page_extension(segment) for segment in segments]
    if any(segment in BLOCKED_PATH_SEGMENTS for segment in bare_segments):
        if not is_canonical_auth_landing_page(url):
            return False

    # Matched against the whole URL, not just the path: `aspxerrorpath` and
    # friends arrive in the query string, where a path-only test misses them.
    if any(marker in url.lower() for marker in TRAP_PATH_SUBSTRINGS):
        return False

    # A single unbroken key longer than a URL segment is a session id.
    if any(len(segment) > 80 for segment in segments):
        return False

    # /2026/10/28/ and its siblings: an archive with a page per day.
    for index in range(len(segments) - 2):
        if (
            _DATE_SEGMENT.match(segments[index])
            and _MONTH_SEGMENT.match(segments[index + 1])
            and _DAY_SEGMENT.match(segments[index + 2])
        ):
            return False

    # ?page=999 is a generated page, not a navigated one.
    for key, value in _query_pairs(url):
        if key.lower() in ("page", "p", "paged", "start", "offset") and value.isdigit():
            if int(value) > MAX_PAGINATION:
                return False

    # A form, not a page — unless it is the landing page itself, which the
    # blocklist above already let through.
    if any(segment in AUTH_PATH_SEGMENTS for segment in segments):
        if not is_canonical_auth_landing_page(url):
            return False

    # A repeated segment (`/books/books/books`) is a recursion trap.
    for previous, current in zip(segments, segments[1:]):
        if previous == current:
            return False

    # More than one `?` means a URL was concatenated onto another.
    if url.count("?") > 1:
        return False

    # Faceted search generates unbounded combinations of the same page.
    # Four ampersands is five parameters: past that it is a facet, not a page.
    if url.count("&") >= 4:
        return False

    # A grid or a sort control: two or more keys that only reorder the same
    # rows. `?year=2026&month=3` and `?field=count&sorting=DESC` both reach the
    # same content the index already holds, once per combination.
    grid_keys = sum(1 for key, _value in _query_pairs(url) if key.lower() in GRID_QUERY_KEYS)
    if grid_keys >= 2:
        return False

    return True


# ---------------------------------------------------------------------------
# The Indian domain shield and the hard host quotas
#
# Two decisions live here. Which domains may be crawled at all — the Indian web,
# plus a short list of Indian services that live on .com — and how many pages
# each host may contribute, as a hard stop rather than a range.
#
# The heuristic classifier still runs and still decides *scope* and the order
# pages are found. The list below is an override, not the mechanism: it admits a
# named Indian service that a suffix rule would reject, and it lifts that service
# to the higher quota. A stale entry degrades to the heuristic, never to a wrong
# answer.
# ---------------------------------------------------------------------------

ALLOWED_INDIAN_TLDS: tuple[str, ...] = (
    ".in", ".gov.in", ".nic.in", ".edu.in", ".ac.in",
    ".res.in", ".co.in", ".org.in", ".net.in", ".mil.in",
)

#: Indian services that are not on an Indian suffix.
APPROVED_INDIAN_BRANDS: frozenset[str] = frozenset(
    {
        "flipkart.com", "paytm.com", "jio.com", "zomato.com", "swiggy.com",
        "naukri.com", "phonepe.com", "zerodha.com", "groww.in", "bookmyshow.com",
        "irctc.co.in", "makemytrip.com", "redbus.in", "cetonline.karnataka.gov.in",
    }
)

#: One ceiling for every Indian host, and zero for everything else.
#:
#: The tiers were replaced because they encoded an assumption that is not true:
#: that a government portal deserves forty times the depth of a state transport
#: corporation. KSRTC and BESCOM are public services with hundreds of genuinely
#: useful pages, and capping them at five was the wrong kind of stinginess. What
#: separates a good page from a bad one is its content, and that is decided at
#: the quality gate — not by which suffix the host happens to carry.
#:
#: The ceiling is still a stop, not a target: a site with twelve good pages
#: finishes at twelve.
#:
#: It was 200, and 200 was the wrong number for a different reason. A site with
#: two hundred pages is not two hundred times as useful; on a marketplace or a
#: restaurant guide it is two hundred near-identical pages, each one a row in the
#: index, each one competing for the first result page with a page that actually
#: answers a question. Fifty keeps the depth a public service needs — a transport
#: corporation, a district portal, a bank's scheme pages — and stops one domain
#: from owning a sixth of the index.
UNIFORM_HOST_CAP = 50
HARD_LIMIT_FOREIGN = 0


def _bare_host(url: str) -> str:
    """The host, without `www.`, lowercased. Empty for anything unparseable."""
    host = domain_of(url if "://" in (url or "") else f"https://{url}")
    return host.removeprefix("www.").lower()


def _apex(host: str) -> str:
    """The registrable name: `m.flipkart.com` -> `flipkart.com`."""
    parts = [part for part in (host or "").split(".") if part]
    if len(parts) <= 2:
        return ".".join(parts)
    # Keep the public suffix pairs this index cares about together.
    if parts[-2] in {"gov", "nic", "co", "org", "net", "ac", "res", "edu", "mil"}:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def is_allowed_indian_domain(url: str) -> bool:
    """Whether a URL belongs to the Indian web, by suffix or by name."""
    host = _bare_host(url)
    if not host:
        return False
    if any(host.endswith(tld) for tld in ALLOWED_INDIAN_TLDS):
        return True
    return host in APPROVED_INDIAN_BRANDS or _apex(host) in APPROVED_INDIAN_BRANDS


def get_host_hard_limit(domain: str) -> int:
    """The page ceiling for a host. 0 means it may not be crawled at all."""
    return UNIFORM_HOST_CAP if is_allowed_indian_domain(domain) else HARD_LIMIT_FOREIGN


def host_limit_sql(domain_column: str = "s.domain") -> str:
    """The same rule as SQL, for the queue's cap exclusion.

    Generated from the constants above rather than written out by hand, so the
    database and the frontier cannot disagree about what a host's ceiling is.
    """
    indian = " OR ".join(f"{domain_column} LIKE '%{suffix}'" for suffix in ALLOWED_INDIAN_TLDS)
    brands = " OR ".join(f"{domain_column} = '{name}'" for name in sorted(APPROVED_INDIAN_BRANDS))
    return (
        f"CASE WHEN {indian} THEN {UNIFORM_HOST_CAP} "
        f"WHEN {brands} THEN {UNIFORM_HOST_CAP} "
        f"ELSE {HARD_LIMIT_FOREIGN} END"
    )


def is_worthy_page(url: str, current_domain_page_count: int, cap: int | None = None) -> bool:
    """Whether a URL may enter the frontier at all.

    Applied here rather than only in the parser: a login token or an endless
    pagination loop is refused before the queue spends a fetch on it.
    """
    rule = _load_agent("03_parser_agent").is_worthy_page
    if cap is None:
        return rule(url, current_domain_page_count)
    return rule(url, current_domain_page_count, cap)


def in_crawl_scope(url: str, source_host: str, *, allow_global: bool = False) -> bool:
    """Whether a link belongs to the crawl.

    The crawl targets the Indian web: the source host itself, any registrable
    domain under an Indian public suffix (`.in`, `.gov.in`, `.nic.in`, `.ac.in`,
    `.res.in`, `.edu.in`, `.org.in`, `.co.in`), or a whitelisted Indian portal.

    `allow_global=True` adds a ring for ordinary global TLDs. It is now on by
    default, which makes this a general web crawler: the index is no longer
    India-only, and this ring is the largest spider-trap surface there is. It
    stays behind `ALLOW_GLOBAL_DOMAINS` so the decision remains reversible —
    set it to false for the previous India-only behaviour.
    """
    host = domain_of(url)
    if not host:
        return False
    if host in UNUSABLE_HOSTS:
        return False
    if host == source_host:
        return True
    if is_authoritative(host):
        return True
    # The classifier decides, not a name list. A target is followed when it
    # scores into a band; a discarded one never expands the graph, whatever
    # linked to it.
    # No referral context here on purpose: a referral lifts a domain's *rank*,
    # not its scope. Whether a foreign host is in the crawl at all is still
    # decided by ALLOW_GLOBAL_DOMAINS, or every government page that links
    # abroad would quietly turn global crawling back on.
    band = classify_domain_priority(url)
    if band == PRIORITY_DISCARD:
        return False
    if band <= PRIORITY_UTILITY:
        return True
    # A band-2 target is reachable, but not from another band-2 site: two
    # unremarkable sites linking to each other is precisely the random
    # third-party network this rule exists to stop. A verified source — a
    # government or academic portal, a bank — may still refer to one.
    # The *band*, not the queue priority: equal priority is about how soon a
    # URL is crawled, not about whether an unknown site may expand the graph.
    if classify_domain_priority(f"https://{source_host}") > PRIORITY_UTILITY:
        return False
    return allow_global and any(host.endswith(tld) for tld in GLOBAL_ALLOWED_TLDS)


def is_civic(host: str) -> bool:
    """An Indian public suffix: civic, academic and national infrastructure.

    These are what the index exists for, so they are the only domains that earn
    the first queue priority.
    """
    return any(host.endswith(suffix) for suffix in PRIORITY_SUFFIXES)


def is_whitelisted(host: str) -> bool:
    """A curated commercial or consumer portal that is allowed but not civic."""
    return any(host == domain or host.endswith(f".{domain}") for domain in WHITELISTED_DOMAINS)


def is_authoritative(host: str) -> bool:
    """In scope by curation: a civic domain or a whitelisted portal."""
    return is_civic(host) or is_whitelisted(host)


#: Hosts that are never worth a queue slot. Every one of them is a login wall,
#: a JavaScript shell, or both: the fetch returns a page with no readable text,
#: so the quality gate rejects it after spending a queue slot, a robots lookup
#: and a fetch. Turning on global crawling admitted them, which is why they
#: started appearing in the pending list.
#:
#: Matched on the registrable domain, so `x.com.evil.example` is unaffected.
UNUSABLE_HOSTS: frozenset[str] = frozenset(
    {
        "x.com",
        "twitter.com",
        "facebook.com",
        "instagram.com",
        "tiktok.com",
        "pinterest.com",
        "snapchat.com",
        "threads.net",
        "reddit.com",
    }
)

#: Domains the frontier must never let go quiet: every seed root plus the
#: whitelisted portals.
AUTHORITATIVE_DOMAINS: tuple[str, ...] = tuple(
    dict.fromkeys([domain_of(url) for url in SEED_URLS] + list(WHITELISTED_DOMAINS))
)


def parse_sitemap_locs(document: str) -> list[str]:
    """Every `<loc>` in a sitemap or sitemap index, in document order."""
    if not document:
        return []
    return [match.group(1).strip() for match in LOC_PATTERN.finditer(document)]


async def discover_sitemap_urls(
    base_url: str,
    client: Any,
    *,
    max_urls: int = SITEMAP_MAX_URLS_PER_DOMAIN,
    max_fetches: int = SITEMAP_MAX_FETCHES,
    allow_global: bool = False,
) -> list[str]:
    """Crawlable URLs from a domain's sitemap, bounded and in scope.

    A `sitemap_index.xml` does not list pages, it lists other sitemaps, so a
    `<loc>` that points at an `.xml` document is followed once (up to
    `max_fetches` in total) rather than being treated as a page.

    Everything here degrades to an empty list: a missing, blocked, gzipped or
    malformed sitemap is not an error, it just yields nothing and the frontier
    falls back to link discovery.
    """
    domain = domain_of(base_url)
    if not domain or client is None:
        return []

    candidates: list[str] = []
    fetches = 0

    for path in SITEMAP_PATHS:
        if fetches >= max_fetches:
            break
        try:
            target = safe_urljoin(base_url, path)
            if target is None:
                continue
            response = await client.get(target)
            fetches += 1
        except Exception as error:  # network shape is the fetcher's problem
            logger.debug("sitemap fetch failed for %s%s: %s", domain, path, error)
            continue

        if response.status_code != 200 or not response.text:
            continue

        for loc in parse_sitemap_locs(response.text):
            if loc.lower().endswith((".xml", ".xml.gz")):
                if fetches >= max_fetches:
                    continue
                try:
                    nested = await client.get(loc)
                    fetches += 1
                except Exception as error:
                    logger.debug("nested sitemap fetch failed for %s: %s", loc, error)
                    continue
                if nested.status_code == 200 and nested.text:
                    candidates.extend(parse_sitemap_locs(nested.text))
            else:
                candidates.append(loc)

        if candidates:
            break

    accepted: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        normalised = normalise_url(candidate)
        if not normalised or normalised in seen:
            continue
        if not is_crawlable(normalised):
            continue
        if not in_crawl_scope(normalised, domain, allow_global=allow_global):
            continue
        # The Indian shield: a foreign host has a hard ceiling of zero, so it
        # never reaches the queue.
        if not is_allowed_indian_domain(normalised):
            continue
        if not is_worthy_page(normalised, 0):
            continue
        seen.add(normalised)
        accepted.append(normalised)
        if len(accepted) >= max_urls:
            break

    return accepted


# ---------------------------------------------------------------------------
# Dynamic authority and sector classification
#
# No brand names. A domain is scored from what it structurally is — its suffix,
# its shape, and where the link came from — because a list of names is wrong the
# week after it is written and cannot cover the global web.
# ---------------------------------------------------------------------------

#: Bands, lowest first. 99 is "do not crawl".
PRIORITY_SOVEREIGN = 0
PRIORITY_UTILITY = 1
PRIORITY_ENTERPRISE = 2
PRIORITY_DISCARD = 99

#: Government and military suffixes, anywhere in the world.
#: Multi-part suffixes are listed explicitly: "karnataka.gov.in" does not end
#: with ".gov", so a single-part list silently misses every Indian government
#: domain — which is the whole point of the band.
SOVEREIGN_SUFFIXES: tuple[str, ...] = (
    ".gov", ".gov.in", ".gov.uk", ".gov.au", ".govt", ".gob", ".gouv", ".gc.ca",
    ".mil", ".mil.in", ".nic.in",
)

#: Higher education and research.
ACADEMIC_SUFFIXES: tuple[str, ...] = (
    ".edu", ".edu.in", ".ac.in", ".res.in", ".ac.uk", ".edu.au", ".ac.jp",
)

#: Stems that mark a banking, financial or payments institution. A stem is a
#: shape, not a brand: any bank in any country lands here.
FINANCIAL_STEMS: frozenset[str] = frozenset(
    {
        "bank", "banking", "finance", "financial", "fintech", "insurance",
        "mutualfund", "pension", "treasury", "securities", "exchange",
        "payments", "wallet", "credit", "lending",
    }
)

#: Suffixes that are themselves a sector.
FINANCIAL_SUFFIXES: tuple[str, ...] = (".bank", ".finance", ".insurance")

#: A registrable label longer than this is a phrase, and phrases in hostnames
#: are how keyword-stuffed SEO farms are built.
MAX_CLEAN_LABEL = 24
#: More hyphens than this in a label is the same signal.
MAX_LABEL_HYPHENS = 1


def _registrable_label(host: str) -> str:
    """The name a person would say: "karnataka" from karnataka.gov.in."""
    parts = [part for part in (host or "").lower().split(".") if part]
    if not parts:
        return ""
    if len(parts) >= 3 and parts[-2] in {"gov", "nic", "ac", "res", "co", "org", "edu", "com", "net"}:
        return parts[-3]
    return parts[-2] if len(parts) >= 2 else parts[0]


def looks_like_spam(host: str) -> bool:
    """Whether a hostname has the shape of a content farm rather than a site."""
    label = _registrable_label(host)
    if not label:
        return True
    if len(label) > MAX_CLEAN_LABEL:
        return True
    if label.count("-") > MAX_LABEL_HYPHENS:
        return True
    # A long run of digits is a generated host, not a name.
    return bool(re.search(r"\d{4,}", label))


def classify_domain_priority(domain: str, source_context: dict | None = None) -> int:
    """Score a domain into a crawl band, from its structure and its referrer.

    `source_context` carries what we know about the link: the band of the page
    that pointed here, and whether that page was a government one. An official
    portal vouching for a service provider is the strongest signal available
    without a list of names, so it is used as one.
    """
    host = domain_of(domain if "://" in (domain or "") else f"https://{domain}")
    if not host:
        return PRIORITY_DISCARD
    if host in UNUSABLE_HOSTS:
        return PRIORITY_DISCARD

    if any(host.endswith(suffix) for suffix in SOVEREIGN_SUFFIXES):
        return PRIORITY_SOVEREIGN
    if any(host.endswith(suffix) for suffix in ACADEMIC_SUFFIXES):
        return PRIORITY_SOVEREIGN

    # Checked before any referral: a keyword-stuffed host stays discarded even
    # when a government portal links to it, because the shape is the evidence.
    if looks_like_spam(host):
        return PRIORITY_DISCARD

    context = source_context or {}
    source_band = int(context.get("source_priority", PRIORITY_DISCARD))
    source_host = str(context.get("source_host") or "")

    # An authority referral: a government portal pointing at a service provider.
    if source_band == PRIORITY_SOVEREIGN and source_host and source_host != host:
        return PRIORITY_UTILITY

    if any(host.endswith(suffix) for suffix in FINANCIAL_SUFFIXES):
        return PRIORITY_UTILITY
    label = _registrable_label(host)
    if any(stem in label for stem in FINANCIAL_STEMS):
        return PRIORITY_UTILITY

    return PRIORITY_ENTERPRISE


#: The priority every legitimate domain is queued at. Government, news,
#: finance, tech, education and commerce share it: a queue that favours one
#: sector starves the rest, and a portal with 40 pending links then owns the
#: batch. Ranking quality is the search engine's job, not the queue's.
ENQUEUE_PRIORITY = 1


def priority_of(url: str) -> int:
    """The band for a URL, lower sorting first. 99 means do not crawl.

    The band still decides *whether* a URL is crawlable — the discard band is
    the anti-spam filter — but it no longer decides how soon. Every band that
    survives is queued at `ENQUEUE_PRIORITY`.
    """
    band = classify_domain_priority(url)
    if band == PRIORITY_DISCARD:
        return PRIORITY_DISCARD
    return ENQUEUE_PRIORITY


class FrontierAgent:
    """Reads and writes the crawl frontier."""

    def __init__(
        self,
        store: IndexStore,
        settings: Settings | None = None,
        client: Any | None = None,
    ) -> None:
        self._store = store
        self._settings = settings or get_settings()
        #: Shared httpx client for sitemap harvesting. Optional so the frontier
        #: can be exercised without a network.
        self._client = client
        self._harvested_at: dict[str, float] = {}

    async def enqueue(self, urls: list[str] | tuple[str, ...] | set[str]) -> int:
        """Queue URLs, priority first, skipping anything already known.

        Insert order is what makes priority real, so the list is sorted before
        it reaches the store rather than relying on the dequeue query.
        """
        candidates: list[FrontierItem] = []
        seen: set[str] = set()
        for url in urls:
            cleaned = (url or "").strip()
            if not cleaned.startswith(("http://", "https://")):
                continue
            if cleaned in seen:
                continue
            domain = domain_of(cleaned)
            if not domain:
                continue
            seen.add(cleaned)
            candidates.append(FrontierItem(cleaned, domain, priority_of(cleaned)))

        if not candidates:
            return 0

        pending = await self.depth()
        if pending >= MAX_PENDING_QUEUE:
            logger.debug(
                "frontier full (%d pending >= %d), dropping %d new URLs",
                pending,
                MAX_PENDING_QUEUE,
                len(candidates),
            )
            return 0

        # One call must not overshoot the cap: trim to the room that is left.
        capacity = MAX_PENDING_QUEUE - pending
        if len(candidates) > capacity:
            logger.debug(
                "frontier near capacity (%d left), keeping %d of %d URLs",
                capacity,
                capacity,
                len(candidates),
            )
            candidates = candidates[:capacity]

        candidates.sort(key=lambda item: (item.priority, len(item.url), item.url))

        # No pre-flight `known_urls` query: `enqueue_urls` is INSERT OR IGNORE
        # and reports the rows it actually inserted, so it already answers
        # "how many of these were new" in the one request it has to make
        # anyway. The extra read was a round trip against the rate limiter on
        # every batch, for an answer we were about to compute for free.
        added = await self._store.enqueue_urls([(item.url, item.domain) for item in candidates])
        if added:
            logger.info("frontier: queued %d new URLs (depth now %d)", added, await self.depth())
        return added

    def filter_links(
        self,
        links: list[str] | tuple[str, ...],
        source_url: str,
        *,
        allow_global: bool = False,
    ) -> list[str]:
        """The subset of a page's links that belongs in the frontier.

        Pure and synchronous: no database, no network. The orchestrator calls
        this per page and enqueues the aggregate once per batch.
        """
        source_host = domain_of(source_url)
        accepted: list[str] = []
        seen: set[str] = set()

        # Hoisted: normalising the source once instead of once per link.
        try:
            normalised_source = normalise_url(source_url)
        except Exception:
            normalised_source = ""

        for link in links:
            # Belt and braces. normalise_url() already refuses a bad port, but a
            # dirty href is page-supplied data and must never cost the batch.
            try:
                normalised = normalise_url(link)
            except Exception:
                continue
            if not normalised or normalised in seen:
                continue
            if normalised == normalised_source:
                continue
            if not is_crawlable(normalised):
                continue
            if not in_crawl_scope(normalised, source_host, allow_global=allow_global):
                continue
            if not is_allowed_indian_domain(normalised):
                continue
            if not is_worthy_page(normalised, 0):
                continue
            seen.add(normalised)
            accepted.append(normalised)

        return accepted

    async def discover(self, links: list[str] | tuple[str, ...], source_url: str) -> int:
        """Filter a page's links, drop hosts at their ceiling, queue the rest."""
        candidates = self.filter_links(links, source_url)
        if not candidates:
            return 0

        # The hard stop. A host that has reached its tier's ceiling contributes
        # no further page — the count is fetched once for the whole batch, never
        # once per URL.
        hosts = list({domain_of(url) for url in candidates})
        counts = await self._store.domain_page_counts(hosts)
        under_quota = [
            url for url in candidates
            if counts.get(domain_of(url), 0) < get_host_hard_limit(domain_of(url))
        ]
        if not under_quota:
            logger.info(
                "discovery from %s produced %d links, all at their host ceiling",
                source_url, len(candidates),
            )
            return 0
        return await self.enqueue(under_quota)

    async def next_batch(self, limit: int | None = None) -> list[QueuedUrl]:
        """The next batch of pending URLs, in the order the plan specifies."""
        size = limit or self._settings.crawl_batch_size
        return await self._store.pending_batch(size)

    async def depth(self) -> int:
        return await self._store.queue_depth()

    async def refill(self, minimum: int = 1) -> int:
        """Keep the frontier alive, and keep it diverse.

        Three stages, in order:

        1. queue any seed that has not been seen yet;
        2. if every seed is already indexed, return the stalest crawled URLs to
           `pending` once their cooldown has elapsed;
        3. if the queue has work but none of it comes from an authoritative
           domain, re-arm the stalest crawled authoritative URLs.

        Stage 2 is what stops the stall: with only stage 1, an exhausted seed
        list means `enqueue()` rejects every URL as already known, the queue
        stays empty, and the worker idles for good. Stage 3 is what stops the
        frontier drifting into nothing but one niche domain.

        Every stage respects the cooldown — re-enqueueing a seed that is
        already `processed` does nothing, because `enqueue()` rejects known
        URLs, so "force" has to mean "re-arm", not "insert again".
        """
        if await self.depth() >= minimum:
            if await self.has_authoritative_pending():
                return 0
            return await self._rearm_authoritative()

        # Discovery is for a thin frontier. With eighteen thousand URLs already
        # waiting, asking domains what else they publish spends requests and CPU
        # to make a backlog bigger — and the log line reads `urls_queued=0`,
        # which is the work having been pointless rather than the work being
        # finished.
        if await self.depth() >= self._settings.crawl_frontier_pause_above:
            logger.debug(
                "frontier expansion paused: %d URLs already pending (resumes below %d)",
                await self.depth(),
                self._settings.crawl_frontier_resume_below,
            )
            return 0

        # A thin frontier is the moment to ask a domain what it publishes,
        # rather than waiting to rediscover it one link at a time.
        harvested = await self.harvest_sitemap()
        if harvested:
            return harvested

        added = await self.enqueue(SEED_URLS)
        if added:
            return added

        rearmed = await self._store.rearm_processed(
            limit=self._settings.rearm_batch_size,
            cooldown_seconds=self._settings.rearm_cooldown_seconds,
        )
        if rearmed:
            logger.info(
                "frontier re-armed: %d previously crawled URLs returned to pending "
                "after a %ds cooldown",
                rearmed,
                self._settings.rearm_cooldown_seconds,
            )
        return rearmed

    async def harvest_sitemap(
        self,
        domains: tuple[str, ...] | None = None,
        *,
        force: bool = False,
    ) -> int:
        """Harvest eligible Indian-domain sitemaps concurrently and enqueue once.

        The low-water guard applies to opportunistic refill only. Explicitly
        discovered domains can bypass it, because a busy frontier must not
        prevent sitemap discovery. Network probes are bounded and gathered in
        parallel; the previous serial loop could spend several timeouts per
        domain and block a crawl batch for minutes. URLs are enqueued in one
        store call after all probes finish.
        """
        if self._client is None:
            return 0
        if not force and await self.depth() >= FRONTIER_LOW_WATER:
            return 0

        now = time.monotonic()
        eligible: list[str] = []
        for domain in dict.fromkeys(domains or AUTHORITATIVE_DOMAINS):
            if not domain or not is_authoritative(domain):
                continue
            last = self._harvested_at.get(domain)
            if last is not None and now - last < SITEMAP_COOLDOWN_SECONDS:
                continue
            # Record the attempt before awaiting network I/O so another caller
            # cannot schedule the same domain while this harvest is in flight.
            self._harvested_at[domain] = now
            eligible.append(domain)

        if not eligible:
            return 0

        semaphore = asyncio.Semaphore(SITEMAP_CONCURRENCY)

        async def harvest_one(domain: str) -> tuple[str, list[str]]:
            async with semaphore:
                try:
                    urls = await discover_sitemap_urls(f"https://{domain}/", self._client)
                    return domain, urls
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    logger.warning("sitemap harvest failed for %s: %s", domain, error)
                    return domain, []

        results = await asyncio.gather(*(harvest_one(domain) for domain in eligible))
        discovered: list[str] = []
        domains_with_urls = 0
        for _domain, urls in results:
            if urls:
                domains_with_urls += 1
                discovered.extend(urls)

        # Dedupe across sitemaps and perform a single bounded queue insert.
        discovered = list(dict.fromkeys(discovered))
        added = await self.enqueue(discovered) if discovered else 0
        logger.info(
            "sitemap harvest complete: domains_checked=%d domains_with_urls=%d "
            "urls_found=%d urls_queued=%d",
            len(eligible),
            domains_with_urls,
            len(discovered),
            added,
        )
        return added

    async def has_authoritative_pending(self) -> bool:
        """Is any authoritative domain waiting to be crawled?"""
        domains = await self._store.pending_domains()
        return any(is_authoritative(domain) for domain in domains)

    async def _rearm_authoritative(self) -> int:
        rearmed = await self._store.rearm_processed(
            limit=self._settings.rearm_batch_size,
            cooldown_seconds=self._settings.rearm_cooldown_seconds,
            domains=AUTHORITATIVE_DOMAINS,
        )
        if rearmed:
            logger.info(
                "frontier re-armed %d authoritative URLs (no seed or whitelisted "
                "domain had work waiting)",
                rearmed,
            )
        return rearmed


__all__ = [
    "AUTHORITATIVE_DOMAINS",
    "FRONTIER_LOW_WATER",
    "GLOBAL_ALLOWED_TLDS",
    "LOC_PATTERN",
    "SITEMAP_CONCURRENCY",
    "SITEMAP_COOLDOWN_SECONDS",
    "SITEMAP_MAX_FETCHES",
    "SITEMAP_MAX_URLS_PER_DOMAIN",
    "SITEMAP_PATHS",
    "TWO_PART_SUFFIXES",
    "discover_sitemap_urls",
    "parse_sitemap_locs",
    "BLOCKED_PATH_SEGMENTS",
    "TRAP_PATH_SUBSTRINGS",
    "UNUSABLE_HOSTS",
    "TRAP_RESOLVED_MARKERS",
    "FrontierAgent",
    "FrontierItem",
    "JUNK_EXTENSIONS",
    "MAX_PATH_DEPTH",
    "MAX_PENDING_QUEUE",
    "PRIORITY_SUFFIXES",
    "SEED_URLS",
    "GRID_QUERY_KEYS",
    "TRACKING_PARAMS",
    "WHITELISTED_DOMAINS",
    "domain_of",
    "safe_urlparse",
    "in_crawl_scope",
    "is_authoritative",
    "is_civic",
    "is_whitelisted",
    "is_crawlable",
    "normalise_url",
    "priority_of",
]


# ---------------------------------------------------------------------------
# Contract
#
# This agent's rules as data. `audit_contract()` checks them against the live
# values above and reports breaches to the supervisor (agent 14); it fails
# when a constant is edited into a state that breaks its own rule.
# ---------------------------------------------------------------------------

from app.agents import _contract as _contract_rules

CONTRACT = {
    "agent": "01_frontier_agent",
    "reports_to": _contract_rules.SUPERVISOR,
    "rules": [
        _contract_rules.Rule("PRIORITY_SUFFIXES", globals().get("PRIORITY_SUFFIXES"), _contract_rules.has_items(1), "PRIORITY_SUFFIXES must satisfy has_items(1)"),
        _contract_rules.Rule("RESERVED_SUFFIXES", globals().get("RESERVED_SUFFIXES"), _contract_rules.has_items(1), "RESERVED_SUFFIXES must satisfy has_items(1)"),
    ],
}

audit_contract = _contract_rules.make_audit_contract(__name__, CONTRACT)
telemetry = _contract_rules.make_telemetry(__name__, CONTRACT)
