"""检查 WebFetch 的目标 URL，获取页面并提取可读文本。缓存截断前的纯文本，可按请求进一步提取，最后限制返回长度。"""

from __future__ import annotations

from ..utf16 import utf16_clip
from .fetch_cache import FetchedPage, getCachedPage, setCachedFetch
from .fetch_extract import PageExtraction
from .schema import objectSchema, parameter
from .ssrf import blockedUrlReason
from .types import Tool, ToolArgs, ToolContext
from .web_feed import parseFeed
from .web_network import fetchWeb
from .web_page import htmlToText
from .web_response import SourceRestriction, responseUrl


def truncateText(text: str, maximum: int) -> str:
    return utf16_clip(text, maximum, "\n…(已截断)")


async def readWebPage(url: str, ctx: ToolContext) -> FetchedPage | str:
    reason = blockedUrlReason(url)
    if reason:
        return f"Error: Fetch denied ({reason})" if ctx.lang == "en" else f"Error: 拒绝抓取({reason})"
    cached = getCachedPage(url)
    if cached is not None:
        return cached
    try:
        response = await ctx.webAccess.request(url, ctx.fetchImpl or fetchWeb, signal=ctx.signal)
    except Exception as error:
        detail = "抓取超时(30s)" if isinstance(error, TimeoutError) else str(error)
        return f"Error: Fetch failed ({detail})" if ctx.lang == "en" else f"Error: 抓取失败({detail})"
    if isinstance(response, SourceRestriction):
        return response.describe(ctx.lang)
    final_url = responseUrl(response, url)
    if not response.is_success:
        return (f"Error: Fetch failed HTTP {response.status_code} ({final_url})" if ctx.lang == "en"
                else f"Error: 抓取失败 HTTP {response.status_code}（{final_url}）")
    try:
        feed = parseFeed(response.content, final_url, response.headers.get("content-type", ""))
    except ValueError:
        return (f"Error: Invalid publisher feed ({final_url})" if ctx.lang == "en"
                else f"Error: 订阅源格式无效（{final_url}）")
    text = "\n\n".join(item.render() for item in feed.articles) if feed else htmlToText(response.text, final_url)
    page = FetchedPage(text, final_url, response.status_code, feed)
    setCachedFetch(url, page)
    return page


async def _handler(args: ToolArgs, ctx: ToolContext) -> str:
    page = await readWebPage(args["url"], ctx)
    if isinstance(page, str):
        return page
    text = page.text
    maximum = args.get("max_chars", 20000)
    heading = "Page opened" if ctx.lang == "en" else "已读取网页"
    if args.get("prompt") and ctx.extractFromPage is not None:
        try:
            answer = await ctx.extractFromPage(text, args["prompt"])
            if isinstance(answer, str):
                answer = PageExtraction("found" if answer.strip() else "unconfirmed", answer)
        except Exception:
            answer = PageExtraction("unconfirmed", "")
        if answer.status == "found":
            heading = "Requested information found" if ctx.lang == "en" else "已提取所需信息"
        elif answer.status == "not_found":
            heading = ("Error: Page opened, requested information not found" if ctx.lang == "en"
                       else "Error: 页面已打开，但未找到所需信息")
        else:
            heading = ("Error: Page opened, extraction could not be verified" if ctx.lang == "en"
                       else "Error: 页面已打开，但无法确认提取结果")
        text = answer.text
    elif page.feed:
        text, shown = page.feed.render_within(maximum)
        total = len(page.feed.articles)
        count = str(total) if shown == total else f"{shown}/{total}"
        label = f"{count} articles" if ctx.lang == "en" else f"{count} 篇文章"
        heading = f"{page.feed.kind} · {label}"
        if not shown and total:
            heading = "Error: " + heading
            text = "Increase max_chars to show a whole entry." if ctx.lang == "en" else "请调高 max_chars 以读取完整条目。"
    body = truncateText(text, maximum)
    return f"{heading}\n{page.url} (HTTP {page.status})\n\n{body}"


_SCHEMA = objectSchema({
    "url": {"type": "string", "format": "uri", "description": "要抓取的 http(s) URL"},
    "max_chars": parameter("integer", "正文的字符上限，不含来源与状态，默认 20000", minimum=100),
    "prompt": parameter("string", "按此指令从抓到的页面里提取相关内容,返回提取结果而非整页;不传则返回整页纯文本(默认行为)"),
}, ["url"])

DESCRIPTION = (
    "读取公开网页正文和文章链接，RSS/Atom 按条目返回标题、地址与日期。可选 prompt 提取所需信息。验证、访问拒绝、限流或信息缺失"
    "时会说明原因。当前来源受限时可改查其他发布方的公开订阅源。max_chars 默认 20000。请求超时 30 秒，拒绝本机及内网目标。"
)
DESCRIPTION_EN = (
    "Fetch a public URL and extract text from the HTML. Use max_chars to bound the "
    "text, with 20,000 by default, or provide an extraction request for specific "
    "information. Requests have a 30-second timeout and reject local, private, and "
    "cloud metadata targets. Article links and RSS/Atom entries are preserved. Restricted sources and missing evidence are reported."
)

fetchUrlTool = Tool(name="WebFetch", description=DESCRIPTION, descriptionEn=DESCRIPTION_EN,
                    schema=_SCHEMA, capability="network", handler=_handler)
