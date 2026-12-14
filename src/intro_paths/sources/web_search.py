"""Гибридный Read-Only источник веб-поиска для MCP-сервера.

Приоритет провайдеров (с изоляцией секретов на стороне MCP):
1. Tavily (если задан `TAVILY_API_KEY` в окружении MCP-сервера);
2. Brave Search (если задан `BRAVE_SEARCH_API_KEY`);
3. Бесплатный стек без ключей: DuckDuckGo Instant Answer API + Wikipedia/Wikimedia REST API;
4. Запасной офлайн-снимок (`data/demo/web_snapshots/`) для вымышленных демо-целей,
   режима `snapshot`, `INTRO_PATHS_OFFLINE=1` или при недоступности сети.

Безопасность:
- Фиксированный allowlist HTTPS-эндпоинтов (анти-SSRF, никаких произвольных URL).
- Санитизация сниппетов (удаление HTML-тегов, bidi/zero-width символов, ограничение длины).
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from ..normalize import normalize_org
from .http import HttpClient, HttpError

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")
_BIDI_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")

ALLOWED_SEARCH_HOSTS = frozenset(
    {
        "api.tavily.com",
        "api.search.brave.com",
        "api.duckduckgo.com",
        "en.wikipedia.org",
    }
)


def _clean_snippet(text: str, max_len: int = 400) -> str:
    no_html = _HTML_TAG_RE.sub(" ", text or "")
    no_bidi = _BIDI_RE.sub("", no_html)
    collapsed = _WHITESPACE_RE.sub(" ", no_bidi).strip()
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max_len - 1].rstrip() + "…"


def _domain_of(url: str) -> str:
    try:
        return urlparse(url).netloc.lower()
    except ValueError:
        return ""


@dataclass(frozen=True)
class WebSearchHit:
    title: str
    snippet: str
    source_domain: str
    url: str = ""
    published_at: str = ""
    provider: str = ""


@dataclass
class WebSearchResult:
    query: str
    provider: str
    hits: list[WebSearchHit] = field(default_factory=list)
    cached: bool = False
    note: str = ""

    def to_mcp_payload(self) -> dict[str, Any]:
        """Формат для MCP-ответа: разделяет чистые факты и `citations` (защита от EchoLeak)."""
        return {
            "query": self.query,
            "provider": self.provider,
            "found": len(self.hits),
            "note": self.note,
            "items": [
                {
                    "title": h.title,
                    "snippet": h.snippet,
                    "source_domain": h.source_domain,
                    "published_at": h.published_at,
                }
                for h in self.hits
            ],
            "citations": [
                {
                    "title": h.title,
                    "source_domain": h.source_domain,
                    "url": h.url,
                }
                for h in self.hits
                if h.url
            ],
        }


class SnapshotWebSearchSource:
    """Офлайн-снимки веб-разведки из `data/demo/web_snapshots/*.json`."""

    def __init__(self, snapshots_dir: str | Path) -> None:
        self.dir = Path(snapshots_dir)

    def search(self, query: str, *, topic: str = "news", max_results: int = 3) -> WebSearchResult | None:
        if not self.dir.exists():
            return None
        q_norm = normalize_org(query)
        q_tokens = {tok for tok in re.findall(r"[a-zа-яё0-9]+", query.lower()) if len(tok) >= 3}
        for path in sorted(self.dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            target_name = str(data.get("target", ""))
            t_norm = normalize_org(target_name)
            aliases = [normalize_org(a) for a in (data.get("aliases") or [])]
            matched = bool(
                (t_norm and (t_norm in q_norm or q_norm in t_norm))
                or any(a and (a in q_norm or q_norm in a) for a in aliases)
                or (t_norm and set(t_norm.split()) <= q_tokens)
            )
            if not matched:
                continue
            raw_hits = data.get("hits") or []
            hits = [
                WebSearchHit(
                    title=_clean_snippet(str(h.get("title", "")), 140),
                    snippet=_clean_snippet(str(h.get("snippet", "")), 400),
                    source_domain=str(h.get("source_domain") or _domain_of(str(h.get("url", "")))),
                    url=str(h.get("url", "")),
                    published_at=str(h.get("published_at", "")),
                    provider="snapshot",
                )
                for h in raw_hits[:max_results]
            ]
            return WebSearchResult(
                query=query,
                provider="snapshot",
                hits=hits,
                cached=True,
                note=str(data.get("note") or "Офлайн-снимок веб-разведки"),
            )
        return None


class HybridWebSearchSource:
    """Гибридный веб-поиск: Tavily / Brave -> DuckDuckGo + Wikipedia -> Snapshot fallback."""

    def __init__(
        self,
        *,
        http: HttpClient | None = None,
        snapshots: SnapshotWebSearchSource | None = None,
        mode: str = "live",  # live | snapshot | disabled
        env: dict[str, str] | None = None,
    ) -> None:
        self.http = http or HttpClient(
            user_agent="intro-paths-mcp/1.0",
            min_interval=0.25,
            cache_dir=Path("data") / ".cache" / "web_search",
            retries=2,
            timeout=10.0,
        )
        self.snapshots = snapshots
        self.mode = mode
        self._env = os.environ if env is None else env

    def _is_fictional_snapshot(self, query: str) -> WebSearchResult | None:
        if self.snapshots is None or not self.snapshots.dir.exists():
            return None
        q_norm = normalize_org(query)
        for path in sorted(self.snapshots.dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not data.get("fictional"):
                continue
            t_norm = normalize_org(str(data.get("target", "")))
            if t_norm and (t_norm in q_norm or q_norm in t_norm):
                return self.snapshots.search(query)
        return None

    def _search_tavily(self, query: str, *, topic: str, max_results: int) -> WebSearchResult | None:
        api_key = (self._env.get("TAVILY_API_KEY") or "").strip()
        if not api_key:
            return None
        url = "https://api.tavily.com/search"
        assert urlparse(url).netloc in ALLOWED_SEARCH_HOSTS
        resp = self.http.session.post(
            url,
            json={
                "api_key": api_key,
                "query": query,
                "topic": "news" if topic == "news" else "general",
                "max_results": max_results,
                "include_answer": False,
            },
            timeout=self.http.timeout,
        )
        if resp.status_code != 200:
            raise HttpError(f"Tavily HTTP {resp.status_code}")
        data = resp.json()
        hits = []
        for item in (data.get("results") or [])[:max_results]:
            item_url = str(item.get("url", ""))
            hits.append(
                WebSearchHit(
                    title=_clean_snippet(str(item.get("title", "")), 140),
                    snippet=_clean_snippet(str(item.get("content", "")), 400),
                    source_domain=_domain_of(item_url),
                    url=item_url,
                    published_at=str(item.get("published_date", "")),
                    provider="tavily",
                )
            )
        return WebSearchResult(query=query, provider="tavily", hits=hits)

    def _search_brave(self, query: str, *, max_results: int) -> WebSearchResult | None:
        api_key = (self._env.get("BRAVE_SEARCH_API_KEY") or "").strip()
        if not api_key:
            return None
        url = "https://api.search.brave.com/res/v1/web/search"
        assert urlparse(url).netloc in ALLOWED_SEARCH_HOSTS
        resp = self.http.session.get(
            url,
            params={"q": query, "count": max_results},
            headers={"Accept": "application/json", "X-Subscription-Token": api_key},
            timeout=self.http.timeout,
        )
        if resp.status_code != 200:
            raise HttpError(f"Brave Search HTTP {resp.status_code}")
        data = resp.json()
        hits = []
        for item in ((data.get("web") or {}).get("results") or [])[:max_results]:
            item_url = str(item.get("url", ""))
            hits.append(
                WebSearchHit(
                    title=_clean_snippet(str(item.get("title", "")), 140),
                    snippet=_clean_snippet(str(item.get("description", "")), 400),
                    source_domain=_domain_of(item_url),
                    url=item_url,
                    published_at=str(item.get("age", "")),
                    provider="brave",
                )
            )
        return WebSearchResult(query=query, provider="brave", hits=hits)

    def _search_ddg_and_wiki(self, query: str, *, max_results: int) -> WebSearchResult:
        hits: list[WebSearchHit] = []
        # 1. DuckDuckGo Instant Answer JSON API (без ключа)
        try:
            ddg_url = "https://api.duckduckgo.com/"
            assert urlparse(ddg_url).netloc in ALLOWED_SEARCH_HOSTS
            ddg = self.http.get_json(
                ddg_url,
                params={"q": query, "format": "json", "no_html": "1", "skip_disambig": "1"},
            )
            if isinstance(ddg, dict):
                abstract = _clean_snippet(str(ddg.get("AbstractText") or ""))
                abstract_url = str(ddg.get("AbstractURL") or "")
                heading = _clean_snippet(str(ddg.get("Heading") or query), 140)
                if abstract:
                    hits.append(
                        WebSearchHit(
                            title=heading,
                            snippet=abstract,
                            source_domain=_domain_of(abstract_url) or "duckduckgo.com",
                            url=abstract_url,
                            provider="duckduckgo",
                        )
                    )
                for topic_item in ddg.get("RelatedTopics") or []:
                    if len(hits) >= max_results:
                        break
                    if isinstance(topic_item, dict) and topic_item.get("Text"):
                        t_url = str(topic_item.get("FirstURL") or "")
                        hits.append(
                            WebSearchHit(
                                title=_clean_snippet(str(topic_item.get("Text")), 90),
                                snippet=_clean_snippet(str(topic_item.get("Text")), 300),
                                source_domain=_domain_of(t_url) or "duckduckgo.com",
                                url=t_url,
                                provider="duckduckgo",
                            )
                        )
        except (HttpError, ValueError, TypeError):
            pass

        # 2. Wikipedia OpenSearch + Summary API (без ключа)
        if len(hits) < max_results:
            try:
                wiki_api = "https://en.wikipedia.org/w/api.php"
                assert urlparse(wiki_api).netloc in ALLOWED_SEARCH_HOSTS
                open_res = self.http.get_json(
                    wiki_api,
                    params={"action": "opensearch", "search": query, "limit": max_results, "format": "json"},
                )
                if isinstance(open_res, list) and len(open_res) >= 4:
                    titles = open_res[1] or []
                    descs = open_res[2] or []
                    urls = open_res[3] or []
                    for title, desc, w_url in zip(titles, descs, urls):
                        if len(hits) >= max_results:
                            break
                        snippet = _clean_snippet(str(desc))
                        if not snippet:
                            try:
                                sum_url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{quote(str(title))}"
                                summary = self.http.get_json(sum_url)
                                snippet = _clean_snippet(str((summary or {}).get("extract") or ""))
                            except (HttpError, ValueError, TypeError):
                                snippet = str(title)
                        if snippet:
                            hits.append(
                                WebSearchHit(
                                    title=_clean_snippet(str(title), 140),
                                    snippet=snippet,
                                    source_domain="en.wikipedia.org",
                                    url=str(w_url),
                                    provider="wikipedia",
                                )
                            )
            except (HttpError, ValueError, TypeError):
                pass

        return WebSearchResult(query=query, provider="duckduckgo+wikipedia", hits=hits[:max_results])

    def search(self, query: str, *, topic: str = "news", max_results: int = 3) -> WebSearchResult:
        if self.mode == "disabled":
            return WebSearchResult(query=query, provider="disabled", hits=[], note="Веб-поиск отключён политикой.")

        forced_offline = (self._env.get("INTRO_PATHS_OFFLINE") or "").strip().lower() in ("1", "true", "yes")
        if self.mode == "snapshot" or forced_offline:
            if self.snapshots:
                snap = self.snapshots.search(query, topic=topic, max_results=max_results)
                if snap is not None:
                    return snap
            return WebSearchResult(query=query, provider="snapshot", hits=[], note="Офлайн-снимок не найден.")

        # Вымышленные демо-цели (Contoso, Northwind и т.д.) не уходят в реальный веб-поиск.
        fictional = self._is_fictional_snapshot(query)
        if fictional is not None:
            return fictional

        # Пробуем платные/ключевые провайдеры -> бесплатный стек -> запасной снимок.
        for fn in (
            lambda: self._search_tavily(query, topic=topic, max_results=max_results),
            lambda: self._search_brave(query, max_results=max_results),
        ):
            try:
                res = fn()
                if res is not None and res.hits:
                    return res
            except (HttpError, ValueError, TypeError, OSError):
                continue

        free_res = self._search_ddg_and_wiki(query, max_results=max_results)
        if free_res.hits:
            return free_res

        if self.snapshots:
            snap = self.snapshots.search(query, topic=topic, max_results=max_results)
            if snap is not None:
                return snap

        return WebSearchResult(
            query=query,
            provider="duckduckgo+wikipedia",
            hits=[],
            note="Свежих результатов веб-поиска не найдено; используйте данные сети и SEC/OpenAlex.",
        )
