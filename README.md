# GB Standards MCP

> 把四个中国官方标准数据源接入任意 MCP 客户端的本地 stdio 服务器套件。
>
> 纯 Python 标准库、零第三方依赖；四个服务器共享同一套 MCP 运行时、工具面（search / check / download）、响应信封与配置格式。
>
> 本项目由Deepseek V4.1-flash通过Deepseek Harness编写。

本仓库提供四个互相独立的 MCP Server，每个只负责一个官方数据源：

| Server | 数据源 | 内容 | 工具 |
| --- | --- | --- | --- |
| `openstd` | [国家标准全文公开系统](https://openstd.samr.gov.cn) | GB、GB/T、GB/Z 国家标准 | `openstd_search` / `openstd_check` / `openstd_download` |
| `cfsa` | [食品安全国家标准数据检索平台](https://sppt.cfsa.net.cn:8086/db) | 食品安全国家标准（GB 2760、GB 5009 系列等） | `cfsa_search` / `cfsa_check` / `cfsa_download` |
| `ccsn` | [工程建设标准化信息网](https://www.ccsn.org.cn/newweb/standardQuery) | 工程建设标准（GB 50xxx、GB/T 50xxx 等题录与公开全文） | `ccsn_search` / `ccsn_check` / `ccsn_download` |
| `mee` | [生态环境部标准文本](https://www.mee.gov.cn/ywgz/fgbz/bz/) | 生态环境标准（HJ、GB 等） | `mee_search` / `mee_check` / `mee_download` |

> 非官方项目。所有数据版权归原发布机构所有；
>
> 本项目只做公开数据的检索与下载封装，不转载、不镜像标准正文。

---

## 目录

- [特性](#特性)
- [快速开始](#快速开始)
- [在 MCP 客户端中注册](#在-mcp-客户端中注册)
- [工具参考](#工具参考)
- [统一约定](#统一约定)
- [配置](#配置)
- [目录结构](#目录结构)
- [测试](#测试)
- [合规与免责声明](#合规与免责声明)
- [Roadmap](#roadmap)
- [Contributing](#contributing)
- [License](#license)

---

## 特性

- **四个数据源、一套使用方式**：每个 server 都提供 `search` / `check` / `download` 三个工具，参数命名与返回字段尽量对齐。
- **统一协议实现**：共用 `servers/mcp_common.py`，按行 JSON-RPC 2.0（MCP stdio），通知不回帧，未知方法回 `-32601`，业务失败用 `isError=true` 而不是崩溃。
- **统一响应信封**：成功 `{"ok": true, "server": ..., "tool": ..., ...}`；失败 `{"ok": false, "server": ..., "tool": ..., "error": "..."}`。
- **零依赖**：只用 Python 标准库（`urllib`、`json`、`http.cookiejar` 等），不需要 `pip install`。
- **可配置**：站点地址、超时、下载目录、大小上限、请求节流、User-Agent 都在 `config/<server>.json`。
- **可离线测试**：`tests/smoke_stdio.py` 不联网验证握手与工具清单；`tests/smoke_live.py` 联网跑一次真实检索。
- **下载保护**：流式写盘、原子替换、`%PDF` 魔数校验、大小上限、断点文件清理、同名默认不覆盖。

## 快速开始

### 环境

- Python 3.10+（只在 3.14 上实测，3.10/3.11/3.12 应同样可用）
- 能访问上述四个官方站点（中国大陆网络环境）

### 安装

```bash
git clone https://github.com/<you>/gb-standards-mcp.git
cd gb-standards-mcp

# 生成实际配置（不要提交 config/*.json，已在 .gitignore 中忽略）
cp config/openstd.example.json config/openstd.json
cp config/cfsa.example.json   config/cfsa.json
cp config/ccsn.example.json   config/ccsn.json
cp config/mee.example.json    config/mee.json
```

Windows PowerShell：

```powershell
Copy-Item config\openstd.example.json config\openstd.json
Copy-Item config\cfsa.example.json   config\cfsa.json
Copy-Item config\ccsn.example.json   config\ccsn.json
Copy-Item config\mee.example.json    config\mee.json
```

### 离线自检

```bash
python tests/smoke_stdio.py
# PASS openstd tools: openstd_search, openstd_check, openstd_download
# PASS cfsa    tools: cfsa_search, cfsa_check, cfsa_download
# PASS ccsn    tools: ccsn_search, ccsn_check, ccsn_download
# PASS mee     tools: mee_search, mee_check, mee_download
# offline smoke: all servers OK
```

### 联网自检

```bash
# Linux / macOS
CHINASTD_LIVE=1 python tests/smoke_live.py

# Windows PowerShell
$env:CHINASTD_LIVE='1'; python tests/smoke_live.py
```

### 手动跑一个服务器

服务器从 stdin 读、往 stdout 写，一行一个 JSON-RPC 帧：

```bash
printf '%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"manual","version":"0"}}}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
  | python servers/openstd_server.py
```

## 在 MCP 客户端中注册

任何支持 stdio MCP 的客户端都可以用下面这种形式注册（`command` 指向 Python 解释器，`args` 指向某个 server 脚本，`cwd` 指向仓库根）：

```json
{
  "mcpServers": {
    "openstd": {
      "command": "python",
      "args": ["servers/openstd_server.py"],
      "cwd": "/absolute/path/to/gb-standards-mcp"
    },
    "cfsa": {
      "command": "python",
      "args": ["servers/cfsa_server.py"],
      "cwd": "/absolute/path/to/gb-standards-mcp"
    },
    "ccsn": {
      "command": "python",
      "args": ["servers/ccsn_server.py"],
      "cwd": "/absolute/path/to/gb-standards-mcp"
    },
    "mee": {
      "command": "python",
      "args": ["servers/mee_server.py"],
      "cwd": "/absolute/path/to/gb-standards-mcp"
    }
  }
}
```

DeepSeek Harness（DSH）的 `mcp_connector_configure` 等价写法（按需把路径换成你的）：

```python
mcp_connector_configure(
    name="OpenStd MCP", serverName="openstd", transport="stdio",
    command=r"D:\path\to\python.exe",
    args=[r"D:\path\to\gb-standards-mcp\servers\openstd_server.py"],
    cwd=r"D:\path\to\gb-standards-mcp", scope="global",
)
```

> 注册后工具通常会在客户端下一轮对话/下一次刷新时出现。

## 工具参考

### openstd（国家标准全文公开系统）

| 工具 | 参数 | 说明 |
| --- | --- | --- |
| `openstd_search` | `keyword`（必填，标准号/名称）、`type`：`all` / `GB` / `GB/T` / `GB/Z`、`page`、`page_size`（≤50） | 按编号或名称检索；`all` 自动排除外文版 |
| `openstd_check` | `query`（标准号/名称/32 位 hcno） | 是否存在 + 详情 + 是否可下载 + 站点原因 |
| `openstd_download` | `query` 或 `hcno`、`output_dir?`、`overwrite?` | 下载站点公开的 PDF；文件名用站点原名 |

### cfsa（食品安全国家标准数据检索平台）

| 工具 | 参数 | 说明 |
| --- | --- | --- |
| `cfsa_search` | `keyword`（可空）、`category?`（中文名或代码，如 食品添加剂/1024）、`limit`（≤200） | 按编号/名称/食品类别检索 |
| `cfsa_check` | `query`（标准号/名称/36 位记录 GUID） | 是否存在 + 详情（状态、类别、英文名、附件）+ 是否可下载 |
| `cfsa_download` | `query`、`output_dir?`、`overwrite?` | 下载附件 PDF；无附件则返回站点情况 |

食品类别代码：污染物 `1022`、微生物 `1023`、食品添加剂 `1024`、食品产品 `1025`、生产经营规范 `1026`、食品相关产品 `1027`、营养与特殊膳食食品 `1028`、理化检验方法与规程 `1029`、微生物检验方法与规程 `1030`、毒理学评价方法与程序 `1031`、食品中放射性物质 `2031`、食品营养强化剂 `1574`、标签 `2032`、农药残留 `1077`、兽药残留 `2030`、修改单 `2033`。

### ccsn（工程建设标准化信息网）

| 工具 | 参数 | 说明 |
| --- | --- | --- |
| `ccsn_search` | `keyword`（必填，可空字符串=全部）、`page`、`page_size`（≤100） | 服务端分页检索题录 |
| `ccsn_check` | `query`（标准号/名称/36 位 guid） | 是否存在 + 详情（状态、类型、主编单位、公告）+ 是否有全文 |
| `ccsn_download` | `query`、`output_dir?`、`overwrite?` | 下载站点公开全文 PDF；只有题录时返回站点情况 |

### mee（生态环境部标准文本）

| 工具 | 参数 | 说明 |
| --- | --- | --- |
| `mee_search` | `keyword`（可空）、`category?`（slug 或中文名，如 jcffbz/环境监测方法标准及监测规范）、`page`、`page_size` | 关键词走站内检索；空关键词+类别按类别浏览；都为空返回最新标准 |
| `mee_check` | `query`（标准号/名称/详情页 URL） | 是否存在 + 详情（标准号/英文名/实施日期/替代关系/附件）+ 是否可下载 |
| `mee_download` | `query`、`attachment_index?`、`output_dir?`、`overwrite?` | 下载页面公开附件（通常 PDF）；无附件返回站点情况 |

类别 slug：`shjbh` 水环境保护、`dqhjbh` 大气环境保护、`wlhj` 环境噪声与振动、`trhj` 土壤环境保护、`gthw` 固体废物与化学品环境污染控制、`hxxhj` 核辐射与电磁辐射环境保护、`stzl` 生态环境保护、`hp` 环境影响评价、`pwxk` 排污许可、`other` 其他环境保护标准、`wrfzjszc` 污染防治技术政策、`kxxjszn` 可行技术指南、`jcffbz` 环境监测方法标准及监测规范。

## 统一约定

### 协议与响应信封

- 传输：stdin/stdout 按行 JSON-RPC 2.0（UTF-8，一行一帧）；兼容忽略 `Content-Length:` 头。
- 通知（无 `id`）不回帧；`ping` 回 `{}`；未知方法回 `-32601`。
- 成功结果：

```json
{
  "ok": true,
  "server": "openstd",
  "tool": "openstd_check",
  "exists": true,
  "matches": [ ... ]
}
```

- 业务失败（工具结果里 `isError=true`，而不是 JSON-RPC error）：

```json
{
  "ok": false,
  "server": "openstd",
  "tool": "openstd_download",
  "error": "站点不提供该标准的下载……；站点原因：废止标准不提供标准文本阅读服务"
}
```

### 状态与“废止”语义

本项目**不自行判定标准是否有效**，一律转发站点状态；四个站点对废止标准的处理不同：

| Server | 搜索结果 | `check` 对废止标准 | `download` 对废止标准 |
| --- | --- | --- | --- |
| `openstd` | 列表含 `status` 字段 | `status=废止`、`downloadable=false`、带站点原文 `site_reason` | `isError=true` + 站点原因，不落盘 |
| `cfsa` | 列表不含状态（站点接口不返回），需 `check` | `status=废止`，`downloadable` 取决于站点是否还有附件（常见仍为 `true`） | 有附件就下载；无附件才报错 |
| `ccsn` | 列表含 `status`，但公开检索索引通常只收现行记录 | 按标准号通常 `exists=false`；按记录详情可见 `status=废止`、`fulltext_available=false` | 只有题录时 `isError=true` |
| `mee` | 列表无状态字段（站点不提供） | 只返回标准号/名称/实施日期/替代关系/附件，无现行/废止判定 | 有附件即下载；无附件才报错 |

### 下载命名与落盘

- 文件名优先取站点 `Content-Disposition`（中文/空格按站点规则解码），没有时才用「标准号 + 名称」兜底。
- 流式写盘到 `*.part`，校验 `%PDF` 魔数与大小后再原子替换；超过 `max_download_mb` 中止。
- 目标文件已存在默认报错，`overwrite=true` 才覆盖。
- 默认目录：`standards/<server>/`（相对路径按 workspace 解析，可用 `output_dir` 覆盖）。

### 请求节流

服务器按配置里的 `request_interval_ms` 在请求间 sleep（默认 300–400ms），避免对官方站点造成压力。请勿把间隔改到 0 后做高频批量抓取。

## 配置

复制 `config/<server>.example.json` 为 `config/<server>.json` 即可；全部字段都有默认值，缺失也能跑。

| 字段 | 适用 | 默认 | 说明 |
| --- | --- | --- | --- |
| `base_url` | 全部 | 各站官方地址 | 站点根地址 |
| `timeout_seconds` | 全部 | 60 | 普通请求超时 |
| `download_timeout_seconds` | 全部 | 180 / 300 | 下载请求超时 |
| `default_output_dir` | 全部 | `standards/<server>` | 下载保存目录（相对路径按 workspace 解析） |
| `max_download_mb` | 全部 | 300 / 500 | 单文件大小上限 |
| `request_interval_ms` | 全部 | 300 / 350 / 400 | 请求间节流 |
| `user_agent` / `accept_language` | 全部 | 桌面 Chrome UA | 请求头 |
| `api_prefix` / `web_prefix` | ccsn | `/newweb/api/`、`/newweb` | 站点路径前缀 |
| `search_channelid` | mee | `270514` | 站内检索频道 ID |

环境变量（可选）：

| 变量 | 作用 |
| --- | --- |
| `CHINASTD_CONFIG_DIR` | 覆盖配置目录，读取其中的 `<server>.json` |
| `CHINASTD_WORKSPACE` | 覆盖相对路径解析基准 |
| `CHINASTD_DEBUG` | 非空时把工具异常 traceback 打到 stderr |

## 目录结构

```text
gb-standards-mcp/
├── servers/
│   ├── mcp_common.py        # 统一 stdio MCP 运行时（协议 + 信封 + 错误处理）
│   ├── fs_utils.py          # 共享落盘工具（原子替换/占用重试/.part 清理）
│   ├── openstd_server.py    # 国家标准全文公开系统
│   ├── cfsa_server.py       # 食品安全国家标准数据检索平台
│   ├── ccsn_server.py       # 工程建设标准化信息网
│   └── mee_server.py        # 生态环境部标准文本
├── config/
│   ├── openstd.example.json
│   ├── cfsa.example.json
│   ├── ccsn.example.json
│   └── mee.example.json
├── tests/
│   ├── smoke_stdio.py       # 离线：握手 + 工具清单 + ping
│   └── smoke_live.py        # 联网：每个站点一次真实检索（需 CHINASTD_LIVE=1）
├── .gitignore
├── LICENSE                  # MIT
└── README.md
```

## 测试

```bash
# 离线（CI 友好）
python tests/smoke_stdio.py

# 联网（会访问三个官方站点）
CHINASTD_LIVE=1 python tests/smoke_live.py
```

建议 CI 只跑离线测试；联网测试放手动或定时任务，并对失败做告警而不是阻断。

## 合规与免责声明

- 四个数据源均为公开的官方站点，本项目只调用其公开页面与公开接口，不涉及登录、不绕过验证码。
- 若站点要求人机校验、限流或维护中，工具会如实返回站点错误；本项目不会尝试规避。项目管理者也绝对不鼓励向项目中添加任何可以规避人机验证的任何功能，相关的PR会被拒绝。
- 标准正文版权归发布机构/出版单位所有。请仅将下载内容用于个人学习、研究与合规用途，不要二次分发、镜像或商用。由此产生的著作权纠纷问题，本项目的全体贡献者不承担责任。
- 使用本项目造成的任何后果由使用者自行承担；请遵守目标站点的服务条款与 robots 约定，控制请求频率。
- **使用本项目即默认你清楚的了解，知晓并同意许可证中的全部内容，并确保自己不通过该项目发起恶意网络攻击或进行其他违法行为。**
- 如因对本项目的修改造成第三人损害，由修改者承担责任。

## Roadmap

- [ ] 紧急：设计环境相关国家标准的MCP
- [ ] 统一 CLI 入口（`python -m chinastd_mcp <server>`）
- [ ] 可选的本地缓存（搜索/详情 TTL）
- [ ] 下载断点续传（站点支持 Range 时）
- [ ] 更多数据源（如行业标准、地方标准公开平台）

  *碎碎念：这里是作者的碎碎念，与项目没有技术性的关联*

  *这是我在做国家标准公开化情况调查时让DS随手写的，感觉这方面没有统一的轮子，就给push上来了*

  *这个项目在一般领域的应用就是可以接入到Agent框架里面，减少其在国家标准检索类问题上的幻觉，当然你也可以将它接入自己的程序做一些自动化下载之类的*

  *当前，国家标准之间的引用极为复杂，一个单独的国家标准可能会层层叠叠的引用上千甚至上万个其他标准。但是由于官方公开网站的客观情况，大规模的下载相当难以进行。基于合规性考量，暂时没有其他的方法来解决人机验证和限流相关问题，我也不推荐大家做这些尝试*

  *部分国标下载之后可能会出现无法使用一般PDF库读取而只能用OCR方法获取页面的情况，这与本项目无关，推测是特定历史时期的排版软件产生的字体映射问题，相关情况在人大提案答复中亦有涉及*

  *我不太清楚为什么没有开发环标相关的MCP，这将在之后的版本中解决，当然有人愿意代劳更是不胜感激*

  *更多的数据源就会带来更多的合规性问题，各地的规章制度似乎也不甚相同，可以作为一个长期性的话题讨论*
  
  *感谢你看到这里，我们以后见*
  



## Contributing

1. Fork 本仓库并新建分支。
2. 三个 server 的站点逻辑互不共享；改一个站点时不要动其它两个的解析逻辑。
3. 提交前至少跑通 `python tests/smoke_stdio.py`；涉及站点接口的改动请附 `CHINASTD_LIVE=1` 实测输出。
4. PR 描述里写清楚：站点、接口、变更点、失败面。
5. **请注意！所有贡献者对自己所贡献的内容承担责任，具体划分以仓库提交与合并记录为准。**

## License

MIT © 2026 WenquanDanDan — 见 [LICENSE](LICENSE)。
