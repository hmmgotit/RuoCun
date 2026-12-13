"""网页搜索受限时，按新闻请求从发布方订阅源选取可核对的条目。"""

from __future__ import annotations

import re
from datetime import date, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from .fetch_url import readWebPage
from .types import ToolContext
from .web_feed import Article

_AI_FEEDS = (
    ("TechCrunch", "https://techcrunch.com/category/artificial-intelligence/feed/"),
    ("The Verge", "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml"),
)
_GENERAL_FEED = ("BBC News", "https://feeds.bbci.co.uk/news/rss.xml")
_NEWS = re.compile(r"新闻|快讯|资讯|头条|报道|最新消息|\b(news|headlines?|announcements?)\b", re.I)
_TECH = re.compile(r"人工智能|科技|\b(ai|tech|technology|artificial intelligence)\b", re.I)
_SITE = re.compile(r"\bsite:([\w.-]+)", re.I)
_GENERIC_ZH = re.compile(r"人工智能|最新消息|发布了什么|有哪些|有什么|科技|今天|今日|最新|新闻|快讯|资讯|头条|报道|消息|重大|主要|全球|关于|的")
_GENERIC_EN = set("ai artificial intelligence tech technology latest recent news headlines headline today major "
                  "announcement announcements breaking top the a an of in on for and global world".split())


def _article_day(article: Article) -> date | None:
    try:
        stamp = datetime.fromisoformat(article.date)
    except ValueError:
        try:
            stamp = parsedate_to_datetime(article.date)
        except (TypeError, ValueError, OverflowError):
            return None
    try:
        return stamp.astimezone().date()
    except (OSError, ValueError, OverflowError):
        return None


def _feeds(query: str) -> tuple[tuple[str, str], ...]:
    sites = tuple("." + site.removeprefix("www.") for site in _SITE.findall(query.lower()))
    if sites:
        # 补上域名边界，完整主机名与子域名可以共用一次后缀匹配。
        return tuple((name, url) for name, url in (*_AI_FEEDS, _GENERAL_FEED)
                     if ("." + (urlsplit(url).hostname or "").removeprefix("www.")).endswith(sites))
    return _AI_FEEDS if _TECH.search(query) else (_GENERAL_FEED,)


async def newsFallback(query: str, maximum: int, reason: str, ctx: ToolContext) -> str:
    sources = _feeds(query)
    if not _NEWS.search(query) or not sources or ctx.signal.is_set():
        return reason
    terms = set(re.findall(r"[\w]+", _GENERIC_ZH.sub(" ", _SITE.sub("", query)).casefold())) - _GENERIC_EN
    today = datetime.now().astimezone().date() if re.search(r"今天|今日|\btoday\b", query, re.I) else None
    checked: list[str] = []
    for name, url in sources:
        if ctx.signal.is_set():
            break
        page = await readWebPage(url, ctx)
        if isinstance(page, str):
            checked.append(f"{name}: {page.removeprefix('Error: ')}")
            continue
        if page.feed is None:
            checked.append(f"{name}: " + ("not a feed" if ctx.lang == "en" else "未取得订阅数据"))
            continue
        articles = [item for item in page.feed.articles
                    if all(term in item.title.casefold() for term in terms)
                    and (today is None or _article_day(item) == today)][:maximum]
        if not articles:
            checked.append(f"{name}: " + ("0 matching entries" if ctx.lang == "en" else "0 条匹配"))
            continue
        cause = reason.removeprefix("Error: ")
        short = cause.split(" (", 1)[0].split("（", 1)[0]
        if ctx.lang == "en":
            heading = f"Publisher feed · {name} · {len(articles)} articles · DuckDuckGo {short.removeprefix('Source ')}"
            scope = "Coverage: recent entries in this publisher feed."
        else:
            heading = f"订阅源补充 · {name} · {len(articles)} 篇文章 · DuckDuckGo {short.removeprefix('来源')}"
            scope = "范围为此发布方订阅源中的近期条目。"
        body = "\n\n".join(f"{index}. {article.render()}" for index, article in enumerate(articles, start=1))
        history = "\n" + " | ".join(checked) if checked else ""
        return f"{heading}\n{page.url} (HTTP {page.status})\n{cause}{history}\n{scope}\n\n{body}"
    details = " | ".join(checked)
    return reason + "\n" + ("Publisher feeds checked: " if ctx.lang == "en" else "订阅源核对结果：") + details
