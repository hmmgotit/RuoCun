"""调用 DuckDuckGo 的网页搜索接口，解析 HTML 中的结果并整理标题、地址和摘要。"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from urllib.parse import quote, unquote

from .news_search import newsFallback
from .schema import objectSchema, parameter
from .types import Tool, ToolArgs, ToolContext
from .web_network import fetchWeb
from .web_response import SourceRestriction


def stripTags(text: str) -> str:
    text = re.sub(r"<[^>]+>", "", text)
    for pattern, value in (("&amp;", "&"), ("&#x27;|&#39;", "'"), ("&quot;", '"')):
        text = re.sub(pattern, lambda _: value, text, flags=re.I)
    return re.sub(r"\s+", " ", text).strip()


def decodeDdgUrl(href: str) -> str:
    match = re.search(r"[?&]uddg=([^&]+)", href)
    if match:
        try:
            if re.search(r"%(?![0-9a-f]{2})", match[1], flags=re.I):
                return href
            return unquote(match[1], errors="strict")
        except UnicodeError:
            return href
    return "https:" + href if href.startswith("//") else href


class _SearchPage(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.results: list[list[str]] = []
        self.empty = False
        self.capture: tuple[str, int] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        fields = dict(attrs)
        classes = (fields.get("class") or "").split()
        if "no-results" in classes or "no-results__message" in classes:
            self.empty = True
        if tag == "a" and "result__a" in classes:
            self.capture = None
            href = decodeDdgUrl(fields.get("href") or "")
            if href.startswith(("https://", "http://")):
                self.results.append(["", href, ""])
                self.capture = (tag, 0)
        elif "result__snippet" in classes and self.results:
            self.capture = (tag, 2)

    def handle_data(self, data: str) -> None:
        if self.capture:
            self.results[-1][self.capture[1]] += data

    def handle_endtag(self, tag: str) -> None:
        if self.capture and tag == self.capture[0]:
            self.capture = None


def parseSearchResults(html: str, maximum: int = 5, lang: str = "zh") -> str:
    page = _SearchPage()
    page.feed(html)
    results = []
    for index, (title, url, snippet) in enumerate(page.results[:maximum], start=1):
        results.append(f"{index}. {' '.join(title.split())}\n   {url}\n   {' '.join(snippet.split())}".rstrip())
    if results:
        return "\n\n".join(results)
    if page.empty:
        return "(No search results)" if lang == "en" else "(无搜索结果)"
    return ("Error: Unrecognized search page (DuckDuckGo)" if lang == "en"
            else "Error: 搜索页面格式未识别（DuckDuckGo）")


async def _handler(args: ToolArgs, ctx: ToolContext) -> str:
    query, maximum = args["query"], args.get("max_results", 5)
    url = "https://html.duckduckgo.com/html/?q=" + quote(query, safe="-_.!~*'()")
    try:
        response = await ctx.webAccess.request(url, ctx.fetchImpl or fetchWeb, headers={"User-Agent": "Mozilla/5.0"},
                                               signal=ctx.signal)
    except Exception as error:
        detail = "搜索超时(30s)" if isinstance(error, TimeoutError) else str(error)
        reason = f"Error: Search failed ({detail})" if ctx.lang == "en" else f"Error: 搜索失败({detail})"
        return await newsFallback(query, maximum, reason, ctx)
    if isinstance(response, SourceRestriction):
        return await newsFallback(query, maximum, response.describe(ctx.lang), ctx)
    if not response.is_success:
        reason = (f"Error: Search failed HTTP {response.status_code}" if ctx.lang == "en"
                  else f"Error: 搜索失败 HTTP {response.status_code}")
        return await newsFallback(query, maximum, reason, ctx)
    results = parseSearchResults(response.text, maximum, ctx.lang)
    if results.startswith("Error:"):
        return await newsFallback(query, maximum, results, ctx)
    return results


_SCHEMA = objectSchema({
    "query": parameter("string", "搜索关键词"),
    "max_results": parameter("integer", "返回结果数,默认 5", minimum=1, maximum=10),
}, ["query"])

DESCRIPTION = (
    "通过 DuckDuckGo 查找网页，返回标题、地址和摘要。max_results 默认 5、最多 10；请求最多等待 30 秒。需要引用或核对时用 "
    "WebFetch 打开结果。新闻搜索受限时会尝试匹配发布方公开订阅源，并给出来源及覆盖范围。"
)
DESCRIPTION_EN = (
    "Search DuckDuckGo for pages and get their titles, URLs, and snippets. max_results "
    "defaults to five and is capped at ten. Requests time out after 30 seconds. Open a "
    "result with WebFetch to verify it before citing it. For blocked news searches, matching publisher feeds are labeled explicitly."
)

webSearchTool = Tool(name="WebSearch", description=DESCRIPTION, descriptionEn=DESCRIPTION_EN,
                     schema=_SCHEMA, capability="network", handler=_handler)
