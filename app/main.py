from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, HttpUrl


app = FastAPI(title="GEO Analyzer MVP")

app.mount("/static", StaticFiles(directory="app/static"), name="static")
templates = Jinja2Templates(directory="app/templates")


class AnalyzeRequest(BaseModel):
    url: HttpUrl


class FetchResult(BaseModel):
    url: str
    final_url: str
    status_code: int
    content_type: Optional[str] = None
    html: str


@dataclass
class Suggestion:
    key: str
    title: str
    severity: str  # info | warn | critical
    why: str
    how: str


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_http_url(url: str) -> bool:
    try:
        p = urlparse(url)
        return p.scheme in {"http", "https"} and bool(p.netloc)
    except Exception:
        return False


async def fetch_html(url: str) -> FetchResult:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }

    timeout = httpx.Timeout(connect=10.0, read=20.0, write=10.0, pool=10.0)
    async with httpx.AsyncClient(
        headers=headers,
        follow_redirects=True,
        timeout=timeout,
    ) as client:
        resp = await client.get(str(url))

    ct = resp.headers.get("content-type")
    html = resp.text or ""

    return FetchResult(
        url=str(url),
        final_url=str(resp.url),
        status_code=resp.status_code,
        content_type=ct,
        html=html,
    )


def _soup_from_html(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "lxml")


def _clean_soup_for_text(soup: BeautifulSoup) -> None:
    for t in soup(["script", "style", "noscript", "svg"]):
        t.decompose()


def _get_meta(soup: BeautifulSoup, name: str) -> Optional[str]:
    tag = soup.find("meta", attrs={"name": name})
    if tag and tag.get("content"):
        return str(tag.get("content")).strip() or None
    return None


def _get_meta_property(soup: BeautifulSoup, prop: str) -> Optional[str]:
    tag = soup.find("meta", attrs={"property": prop})
    if tag and tag.get("content"):
        return str(tag.get("content")).strip() or None
    return None


def _get_link_rel(soup: BeautifulSoup, rel: str) -> Optional[str]:
    tag = soup.find("link", attrs={"rel": re.compile(rf"\\b{re.escape(rel)}\\b", re.I)})
    if tag and tag.get("href"):
        return str(tag.get("href")).strip() or None
    return None


def _extract_jsonld(soup: BeautifulSoup) -> List[Any]:
    out: List[Any] = []
    for s in soup.find_all("script", attrs={"type": re.compile("ld\\+json", re.I)}):
        raw = s.get_text("\n", strip=True)
        if not raw:
            continue
        try:
            data = json.loads(raw)
            out.append(data)
        except Exception:
            continue
    return out


def _flatten_jsonld_types(item: Any) -> List[str]:
    types: List[str] = []

    def walk(x: Any) -> None:
        if isinstance(x, dict):
            t = x.get("@type")
            if isinstance(t, str):
                types.append(t)
            elif isinstance(t, list):
                for tt in t:
                    if isinstance(tt, str):
                        types.append(tt)
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for xx in x:
                walk(xx)

    walk(item)
    return list(dict.fromkeys(types))


def _pick_main_container(soup: BeautifulSoup):
    for sel in ["main", "article", "[role=main]", "#content", ".content", "#main", ".main"]:
        node = soup.select_one(sel)
        if node:
            return node
    return soup.body or soup


def _extract_text_and_structure(soup: BeautifulSoup) -> Dict[str, Any]:
    _clean_soup_for_text(soup)
    main = _pick_main_container(soup)

    paragraphs = [p.get_text(" ", strip=True) for p in main.find_all("p")]
    paragraphs = [p for p in paragraphs if p]

    lists = []
    for ul in main.find_all(["ul", "ol"]):
        items = [li.get_text(" ", strip=True) for li in ul.find_all("li")]
        items = [i for i in items if i]
        if items:
            lists.append(items)

    text = main.get_text("\n", strip=True)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    joined = "\n".join(lines)

    words = re.findall(r"[\u4e00-\u9fff]|[A-Za-z0-9]+", joined)
    word_count = len(words)

    headings = []
    for level in range(1, 7):
        for h in main.find_all(f"h{level}"):
            t = h.get_text(" ", strip=True)
            if t:
                headings.append({"level": level, "text": t})

    return {
        "text": joined,
        "word_count": word_count,
        "paragraphs": paragraphs,
        "lists": lists,
        "headings": headings,
    }


def _detect_qa_patterns(paragraphs: List[str]) -> Dict[str, Any]:
    qa_pairs: List[Tuple[str, str]] = []

    q_re = re.compile(r"^(Q|问|问题)[:：\\s]+(.+)$", re.I)
    a_re = re.compile(r"^(A|答|回答)[:：\\s]+(.+)$", re.I)

    pending_q: Optional[str] = None
    for p in paragraphs:
        qm = q_re.match(p)
        if qm:
            pending_q = qm.group(2).strip()
            continue
        am = a_re.match(p)
        if am and pending_q:
            qa_pairs.append((pending_q, am.group(2).strip()))
            pending_q = None

    return {"count": len(qa_pairs), "pairs": qa_pairs[:8]}


def _extract_citation_candidates(text: str) -> List[str]:
    candidates: List[str] = []
    for line in text.splitlines():
        ln = line.strip()
        if not ln:
            continue
        if len(ln) < 25 or len(ln) > 220:
            continue
        if re.search(r"\\d", ln) or re.search(r"(是|指|定义|means|refers to|defined as)\\b", ln, re.I):
            candidates.append(ln)
        if len(candidates) >= 10:
            break
    return candidates


def _count_outbound_links(soup: BeautifulSoup, final_url: str) -> int:
    try:
        host = urlparse(final_url).netloc
    except Exception:
        host = ""

    count = 0
    for a in soup.find_all("a"):
        href = a.get("href")
        if not href or not _is_http_url(href):
            continue
        try:
            if urlparse(href).netloc and urlparse(href).netloc != host:
                count += 1
        except Exception:
            continue
    return count


def _score_and_suggest(analysis: Dict[str, Any]) -> Tuple[int, List[Suggestion], Dict[str, Any]]:
    score = 100
    suggestions: List[Suggestion] = []

    def add(key: str, title: str, severity: str, penalty: int, why: str, how: str) -> None:
        nonlocal score
        score -= penalty
        suggestions.append(Suggestion(key=key, title=title, severity=severity, why=why, how=how))

    title = analysis.get("title")
    meta_desc = analysis.get("meta_description")
    canonical = analysis.get("canonical")
    h1_count = analysis.get("h1_count", 0)
    word_count = analysis.get("content", {}).get("word_count", 0)
    paragraphs = analysis.get("content", {}).get("paragraphs", [])
    lists = analysis.get("content", {}).get("lists", [])
    jsonld_types = analysis.get("jsonld_types", [])
    qa = analysis.get("qa", {})
    citation_candidates = analysis.get("citation_candidates", [])
    outbound_links = analysis.get("outbound_links", 0)
    author = analysis.get("author")
    published_time = analysis.get("published_time")

    if not title or len(title) < 10:
        add(
            "title_missing_or_short",
            "Title 过短或缺失",
            "critical",
            12,
            "答案引擎常用 title 做主题归因与摘要锚点，过短/缺失会降低可理解性。",
            "建议 15-60 字符，包含核心实体/主题 + 价值主张。",
        )

    if not meta_desc or len(meta_desc) < 50:
        add(
            "meta_description_missing_or_short",
            "Meta Description 过短或缺失",
            "warn",
            6,
            "虽然不直接决定引用，但常影响抓取摘要与意图匹配。",
            "写清：对象是谁、解决什么问题、关键数据/差异点（约 80-160 字符）。",
        )

    if not canonical:
        add(
            "canonical_missing",
            "Canonical 缺失",
            "info",
            2,
            "同内容多 URL 会稀释信号，影响答案引擎选择权威版本。",
            "为页面添加 <link rel=\"canonical\"> 指向首选 URL。",
        )

    if h1_count == 0:
        add(
            "h1_missing",
            "缺少 H1",
            "critical",
            10,
            "缺少明确主题标题会降低信息结构可解析性。",
            "添加唯一 H1，并确保与 title 主题一致。",
        )
    elif h1_count > 1:
        add(
            "multiple_h1",
            "存在多个 H1",
            "warn",
            4,
            "多个主标题可能让主题聚焦变弱。",
            "保留一个主 H1，其余改为 H2/H3。",
        )

    if word_count < 300:
        add(
            "content_too_short",
            "正文信息量偏少",
            "warn",
            8,
            "答案引擎更偏好可验证、信息密度高的内容，过短难覆盖子问题与约束条件。",
            "补充：定义/边界/步骤/对比/示例/常见误区，并增加可引用的短段落。",
        )

    if paragraphs:
        long_para = max((len(p) for p in paragraphs), default=0)
        if long_para > 260:
            add(
                "paragraphs_too_long",
                "段落偏长，影响摘要与引用",
                "info",
                2,
                "答案引擎更容易从短段落/列表提取要点。",
                "将长段落拆成 2-4 句；关键结论独立成段或使用列表。",
            )

    list_items = sum(len(x) for x in lists)
    if list_items < 5 and word_count >= 500:
        add(
            "not_enough_lists",
            "列表/要点结构偏少",
            "info",
            2,
            "结构化要点更利于生成式引擎快速抽取与重组。",
            "在关键章节增加 bullet：步骤、对比项、结论、注意事项。",
        )

    if not citation_candidates:
        add(
            "few_citable_snippets",
            "缺少可直接引用的短结论/定义句",
            "warn",
            6,
            "答案引擎倾向引用清晰的定义句、数据点、约束条件。",
            "为每个核心概念写 1-2 句“X 是…/用于…/适用于…”并配上数字/条件。",
        )

    has_faq_schema = any(t.lower() == "faqpage" for t in [str(x) for x in jsonld_types])
    if qa.get("count", 0) >= 2 and not has_faq_schema:
        add(
            "faq_without_schema",
            "检测到 FAQ 文本，但缺少 FAQPage 结构化数据",
            "info",
            2,
            "FAQ Schema 有助于答案引擎识别问答对并提升引用一致性。",
            "为 FAQ 区块添加 JSON-LD 的 FAQPage（保持问题/答案与页面一致）。",
        )

    if qa.get("count", 0) == 0:
        add(
            "missing_faq_section",
            "缺少 FAQ（常见问题）模块",
            "info",
            3,
            "FAQ 可以覆盖长尾问题，增强答案引擎对意图与边界条件的理解。",
            "补 5-8 个高频问题：定义、成本、步骤、适用场景、对比、误区。",
        )

    if not author:
        add(
            "missing_author",
            "缺少作者信息（E-E-A-T 信号）",
            "info",
            2,
            "作者/机构信息可提升可信度与可归因性。",
            "增加作者署名、作者简介、机构信息与联系方式/关于页面链接。",
        )

    if not published_time:
        add(
            "missing_publish_time",
            "缺少发布日期/更新时间",
            "info",
            2,
            "答案引擎更偏好可时效判断的内容。",
            "在页面显著位置标注发布日期与最近更新时间（并可加入 Article schema）。",
        )

    if outbound_links == 0 and word_count >= 400:
        add(
            "no_outbound_links",
            "缺少外部引用/来源链接",
            "info",
            2,
            "适当引用权威来源可提升可验证性。",
            "为关键数据点添加 1-3 个权威出处链接（政府/标准/论文/头部机构）。",
        )

    score = max(0, min(100, score))

    breakdown = {
        "content": {
            "word_count": word_count,
            "paragraphs": len(paragraphs),
            "list_items": list_items,
            "citable_snippets": len(citation_candidates),
        },
        "structure": {
            "h1_count": h1_count,
            "has_faq_schema": has_faq_schema,
            "jsonld_types": jsonld_types,
        },
        "trust": {
            "author": bool(author),
            "published_time": bool(published_time),
            "outbound_links": outbound_links,
        },
    }

    return score, suggestions, breakdown


def analyze_html(fetch: FetchResult) -> Dict[str, Any]:
    soup = _soup_from_html(fetch.html)

    title = (soup.title.get_text(" ", strip=True) if soup.title else None) or None
    meta_desc = _get_meta(soup, "description")
    robots = _get_meta(soup, "robots")
    canonical = _get_link_rel(soup, "canonical")

    og_title = _get_meta_property(soup, "og:title")
    og_desc = _get_meta_property(soup, "og:description")

    jsonld = _extract_jsonld(soup)
    types: List[str] = []
    for item in jsonld:
        types.extend(_flatten_jsonld_types(item))
    types = list(dict.fromkeys(types))

    content = _extract_text_and_structure(soup)
    headings = content.get("headings", [])
    h1_count = sum(1 for h in headings if h.get("level") == 1)

    qa = _detect_qa_patterns(content.get("paragraphs", []))
    citation_candidates = _extract_citation_candidates(content.get("text", ""))

    # 轻量 E-E-A-T 信号（启发式）
    author = _get_meta(soup, "author") or _get_meta_property(soup, "article:author")
    published_time = _get_meta_property(soup, "article:published_time") or _get_meta_property(
        soup, "og:article:published_time"
    )

    outbound_links = _count_outbound_links(soup, fetch.final_url)

    analysis: Dict[str, Any] = {
        "fetched_at": _now_iso(),
        "url": fetch.url,
        "final_url": fetch.final_url,
        "status_code": fetch.status_code,
        "content_type": fetch.content_type,
        "title": title,
        "meta_description": meta_desc,
        "robots": robots,
        "canonical": canonical,
        "og_title": og_title,
        "og_description": og_desc,
        "jsonld_types": types,
        "h1_count": h1_count,
        "author": author,
        "published_time": published_time,
        "outbound_links": outbound_links,
        "qa": qa,
        "citation_candidates": citation_candidates,
        "content": content,
    }

    score, suggestions, breakdown = _score_and_suggest(analysis)
    analysis["geo_score"] = score
    analysis["breakdown"] = breakdown
    analysis["suggestions"] = [asdict(s) for s in suggestions]

    # 控制输出体积：正文只保留前 4000 字符用于 UI
    text = analysis.get("content", {}).get("text", "")
    analysis["content_preview"] = text[:4000]

    return analysis


@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    return templates.TemplateResponse(
        "index.html",
        {
            "request": request,
            "report": None,
            "error": None,
        },
    )


@app.post("/analyze", response_class=HTMLResponse)
async def analyze(request: Request, url: str = Form(...)):
    if not _is_http_url(url):
        return templates.TemplateResponse(
            "index.html",
            {
                "request": request,
                "report": None,
                "error": "URL 必须以 http(s):// 开头，并且包含域名。",
            },
        )

    try:
        fetch = await fetch_html(url)
        if fetch.status_code >= 400:
            return templates.TemplateResponse(
                "index.html",
                {
                    "request": request,
                    "report": None,
                    "error": f"抓取失败：HTTP {fetch.status_code}（可能被拦截/需要验证码）",
                },
            )

        report = analyze_html(fetch)
        return templates.TemplateResponse(
            "index.html",
            {
                "request": request,
                "report": report,
                "error": None,
            },
        )
    except Exception as e:
        return templates.TemplateResponse(
            "index.html",
            {
                "request": request,
                "report": None,
                "error": f"分析异常：{type(e).__name__}: {e}",
            },
        )


@app.post("/api/analyze", response_class=JSONResponse)
async def api_analyze(payload: AnalyzeRequest):
    fetch = await fetch_html(str(payload.url))
    if fetch.status_code >= 400:
        return JSONResponse(
            {
                "error": f"fetch_failed: HTTP {fetch.status_code}",
                "url": fetch.url,
                "final_url": fetch.final_url,
                "status_code": fetch.status_code,
            },
            status_code=400,
        )

    report = analyze_html(fetch)
    return JSONResponse(report)
