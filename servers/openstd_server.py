#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""国家标准全文公开系统（openstd.samr.gov.cn）本地 MCP 服务器。

纯 Python 标准库实现，通过 stdio 提供 3 个工具：

  openstd_search    按标准编号或名称搜索 GB / GB/T / GB/Z
  openstd_check     检查标准是否存在，并给出站点是否提供下载及站点原因
  openstd_download  下载站点公开可下载的标准 PDF

协议：stdin/stdout 按行 JSON-RPC 2.0（LSP 风格的 Content-Length 帧会被忽略），
日志一律写 stderr，绝不污染 stdout。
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

try:  # 与服务器同目录的共享落盘工具（脚本方式运行时 sys.path 已含脚本目录）
    from fs_utils import (
        close_quietly,
        flush_and_fsync,
        remove_quietly,
        replace_with_retry,
        unique_part_path,
    )
except ImportError:  # 以包/自定义 loader 导入时兜底：把脚本目录加进 sys.path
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
CONFIG_PATH = CONFIG_DIR / "openstd.json"

DEFAULT_CONFIG = {
    "base_url": "https://openstd.samr.gov.cn",
    "timeout_seconds": 60,
    "download_timeout_seconds": 180,
    "default_output_dir": "standards",
    "max_download_mb": 300,
    "request_interval_ms": 300,
    "user_agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "accept_language": "zh-CN,zh;q=0.9",
}

TYPE_P1 = {"all": 0, "GB": 1, "GB/T": 2, "GB/Z": 3}
CATEGORY_MAP = {"强标": "GB", "推标": "GB/T", "指导": "GB/Z"}
STATUS_RANK = {"现行": 0, "即将实施": 1}
HEX32 = re.compile(r"^[0-9A-Fa-f]{32}$")

TOOLS = [
    {
        "name": "openstd_search",
        "description": (
            "在国家标准全文公开系统（openstd.samr.gov.cn）按标准编号或名称搜索"
            "GB、GB/T、GB/Z 三类国家标准。返回标准号、名称、类别、状态、发布日期、"
            "实施日期、内部编号 hcno 等；可用 hcno 继续调用 openstd_check/openstd_download。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "keyword": {
                    "type": "string",
                    "description": "搜索关键词：标准编号（如 GB 16809、GB/T 1.1-2020）或标准名称（如 防火窗）",
                },
                "type": {
                    "type": "string",
                    "enum": ["all", "GB", "GB/T", "GB/Z"],
                    "description": "标准类别：all=GB+GB/T+GB/Z（默认，自动排除外文版），GB=强制性，GB/T=推荐性，GB/Z=指导性技术文件",
                    "default": "all",
                },
                "page": {"type": "integer", "minimum": 1, "default": 1, "description": "页码，从 1 开始"},
                "page_size": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "default": 10,
                    "description": "每页数量，最大 50",
                },
            },
            "required": ["keyword"],
        },
    },
    {
        "name": "openstd_check",
        "description": (
            "检查某个标准是否存在于国家标准全文公开系统，并返回该标准的详情"
            "（名称、状态、发布日期、实施日期、CCS/ICS 等）以及站点是否提供下载和站点给出的原因。"
            "支持标准编号、标准名称或 32 位 hcno。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "标准编号（如 GB 16809-2024、GB/T 1.1-2020）、标准名称（如 防火窗）或 32 位 hcno",
                }
            },
            "required": ["query"],
        },
    },
    {
        "name": "openstd_download",
        "description": (
            "从国家标准全文公开系统下载站点公开可下载的标准 PDF（GB / GB/T / GB/Z）。"
            "若站点不提供下载（采标版权限制、废止标准、暂无全文等），会返回站点原文原因而不下载。"
            "文件名使用站点 Content-Disposition 原文件名；默认保存到 workspace/standards/。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "标准编号（如 GB 16809-2024）、精确名称或 32 位 hcno",
                },
                "hcno": {
                    "type": "string",
                    "description": "可选：直接指定 32 位 hcno（优先于 query），对应 openstd_search 返回的 hcno",
                },
                "output_dir": {
                    "type": "string",
                    "description": "可选：覆盖默认保存目录（默认取 config/openstd.json 的 default_output_dir）",
                },
                "overwrite": {
                    "type": "boolean",
                    "default": False,
                    "description": "目标文件已存在时是否覆盖；默认 false，已存在则报错",
                },
            },
            "required": ["query"],
        },
    },
]


class SiteError(Exception):
    """业务/站点错误，返回给调用方，不崩溃服务器。"""


class ToolInputError(Exception):
    """工具参数错误。"""


# ---------------------------------------------------------------------------
# 基础设施：配置、HTTP、日志
# ---------------------------------------------------------------------------

def log(message):
    print("[openstd] " + str(message), file=sys.stderr, flush=True)


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict):
            cfg.update(raw)
    except FileNotFoundError:
        pass
    except Exception as exc:  # 配置损坏时用默认值，不阻塞服务器
        log("配置文件读取失败，使用默认配置: %s" % exc)
    base = str(cfg.get("base_url") or DEFAULT_CONFIG["base_url"]).rstrip("/")
    cfg["base_url"] = base
    out = str(cfg.get("default_output_dir") or "standards")
    if not os.path.isabs(out):
        out = str(WORKSPACE / out)
    cfg["default_output_dir"] = os.path.normpath(out)
    return cfg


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
        (
            "Accept",
            "text/html,application/xhtml+xml,application/xml;q=0.9,"
            "application/octet-stream,*/*;q=0.8",
        ),
        ("Accept-Language", str(cfg.get("accept_language") or "zh-CN,zh;q=0.9")),
    ]
    return _opener


def _sleep_interval(cfg):
    try:
        ms = int(cfg.get("request_interval_ms") or 0)
    except Exception:
        ms = 0
    if ms > 0:
        time.sleep(ms / 1000.0)


def http_open(cfg, url, referer=None, timeout=None):
    opener = get_opener(cfg)
    headers = {}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    to = float(timeout if timeout is not None else cfg.get("timeout_seconds", 60))
    return opener.open(req, timeout=to)


def http_get(cfg, url, referer=None, timeout=None):
    try:
        resp = http_open(cfg, url, referer=referer, timeout=timeout)
        data = resp.read()
        final_url = resp.geturl()
        headers = dict(resp.headers)
        status = resp.status
    except urllib.error.HTTPError as exc:
        raise SiteError("站点返回 HTTP %s：%s" % (exc.code, url))
    except urllib.error.URLError as exc:
        raise SiteError("网络无法访问站点（%s）：%s" % (url, exc.reason))
    except TimeoutError:
        raise SiteError("访问站点超时：%s" % url)
    _sleep_interval(cfg)
    return status, final_url, headers, data


def decode_html(data):
    return data.decode("utf-8", "replace")


# ---------------------------------------------------------------------------
# 文本/编号归一化
# ---------------------------------------------------------------------------

_DASHES = "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\uff0d\ufe58\ufe63"
_TRANSLATE = {ord(ch): "-" for ch in _DASHES}
_TRANSLATE[ord("\uff0f")] = "/"


def _nfkc(text):
    return unicodedata.normalize("NFKC", str(text or ""))


def strip_tags(fragment):
    text = re.sub(r"<[^>]+>", "", fragment or "")
    text = text.replace("&nbsp;", " ").replace("&amp;", "&").replace("&#39;", "'")
    text = text.replace("&quot;", '"').replace("&lt;", "<").replace("&gt;", ">")
    return re.sub(r"\s+", " ", text).strip()


def normalize_search_keyword(keyword):
    """用于发给站点的关键词：NFKC + 统一破折号/全角斜杠 + 压缩空白。"""
    text = _nfkc(keyword).translate(_TRANSLATE)
    return re.sub(r"\s+", " ", text).strip()


def normalize_no(value):
    """标准编号归一化：用于精确比对。去空白、统一破折号/斜杠、大写。"""
    text = normalize_search_keyword(value).upper()
    return re.sub(r"\s+", "", text)


def looks_like_standard_no(value):
    text = normalize_no(value)
    return bool(re.match(r"^GB(?:/T|/Z|T|Z)?\d", text))


def _sort_date_key(value):
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(value or ""))
    if not m:
        return 0
    try:
        return int(m.group(1)) * 10000 + int(m.group(2)) * 100 + int(m.group(3))
    except Exception:
        return 0


# ---------------------------------------------------------------------------
# 搜索
# ---------------------------------------------------------------------------

def _parse_search_page(html, type_key):
    total = 0
    m = re.search(r"共</a>&nbsp;(\d+)&nbsp;", html)
    if m:
        total = int(m.group(1))
    else:
        m2 = re.search(r"共\s*(\d+)\s*条标准", strip_tags(html))
        if m2:
            total = int(m2.group(1))
    page = 1
    pages = 1
    pm = re.search(r'<a style="color: red;">(\d+)</a>&nbsp;/&nbsp;(\d+)', html)
    if pm:
        page = int(pm.group(1))
        pages = int(pm.group(2))

    items = []
    filtered_foreign = 0
    for row in re.finditer(r"<tr>(.*?)</tr>", html, re.S):
        block = row.group(1)
        hm = re.search(r"showInfo\('([0-9A-Fa-f]{32})'\)", block)
        if not hm:
            continue
        tds = re.findall(r"<td[^>]*>(.*?)</td>", block, re.S)
        if len(tds) < 7:
            continue
        language = strip_tags(tds[2]) if len(tds) > 2 else ""
        adopted = bool(strip_tags(tds[3])) if len(tds) > 3 else False
        no = strip_tags(tds[1])
        if type_key == "all" and language:
            filtered_foreign += 1
            continue
        item = {
            "no": no,
            "name": strip_tags(tds[4]) if len(tds) > 4 else "",
            "category": strip_tags(tds[5]) if len(tds) > 5 else "",
            "status": strip_tags(tds[6]) if len(tds) > 6 else "",
            "publish_date": strip_tags(tds[7]) if len(tds) > 7 else "",
            "implement_date": strip_tags(tds[8]) if len(tds) > 8 else "",
            "hcno": hm.group(1).upper(),
            "language": language,
            "adopted": adopted,
        }
        item["type"] = CATEGORY_MAP.get(item["category"], item["category"])
        for field in ("publish_date", "implement_date"):
            if item[field] and not re.match(r"^\d{4}-\d{2}-\d{2}$", item[field]):
                item[field] = ""
        items.append(item)

    result = {
        "total": total,
        "page": page,
        "pages": pages,
        "returned": len(items),
        "items": items,
    }
    if type_key == "all" and filtered_foreign:
        result["note"] = (
            "type=all 已排除 %d 条国家标准外文版记录（语种非中文）；"
            "total/分页为站点“全部”口径，仍包含外文版。" % filtered_foreign
        )
    return result


def _search_once(cfg, keyword, type_key, page, page_size):
    p1 = TYPE_P1.get(type_key, 0)
    base = cfg["base_url"]
    query = urllib.parse.urlencode(
        {
            "p.p1": p1,
            "p.p90": "circulation_date",
            "p.p91": "desc",
            "p.p2": keyword,
            "page": page,
            "pageSize": page_size,
        }
    )
    url = "%s/bzgk/std/std_list?%s" % (base, query)
    status, final_url, headers, data = http_get(cfg, url)
    if status != 200:
        raise SiteError("搜索页返回 HTTP %s" % status)
    result = _parse_search_page(decode_html(data), type_key)
    result["keyword_used"] = keyword
    result["source_url"] = final_url
    return result


def search_site(cfg, keyword, type_key="all", page=1, page_size=10):
    """搜索，并在 0 结果时尝试少量常见归一化变体（破折号/空格/斜杠差异）。"""
    base_kw = normalize_search_keyword(keyword)
    variants = []

    def add(value):
        if value and value not in variants:
            variants.append(value)

    add(base_kw)
    add(_nfkc(keyword).translate(_TRANSLATE))
    compact = re.sub(r"\s+", "", base_kw)
    add(compact)
    add(compact.replace("/", ""))
    add(compact.replace("/", "").upper())

    last = None
    for kw in variants:
        last = _search_once(cfg, kw, type_key, page, page_size)
        if last.get("total", 0) > 0 or last.get("returned", 0) > 0:
            return last
    return last


# ---------------------------------------------------------------------------
# 详情页
# ---------------------------------------------------------------------------

def _content_field(html, label):
    pattern = (
        r">\s*" + re.escape(label) + r"\s*</div>\s*"
        r'<div[^>]*class="[^"]*content"[^>]*>\s*(.*?)\s*</div>'
    )
    m = re.search(pattern, html, re.S)
    if not m:
        return ""
    return strip_tags(m.group(1))


def fetch_detail(cfg, hcno):
    base = cfg["base_url"]
    url = "%s/bzgk/std/newGbInfo?hcno=%s" % (base, urllib.parse.quote(hcno))
    status, final_url, headers, data = http_get(cfg, url)
    if status != 200:
        raise SiteError("标准详情页返回 HTTP %s" % status)
    html = decode_html(data)

    tm = re.search(r"<title>(.*?)</title>", html, re.S)
    title = strip_tags(tm.group(1)) if tm else ""
    no = ""
    if title.startswith("国家标准|"):
        no = title.split("|", 1)[1].strip()
    name_m = re.search(r"中文标准名称：<b>(.*?)</b>", html, re.S)
    name = strip_tags(name_m.group(1)) if name_m else ""

    if not no or not name:
        return {
            "found": False,
            "hcno": hcno,
            "title": title,
            "url": url,
            "note": "站点未返回可识别的标准详情，可能该 hcno 不存在或页面结构异常。",
        }

    en_m = re.search(r"英文标准名称：(.*?)</td>", html, re.S)
    status_m = re.search(r"标准状态：.*?<span[^>]*>(.*?)</span>", html, re.S)
    danger = [
        strip_tags(x)
        for x in re.findall(r'<span class="text-danger" >(.*?)</span>', html, re.S)
        if strip_tags(x)
    ]
    buttons = re.findall(r'class="btn ([a-z_]+) btn-sm', html)
    buttons = list(dict.fromkeys(buttons))
    downloadable = "xz_btn" in buttons
    preview_available = "ck_btn" in buttons

    detail = {
        "found": True,
        "hcno": hcno,
        "no": no,
        "name": name,
        "name_en": strip_tags(en_m.group(1)) if en_m else "",
        "status": strip_tags(status_m.group(1)) if status_m else "",
        "publish_date": _content_field(html, "发布日期"),
        "implement_date": _content_field(html, "实施日期"),
        "ccs": _content_field(html, "中国标准分类号（CCS）"),
        "ics": _content_field(html, "国际标准分类号（ICS）"),
        "authority": _content_field(html, "主管部门"),
        "admin_department": _content_field(html, "归口部门"),
        "publisher": _content_field(html, "发布单位"),
        "remark": _content_field(html, "备注"),
        "downloadable": downloadable,
        "preview_available": preview_available,
        "site_reason": "；".join(danger),
        "url": url,
    }
    if not detail["downloadable"] and not detail["site_reason"]:
        detail["site_reason"] = "站点详情页未提供“下载标准”按钮（系统未公开该标准全文）。"
    return detail


# ---------------------------------------------------------------------------
# 工具：search / check / download
# ---------------------------------------------------------------------------

def tool_search(args):
    keyword = str(args.get("keyword") or "").strip()
    if not keyword:
        raise ToolInputError("keyword 不能为空")
    type_key = str(args.get("type") or "all").strip()
    if type_key not in TYPE_P1:
        raise ToolInputError("type 只能是 all / GB / GB/T / GB/Z")
    page = max(1, int(args.get("page") or 1))
    page_size = min(50, max(1, int(args.get("page_size") or 10)))
    cfg = load_config()
    result = search_site(cfg, keyword, type_key, page, page_size)
    result["ok"] = True
    result["query"] = keyword
    result["type"] = type_key
    return result


def _merge_list_and_detail(list_item, detail):
    merged = dict(list_item or {})
    if detail and detail.get("found"):
        for key in (
            "no",
            "name",
            "name_en",
            "status",
            "publish_date",
            "implement_date",
            "ccs",
            "ics",
            "authority",
            "admin_department",
            "publisher",
            "remark",
            "downloadable",
            "preview_available",
            "site_reason",
            "url",
        ):
            value = detail.get(key)
            if value not in (None, ""):
                merged[key] = value
        merged["hcno"] = detail.get("hcno") or merged.get("hcno")
    return merged


def _collect_exact_matches(cfg, query, max_pages=3):
    """返回 (search_result, exact_items)。"""
    qnorm = normalize_no(query)
    result = search_site(cfg, query, "all", 1, 50)
    exact = [it for it in result.get("items", []) if normalize_no(it.get("no")) == qnorm]
    page = 1
    total_pages = min(int(result.get("pages") or 1), max_pages)
    while not exact and page < total_pages:
        page += 1
        more = search_site(cfg, result.get("keyword_used") or query, "all", page, 50)
        exact = [it for it in more.get("items", []) if normalize_no(it.get("no")) == qnorm]
    return result, exact


def tool_check(args):
    query = str(args.get("query") or "").strip()
    if not query:
        raise ToolInputError("query 不能为空")
    cfg = load_config()

    if HEX32.match(query):
        detail = fetch_detail(cfg, query.upper())
        return {
            "ok": True,
            "query": query,
            "match_kind": "hcno",
            "exists": bool(detail.get("found")),
            "matches": [detail] if detail.get("found") else [],
            "note": "" if detail.get("found") else detail.get("note", ""),
        }

    is_number = looks_like_standard_no(query)
    result, exact = _collect_exact_matches(cfg, query) if is_number else (None, [])
    if not is_number:
        result = search_site(cfg, query, "all", 1, 50)
        candidates = result.get("items", [])[:5]
        exists = bool(candidates)
        match_kind = "name"
    else:
        exists = bool(exact)
        candidates = (exact or result.get("items", []))[:5]
        match_kind = "exact" if exact else "none"

    matches = []
    for item in candidates:
        hcno = item.get("hcno")
        detail = None
        try:
            detail = fetch_detail(cfg, hcno) if hcno else None
        except SiteError as exc:
            log("check 详情获取失败 %s: %s" % (hcno, exc))
        matches.append(_merge_list_and_detail(item, detail))

    out = {
        "ok": True,
        "query": query,
        "match_kind": match_kind,
        "exists": exists,
        "total_on_site": result.get("total", 0) if result else 0,
        "matches": matches,
    }
    if not is_number and exists:
        out["note"] = "按名称查询，返回前 %d 条匹配；如需精确结果请用标准编号或 hcno。" % len(matches)
    if is_number and not exists:
        out["note"] = (
            "未找到标准号与输入完全一致的标准；matches 为站点按关键词返回的相近结果，供核对。"
        )
    return out


def _pick_best(items):
    def key(item):
        rank = STATUS_RANK.get(item.get("status"), 9)
        return (rank, -_sort_date_key(item.get("publish_date")))

    return sorted(items, key=key)[0]


def _resolve_target(cfg, query, hcno=None):
    if hcno:
        hcno = hcno.strip().upper()
        if not HEX32.match(hcno):
            raise ToolInputError("hcno 必须是 32 位十六进制字符串")
        detail = fetch_detail(cfg, hcno)
        if not detail.get("found"):
            raise SiteError("hcno %s 对应的标准不存在：%s" % (hcno, detail.get("note", "")))
        return detail

    query = query.strip()
    if HEX32.match(query):
        return _resolve_target(cfg, query, hcno=query)

    is_number = looks_like_standard_no(query)
    result = search_site(cfg, query, "all", 1, 50)
    items = result.get("items", [])
    if not items:
        raise SiteError(
            "站点未找到与 %r 匹配的标准（total=0）。请核对编号/名称，或先用 openstd_search 搜索。" % query
        )

    if is_number:
        qnorm = normalize_no(query)
        exact = [it for it in items if normalize_no(it.get("no")) == qnorm]
        pool = exact or items
        if not exact and len(items) > 1:
            cand = [
                {"hcno": it["hcno"], "no": it["no"], "name": it["name"], "status": it["status"]}
                for it in items[:8]
            ]
            raise SiteError(
                "没有标准号与 %r 完全一致的结果，为避免误下载已停止；候选：%s"
                % (query, json.dumps(cand, ensure_ascii=False))
            )
        chosen = _pick_best(pool)
    else:
        if len(items) == 1:
            chosen = items[0]
        else:
            cand = [
                {"hcno": it["hcno"], "no": it["no"], "name": it["name"], "status": it["status"]}
                for it in items[:8]
            ]
            raise SiteError(
                "名称 %r 匹配到 %d 条标准，无法唯一确定；请改用标准编号或指定 hcno。候选：%s"
                % (query, len(items), json.dumps(cand, ensure_ascii=False))
            )

    detail = fetch_detail(cfg, chosen["hcno"])
    if not detail.get("found"):
        raise SiteError("标准 %s 详情页不可用：%s" % (chosen.get("no"), detail.get("note", "")))
    return detail


def _filename_from_content_disposition(header_value):
    if not header_value:
        return ""
    value = str(header_value)
    m = re.search(r"filename\*\s*=\s*UTF-8''([^;]+)", value, re.I)
    if m:
        return urllib.parse.unquote(m.group(1).strip().strip('"'))
    m = re.search(r'filename\s*=\s*"?([^";]+)"?', value, re.I)
    if not m:
        return ""
    return urllib.parse.unquote(m.group(1).strip().strip('"'))


def _safe_filename(name, fallback_no):
    name = (name or "").strip()
    if not name:
        name = re.sub(r"[^0-9A-Za-z._+ -]+", "_", fallback_no or "standard") + ".pdf"
    name = name.replace("\\", "_").replace("/", "_")
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name)
    name = name.strip().rstrip(".")
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    return name


def tool_download(args):
    cfg = load_config()
    query = str(args.get("query") or "").strip()
    hcno_arg = str(args.get("hcno") or "").strip()
    if not query and not hcno_arg:
        raise ToolInputError("query 或 hcno 至少提供一个")
    if hcno_arg and not HEX32.match(hcno_arg):
        raise ToolInputError("hcno 必须是 32 位十六进制字符串")

    output_dir = str(args.get("output_dir") or "").strip() or cfg["default_output_dir"]
    outdir = Path(os.path.expanduser(output_dir))
    if not outdir.is_absolute():
        outdir = WORKSPACE / outdir
    outdir = outdir.resolve()
    overwrite = bool(args.get("overwrite", False))

    detail = _resolve_target(cfg, query or hcno_arg, hcno=hcno_arg or None)
    if not detail.get("downloadable"):
        raise SiteError(
            "站点不提供该标准的下载（GB、GB/T、GB/Z 三类中均可能因采标版权、废止、暂无全文等原因不可下载）。"
            "标准：%s %s；站点原因：%s"
            % (detail.get("no"), detail.get("name"), detail.get("site_reason"))
        )

    outdir.mkdir(parents=True, exist_ok=True)
    base = cfg["base_url"]
    hcno = detail["hcno"]
    detail_url = "%s/bzgk/std/newGbInfo?hcno=%s" % (base, hcno)
    show_url = "%s/bzgk/std/showGb?type=download&hcno=%s&request_locale=zh" % (base, hcno)
    view_url = "%s/bzgk/std/viewGb?hcno=%s" % (base, hcno)

    t0 = time.time()
    _status, _final, _headers, show_body = http_get(cfg, show_url, referer=detail_url)
    show_html = decode_html(show_body)
    valid_m = re.search(r"var isValid = '(\w+)'", show_html)
    if not valid_m:
        raise SiteError("站点下载校验页异常（未返回 isValid），可能被重定向或该标准不提供下载。")
    if valid_m.group(1).lower() != "true":
        raise SiteError("站点要求验证码校验（isValid=false），本次无法自动下载，请稍后重试。")

    try:
        resp = http_open(cfg, view_url, referer=show_url, timeout=cfg.get("download_timeout_seconds", 180))
    except urllib.error.HTTPError as exc:
        raise SiteError("下载接口返回 HTTP %s" % exc.code)
    except urllib.error.URLError as exc:
        raise SiteError("下载接口网络错误：%s" % exc.reason)

    # resp 必须在 finally 中关闭：HTTP 流读完后立刻释放连接/句柄，避免影响 Windows 上的 rename。
    try:
        content_type = str(resp.headers.get("Content-Type") or "")
        content_disp = resp.headers.get("Content-Disposition") or ""
        content_length = resp.headers.get("Content-Length")
        try:
            declared = int(content_length) if content_length not in (None, "") else 0
        except Exception:
            declared = 0
        max_bytes = int(float(cfg.get("max_download_mb") or 300) * 1024 * 1024)
        if declared and declared > max_bytes:
            raise SiteError(
                "站点返回文件 %d 字节，超过配置上限 %d 字节（max_download_mb）。" % (declared, max_bytes)
            )

        filename = _safe_filename(
            _filename_from_content_disposition(content_disp), detail.get("no", "")
        )
        dest = outdir / filename
        if dest.exists() and not overwrite:
            raise SiteError("文件已存在：%s（如需覆盖请传 overwrite=true）" % dest)
        tmp = unique_part_path(dest)

        sha = hashlib.sha256()
        written = 0
        header_probe = b""
        try:
            with open(tmp, "wb") as handle:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    if not header_probe:
                        header_probe = chunk[:8]
                    written += len(chunk)
                    if written > max_bytes:
                        raise SiteError(
                            "下载超过配置上限 %d 字节（max_download_mb），已中止。" % max_bytes
                        )
                    sha.update(chunk)
                    handle.write(chunk)
                # with 内最后一步：刷盘 + fsync；随后句柄立即关闭，rename 前不残留占用。
                flush_and_fsync(handle)
            if written == 0:
                raise SiteError(
                    "站点返回空文件（Content-Type=%s）。可能触发下载校验/验证码，请稍后重试。" % content_type
                )
            if not header_probe.startswith(b"%PDF"):
                raise SiteError(
                    "站点返回内容不是 PDF（起始字节 %r，Content-Type=%s）。" % (header_probe, content_type)
                )
            if declared and written != declared:
                raise SiteError("下载不完整：声明 %d 字节，实际 %d 字节。" % (declared, written))
            try:
                replace_with_retry(tmp, dest)
            except OSError as exc:
                # 目标文件被占用等落盘失败：转成可重试的业务错误，而不是“内部错误”。
                log("重命名失败：%s -> %s: %r" % (tmp, dest, exc))
                raise SiteError(str(exc))
        finally:
            remove_quietly(tmp)
    finally:
        close_quietly(resp)

    _sleep_interval(cfg)
    elapsed_ms = int((time.time() - t0) * 1000)
    result = {
        "ok": True,
        "saved_path": str(dest),
        "filename": filename,
        "size_bytes": written,
        "sha256": sha.hexdigest(),
        "standard": {
            "no": detail.get("no"),
            "name": detail.get("name"),
            "status": detail.get("status"),
            "publish_date": detail.get("publish_date"),
            "implement_date": detail.get("implement_date"),
            "hcno": hcno,
        },
        "source": {
            "detail_url": detail_url,
            "show_url": show_url,
            "view_url": view_url,
            "content_type": content_type,
        },
        "elapsed_ms": elapsed_ms,
    }
    return result


TOOL_HANDLERS = {
    "openstd_search": tool_search,
    "openstd_check": tool_check,
    "openstd_download": tool_download,
}

# ---------------------------------------------------------------------------
# 统一 MCP stdio 运行时（见 servers/mcp_common.py）
# ---------------------------------------------------------------------------

def main():
    run_stdio_server("openstd", TOOLS, TOOL_HANDLERS)


if __name__ == "__main__":
    main()
