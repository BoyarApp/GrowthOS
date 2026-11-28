import hashlib
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree

from .errors import IntelligenceError, UnsafeSource
from .safe_fetch import SafeFetcher, validate_url


class PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.description = ""
        self.lang = ""
        self.headings: list[str] = []
        self.links: list[dict] = []
        self.text: list[str] = []
        self.image_count = 0
        self.images_without_alt = 0
        self.canonical = ""
        self.structured_data_count = 0
        self._ignore = 0
        self._title = False
        self._heading = False

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag in {"script", "style", "noscript", "template"}:
            self._ignore += 1
        if tag == "script" and values.get("type") == "application/ld+json":
            self.structured_data_count += 1
        if tag == "html":
            self.lang = values.get("lang", "") or ""
        if tag == "title":
            self._title = True
        if tag in {"h1", "h2", "h3"}:
            self._heading = True
        if tag == "meta" and (values.get("name") or "").lower() == "description":
            self.description = values.get("content", "") or ""
        if tag == "link" and values.get("rel") == "canonical":
            self.canonical = values.get("href", "") or ""
        if tag == "a" and values.get("href"):
            self.links.append({"href": values["href"]})
        if tag == "img":
            self.image_count += 1
            if "alt" not in values:
                self.images_without_alt += 1

    def handle_endtag(self, tag):
        if tag in {"script", "style", "noscript", "template"}:
            self._ignore = max(0, self._ignore - 1)
        if tag == "title":
            self._title = False
        if tag in {"h1", "h2", "h3"}:
            self._heading = False

    def handle_data(self, data):
        if self._ignore:
            return
        value = re.sub(r"\s+", " ", data).strip()
        if not value:
            return
        if self._title:
            self.title += value
        elif self._heading:
            self.headings.append(value)
        self.text.append(value)


def parse_page(text: str) -> PageParser:
    parser = PageParser()
    parser.feed(text)
    return parser


async def audit_website(fetcher: SafeFetcher, url: str) -> dict:
    await fetcher.check_robots(url)
    result = await fetcher.fetch(url)
    parser = parse_page(result.text)
    checks = [
        ("https", urlsplit(result.url).scheme == "https", "Serve the website over HTTPS.", result.url),
        ("title", bool(parser.title.strip()), "Provide a descriptive page title.", parser.title[:200]),
        (
            "description",
            bool(parser.description.strip()),
            "Add a relevant meta description.",
            parser.description[:500],
        ),
        ("headings", bool(parser.headings), "Use descriptive page headings.", parser.headings[:8]),
        ("language", bool(parser.lang), "Declare the document language.", parser.lang),
        (
            "image_alt",
            parser.images_without_alt == 0,
            "Add useful alternative text to images.",
            {"images": parser.image_count, "missing_alt": parser.images_without_alt},
        ),
        ("canonical", bool(parser.canonical), "Declare the intended canonical URL.", parser.canonical),
        (
            "structured_data",
            parser.structured_data_count > 0,
            "Consider appropriate factual structured data.",
            parser.structured_data_count,
        ),
    ]
    visible = " ".join(parser.text)
    evidence = result.evidence() | {"kind": "website_audit", "robots_checked": True}
    return {
        "score": round(sum(item[1] for item in checks) / len(checks) * 100),
        "score_definition": "Percentage of eight observable technical/content checks passed; not a ranking prediction.",
        "checks": [
            {"id": k, "passed": passed, "recommendation": rec, "observed": observed}
            for k, passed, rec, observed in checks
        ],
        "brand": {
            "name": parser.title[:200] or urlsplit(result.url).hostname,
            "description": parser.description[:2000],
            "website": result.url,
            "headings": parser.headings[:20],
            "visible_text": visible[:18000],
        },
        "evidence": [evidence],
        "limitations": [
            "Single retrieved page; no private analytics, keyword volume or search-ranking measurement.",
            "JavaScript-only content is not rendered by this text crawler.",
        ],
        "usage": {"network_requests": 2, "model_requests": 0},
    }


def _clean_text(text: str) -> str:
    return " ".join(parse_page(text).text)


def parse_feed(text: str, base_url: str) -> list[dict]:
    # Reject declarations rather than allowing expansion of untrusted XML entities.
    if re.search(r"<!\s*(DOCTYPE|ENTITY)", text, flags=re.I):
        raise UnsafeSource("XML entities and document type declarations are forbidden.")
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError as exc:
        raise IntelligenceError("Source feed is not valid XML.") from exc
    items = []
    for node in root.iter():
        if node.tag.split("}")[-1] not in {"item", "entry"}:
            continue
        fields = {}
        for child in node:
            name = child.tag.split("}")[-1]
            value = "".join(child.itertext()).strip()
            if name == "link":
                value = child.attrib.get("href", value)
            fields.setdefault(name, value)
        link = urljoin(base_url, fields.get("link", base_url))
        try:
            validate_url(link)
        except UnsafeSource:
            continue
        items.append(
            {
                "title": _clean_text(fields.get("title", ""))[:400],
                "text": _clean_text(
                    fields.get("description", fields.get("summary", fields.get("content", "")))
                )[:3000],
                "url": link,
                "published_at": fields.get("pubDate", fields.get("published", fields.get("updated"))),
            }
        )
        if len(items) >= 100:
            break
    return items


async def research_sources(
    fetcher: SafeFetcher, sources: list[dict], query: str, max_sources: int = 12
) -> dict:
    if len(sources) > max_sources:
        raise IntelligenceError(f"At most {max_sources} sources may be researched at once.")
    if not query.strip() or len(query) > 2000:
        raise IntelligenceError("Research query must contain 1–2000 characters.")
    tokens = set(re.findall(r"[\w-]{3,}", query.lower()))
    results, failures, evidence = [], [], []
    for source in sources:
        url = str(source.get("url", ""))
        if source.get("authorized") is not True:
            failures.append(
                {
                    "url": url,
                    "code": "authorization_required",
                    "message": "Record source permission before research.",
                }
            )
            continue
        try:
            await fetcher.check_robots(url)
            fetched = await fetcher.fetch(url)
            ev = fetched.evidence() | {
                "permission_basis": str(source.get("permission_basis", "Customer-authorized source"))[:500]
            }
            evidence.append(ev)
            kind = source.get("kind", "website")
            if kind in {"rss", "atom", "feed"} or "xml" in fetched.content_type:
                candidates = parse_feed(fetched.text, fetched.url)
            else:
                page = parse_page(fetched.text)
                candidates = [
                    {
                        "title": page.title,
                        "text": " ".join(page.text)[:6000],
                        "url": fetched.url,
                        "published_at": None,
                    }
                ]
            for item in candidates:
                haystack = (item["title"] + " " + item["text"]).lower()
                matches = sorted(token for token in tokens if token in haystack)
                if tokens and not matches:
                    continue
                results.append(
                    item
                    | {
                        "id": hashlib.sha256(item["url"].encode()).hexdigest()[:24],
                        "source_url": fetched.url,
                        "source_sha256": ev["sha256"],
                        "retrieved_at": ev["retrieved_at"],
                        "matched_terms": matches,
                        "relevance": round(len(matches) / max(1, len(tokens)), 3),
                    }
                )
        except IntelligenceError as exc:
            failures.append({"url": url, "code": exc.code, "message": str(exc)})
    unique = {item["url"]: item for item in results}
    ordered = sorted(unique.values(), key=lambda item: item["relevance"], reverse=True)[:100]
    return {
        "query": query,
        "results": ordered,
        "evidence": evidence,
        "source_errors": failures,
        "coverage": "Only the authorized sources supplied; not comprehensive web or social search.",
        "usage": {"network_requests_upper_bound": 2 * len(sources), "model_requests": 0},
    }


def rank_opportunities(items: list[dict], objective: str) -> dict:
    """Transparent evidence scoring. A score is a ranking heuristic, not purchase probability."""
    tokens = set(re.findall(r"[\w-]{3,}", objective.lower()))
    ranked = []
    for item in items[:200]:
        if not item.get("url") or not item.get("source_sha256") or not item.get("retrieved_at"):
            continue
        text = str(item.get("title", "")) + " " + str(item.get("text", ""))
        lower = text.lower()
        matches = [token for token in tokens if token in lower]
        relevance = len(matches) / max(1, len(tokens))
        signals = [
            signal
            for signal in ["looking for", "need help", "recommend", "seeking", "request for", "budget"]
            if signal in lower
        ]
        score = min(100, round(65 * relevance + min(25, len(signals) * 10) + 10))
        ranked.append(
            item
            | {
                "score": score,
                "score_basis": {
                    "relevance": round(relevance, 3),
                    "intent_phrases": signals,
                    "source_evidence_present": True,
                },
                "recommended_action": "Review context and channel permission before engaging.",
            }
        )
    return {
        "opportunities": sorted(ranked, key=lambda x: x["score"], reverse=True),
        "score_definition": "Heuristic relevance + explicit intent phrases + provenance. Not conversion probability.",
    }
