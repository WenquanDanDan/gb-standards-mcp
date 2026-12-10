#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""工程建设标准化信息网 / 国家工程建设标准数据中心（www.ccsn.org.cn）本地 MCP 服务器。

纯 Python 标准库实现，stdio JSON-RPC 2.0。工具：
  ccsn_search    检索工程建设标准（题录：标准号/名称/状态/发布日期等）
  ccsn_check     检查标准是否存在 + 详情 + 是否提供全文 PDF
  ccsn_download  下载站点公开提供的标准全文 PDF（无全文记录返回站点情况）

站点公开接口无需登录/API Key；全文 PDF 由公开详情页自身内嵌的
/newweb/api/AccessoryMgeSvr.assx/getFile?id=<FullTextFile> 提供。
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
CONFIG_PATH = CONFIG_DIR / "ccsn.json"

DEFAULT_CONFIG = {
    "base_url": "https://www.ccsn.org.cn",
    "api_prefix": "/newweb/api/",
    "web_prefix": "/newweb",
    "timeout_seconds": 60,
    "download_timeout_seconds": 300,
    "default_output_dir": "standards/ccsn",
    "max_download_mb": 500,
    "request_interval_ms": 350,
    "user_agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "accept_language": "zh-CN,zh;q=0.9",
}

STATUS_RANK = {"现行": 0, "即将实施": 1, "废止": 9}
UUID_RE = re.compile(r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$")

TOOLS = [
    {
        "name": "ccsn_search",
        "description": (
            "在工程建设标准化信息网（www.ccsn.org.cn，国家工程建设标准数据中心）按标准号或名称检索工程建设标准。"
            "返回标准号、名称、状态、类型、发布/实施日期、记录 guid 等题录信息，支持翻页。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "keyword": {
                    "type": "string",
                    "description": "关键词：标准号（如 GB/T50001-2017、GB50003-2011）或名称（如 房屋建筑制图统一标准）；空字符串=全部",
                },
                "page": {"type": "integer", "minimum": 1, "default": 1, "description": "页码"},
                "page_size": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "default": 10,
                    "description": "每页条数（站点上限 100）",
                },
            },
            "required": ["keyword"],
        },
    },
    {
        "name": "ccsn_check",
        "description": (
            "检查某个工程建设标准是否存在，并返回详情（标准号、名称、英文名、状态、类型、发布/实施/废止日期、"
            "主编单位、公告信息等）以及站点是否提供全文 PDF（fulltext_available / fulltext_url）。"
            "支持标准号、标准名称或记录 guid。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "标准号（如 GB/T50001-2017）、标准名称或 36 位记录 guid",
                }
            },
            "required": ["query"],
        },
    },
    {
        "name": "ccsn_download",
        "description": (
            "下载工程建设标准化信息网公开提供的标准全文 PDF。若该记录只有题录、无全文文件，会返回站点情况而不下载。"
            "文件名优先使用站点 Content-Disposition，默认保存到 workspace/standards/ccsn/。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "标准号、精确名称或 36 位记录 guid"},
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
    print("[ccsn] " + str(message), file=sys.stderr, flush=True)


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict):
            cfg.update(raw)
    except FileNotFoundError:
        pass
    except Exception as exc:
        log("配置读取失败，用默认配置: %s" % exc)
    cfg["base_url"] = str(cfg.get("base_url") or DEFAULT_CONFIG["base_url"]).rstrip("/")
    out = str(cfg.get("default_output_dir") or "standards/ccsn")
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
        ("Accept", "application/json, text/plain, */*"),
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


def _referer(cfg):
    return cfg["base_url"] + cfg.get("web_prefix", "/newweb") + "/standardQuery"


def http_open(cfg, url, fields=None, timeout=None):
    headers = {}
    data = None
    if fields is not None:
        data = urllib.parse.urlencode(fields).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
    headers["Referer"] = _referer(cfg)
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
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


def api_post(cfg, method, fields):
    url = cfg["base_url"] + cfg.get("api_prefix", "/newweb/api/") + method
    resp = http_open(cfg, url, fields)
    raw = resp.read().decode("utf-8", "replace")
    try:
        return json.loads(raw)
    except Exception:
        raise SiteError("接口 %s 返回非 JSON：%s" % (method, raw[:200]))


# ---------------------------------------------------------------------------
# 文本
# ---------------------------------------------------------------------------

_DASHES = "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\uff0d\ufe58\ufe63"


def _nfkc(text):
    return unicodedata.normalize("NFKC", str(text or ""))


def strip_html(fragment, limit=800):
    text = re.sub(r"<br\s*/?>", "\n", fragment or "", flags=re.I)
    text = re.sub(r"</p>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = (
        text.replace("&nbsp;", " ")
        .replace("&ensp;", " ")
        .replace("&amp;", "&")
        .replace("&quot;", '"')
        .replace("&#39;", "'")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
    )
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text).strip()
    return text[:limit]


def normalize_code(value):
    text = _nfkc(value).translate({ord(ch): "-" for ch in _DASHES}).upper()
    return re.sub(r"\s+", "", text)


def is_code_like(value):
    text = normalize_code(value)
    return bool(re.match(r"^GB(?:/[TZ])?\d", text))


def date_part(value):
    m = re.match(r"(\d{4}-\d{2}-\d{2})", str(value or ""))
    return m.group(1) if m else ""


def sort_date_key(value):
    d = date_part(value)
    return int(d.replace("-", "")) if d else 0


def code_matches_code(record_code, query):
    qn = normalize_code(query)
    rn = normalize_code(record_code)
    if rn == qn:
        return True
    base = re.split(r"[（(]", rn)[0]
    if base == qn:
        return True
    if rn.startswith(qn) and len(rn) > len(qn) and rn[len(qn)] in "(（":
        return True
    return False


def search_variants(query):
    raw = _nfkc(query).translate({ord(ch): "-" for ch in _DASHES}).strip()
    compact = re.sub(r"\s+", "", raw)
    variants = []

    def add(v):
        v = (v or "").strip()
        if v and v not in variants:
            variants.append(v)

    add(raw)
    add(compact)
    m = re.match(r"^GB(\d.*)$", compact, re.I)
    if m:
        add("GB/T" + m.group(1))
    m2 = re.match(r"^GB/T(\d.*)$", compact, re.I)
    if m2:
        add("GB" + m2.group(1))
    return variants


# ---------------------------------------------------------------------------
# 搜索 / 详情
# ---------------------------------------------------------------------------

def map_list_item(row):
    return {
        "no": (row.get("StandardCode") or "").strip(),
        "name": (row.get("StandardCNName") or "").strip(),
        "status": (row.get("StandardState") or "").strip(),
        "type": (row.get("StandardType") or "").strip(),
        "publish_date": date_part(row.get("PublishDate")),
        "implement_date": date_part(row.get("PerformDate")),
        "abolish_date": date_part(row.get("AbolishDate")),
        "guid": (row.get("Guid") or "").strip(),
        "replace_standard_code": (row.get("ReplaceStandardCode") or "").strip(),
    }


def search_page(cfg, keyword, page=1, page_size=10):
    payload = api_post(
        cfg,
        "StandardQuery.assx/queryStandard",
        {"gjz": keyword, "pageIndex": int(page), "pageSize": int(page_size)},
    )
    if not isinstance(payload, dict) or "List" not in payload:
        raise SiteError("查询接口返回结构异常：%s" % json.dumps(payload, ensure_ascii=False)[:200])
    items = [map_list_item(row) for row in payload.get("List") or []]
    return {
        "total": int(payload.get("Total") or 0),
        "page": int(payload.get("PageNum") or page),
        "pages": int(payload.get("Pages") or 0),
        "page_size": int(payload.get("PageSize") or page_size),
        "returned": len(items),
        "items": items,
    }


def search_with_variants(cfg, keyword, page=1, page_size=10):
    last = None
    for kw in search_variants(keyword) if keyword.strip() else [""]:
        last = search_page(cfg, kw, page, page_size)
        if last["total"] > 0:
            last["keyword_used"] = kw
            return last
    if last is None:
        last = search_page(cfg, keyword, page, page_size)
    last["keyword_used"] = keyword
    return last


def fetch_detail(cfg, guid):
    payload = api_post(cfg, "StandardQuery.assx/queryStandardByGuid", {"guid": guid})
    if not isinstance(payload, dict) or not payload.get("StandardCode"):
        return {"found": False, "guid": guid, "note": "站点未返回该 guid 的题录详情"}
    fulltext_file = (payload.get("FullTextFile") or "").strip()
    fulltext_url = ""
    if fulltext_file:
        fulltext_url = (
            cfg["base_url"]
            + cfg.get("api_prefix", "/newweb/api/")
            + "AccessoryMgeSvr.assx/getFile?id="
            + urllib.parse.quote(fulltext_file)
        )
    detail = {
        "found": True,
        "guid": (payload.get("Guid") or guid).strip(),
        "no": (payload.get("StandardCode") or "").strip(),
        "name": (payload.get("StandardCNName") or "").strip(),
        "name_en": (payload.get("StandardENName") or "").strip(),
        "status": (payload.get("StandardState") or "").strip(),
        "type": (payload.get("StandardType") or "").strip(),
        "publish_date": date_part(payload.get("PublishDate")),
        "implement_date": date_part(payload.get("PerformDate")),
        "abolish_date": date_part(payload.get("AbolishDate")),
        "approval_department": (payload.get("ApprovalDep") or "").strip(),
        "publish_units": (payload.get("PublishUnits") or "").strip(),
        "publish_unit": (payload.get("PubUnit") or "").strip(),
        "edit_units": (payload.get("EditUnits") or "").strip(),
        "edit_sector": (payload.get("EditSector") or "").strip(),
        "edit_department": (payload.get("EditDepartment") or "").strip(),
        "publisher": (payload.get("PublishCompany") or "").strip(),
        "publish_price": payload.get("PublishPrice"),
        "total_page_count": payload.get("TotalPageCount"),
        "has_commentary": payload.get("HasCommentary"),
        "fulltext_available": bool(fulltext_file),
        "fulltext_file": fulltext_file,
        "fulltext_type": payload.get("FullTextType"),
        "fulltext_url": fulltext_url,
        "notice_num": (payload.get("NoticeNum") or "").strip(),
        "notice_title": (payload.get("NoticeTitle") or "").strip(),
        "scope": strip_html(payload.get("Scope")),
        "purpose": strip_html(payload.get("Purpose")),
        "main_content": strip_html(payload.get("MainContent"), limit=1200),
        "url": "%s%s/standardQuery?guid=%s&showDetail=true" % (
            cfg["base_url"],
            cfg.get("web_prefix", "/newweb"),
            urllib.parse.quote((payload.get("Guid") or guid).strip()),
        ),
    }
    if not detail["fulltext_available"]:
        detail["site_reason"] = "站点该记录只有题录，未提供全文 PDF（FullTextFile 为空）。"
    return detail


# ---------------------------------------------------------------------------
# 下载
# ---------------------------------------------------------------------------

def resolve_record(cfg, query):
    query = str(query or "").strip()
    if UUID_RE.match(query):
        detail = fetch_detail(cfg, query)
        if not detail.get("found"):
            raise SiteError("guid %s 的记录不存在：%s" % (query, detail.get("note", "")))
        return detail

    result = search_with_variants(cfg, query, page=1, page_size=50)
    records = result["items"]
    if not records:
        raise SiteError("站点未找到与 %r 匹配的工程建设标准。" % query)
    if is_code_like(query):
        exact = [r for r in records if code_matches_code(r.get("no"), query)]
        pool = exact or records
        if not exact and len(records) > 1:
            cand = [
                {"no": r.get("no"), "name": r.get("name"), "status": r.get("status"), "guid": r.get("guid")}
                for r in records[:8]
            ]
            raise SiteError(
                "没有标准号与 %r 完全一致的结果，为避免误下载已停止；候选：%s"
                % (query, json.dumps(cand, ensure_ascii=False))
            )
        chosen = sorted(
            pool,
            key=lambda r: (STATUS_RANK.get(r.get("status"), 5), -sort_date_key(r.get("publish_date"))),
        )[0]
    else:
        if len(records) == 1:
            chosen = records[0]
        else:
            cand = [
                {"no": r.get("no"), "name": r.get("name"), "status": r.get("status"), "guid": r.get("guid")}
                for r in records[:8]
            ]
            raise SiteError(
                "名称 %r 匹配到 %d 条记录，无法唯一确定；请改用标准号或指定 guid。候选：%s"
                % (query, len(records), json.dumps(cand, ensure_ascii=False))
            )
    detail = fetch_detail(cfg, chosen["guid"])
    if not detail.get("found"):
        raise SiteError("标准 %s 详情不可用：%s" % (chosen.get("no"), detail.get("note", "")))
    return detail


def _filename_from_cd(header_value, sample_url=""):
    """优先取 Content-Disposition；站点可能用 + 表示空格、%XX 表示中文。"""
    raw = ""
    if header_value:
        m = re.search(r'filename\s*=\s*"?([^";]+)"?', str(header_value), re.I)
        if m:
            raw = m.group(1).strip().strip('"')
    if not raw and sample_url:
        raw = urllib.parse.urlparse(sample_url).path.rsplit("/", 1)[-1]
    if not raw:
        return ""
    name = urllib.parse.unquote(raw)
    name = name.replace("+", " ")
    return name


def _safe_filename(name, fallback):
    name = (name or "").strip() or (fallback or "standard")
    name = name.replace("\\", "_").replace("/", "_")
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name).strip().rstrip(".")
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    return name


def download_record(cfg, detail, output_dir, overwrite):
    if not detail.get("fulltext_available") or not detail.get("fulltext_file"):
        raise SiteError(
            "站点该记录未提供全文 PDF（仅题录）。标准：%s %s；%s"
            % (detail.get("no"), detail.get("name"), detail.get("site_reason", ""))
        )
    outdir = Path(os.path.expanduser(output_dir)) if output_dir else Path(cfg["default_output_dir"])
    if not outdir.is_absolute():
        outdir = WORKSPACE / outdir
    outdir = outdir.resolve()
    outdir.mkdir(parents=True, exist_ok=True)

    t0 = time.time()
    url = detail["fulltext_url"]
    resp = http_open(cfg, url, timeout=cfg.get("download_timeout_seconds", 300))
    # resp 必须在 finally 中关闭：HTTP 流读完后立刻释放连接/句柄，避免影响 Windows 上的 rename。
    try:
        content_type = str(resp.headers.get("Content-Type") or "")
        content_disp = resp.headers.get("Content-Disposition") or ""
        content_length = resp.headers.get("Content-Length")
        fallback = "%s %s.pdf" % (detail.get("no", ""), detail.get("name", ""))
        filename = _safe_filename(_filename_from_cd(content_disp, url), fallback)
        dest = outdir / filename
        if dest.exists() and not overwrite:
            raise SiteError("文件已存在：%s（如需覆盖请传 overwrite=true）" % dest)
        declared = 0
        try:
            declared = int(content_length) if content_length not in (None, "") else 0
        except Exception:
            declared = 0
        max_bytes = int(float(cfg.get("max_download_mb") or 500) * 1024 * 1024)
        if declared and declared > max_bytes:
            raise SiteError("站点返回文件 %d 字节，超过上限 %d。" % (declared, max_bytes))

        tmp = unique_part_path(dest)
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
                # with 内最后一步：刷盘 + fsync；随后句柄立即关闭，rename 前不残留占用。
                flush_and_fsync(handle)
            if written == 0:
                raise SiteError("站点返回空文件（Content-Type=%s）。" % content_type)
            if not probe.startswith(b"%PDF"):
                raise SiteError("站点返回内容不是 PDF（起始字节 %r，Content-Type=%s）。" % (probe, content_type))
            if declared and written != declared:
                raise SiteError("下载不完整：声明 %d 字节，实际 %d。" % (declared, written))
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

    return {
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
            "guid": detail.get("guid"),
            "total_page_count": detail.get("total_page_count"),
        },
        "source": {"fulltext_url": url, "detail_url": detail.get("url"), "content_type": content_type},
        "elapsed_ms": int((time.time() - t0) * 1000),
    }


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------

def tool_search(args):
    cfg = load_config()
    keyword = str(args.get("keyword") or "").strip()
    page = max(1, int(args.get("page") or 1))
    page_size = min(100, max(1, int(args.get("page_size") or 10)))
    result = search_with_variants(cfg, keyword, page, page_size)
    result["ok"] = True
    result["query"] = keyword
    return result


def tool_check(args):
    cfg = load_config()
    query = str(args.get("query") or "").strip()
    if not query:
        raise ToolInputError("query 不能为空")
    if UUID_RE.match(query):
        detail = fetch_detail(cfg, query)
        return {
            "ok": True,
            "query": query,
            "match_kind": "guid",
            "exists": bool(detail.get("found")),
            "matches": [detail] if detail.get("found") else [],
        }

    result = search_with_variants(cfg, query, page=1, page_size=50)
    records = result["items"]
    is_code = is_code_like(query)
    if is_code:
        exact = [r for r in records if code_matches_code(r.get("no"), query)]
        candidates = (exact or records)[:5]
        match_kind = "exact" if exact else "none"
        exists = bool(exact)
    else:
        candidates = records[:5]
        match_kind = "name"
        exists = bool(records)

    matches = []
    for item in candidates:
        detail = None
        try:
            detail = fetch_detail(cfg, item["guid"])
        except SiteError as exc:
            log("check 详情失败 %s: %s" % (item.get("guid"), exc))
        merged = dict(item)
        if detail and detail.get("found"):
            merged.update({k: v for k, v in detail.items() if v not in (None, "")})
        matches.append(merged)

    out = {
        "ok": True,
        "query": query,
        "match_kind": match_kind,
        "exists": exists,
        "total_on_site": result.get("total", 0),
        "matches": matches,
    }
    if is_code and not exists:
        out["note"] = "未找到标准号完全一致的记录；matches 为站点返回的相近结果，供核对。"
    if not is_code and exists:
        out["note"] = "按名称查询，返回前 %d 条匹配；精确结果请用标准号或 guid。" % len(matches)
    return out


def tool_download(args):
    cfg = load_config()
    query = str(args.get("query") or "").strip()
    if not query:
        raise ToolInputError("query 不能为空")
    output_dir = str(args.get("output_dir") or "").strip()
    overwrite = bool(args.get("overwrite", False))
    detail = resolve_record(cfg, query)
    return download_record(cfg, detail, output_dir, overwrite)


TOOL_HANDLERS = {
    "ccsn_search": tool_search,
    "ccsn_check": tool_check,
    "ccsn_download": tool_download,
}

# ---------------------------------------------------------------------------
# 统一 MCP stdio 运行时（见 servers/mcp_common.py）
# ---------------------------------------------------------------------------

def main():
    run_stdio_server("ccsn", TOOLS, TOOL_HANDLERS)


if __name__ == "__main__":
    main()
