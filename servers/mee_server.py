#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生态环境部标准文本（www.mee.gov.cn/ywgz/fgbz/bz/）本地 MCP 服务器。

纯 Python 标准库实现，stdio JSON-RPC 2.0。工具：
  mee_search    检索生态环境标准（按标准号/名称/类别，或浏览最新标准）
  mee_check     检查标准是否存在 + 详情 + 是否提供附件下载
  mee_download  下载站点公开提供的标准 PDF/DOC 附件

数据源：生态环境部「生态环境标准 → 标准文本」栏目
（https://www.mee.gov.cn/ywgz/fgbz/bz/bzwb/），公开只读，无需登录/API Key。
"""

import hashlib
import http.cookiejar
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from mcp_common import env_config_dir, env_workspace, run_stdio_server

try:  # 与服务器同目录的共享落盘工具
    from fs_utils import (
        close_quietly,
        flush_and_fsync,
        remove_quietly,
        replace_with_retry,
        unique_part_path,
    )
except ImportError:  # 以包/自定义 loader 导入时兜底
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from fs_utils import (
        close_quietly,
        flush_and_fsync,
        remove_quietly,
        replace_with_retry,
        unique_part_path,
    )

SERVER_FILE = Path(__file__).resolve()
WORKSPACE = Path(env_workspace(SERVER_FILE.parent.parent))
CONFIG_DIR = Path(env_config_dir(WORKSPACE / "config"))
CONFIG_PATH = CONFIG_DIR / "mee.json"

DEFAULT_CONFIG = {
    "base_url": "https://www.mee.gov.cn",
    "search_channelid": 270514,
    "timeout_seconds": 60,
    "download_timeout_seconds": 300,
    "default_output_dir": "standards/mee",
    "max_download_mb": 300,
    "request_interval_ms": 400,
    "user_agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "accept_language": "zh-CN,zh;q=0.9",
}

STD_SECTION = "/ywgz/fgbz/bz/bzwb"
BZW_ROOT = "/ywgz/fgbz/bz/bzwb/"
CATEGORIES = {
    "shjbh": "水环境保护",
    "dqhjbh": "大气环境保护",
    "wlhj": "环境噪声与振动",
    "trhj": "土壤环境保护",
    "gthw": "固体废物与化学品环境污染控制",
    "hxxhj": "核辐射与电磁辐射环境保护",
    "stzl": "生态环境保护",
    "hp": "环境影响评价",
    "pwxk": "排污许可",
    "other": "其他环境保护标准",
    "wrfzjszc": "污染防治技术政策",
    "kxxjszn": "可行技术指南",
    "jcffbz": "环境监测方法标准及监测规范",
}
CATEGORY_BY_NAME = {name: slug for slug, name in CATEGORIES.items()}
CATEGORY_MAP = CATEGORIES  # backwards-friendly alias

CODE_RE = re.compile(
    r"([A-Z]{2,6}(?:/[A-Z]{1,2})?\s*\d+(?:\.\d+)*(?:\s*[—–\-−]\s*\d{4}))"
)
DASHES = "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\uff0d\ufe58\ufe63"
TRANSLATE = {ord(ch): "-" for ch in DASHES}
TRANSLATE[ord("\uff0f")] = "/"

TOOLS = [
    {
        "name": "mee_search",
        "description": (
            "在生态环境部「标准文本」栏目检索生态环境标准（HJ、GB 等）。"
            "按标准号/名称走站内检索；也可按类别浏览该类别列表（如 环境监测方法标准及监测规范），"
            "或留空关键词+类别返回最新标准。返回标准号、名称、实施日期、详情页 URL 等。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "keyword": {
                    "type": "string",
                    "description": "标准号（如 HJ 1494、HJ 1494—2026）或名称关键词；可为空（配合 category）",
                },
                "category": {
                    "type": "string",
                    "description": (
                        "可选：类别 slug 或中文名，如 jcffbz / 环境监测方法标准及监测规范、"
                        "shjbh / 水环境保护、dqhjbh / 大气环境保护、trhj / 土壤环境保护、"
                        "gthw / 固体废物与化学品环境污染控制、hp / 环境影响评价、pwxk / 排污许可 等"
                    ),
                },
                "page": {"type": "integer", "minimum": 1, "default": 1, "description": "页码"},
                "page_size": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "default": 10,
                    "description": "按关键词检索时站点固定每页约 10 条；按类别浏览时每页 15 条。返回时本地截断",
                },
            },
            "required": ["keyword"],
        },
    },
    {
        "name": "mee_check",
        "description": (
            "检查某个生态环境标准是否存在，并返回详情：标准号、名称、英文名称、实施日期、"
            "类别、替代关系、详情页 URL、附件列表（PDF/DOC）以及站点是否提供附件下载。"
            "支持标准号、名称、详情页 URL。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "标准号（如 HJ 77.3—2026）、名称（如 水质 电导率的测定）或详情页 URL",
                }
            },
            "required": ["query"],
        },
    },
    {
        "name": "mee_download",
        "description": (
            "下载生态环境部标准文本页面公开提供的标准附件（通常为 PDF，也可能是 DOC）。"
            "无附件时返回站点情况；文件名优先用站点 Content-Disposition，否则用「标准号 + 名称」生成，"
            "默认保存到 workspace/standards/mee/。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "标准号、精确名称或详情页 URL"},
                "attachment_index": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 0,
                    "description": "页面有多个附件时选择第几个（从 0 开始，默认 0）",
                },
                "output_dir": {"type": "string", "description": "可选：覆盖默认保存目录"},
                "overwrite": {"type": "boolean", "default": False, "description": "目标文件已存在时是否覆盖"},
            },
            "required": ["query"],
        },
    },
]


class SiteError(Exception):
    pass


class ToolInputError(Exception):
    pass


def log(message):
    print("[mee] " + str(message), file=sys.stderr, flush=True)


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict):
            cfg.update(raw)
    except FileNotFoundError:
        pass
    except Exception as exc:
        log("读取配置失败，使用默认值: %s" % exc)
    cfg["base_url"] = str(cfg.get("base_url") or DEFAULT_CONFIG["base_url"]).rstrip("/")
    out = str(cfg.get("default_output_dir") or DEFAULT_CONFIG["default_output_dir"])
    if not os.path.isabs(out):
        out = str(WORKSPACE / out)
    cfg["default_output_dir"] = os.path.normpath(out)
    return cfg


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

_cookie_jar = http.cookiejar.CookieJar()
_opener = None


def get_opener(cfg):
    global _opener
    if _opener is None:
        _opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(_cookie_jar)
        )
    _opener.addheaders = [
        ("User-Agent", str(cfg.get("user_agent") or DEFAULT_CONFIG["user_agent"])),
        ("Accept", "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"),
        ("Accept-Language", str(cfg.get("accept_language") or "zh-CN,zh;q=0.9")),
    ]
    return _opener


def _sleep(cfg):
    try:
        ms = int(cfg.get("request_interval_ms") or 0)
    except Exception:
        ms = 0
    if ms > 0:
        time.sleep(ms / 1000.0)


def http_open(cfg, url, referer=None, timeout=None):
    headers = {}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    to = float(timeout if timeout is not None else cfg.get("timeout_seconds", 60))
    try:
        resp = get_opener(cfg).open(req, timeout=to)
    except urllib.error.HTTPError as exc:
        raise SiteError("站点返回 HTTP %s：%s" % (exc.code, url))
    except urllib.error.URLError as exc:
        raise SiteError("网络无法访问站点：%s" % exc.reason)
    except TimeoutError:
        raise SiteError("访问站点超时：%s" % url)
    _sleep(cfg)
    return resp


def http_get_text(cfg, url, referer=None):
    resp = http_open(cfg, url, referer=referer)
    return resp.read().decode("utf-8", "replace")


# ---------------------------------------------------------------------------
# 文本 / 编号
# ---------------------------------------------------------------------------

def _nfkc(text):
    return unicodedata.normalize("NFKC", str(text or ""))


def strip_tags(fragment):
    text = re.sub(r"<[^>]+>", " ", fragment or "")
    text = (
        text.replace("&nbsp;", " ")
        .replace("&ensp;", " ")
        .replace("&amp;", "&")
        .replace("&quot;", '"')
        .replace("&#39;", "'")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
    )
    return re.sub(r"\s+", " ", text).strip()


def normalize_code(value):
    text = _nfkc(value).translate(TRANSLATE).upper()
    text = re.sub(r"\s+", "", text)
    # 截掉「代替/部分代替」等关系描述
    text = re.split(r"代替", text)[0]
    return text.strip()


def clean_code_display(value):
    """保留站点展示风格，但去掉「代替…」尾部。"""
    text = strip_tags(value)
    return re.split(r"部分代替|代替", text)[0].strip()


def extract_code(text):
    m = CODE_RE.search(text or "")
    if not m:
        return ""
    return m.group(1).strip()


def _split_relation(full_code_text):
    text = clean_code_display(full_code_text)
    raw = strip_tags(full_code_text)
    m = re.search(r"(部分代替|代替)(.*)$", raw)
    relation = (m.group(1) + m.group(2)).strip() if m else ""
    return text, relation


def is_code_like(value):
    text = normalize_code(value)
    return bool(re.match(r"^[A-Z]{2,6}(?:/[A-Z]{1,2})?\d", text))


def date_part(text):
    m = re.search(r"(\d{4}-\d{2}-\d{2})", str(text or ""))
    return m.group(1) if m else ""


def year_of(code):
    m = re.search(r"-(\d{4})$", normalize_code(code))
    return int(m.group(1)) if m else 0


def category_from_url(url):
    m = re.search(r"/bzwb/([a-z]+)/", str(url or ""))
    if not m:
        return ""
    return m.group(1)


def category_name(slug):
    return CATEGORIES.get(slug, slug)


def resolve_category(value):
    if not value:
        return ""
    text = _nfkc(value).strip()
    if text in CATEGORIES:
        return text
    if text in CATEGORY_BY_NAME:
        return CATEGORY_BY_NAME[text]
    lowered = text.lower()
    if lowered in CATEGORIES:
        return lowered
    for name, slug in CATEGORY_BY_NAME.items():
        if name and name in text:
            return slug
    raise ToolInputError(
        "未知类别：%s；可用 slug 或中文名：%s"
        % (value, "、".join("%s(%s)" % (name, slug) for slug, name in CATEGORIES.items()))
    )


# ---------------------------------------------------------------------------
# 站内检索（TRS WAS5）
# ---------------------------------------------------------------------------

def _search_url(cfg, keyword, page):
    channelid = str(cfg.get("search_channelid") or 270514)
    query = urllib.parse.urlencode(
        {"channelid": channelid, "searchword": keyword, "page": int(page)}
    )
    return cfg["base_url"] + "/was5/web/search?" + query


def _parse_search_html(html):
    total = 0
    pages = 0
    m = re.search(r'id="count_temp"[^>]*value="(\d+)"', html)
    if m:
        total = int(m.group(1))
    m = re.search(r'id="countPage"[^>]*value="(\d+)"', html)
    if m:
        pages = int(m.group(1))
    items = []
    for block in re.findall(r'<li class="li">(.*?)</li>', html, re.S):
        href = re.search(r'href="([^"]+)"', block)
        title_m = re.search(r'<h2[^>]*>(.*?)</h2>', block, re.S)
        date_m = re.search(r'<span class="span">\s*([\d-]+)', block)
        snip_m = re.search(r'<p class="p">(.*?)</p>', block, re.S)
        if not href:
            continue
        title_html = title_m.group(1) if title_m else ""
        title_html = re.sub(r"<em[^>]*>.*?</em>", "", title_html, flags=re.S)
        title = strip_tags(title_html)
        snippet = strip_tags(snip_m.group(1)) if snip_m else ""
        url = href.group(1).strip()
        if url.startswith("//"):
            url = "https:" + url
        elif url.startswith("/"):
            url = "https://www.mee.gov.cn" + url
        items.append(
            {
                "url": url,
                "title": title,
                "implement_date": date_m.group(1) if date_m else "",
                "snippet": snippet,
                "code": extract_code(title + " " + snippet),
                "category": category_from_url(url),
                "category_name": category_name(category_from_url(url)),
            }
        )
    return {"total": total, "pages": pages, "items": items}


def _search_variants(query):
    raw = _nfkc(query).translate(TRANSLATE).strip()
    raw = re.sub(r"\s+", " ", raw)
    variants = []

    def add(value):
        value = (value or "").strip()
        if value and value not in variants:
            variants.append(value)

    add(raw)
    add(re.search(r"[A-Za-z]{2,6}(?:/[A-Za-z]{1,2})?\d", raw) and re.sub(
        r"([A-Za-z]{2,6}(?:/[A-Za-z]{1,2})?)\s*(\d)", r"\1 \2", raw
    ) or "")
    add(raw.replace("—", "-").replace("–", "-"))
    # 中文多词查询：追加最长词兜底（站内检索对空格是 AND，容易 0 命中）
    tokens = [t for t in re.split(r"[\s,，、;；]+", raw) if t]
    if len(tokens) > 1:
        add(max(tokens, key=len))
    return variants


def search_site(cfg, keyword, page=1):
    last = None
    for variant in _search_variants(keyword):
        html = http_get_text(cfg, _search_url(cfg, variant, page))
        parsed = _parse_search_html(html)
        parsed["keyword_used"] = variant
        last = parsed
        if parsed["total"] > 0:
            return parsed
    return last or {"total": 0, "pages": 0, "items": [], "keyword_used": keyword}


# ---------------------------------------------------------------------------
# 类别浏览
# ---------------------------------------------------------------------------

def _list_page_url(base_dir, page):
    if page <= 1:
        return base_dir if base_dir.endswith("/") else base_dir + "/"
    return urllib.parse.urljoin(base_dir if base_dir.endswith("/") else base_dir + "/", "index_%d.shtml" % (page - 1))


def browse_category(cfg, slug, page=1):
    base = cfg["base_url"] + BZW_ROOT + slug + "/"
    html = http_get_text(cfg, base, referer=cfg["base_url"] + BZW_ROOT)
    redirect = re.search(r'http-equiv="refresh"\s+content="\s*0;url=([^"]+)"', html, re.I)
    if redirect:
        base = urllib.parse.urljoin(base, redirect.group(1).strip())
        html = http_get_text(cfg, base, referer=cfg["base_url"] + BZW_ROOT)
    page_url = _list_page_url(base, page)
    if page > 1:
        html = http_get_text(cfg, page_url, referer=base)
    pages_m = re.search(r"var countPage = (\d+)", html)
    pages = int(pages_m.group(1)) if pages_m else 1
    items = []
    for block in re.findall(r"<li[^>]*>(.*?)</li>", html, re.S):
        a = re.search(r'<a[^>]+href="([^"]*t\d{8}_\d+\.shtml)"[^>]*>(.*?)</a>', block, re.S)
        if not a:
            continue
        url = urllib.parse.urljoin(page_url, a.group(1))
        title = strip_tags(a.group(2))
        date_m = re.search(r"<span>\s*([\d-]+)\s*实施", block)
        items.append(
            {
                "url": url,
                "title": title,
                "implement_date": date_m.group(1) if date_m else "",
                "snippet": "",
                "code": extract_code(title),
                "category": slug,
                "category_name": category_name(slug),
            }
        )
    return {"total": pages * 15 if items else 0, "pages": pages, "items": items, "keyword_used": ""}


# ---------------------------------------------------------------------------
# 详情页
# ---------------------------------------------------------------------------

ATTACH_RE = re.compile(
    r'href=["\']([^"\']+\.(?:pdf|docx?|wps|zip))["\']', re.I
)


def fetch_detail(cfg, url):
    html = http_get_text(cfg, url, referer=cfg["base_url"] + BZW_ROOT)
    name_m = re.search(r'<h2 class="neiright_Title t1">(.*?)</h2>', html, re.S)
    if not name_m:
        return {"found": False, "url": url, "note": "页面未包含标准详情结构"}
    name = strip_tags(name_m.group(1))
    h3s = [strip_tags(x) for x in re.findall(r"<h3[^>]*>(.*?)</h3>", html, re.S)]
    code_full = ""
    name_en = ""
    for text in h3s:
        if text.startswith("标准号"):
            code_full = text.split("：", 1)[1].strip() if "：" in text else text
        elif not name_en:
            name_en = text
    code, relation = _split_relation(code_full) if code_full else ("", "")
    impl_m = re.search(r"(\d{4}-\d{2}-\d{2})\s*实施", html)
    pub_m = re.search(r'<meta name="PubDate" content="([^"]+)"', html)
    source_m = re.search(r'<meta name="ContentSource" content="([^"]+)"', html)
    desc_m = re.search(r'<div class="neiright_JPZ_GK_CP">\s*<p>(.*?)</p>', html, re.S)
    attachments = []
    for href in ATTACH_RE.findall(html):
        absolute = urllib.parse.urljoin(url, href.strip())
        if "/images/" in absolute or "/resources/" in absolute:
            continue
        ext = absolute.rsplit(".", 1)[-1].lower()
        attachments.append(
            {
                "url": absolute,
                "ext": ext,
                "basename": urllib.parse.unquote(absolute.rsplit("/", 1)[-1]),
            }
        )
    category = category_from_url(url)
    detail = {
        "found": True,
        "url": url,
        "no": code,
        "relation": relation,
        "name": name,
        "name_en": name_en,
        "implement_date": impl_m.group(1) if impl_m else date_part(pub_m.group(1) if pub_m else ""),
        "site_publish_date": pub_m.group(1) if pub_m else "",
        "source": strip_tags(source_m.group(1)) if source_m else "",
        "category": category,
        "category_name": category_name(category),
        "description": strip_tags(desc_m.group(1)) if desc_m else "",
        "attachments": attachments,
        "downloadable": bool(attachments),
    }
    if not detail["downloadable"]:
        detail["site_reason"] = "站点详情页未提供附件下载（该标准页面未挂 PDF/DOC 文件）。"
    return detail


# ---------------------------------------------------------------------------
# 解析目标 + 下载
# ---------------------------------------------------------------------------

def _as_detail_url(cfg, query):
    text = query.strip()
    if text.startswith("http://") or text.startswith("https://"):
        return text
    if text.startswith("/"):
        return cfg["base_url"] + text
    return ""


def _pick_best(details, query):
    qn = normalize_code(query)
    ranked = sorted(details, key=lambda d: year_of(d.get("no")), reverse=True)
    if not qn:
        return ranked[0] if ranked else None
    for d in ranked:
        if normalize_code(d.get("no")) == qn:
            return d
    base = re.split(r"\d{4}$", qn)[0]
    for d in ranked:  # 只给到年份前缀（如 HJ 1494）时取最新年份
        if normalize_code(d.get("no")).startswith(base) and normalize_code(d.get("no")) != qn:
            return d
    return ranked[0] if len(ranked) == 1 else None


def _collect_candidates(cfg, query, max_pages=2, max_candidates=8):
    seen = set()
    candidates = []
    page = 1
    while page <= max_pages:
        result = search_site(cfg, query, page)
        for item in result["items"]:
            if STD_SECTION not in item["url"]:
                continue
            if item["url"] in seen:
                continue
            seen.add(item["url"])
            candidates.append(item)
            if len(candidates) >= max_candidates:
                return candidates
        if page >= (result.get("pages") or 1):
            break
        page += 1
    return candidates


def resolve_record(cfg, query):
    query = str(query or "").strip()
    if not query:
        raise ToolInputError("query 不能为空")
    detail_url = _as_detail_url(cfg, query)
    if detail_url:
        detail = fetch_detail(cfg, detail_url)
        if not detail.get("found"):
            raise SiteError("详情页无法解析：%s" % detail.get("note", ""))
        return detail

    candidates = _collect_candidates(cfg, query)
    if not candidates:
        raise SiteError("站点未找到与 %r 匹配的标准（标准文本栏目内无结果）。" % query)
    details = []
    for item in candidates:
        try:
            d = fetch_detail(cfg, item["url"])
            if d.get("found"):
                details.append(d)
        except SiteError as exc:
            log("详情获取失败 %s: %s" % (item["url"], exc))
    if not details:
        raise SiteError("命中标准页但无法解析详情。")
    if is_code_like(query):
        chosen = _pick_best(details, query)
        if chosen is None:
            cand = [{"no": d.get("no"), "name": d.get("name"), "url": d.get("url")} for d in details[:8]]
            raise SiteError(
                "没有标准号与 %r 完全一致的结果，为避免误下载已停止；候选：%s"
                % (query, json.dumps(cand, ensure_ascii=False))
            )
        return chosen
    if len(details) == 1:
        return details[0]
    cand = [{"no": d.get("no"), "name": d.get("name"), "url": d.get("url")} for d in details[:8]]
    raise SiteError(
        "名称 %r 匹配到 %d 条标准，无法唯一确定；请改用标准号或详情页 URL。候选：%s"
        % (query, len(details), json.dumps(cand, ensure_ascii=False))
    )


def _filename_from_cd(header_value):
    if not header_value:
        return ""
    m = re.search(r'filename\s*=\s*"?([^";]+)"?', str(header_value), re.I)
    if not m:
        return ""
    return urllib.parse.unquote(m.group(1).strip().strip('"'))


def _safe_filename(name, fallback):
    name = (name or "").strip() or (fallback or "standard")
    name = name.replace("\\", "_").replace("/", "_")
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name).strip().rstrip(".")
    return name


def build_filename(detail, attachment):
    ext = attachment.get("ext") or "pdf"
    fallback = "%s %s.%s" % (detail.get("no", ""), detail.get("name", ""), ext)
    fallback = _safe_filename(fallback, "standard." + ext)
    return fallback


def download_record(cfg, detail, attachment_index, output_dir, overwrite):
    attachments = detail.get("attachments") or []
    if not attachments:
        raise SiteError(
            "站点不提供该标准的下载（详情页无附件）。标准：%s %s；%s"
            % (detail.get("no"), detail.get("name"), detail.get("site_reason", ""))
        )
    index = int(attachment_index or 0)
    if index < 0 or index >= len(attachments):
        raise ToolInputError(
            "attachment_index=%d 超出范围（该标准页面共 %d 个附件）" % (index, len(attachments))
        )
    attachment = attachments[index]
    attachment_url = attachment["url"]

    outdir = Path(os.path.expanduser(output_dir)) if output_dir else Path(cfg["default_output_dir"])
    if not outdir.is_absolute():
        outdir = WORKSPACE / outdir
    outdir = outdir.resolve()
    outdir.mkdir(parents=True, exist_ok=True)

    t0 = time.time()
    resp = http_open(
        cfg,
        attachment_url,
        referer=detail.get("url"),
        timeout=cfg.get("download_timeout_seconds", 300),
    )
    content_type = str(resp.headers.get("Content-Type") or "")
    content_disp = resp.headers.get("Content-Disposition") or ""
    content_length = resp.headers.get("Content-Length")
    declared = 0
    try:
        declared = int(content_length) if content_length not in (None, "") else 0
    except Exception:
        declared = 0
    max_bytes = int(float(cfg.get("max_download_mb") or 300) * 1024 * 1024)
    if declared and declared > max_bytes:
        raise SiteError("站点返回文件 %d 字节，超过上限 %d。" % (declared, max_bytes))

    ext = attachment.get("ext") or "pdf"
    fallback = build_filename(detail, attachment)
    filename = _safe_filename(_filename_from_cd(content_disp), fallback)
    if not filename.lower().endswith("." + ext):
        filename += "." + ext
    dest = outdir / filename
    if dest.exists() and not overwrite:
        raise SiteError("文件已存在：%s（如需覆盖请传 overwrite=true）" % dest)
    tmp = Path(unique_part_path(dest))
    sha = hashlib.sha256()
    written = 0
    probe = b""
    try:
        with open(tmp, "wb") as handle:
            while True:
                chunk = resp.read(512 * 1024)
                if not chunk:
                    break
                if not probe:
                    probe = chunk[:8]
                written += len(chunk)
                if written > max_bytes:
                    raise SiteError("下载超过上限 %d 字节，已中止。" % max_bytes)
                sha.update(chunk)
                handle.write(chunk)
            flush_and_fsync(handle)
        close_quietly(resp)
        if written == 0:
            raise SiteError("站点返回空文件（Content-Type=%s）。" % content_type)
        if ext == "pdf" and not probe.startswith(b"%PDF"):
            raise SiteError("站点返回内容不是 PDF（起始字节 %r）。" % probe)
        if declared and written != declared:
            raise SiteError("下载不完整：声明 %d 字节，实际 %d。" % (declared, written))
        replace_with_retry(tmp, dest)
    finally:
        remove_quietly(tmp)

    return {
        "ok": True,
        "saved_path": str(dest),
        "filename": filename,
        "size_bytes": written,
        "sha256": sha.hexdigest(),
        "standard": {
            "no": detail.get("no"),
            "name": detail.get("name"),
            "implement_date": detail.get("implement_date"),
            "category": detail.get("category_name"),
            "url": detail.get("url"),
        },
        "attachment": {"url": attachment_url, "content_type": content_type},
        "elapsed_ms": int((time.time() - t0) * 1000),
    }


# ---------------------------------------------------------------------------
# 工具实现
# ---------------------------------------------------------------------------

def tool_search(args):
    cfg = load_config()
    keyword = str(args.get("keyword") or "").strip()
    category = resolve_category(str(args.get("category") or "").strip())
    page = max(1, int(args.get("page") or 1))
    page_size = min(50, max(1, int(args.get("page_size") or 10)))

    if keyword:
        result = search_site(cfg, keyword, page)
        items = [it for it in result["items"] if STD_SECTION in it["url"]]
        if category:
            items = [it for it in items if ("/bzwb/%s/" % category) in it["url"]]
        result["items"] = items[:page_size]
        result["returned"] = len(result["items"])
        result["page"] = page
        result["page_size"] = 10
        result["category"] = category
        result["category_name"] = category_name(category) if category else ""
        result["ok"] = True
        result["query"] = keyword
        result["note"] = (
            "站点检索每页约 10 条（含少量非标准页面，已过滤为「标准文本」栏目）；"
            "total/pages 为站点原始口径。"
        )
        return result

    if category:
        result = browse_category(cfg, category, page)
        result["items"] = result["items"][:page_size]
        result["returned"] = len(result["items"])
        result["page"] = page
        result["page_size"] = page_size
        result["category"] = category
        result["category_name"] = category_name(category)
        result["ok"] = True
        result["query"] = ""
        result["note"] = "按类别浏览：站点每页约 15 条，page 从 1 开始。"
        return result

    # 无关键词、无类别：返回「标准文本」首页最新列表
    html = http_get_text(cfg, cfg["base_url"] + BZW_ROOT, referer=cfg["base_url"] + "/ywgz/fgbz/bz/")
    items = []
    seen = set()
    for block in re.findall(r"<li[^>]*>(.*?)</li>", html, re.S):
        a = re.search(r'<a[^>]+href="([^"]*t\d{8}_\d+\.shtml)"[^>]*>(.*?)</a>', block, re.S)
        if not a:
            continue
        url = urllib.parse.urljoin(cfg["base_url"] + BZW_ROOT, a.group(1))
        if url in seen:
            continue
        seen.add(url)
        title = strip_tags(a.group(2))
        date_m = re.search(r"<span>\s*([\d-]+)\s*实施", block)
        items.append(
            {
                "url": url,
                "title": title,
                "implement_date": date_m.group(1) if date_m else "",
                "code": extract_code(title),
                "category": category_from_url(url),
                "category_name": category_name(category_from_url(url)),
            }
        )
    return {
        "ok": True,
        "query": "",
        "category": "",
        "total": len(items),
        "pages": 0,
        "returned": min(len(items), page_size),
        "items": items[:page_size],
        "note": "未指定关键词/类别：返回「标准文本」首页最新标准（无分页）；可用 page_size 调整条数。",
    }


def tool_check(args):
    cfg = load_config()
    query = str(args.get("query") or "").strip()
    if not query:
        raise ToolInputError("query 不能为空")
    detail_url = _as_detail_url(cfg, query)
    if detail_url:
        detail = fetch_detail(cfg, detail_url)
        return {
            "ok": True,
            "query": query,
            "match_kind": "url",
            "exists": bool(detail.get("found")),
            "matches": [detail] if detail.get("found") else [],
            "note": "" if detail.get("found") else detail.get("note", ""),
        }

    candidates = _collect_candidates(cfg, query)
    details = []
    for item in candidates[:5]:
        try:
            d = fetch_detail(cfg, item["url"])
            if d.get("found"):
                details.append(d)
        except SiteError as exc:
            log("详情获取失败 %s: %s" % (item["url"], exc))

    is_code = is_code_like(query)
    if is_code:
        qn = normalize_code(query)
        exact = [d for d in details if normalize_code(d.get("no")) == qn]
        base = re.split(r"\d{4}$", qn)[0]
        prefix = [d for d in details if normalize_code(d.get("no")).startswith(base)]
        matches = exact or prefix or details[:5]
        exists = bool(exact or prefix)
        kind = "exact" if exact else ("code_prefix" if prefix else "none")
    else:
        matches = details[:5]
        exists = bool(matches)
        kind = "name"

    out = {
        "ok": True,
        "query": query,
        "match_kind": kind,
        "exists": exists,
        "matches": matches,
        "note": "生态环境部标准文本页不提供「现行/废止」状态字段；以站点详情页为准。",
    }
    if is_code and not exists:
        out["note"] = "未找到标准号完全一致的记录；matches 为站点返回的相近结果，供核对。"
    return out


def tool_download(args):
    cfg = load_config()
    query = str(args.get("query") or "").strip()
    if not query:
        raise ToolInputError("query 不能为空")
    index = int(args.get("attachment_index") or 0)
    output_dir = str(args.get("output_dir") or "").strip()
    overwrite = bool(args.get("overwrite", False))
    detail = resolve_record(cfg, query)
    return download_record(cfg, detail, index, output_dir, overwrite)


TOOL_HANDLERS = {
    "mee_search": tool_search,
    "mee_check": tool_check,
    "mee_download": tool_download,
}


# ---------------------------------------------------------------------------
# 统一 MCP stdio 运行时（见 servers/mcp_common.py）
# ---------------------------------------------------------------------------

def main():
    run_stdio_server("mee", TOOLS, TOOL_HANDLERS)


if __name__ == "__main__":
    main()
