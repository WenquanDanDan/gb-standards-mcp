#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""食品安全国家标准数据检索平台（sppt.cfsa.net.cn）本地 MCP 服务器。

纯 Python 标准库实现，stdio JSON-RPC 2.0。工具：
  cfsa_search    检索食品安全国家标准（按标准号/名称，可按类别过滤）
  cfsa_check     检查标准是否存在 + 详情 + 是否提供附件下载
  cfsa_download  下载站点公开提供的标准 PDF（无附件时返回站点情况）

站点为公开只读数据检索平台，无需登录/API Key。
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
CONFIG_PATH = CONFIG_DIR / "cfsa.json"

DEFAULT_CONFIG = {
    "base_url": "https://sppt.cfsa.net.cn:8086",
    "timeout_seconds": 60,
    "download_timeout_seconds": 180,
    "default_output_dir": "standards/cfsa",
    "max_download_mb": 300,
    "request_interval_ms": 400,
    "user_agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "accept_language": "zh-CN,zh;q=0.9",
}

# 食品类别（站点 lsTab 分类码）
CATEGORY_MAP = {
    "污染物": "1022",
    "微生物": "1023",
    "食品添加剂": "1024",
    "食品产品": "1025",
    "生产经营规范": "1026",
    "食品相关产品": "1027",
    "营养与特殊膳食食品": "1028",
    "理化检验方法与规程": "1029",
    "微生物检验方法与规程": "1030",
    "毒理学评价方法与程序": "1031",
    "食品中放射性物质": "2031",
    "食品营养强化剂": "1574",
    "标签": "2032",
    "农药残留": "1077",
    "兽药残留": "2030",
    "修改单": "2033",
}
CATEGORY_NAME_BY_CODE = {v: k for k, v in CATEGORY_MAP.items()}
STATUS_RANK = {"现行": 0, "即将实施": 1, "废止": 9}
UUID_RE = re.compile(r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$")

TOOLS = [
    {
        "name": "cfsa_search",
        "description": (
            "在食品安全国家标准数据检索平台（sppt.cfsa.net.cn）按标准号或名称检索食品安全国家标准。"
            "返回标准号、标准名称、发布日期、实施日期、记录 ID 及附件信息（可下载时给出 file_guid）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "keyword": {
                    "type": "string",
                    "description": "关键词：标准号（如 GB 2760-2024）或标准名称（如 食品添加剂使用标准）；可为空但要配合 category",
                },
                "category": {
                    "type": "string",
                    "description": "可选：食品类别中文名（如 食品添加剂、理化检验方法与规程）或类别代码（如 1024）；缺省=全部",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "default": 20,
                    "description": "返回条数上限（站点按发布日期倒序返回前 N 条）",
                },
            },
            "required": ["keyword"],
        },
    },
    {
        "name": "cfsa_check",
        "description": (
            "检查某个食品安全国家标准是否存在，并返回详情（标准号、名称、英文名、类别、状态、"
            "发布日期、实施日期、附件文件名）以及站点是否提供附件下载。"
            "支持标准号、标准名称或记录 GUID。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "标准号（如 GB 2760-2024）、标准名称或 36 位记录 GUID",
                }
            },
            "required": ["query"],
        },
    },
    {
        "name": "cfsa_download",
        "description": (
            "下载食品安全国家标准数据检索平台公开提供的标准 PDF。若无附件（站点未提供全文）会返回站点情况；"
            "文件名使用站点 Content-Disposition 原文件名，默认保存到 workspace/standards/cfsa/。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "标准号、精确名称或 36 位记录 GUID"},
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
    print("[cfsa] " + str(message), file=sys.stderr, flush=True)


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
    out = str(cfg.get("default_output_dir") or "standards/cfsa")
    if not os.path.isabs(out):
        out = str(WORKSPACE / out)
    cfg["default_output_dir"] = os.path.normpath(out)
    return cfg


# ---------------------------------------------------------------------------
# HTTP 会话
# ---------------------------------------------------------------------------

_cookie_jar = http.cookiejar.CookieJar()
_opener = None
_initialized = False


def get_opener(cfg):
    global _opener
    if _opener is None:
        _opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(_cookie_jar)
        )
    _opener.addheaders = [
        ("User-Agent", str(cfg.get("user_agent") or DEFAULT_CONFIG["user_agent"])),
        ("Accept", "application/json, text/javascript, text/html, */*; q=0.01"),
        ("Accept-Language", str(cfg.get("accept_language") or "zh-CN,zh;q=0.9")),
        ("X-Requested-With", "XMLHttpRequest"),
    ]
    return _opener


def _sleep(cfg):
    try:
        ms = int(cfg.get("request_interval_ms") or 0)
    except Exception:
        ms = 0
    if ms > 0:
        time.sleep(ms / 1000.0)


def http_open(cfg, path, fields=None, timeout=None):
    url = cfg["base_url"] + path
    data = None
    headers = {}
    if fields is not None:
        data = urllib.parse.urlencode(fields).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    to = float(timeout if timeout is not None else cfg.get("timeout_seconds", 60))
    try:
        resp = get_opener(cfg).open(req, timeout=to)
    except urllib.error.HTTPError as exc:
        raise SiteError("站点返回 HTTP %s：%s" % (exc.code, path))
    except urllib.error.URLError as exc:
        raise SiteError("网络无法访问站点：%s" % exc.reason)
    except TimeoutError:
        raise SiteError("访问站点超时：%s" % path)
    _sleep(cfg)
    return resp


def ensure_session(cfg):
    global _initialized
    if _initialized:
        return
    resp = http_open(cfg, "/db", {"task": "index"})
    resp.read()
    _initialized = True
    time.sleep(0.4)


# ---------------------------------------------------------------------------
# 文本工具
# ---------------------------------------------------------------------------

_DASHES = "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\uff0d\ufe58\ufe63"
_TRANSLATE = {ord(ch): "-" for ch in _DASHES}
_TRANSLATE[ord("\uff0f")] = "/"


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
    text = _nfkc(value).translate(_TRANSLATE).upper()
    return re.sub(r"\s+", "", text)


def is_code_like(value):
    text = normalize_code(value)
    return bool(re.match(r"^GB(?:/[TZ])?\d", text))


def _date_part(value):
    m = re.match(r"(\d{4}-\d{2}-\d{2})", str(value or ""))
    return m.group(1) if m else ""


def _sort_date_key(value):
    d = _date_part(value)
    return int(d.replace("-", "")) if d else 0


def _search_variants(query):
    raw = _nfkc(query).translate(_TRANSLATE).strip()
    compact = re.sub(r"\s+", "", raw)
    variants = []

    def add(v):
        v = (v or "").strip()
        if v and v not in variants:
            variants.append(v)

    add(raw)
    add(compact)
    add(compact.upper())
    m = re.match(r"^(GB(?:/T|/Z)?)(\d.*)$", compact, re.I)
    if m:
        add(m.group(1).upper() + " " + m.group(2))
    return variants


# ---------------------------------------------------------------------------
# 搜索
# ---------------------------------------------------------------------------

def _resolve_category(value):
    if not value:
        return "", ""
    value = str(value).strip()
    if value in CATEGORY_MAP:
        return CATEGORY_MAP[value], value
    if value in CATEGORY_NAME_BY_CODE:
        return value, CATEGORY_NAME_BY_CODE[value]
    raise ToolInputError(
        "未知 food category：%s；可用中文名或代码：%s"
        % (value, "、".join("%s(%s)" % (k, v) for k, v in CATEGORY_MAP.items()))
    )


def _search_once(cfg, keyword, category_code, limit):
    ensure_session(cfg)
    resp = http_open(
        cfg,
        "/db?task=indexSearch",
        {
            # 站点检索逻辑：关键词检索时必须传大值（9999）才返回结果，小值会返回空列表；
            # 条数在本地按 limit 截断。
            "isLength": 9999,
            "num_tn": 5,
            "standard_type": category_code or "",
            "keyword": keyword,
        },
    )
    raw = resp.read().decode("utf-8", "replace")
    try:
        data = json.loads(raw)
    except Exception:
        raise SiteError("搜索接口返回非 JSON：%s" % raw[:200])
    if not isinstance(data, list):
        raise SiteError("搜索接口返回结构异常：%s" % raw[:200])
    items = []
    for row in data:
        attachments = []
        for fj in row.get("FJ") or []:
            attachments.append(
                {
                    "file_guid": (fj.get("ID_F") or "").strip(),
                    "fact_name": (fj.get("FACT_NAME") or "").strip(),
                }
            )
        items.append(
            {
                "no": (row.get("CODE") or "").strip(),
                "name": (row.get("TITLE") or "").strip(),
                "publish_date": _date_part(row.get("PDATE")),
                "implement_date": _date_part(row.get("SSRQ")),
                "guid": (row.get("ID") or "").strip(),
                "attachments": attachments,
                "downloadable": bool(attachments),
            }
        )
    return items


def search_records(cfg, keyword, category, limit):
    category_code, category_name = _resolve_category(category)
    limit = max(1, min(int(limit or 20), 200))
    seen = set()
    merged = []
    keyword_used = ""
    variants = [keyword.strip()] if keyword.strip() else [""]
    for kw in variants:
        items = _search_once(cfg, kw, category_code, limit)
        keyword_used = kw
        for it in items:
            key = it.get("guid") or (it.get("no"), it.get("publish_date"))
            if key in seen:
                continue
            seen.add(key)
            merged.append(it)
        if merged:
            break
    if not merged and keyword.strip():
        # 站点偶发瞬时返回空，延迟重试一次
        time.sleep(1.5)
        items = _search_once(cfg, keyword.strip(), category_code, limit)
        keyword_used = keyword.strip()
        for it in items:
            key = it.get("guid") or (it.get("no"), it.get("publish_date"))
            if key in seen:
                continue
            seen.add(key)
            merged.append(it)
    return merged[:limit], category_code, category_name, keyword_used


# ---------------------------------------------------------------------------
# 详情
# ---------------------------------------------------------------------------

def fetch_detail(cfg, record_guid, record_type=2):
    ensure_session(cfg)
    path = "/db?task=goto&type=%d&guid=%s" % (record_type, urllib.parse.quote(record_guid))
    resp = http_open(
        cfg,
        path,
        {
            "task": "goto",
            "accessData": "gj",
            "bzlb": "",
            "fact_name": "",
            "file_guid": "",
            "keyword": "",
        },
    )
    html = resp.read().decode("utf-8", "replace")
    name_m = re.search(r"标准名称\s*</template>\s*(.*?)\s*</el-descriptions-item>", html, re.S)
    en_m = re.search(r"英文名称\s*</template>\s*(.*?)\s*</el-descriptions-item>", html, re.S)
    cat_m = re.search(r"标准类别\s*</template>\s*(.*?)\s*</el-descriptions-item>", html, re.S)
    pub_m = re.search(r"发布日期\s*</template>\s*(.*?)\s*</el-descriptions-item>", html, re.S)
    imp_m = re.search(r"实施日期\s*</template>\s*(.*?)\s*</el-descriptions-item>", html, re.S)
    code_m = re.search(r"标准号:\s*([^<\n]+)", html)
    status_m = re.search(r'<span class="type">\s*(.*?)\s*</span>', html, re.S)
    if not code_m and not name_m:
        return {"found": False, "guid": record_guid, "note": "站点未返回可识别的标准详情页"}

    attachments = []
    for block in re.findall(r'<div class="fjFileItem">(.*?)</div>\s*</div>', html, re.S):
        file_g = re.search(r"load\('([^']+)'\)", block)
        fact = re.search(r"preview\('([^']+)'\)", block)
        display = re.search(r"<span>(.*?)</span>", block, re.S)
        if not file_g:
            continue
        attachments.append(
            {
                "display_name": strip_tags(display.group(1)) if display else "",
                "file_guid": file_g.group(1).strip(),
                "fact_name": fact.group(1).strip() if fact else "",
            }
        )
    detail = {
        "found": True,
        "guid": record_guid,
        "no": strip_tags(code_m.group(1)) if code_m else "",
        "name": strip_tags(name_m.group(1)) if name_m else "",
        "name_en": strip_tags(en_m.group(1)) if en_m else "",
        "category": strip_tags(cat_m.group(1)) if cat_m else "",
        "status": strip_tags(status_m.group(1)) if status_m else "",
        "publish_date": _date_part(strip_tags(pub_m.group(1))) if pub_m else "",
        "implement_date": _date_part(strip_tags(imp_m.group(1))) if imp_m else "",
        "attachments": attachments,
        "downloadable": bool(attachments),
        "url": "%s/db?task=goto&type=%d&guid=%s" % (cfg["base_url"], record_type, record_guid),
    }
    if not detail["downloadable"]:
        detail["site_reason"] = "站点详情页未提供附件下载（该记录未公开全文）。"
    return detail


# ---------------------------------------------------------------------------
# 解析目标 + 下载
# ---------------------------------------------------------------------------

def _pick_best(records):
    def key(item):
        return (
            STATUS_RANK.get(item.get("status"), 5),
            -_sort_date_key(item.get("publish_date")),
        )

    return sorted(records, key=key)[0]


def resolve_record(cfg, query):
    query = str(query or "").strip()
    if UUID_RE.match(query):
        detail = fetch_detail(cfg, query)
        if not detail.get("found"):
            raise SiteError("记录 %s 不存在：%s" % (query, detail.get("note", "")))
        return detail

    records, _, _, _ = search_records(cfg, query, "", 50)
    if not records:
        raise SiteError("站点未找到与 %r 匹配的食品安全国家标准（关键词无结果）。" % query)
    if is_code_like(query):
        qnorm = normalize_code(query)
        exact = [r for r in records if normalize_code(r.get("no")) == qnorm]
        pool = exact or records
        if not exact and len(records) > 1:
            cand = [
                {"no": r.get("no"), "name": r.get("name"), "publish_date": r.get("publish_date"), "guid": r.get("guid")}
                for r in records[:8]
            ]
            raise SiteError(
                "没有标准号与 %r 完全一致的结果，为避免误下载已停止；候选：%s"
                % (query, json.dumps(cand, ensure_ascii=False))
            )
        chosen = _pick_best(pool)
    else:
        if len(records) == 1:
            chosen = records[0]
        else:
            cand = [
                {"no": r.get("no"), "name": r.get("name"), "publish_date": r.get("publish_date"), "guid": r.get("guid")}
                for r in records[:8]
            ]
            raise SiteError(
                "名称 %r 匹配到 %d 条记录，无法唯一确定；请改用标准号或指定 guid。候选：%s"
                % (query, len(records), json.dumps(cand, ensure_ascii=False))
            )
    detail = fetch_detail(cfg, chosen["guid"])
    if not detail.get("found"):
        raise SiteError("标准 %s 详情页不可用：%s" % (chosen.get("no"), detail.get("note", "")))
    return detail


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
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    return name


def download_record(cfg, detail, output_dir, overwrite):
    if not detail.get("downloadable"):
        raise SiteError(
            "站点不提供该标准的下载（未公开全文附件）。标准：%s %s；%s"
            % (detail.get("no"), detail.get("name"), detail.get("site_reason", ""))
        )
    attachment = detail["attachments"][0]
    outdir = Path(os.path.expanduser(output_dir)) if output_dir else Path(cfg["default_output_dir"])
    if not outdir.is_absolute():
        outdir = WORKSPACE / outdir
    outdir = outdir.resolve()
    outdir.mkdir(parents=True, exist_ok=True)

    t0 = time.time()
    ensure_session(cfg)
    resp = http_open(
        cfg,
        "/cfsa_aiguo",
        {
            "task": "d_p",
            "guid": detail["guid"],
            "file_guid": attachment["file_guid"],
            "num_tn": "",
            "type": "2",
            "fact_name": attachment.get("fact_name", ""),
            "filePath": "/opt/tomcat/Res_upload/swfupload/",
            "title_tip": detail.get("name", ""),
        },
        timeout=cfg.get("download_timeout_seconds", 180),
    )
    # resp 必须在 finally 中关闭：HTTP 流读完后立刻释放连接/句柄，避免影响 Windows 上的 rename。
    try:
        content_type = str(resp.headers.get("Content-Type") or "")
        content_disp = resp.headers.get("Content-Disposition") or ""
        content_length = resp.headers.get("Content-Length")
        fallback_name = detail.get("attachments")[0].get("display_name") or (
            detail.get("no", "").replace("/", "_") + ".pdf"
        )
        filename = _safe_filename(_filename_from_cd(content_disp), fallback_name)
        dest = outdir / filename
        if dest.exists() and not overwrite:
            raise SiteError("文件已存在：%s（如需覆盖请传 overwrite=true）" % dest)
        declared = 0
        try:
            declared = int(content_length) if content_length not in (None, "") else 0
        except Exception:
            declared = 0
        max_bytes = int(float(cfg.get("max_download_mb") or 300) * 1024 * 1024)
        if declared and declared > max_bytes:
            raise SiteError("站点返回文件 %d 字节，超过上限 %d。" % (declared, max_bytes))

        tmp = unique_part_path(dest)
        sha = hashlib.sha256()
        written = 0
        probe = b""
        try:
            with open(tmp, "wb") as handle:
                while True:
                    chunk = resp.read(256 * 1024)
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
        },
        "source": {"detail_url": detail.get("url"), "content_type": content_type},
        "elapsed_ms": int((time.time() - t0) * 1000),
    }


# ---------------------------------------------------------------------------
# 工具实现
# ---------------------------------------------------------------------------

def tool_search(args):
    cfg = load_config()
    keyword = str(args.get("keyword") or "").strip()
    category = str(args.get("category") or "").strip()
    if not keyword and not category:
        raise ToolInputError("keyword 与 category 至少提供一个")
    limit = int(args.get("limit") or 20)
    records, category_code, category_name, keyword_used = search_records(cfg, keyword, category, limit)
    return {
        "ok": True,
        "keyword": keyword,
        "keyword_used": keyword_used,
        "category": category_name or "",
        "category_code": category_code,
        "total_returned": len(records),
        "items": records,
        "note": "站点按发布日期倒序返回前 limit 条，无 offset 分页；更精确请用标准号或缩小类别。",
    }


def tool_check(args):
    cfg = load_config()
    query = str(args.get("query") or "").strip()
    if not query:
        raise ToolInputError("query 不能为空")
    if UUID_RE.match(query):
        detail = fetch_detail(cfg, query.upper())
        return {"ok": True, "query": query, "match_kind": "guid", "exists": bool(detail.get("found")), "matches": [detail] if detail.get("found") else []}

    records, _, _, _ = search_records(cfg, query, "", 50)
    is_code = is_code_like(query)
    if is_code:
        qnorm = normalize_code(query)
        exact = [r for r in records if normalize_code(r.get("no")) == qnorm]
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
        "total_returned": len(records),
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
    "cfsa_search": tool_search,
    "cfsa_check": tool_check,
    "cfsa_download": tool_download,
}

# ---------------------------------------------------------------------------
# 统一 MCP stdio 运行时（见 servers/mcp_common.py）
# ---------------------------------------------------------------------------

def main():
    run_stdio_server("cfsa", TOOLS, TOOL_HANDLERS)


if __name__ == "__main__":
    main()
