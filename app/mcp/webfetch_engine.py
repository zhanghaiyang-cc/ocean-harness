"""网页抓取引擎，供内置 ``web_fetch`` MCP 工具调用。

移植自独立 webfetch MCP 服务（server.py + webfetch.py），并按本项目的边界做了三处调整：

1. 不再提供 stdio / CLI 入口，MCP 协议面统一由 ``app/mcp/tools/webfetch.py`` 承担；
2. 配置改读 ``OH_WEBFETCH_*``，缓存默认落在 ``./data/webfetch_cache.db``；
3. 初始 URL 与重定向统一做内网校验（SSRF）：回环 / 私网 / 链路本地 / 保留地址
   一律拒绝，域名先解析再校验，避免工具被模型用来探测内网服务。

零模型依赖：不调用 LLM、不消耗 token；只负责把网页取成干净的 Markdown。
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import socket
import sqlite3
import time
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup, NavigableString, XMLParsedAsHTMLWarning
from loguru import logger
from markdownify import markdownify

from app.core.config import settings

__version__ = "3.1.0"

DEFAULT_UA_DESKTOP = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_UA_MOBILE = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)

# 一定丢弃的标签（header 不在此列：文章页的 header 常含标题与作者署名）
DROP_TAGS = [
    "script", "style", "noscript", "iframe", "svg", "canvas", "form",
    "button", "input", "select", "textarea", "nav", "footer", "aside",
    "template", "object", "embed",
]
CANDIDATE_TAGS = ["article", "main", "div", "section", "td"]
BOILERPLATE_HINT = re.compile(
    r"(comment|share|related|recommend|sidebar|banner|advert|ads?[-_]|promo|"
    r"breadcrumb|pagination|pager|footer|header|nav|menu|login|subscribe|cookie)",
    re.I,
)
# 内网域名后缀：即使解析不到 IP（或本地 hosts 指向公网）也直接拒绝
PRIVATE_HOST_SUFFIXES = (
    "localhost",
    ".localhost",
    ".local",
    ".internal",
    ".intranet",
    ".corp",
    ".home",
    ".lan",
)
# 明显是界面装饰图的 URL 特征（图标、分割线、按钮、logo……）
UI_IMG_HINT = re.compile(
    r"(icon|line-bg|/static/asset/|logo|arrow|btn[-_]|sprite|placeholder|loading|"
    r"whitet|spacer|divider|bg@|blank\.|dot\.)",
    re.I,
)


class BlockedTargetError(ValueError):
    """目标落在回环 / 私网 / 保留地址，按安全策略拒绝。"""


# ---------------------------------------------------------------- 数据结构

@dataclass
class FetchResult:
    ok: bool = False
    url: str = ""                 # 请求的 URL
    final_url: str = ""           # 重定向后的最终 URL
    redirects: list[str] = field(default_factory=list)
    upgraded_to_https: bool = False
    status: int = 0
    content_type: str = ""
    title: str = ""
    markdown: str = ""            # 正文 Markdown
    chars: int = 0                # 正文字符数（含后加的提示语）
    raw_chars: int = 0            # 抽取到的原始正文字符数（不含提示语）
    truncated: bool = False       # 正文是否因超长被截断
    cache_hit: bool = False
    elapsed_ms: int = 0
    error: str | None = None


# ---------------------------------------------------------------- SSRF 防护

def _ip_is_blocked(value: str) -> bool:
    try:
        ip = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return False
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def ensure_public_url(url: str, *, allow_private: bool = False) -> None:
    """拒绝回环 / 私网 / 保留地址；域名会先解析再逐个校验。

    失败抛 ``BlockedTargetError``（安全策略）或 ``ValueError``（DNS / URL 非法）。
    """
    if allow_private:
        return
    parsed = urlparse(url)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("URL 缺少主机名")
    if host in PRIVATE_HOST_SUFFIXES or host.endswith(PRIVATE_HOST_SUFFIXES):
        raise BlockedTargetError(f"目标是本地 / 内网地址（{host}），已阻止")
    if _ip_is_blocked(host):
        raise BlockedTargetError(f"目标是内网地址（{host}），已阻止")

    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise ValueError(f"URL 端口非法：{exc}") from exc
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"域名解析失败（{host}）：{exc}") from exc
    for info in infos:
        address = str(info[4][0])
        if _ip_is_blocked(address):
            raise BlockedTargetError(f"域名解析到内网地址（{address}），已阻止")


# ---------------------------------------------------------------- 缓存

class Cache:
    """SQLite 键值缓存，带 TTL。

    每次读写单独开连接：handler 跑在线程池里，避免跨线程共享连接。
    缓存不可用（路径为空 / 目录不可写 / SQLite 异常）时自动退化为不缓存。
    """

    def __init__(self, path: str, ttl: int = 900):
        self.ttl = max(0, int(ttl or 0))
        self.path = (path or "").strip()
        self.enabled = bool(self.path) and self.ttl > 0
        if not self.enabled:
            return
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
            with self._conn() as db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS cache("
                    "key TEXT PRIMARY KEY, ts REAL NOT NULL, url TEXT, payload TEXT)"
                )
        except (OSError, sqlite3.Error) as exc:
            logger.warning("[web_fetch] cache disabled: {}", str(exc)[:200])
            self.enabled = False

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=5)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            yield db
            db.commit()
        finally:
            db.close()

    @staticmethod
    def key(*parts: str) -> str:
        return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()

    def get(self, key: str) -> dict | None:
        if not self.enabled:
            return None
        try:
            with self._conn() as db:
                row = db.execute(
                    "SELECT ts, payload FROM cache WHERE key=?", (key,)
                ).fetchone()
                if not row:
                    return None
                ts, payload = row
                if time.time() - ts > self.ttl:
                    db.execute("DELETE FROM cache WHERE key=?", (key,))
                    return None
            return json.loads(payload)
        except (sqlite3.Error, json.JSONDecodeError) as exc:
            logger.warning("[web_fetch] cache read failed: {}", str(exc)[:200])
            return None

    def put(self, key: str, url: str, data: dict) -> None:
        if not self.enabled:
            return
        try:
            with self._conn() as db:
                db.execute(
                    "INSERT OR REPLACE INTO cache(key, ts, url, payload) VALUES(?,?,?,?)",
                    (key, time.time(), url, json.dumps(data, ensure_ascii=False)),
                )
        except sqlite3.Error as exc:
            logger.warning("[web_fetch] cache write failed: {}", str(exc)[:200])

    def purge(self) -> int:
        if not self.enabled:
            return 0
        with self._conn() as db:
            count = db.execute("DELETE FROM cache").rowcount
        return count


# ---------------------------------------------------------------- HTML → Markdown

class HtmlToMarkdown:
    """把 HTML 压成正文 Markdown：去噪 → 定位主内容 → 转 md → 清洗。"""

    def __init__(
        self,
        min_main_chars: int = 200,
        keep_images: bool = False,
        keep_links: bool = True,
    ):
        self.min_main_chars = min_main_chars
        self.keep_images = keep_images
        self.keep_links = keep_links

    def convert(
        self, html: str, base_url: str, markup: str = "html", home: bool = False
    ) -> tuple[str, str, str, dict]:
        """返回 (标题, 正文 markdown, meta 描述, JSON-LD 元数据)。

        JSON-LD 会在 _strip_noise 前解析：schema.org 的 headline/author/datePublished
        是现代站点最可靠的元数据，藏在 <script> 里，去噪时会被一并删掉。
        """
        with _ignore_xml_warning():
            soup = BeautifulSoup(html, "lxml-xml" if markup == "xml" else "lxml")
        title = (soup.title.get_text(strip=True) if soup.title else "") or ""

        desc = ""
        meta = soup.find("meta", attrs={"name": "description"}) or soup.find(
            "meta", attrs={"property": "og:description"}
        )
        if meta and meta.get("content"):
            desc = meta["content"].strip()

        ld = self._json_ld(soup)
        if not title and ld.get("title"):
            title = ld["title"]

        self._strip_noise(soup)
        # 首页/门户没有单一主内容容器，直接取 body（导航与页脚已在去噪时移除）
        # XML（feed/sitemap）也没有 article/main 结构，整棵树直接转文本
        if markup == "xml" or home:
            node = soup.body or soup
        else:
            node = self._pick_main(soup)
        # 覆盖率保险：选中的节点文本远小于整页时，说明抓错块了，退回 body
        body_node = soup.body or soup
        if not home and markup == "html":
            node_len = len(node.get_text(strip=True))
            body_len = len(body_node.get_text(strip=True))
            if body_len > 2000 and node_len < body_len * 0.25:
                node = body_node

        self._absolutize(node, base_url)

        strip = []
        if not self.keep_images:
            strip.append("img")
        if not self.keep_links:
            strip.append("a")

        md = markdownify(
            str(node),
            heading_style="ATX",
            bullets="-",
            strip=strip or None,
        )
        return title, self._clean(md), desc, ld

    @staticmethod
    def _json_ld(soup) -> dict:
        """从 schema.org JSON-LD 里提取标题/作者/发布时间/摘要。"""
        out: dict = {}
        for tag in soup.find_all("script", attrs={"type": "application/ld+json"}):
            raw = tag.string or tag.get_text() or ""
            if not raw.strip():
                continue
            try:
                data = json.loads(raw)
            except (TypeError, ValueError):
                continue
            items = data if isinstance(data, list) else [data]
            for it in items:
                if not isinstance(it, dict):
                    continue
                typ = str(it.get("@type", ""))
                is_article = any(k in typ for k in ("Article", "NewsArticle", "BlogPosting", "Report"))
                if is_article:
                    if it.get("headline") and not out.get("title"):
                        out["title"] = str(it["headline"]).strip()
                    author = it.get("author")
                    if author and not out.get("author"):
                        if isinstance(author, dict):
                            out["author"] = author.get("name")
                        elif isinstance(author, list) and author and isinstance(author[0], dict):
                            out["author"] = author[0].get("name")
                    if it.get("datePublished") and not out.get("date"):
                        out["date"] = str(it["datePublished"])[:19].replace("T", " ")
                if it.get("description") and not out.get("desc"):
                    out["desc"] = str(it["description"]).strip()
        return out

    # -- 内部步骤

    @staticmethod
    def _strip_noise(soup: BeautifulSoup) -> None:
        for tag in soup(DROP_TAGS):
            tag.decompose()
        for tag in list(soup.find_all(True)):
            # 父节点已被移除时，子节点会变成孤儿，跳过
            if getattr(tag, "decomposed", False) or getattr(tag, "attrs", None) is None:
                continue
            # 隐藏元素
            style = (tag.get("style") or "").replace(" ", "").lower()
            if "display:none" in style or "visibility:hidden" in style:
                tag.decompose()
                continue
            if tag.get("aria-hidden") == "true":
                tag.decompose()
                continue
            # header 分层处理：只摘掉导航，保留 header 里的内容块
            # （很多站点把「最新文章」放在 header 内的 banner 区，整块删会丢内容）
            if tag.name == "header" and (tag.find("nav") or len(tag.find_all("a")) > 8):
                for nav in tag.find_all("nav"):
                    nav.decompose()
                for lst in tag.find_all(["ul", "ol"]):
                    lis = lst.find_all("li", recursive=False)
                    if lis and sum(len(li.get_text(strip=True)) for li in lis) < 120:
                        lst.decompose()
                if len(tag.get_text(strip=True)) < 120:
                    tag.decompose()
                continue
            # 明显样板区（id/class 命中关键词）
            ident = f"{tag.get('id') or ''} {tag.get('class') or ''}"
            if ident.strip() and BOILERPLATE_HINT.search(ident) and len(tag.get_text(strip=True)) < 400:
                tag.decompose()
        # 注释节点
        for c in soup.find_all(string=lambda s: isinstance(s, NavigableString) and "<!--" in s):
            c.extract()

    def _pick_main(self, soup: BeautifulSoup):
        BLOCK = ["p", "li", "h1", "h2", "h3", "h4", "pre", "table", "blockquote", "dd", "dt"]

        # 1) 语义标签优先
        for sel in ("article", "main", "[role=main]"):
            for node in soup.select(sel):
                if len(node.get_text(strip=True)) >= self.min_main_chars:
                    return node

        # 2) 段落密度打分
        #    只看「块级段落文本」而不是整段 get_text：导航/侧栏里全是短链接，
        #    正文容器才有成段的 <p>。<p> 文本总量越大越可能是正文。
        best, best_score = None, 0.0
        for node in soup.find_all(CANDIDATE_TAGS):
            blocks = node.find_all(BLOCK)
            if not blocks:
                continue
            para_text = sum(len(b.get_text(strip=True)) for b in blocks)
            if para_text < self.min_main_chars:
                continue
            total = len(node.get_text(strip=True)) or 1
            link_len = sum(len(a.get_text(strip=True)) for a in node.find_all("a"))
            link_density = link_len / total
            if link_density > 0.55:          # 链接墙（导航、目录页）直接排除
                continue
            # 段落文本占比高 = 更像正文；块数量多 = 更像文章而非单条摘要
            densely_texted = para_text / total
            score = para_text * (0.5 + 0.5 * densely_texted) * (1 - link_density)
            score += min(len(blocks), 60) * 8
            depth = len(list(node.parents))
            score *= max(0.7, 1 - depth * 0.008)   # 轻微偏好浅层，避免整页 wrapper
            if score > best_score:
                best, best_score = node, score

        if best is not None:
            # 向上收敛：父节点段落文本明显更多、且不是链接墙时，用父节点
            # （避免只抓到文章里的一个小段落，丢掉上下文）
            cur, cur_pt = best, self._para_text(best)
            for _ in range(3):
                parent = cur.parent
                if parent is None or getattr(parent, "name", None) in ("body", "html", "[document]"):
                    break
                parent_pt = self._para_text(parent)
                total = len(parent.get_text(strip=True)) or 1
                link = sum(len(a.get_text(strip=True)) for a in parent.find_all("a")) / total
                if parent_pt >= cur_pt * 1.3 and link < 0.5:
                    cur, cur_pt = parent, parent_pt
                else:
                    break
            return cur
        return soup.body or soup

    @staticmethod
    def _para_text(node) -> int:
        BLOCK = ["p", "li", "h1", "h2", "h3", "h4", "pre", "table", "blockquote", "dd", "dt"]
        return sum(len(b.get_text(strip=True)) for b in node.find_all(BLOCK))

    def _absolutize(self, node, base_url: str) -> None:
        for el in node.find_all("img"):
            value = el.get("src") or ""
            if not value or value.startswith("data:") or UI_IMG_HINT.search(value):
                el.decompose()          # 装饰图直接干掉
        for el in node.find_all("a"):
            value = el.get("href")
            if not value or value.startswith(("data:", "#", "javascript:", "mailto:")):
                continue
            el["href"] = urljoin(base_url, value)

    @staticmethod
    def _clean(md: str) -> str:
        md = re.sub(r"!\[[^\]]*\]\((?:data:|blob:)[^)]*\)", "", md)   # 去 base64 图

        # 同一个 URL 反复出现时，只在首次保留链接语法，后续降级为纯文字
        seen: set[str] = set()

        def _dedupe(m: re.Match) -> str:
            text, url = m.group(1), m.group(2)
            if url in seen:
                return text
            seen.add(url)
            return m.group(0)

        md = re.sub(r"\[([^\]]*)\]\((https?://[^)\s]+)\)", _dedupe, md)

        # 去掉连续重复行：响应式站点常把同一段 DOM 输出两遍
        out_lines: list[str] = []
        for ln in md.split("\n"):
            s = ln.strip()
            if s and out_lines and s == out_lines[-1].strip():
                continue
            out_lines.append(ln)
        md = "\n".join(out_lines)
        md = re.sub(r"\n{3,}", "\n\n", md)                             # 压空行
        md = re.sub(r"[ \t]+\n", "\n", md)                             # 行尾空白
        md = re.sub(r"\n(?:[-*_]\s*){3,}\n", "\n\n", md)               # 冗余分隔线
        return md.strip()


@contextmanager
def _ignore_xml_warning() -> Iterator[None]:
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)
        yield


# ---------------------------------------------------------------- 主类

class WebFetch:
    def __init__(self, **overrides):
        cfg = {
            # 抓取
            "timeout": float(settings.webfetch_timeout_seconds),
            "max_redirects": 6,
            "max_bytes": int(settings.webfetch_max_bytes),
            "https_upgrade": True,
            # 反爬对抗（只改请求头，零成本）
            "ua": settings.webfetch_ua or "desktop",
            "referer": "",
            "cookie": settings.webfetch_cookie,
            # 正文
            "max_chars": int(settings.webfetch_max_chars),
            "min_main_chars": 200,
            "short_content_chars": 5000,
            # 输出形态
            "keep_images": False,
            "keep_links": True,
            # 缓存
            "cache_ttl": int(settings.webfetch_cache_ttl_seconds),
            "cache_path": settings.webfetch_cache_path,
            # 网络
            "proxy": settings.webfetch_proxy,
            "trust_env": bool(settings.webfetch_trust_env),
            # 安全
            "allow_private_hosts": bool(settings.webfetch_allow_private_hosts),
        }
        cfg.update({k: v for k, v in overrides.items() if v is not None})
        self.cfg = cfg
        self.proxy, self.use_env = self._resolve_proxy(cfg["proxy"], cfg["trust_env"])
        self._cache = Cache(cfg["cache_path"], int(cfg["cache_ttl"]))
        self._h2m = HtmlToMarkdown(
            int(cfg["min_main_chars"]),
            bool(cfg["keep_images"]),
            bool(cfg["keep_links"]),
        )

    @staticmethod
    def _resolve_proxy(raw: str, trust_env: bool) -> tuple[str | None, bool]:
        """代理决策：显式禁用 > 显式指定 > 环境变量（信任开关控制）。"""
        value = str(raw or "").strip()
        if value.lower() in ("none", "off", "-", "direct"):
            return None, False
        if value:
            return value, False
        return None, trust_env

    def _client(self, **kw) -> httpx.Client:
        kw.setdefault("trust_env", self.use_env)
        if self.proxy:
            kw.setdefault("proxy", self.proxy)
        return httpx.Client(**kw)

    # -- 对外入口

    def run(
        self,
        url: str,
        *,
        use_cache: bool = True,
        force_refresh: bool = False,
        max_chars: int | None = None,
    ) -> FetchResult:
        """抓取 URL 并返回正文 Markdown。不调用任何模型。"""
        started = time.time()
        render = "|".join(
            str(x) for x in (
                int(self.cfg["keep_images"]), int(self.cfg["keep_links"]),
                self.cfg["min_main_chars"],
            )
        )
        page_key = Cache.key("page", url, render)

        result: FetchResult | None = None
        if use_cache and not force_refresh:
            hit = self._cache.get(page_key)
            if hit:
                # 过滤旧版本缓存里已废弃的字段，避免 FetchResult(**hit) 报错
                known = set(FetchResult.__dataclass_fields__)
                result = FetchResult(**{k: v for k, v in hit.items() if k in known})
                result.cache_hit = True
        if result is None:
            result = self._fetch(url)
            if not result.ok:
                result.elapsed_ms = int((time.time() - started) * 1000)
                return result
            if use_cache:
                self._cache.put(page_key, url, asdict(result))

        # 输出截断：只影响本次返回，不改缓存里的完整正文
        limit = int(self.cfg["max_chars"] if max_chars is None else max_chars)
        if limit and len(result.markdown) > limit:
            suffix = f"\n\n…（正文共 {result.chars} 字符，已截断到 {limit}）"
            result.markdown = result.markdown[:limit] + suffix
            result.truncated = True

        result.elapsed_ms = int((time.time() - started) * 1000)
        return result

    # -- 抓取

    def _fetch(self, url: str) -> FetchResult:
        result, html = self._get_with_retry(url)
        if html is None:
            return result

        # 客户端跳转：不少老站点（政府/门户）返回 200 + 空壳，
        # 再用 <meta refresh> 或 window.location.href 在浏览器里跳到真实地址。
        # HTTP 层看不出重定向，curl -L 也跟不到，只能自己解析。
        if len(html) < 8000:
            nxt = self._client_redirect(html, result.final_url or url)
            if nxt and nxt != (result.final_url or url):
                result2, html2 = self._get_with_retry(nxt)
                if html2:
                    result2.redirects = result.redirects + [nxt]
                    result, html = result2, html2

        result = self._parse(html, result, url)

        # 最后一道兜底：正文几乎为空，但页面里有 ajax 请求的静态 .json
        # （政府网/老式 CMS 常见：列表由脚本拉 JSON 渲染，HTML 里一个字都没有）
        if (result.raw_chars or result.chars) < 300:
            self._try_embedded_data(result, html, url)

        return result

    def _try_embedded_data(self, result: FetchResult, html: str, url: str) -> None:
        """从页面脚本里找 `url: "xxx.json"`，同源请求后把数据转成可读文本。"""
        match = re.search(r"""url\s*:\s*["']([^"']+\.json[^"']*)["']""", html, re.I)
        if not match:
            return
        target = urljoin(url, match.group(1).strip())
        if urlparse(target).netloc != urlparse(url).netloc:
            return
        _, body = self._get_with_retry(target)
        if not body or body.lstrip()[:1] not in ("[", "{"):
            return
        try:
            data = json.loads(body)
        except (TypeError, ValueError):
            return
        text = self._json_to_text(data)
        if not text:
            return
        result.markdown = (
            f"> 数据来源：本页正文由脚本异步加载（HTML 内几乎无文字），"
            f"已自动请求其内嵌数据源 {target}\n\n" + text
        )
        result.chars = len(result.markdown)
        result.ok = True

    @staticmethod
    def _json_to_text(data, limit: int = 30) -> str:
        """把 list[dict] 型数据压成「标题 | 日期 | 链接」的清单。"""
        if isinstance(data, dict):
            for key in ("data", "list", "items", "result", "rows"):
                if isinstance(data.get(key), list):
                    data = data[key]
                    break
        if not isinstance(data, list):
            return ""
        total = len(data)
        out: list[str] = []
        for it in data[:limit]:
            if not isinstance(it, dict):
                continue
            title = next((it[k] for k in ("TITLE", "title", "NAME", "name", "headline") if it.get(k)), "")
            date = next((it[k] for k in ("DOCRELPUBTIME", "date", "pubDate", "DATE", "time") if it.get(k)), "")
            link = next((it[k] for k in ("URL", "url", "link", "href") if it.get(k)), "")
            line = " | ".join(str(x) for x in (title, date, link) if x)
            if line:
                out.append(f"- {line}")
        if not out:
            return ""
        return f"共 {total} 条记录，按原始顺序显示前 {len(out)} 条：\n\n" + "\n".join(out)

    @staticmethod
    def _client_redirect(html: str, base: str) -> str | None:
        """从 meta refresh / JS location 跳转里取出目标 URL。"""
        patterns = [
            r"<meta[^>]+http-equiv=[\"']?refresh[\"']?[^>]+content=[\"']?[^\"'>]*url=([^\"'>\s]+)",
            r"location\.replace\(\s*[\"']([^\"']+)[\"']",
            r"(?:window\.)?location(?:\.href)?\s*=\s*[\"']([^\"']+)[\"']",
        ]
        for pattern in patterns:
            match = re.search(pattern, html, re.I)
            if match:
                target = urljoin(base, match.group(1).strip())
                if target.startswith(("http://", "https://")):
                    return target
        return None

    def _get_with_retry(self, url: str) -> tuple[FetchResult, str | None]:
        """抓取 + 协议补全。https 升级失败会回退 http。

        重试交给管道执行器（按网络错误分类退避），这里只做一次协议降级尝试。
        """
        cfg = self.cfg
        # 像浏览器一样补全协议：example.com → https://example.com
        scheme = re.match(r"^([a-zA-Z][a-zA-Z0-9+.\-]*):", url)
        if not scheme:
            url = "https://" + url.lstrip("/")
        elif scheme.group(1).lower() not in ("http", "https"):
            # 明确拒绝非 http(s) 协议：file:// 读本地文件、ftp://、data:、javascript: 等
            result = FetchResult(url=url)
            result.error = f"不支持的协议：{scheme.group(1)}:（仅支持 http / https）"
            return result, None

        plan = [True, False] if (cfg["https_upgrade"] and url.startswith("http://")) else [False]
        last: FetchResult = FetchResult(url=url)
        for upgrade in plan:
            result = FetchResult(url=url)
            try:
                html, result = self._http_get(url, result, upgrade=upgrade)
                return result, html
            except BlockedTargetError as exc:
                result.error = str(exc)
                return result, None
            except ValueError as exc:
                result.error = f"抓取失败：{exc}"
                return result, None
            except Exception as exc:  # noqa: BLE001 - 网络异常作为结果返回
                last = result
                last.error = f"抓取失败：{exc}"
        return last, None

    def _parse(self, html: str, result: FetchResult, url: str) -> FetchResult:
        ctype = (result.content_type or "").lower().split(";")[0].strip()

        # 重定向链 / 协议升级统一前置：正文里看不到这些传输层信息，但它们常是被问的
        prefix = ""
        if result.upgraded_to_https:
            prefix += "> 协议：原始地址为 http，已自动升级为 https 请求。\n\n"
        if result.error and result.error.startswith("HTTP"):
            prefix += (
                f"> 注意：服务器返回 **{result.error}**。页面可能不存在、已失效或需要权限，"
                "下面的正文未必是你要找的内容，请说明这一点再作答。\n\n"
            )
        if result.redirects:
            prefix = (
                f"> 重定向：共 {len(result.redirects)} 次，"
                + " → ".join([url] + result.redirects)
                + "\n\n"
            )

        # 1) 非文本资源直接拒绝：PDF / 图片 / 压缩包 / 音视频 / 字体
        #    否则二进制会被当文本解析成几万字符乱码，白烧 token 还得不到答案
        if ctype and not (
            ctype.startswith("text/")
            or "html" in ctype
            or "xml" in ctype
            or "json" in ctype
            or ctype == "application/xhtml+xml"
        ):
            result.error = f"非文本资源（{ctype}），无法提取正文；请下载后用对应工具处理"
            return result

        if not html.strip():
            result.error = result.error or "响应体为空"
            return result

        # 1.5) 二进制伪装成文本（有的站把图片按 text/plain 或 octet-stream 返回）
        sample = html[:3000]
        control = sum(
            1 for ch in sample
            if ord(ch) < 9 or 13 < ord(ch) < 32 or ch == "\ufffd"
        )
        if control / max(len(sample), 1) > 0.05:
            result.error = f"响应内容疑似二进制（{ctype or '未知类型'}），无法提取正文"
            return result

        # 2) 纯文本 / JSON / 非 HTML 的文本类型：原样返回
        markup = "xml" if ("xml" in ctype or html.lstrip()[:64].startswith("<?xml")) else "html"
        if markup == "xml":
            # feed / sitemap / 任意 XML：保留原始标签，结构本身就是信息
            result.markdown = prefix + html.strip()
            result.chars = len(result.markdown)
            result.ok = True
            return result
        if ctype and "html" not in ctype:
            result.markdown = prefix + html.strip()
            result.chars = len(result.markdown)
            result.ok = True
            return result

        path = urlparse(result.final_url or url).path or "/"
        # 首页、以及以 / 结尾的栏目页（/blogs/、/jobs/、/jiedu/）都是「多区块并列」，
        # 没有单一主容器，只挑一个块会漏掉其他区块（实测 python.org/blogs 会漏掉更新的那条）
        is_home = path in ("", "/") or path.endswith("/")
        title, md, desc, ld = self._h2m.convert(
            html, result.final_url or url, markup=markup, home=is_home
        )
        result.title = title

        md = prefix + md

        # 结构化元数据前置（作者/时间/摘要常在 JSON-LD 里，正文里没有）
        meta_lines = []
        if ld.get("author"):
            meta_lines.append(f"作者：{ld['author']}")
        if ld.get("date"):
            meta_lines.append(f"发布时间：{ld['date']}")
        if ld.get("desc") and ld["desc"][:20] not in md[:600]:
            meta_lines.append(f"摘要：{ld['desc']}")
        if meta_lines:
            md = "\n".join(f"> {x}" for x in meta_lines) + "\n\n" + md

        # 3) 质量判定：抽出来的东西是否是「链接墙」（导航/页脚/目录）
        link_chars = sum(len(m) for m in re.findall(r"\[[^\]]*\]\([^)]*\)", md))
        linky = link_chars / max(len(md), 1)

        # 4) 兜底：抽不到正文时用 title + meta description 顶上；
        #    只抽到链接墙但正文本身有量（门户首页）时，补在前面而不是替换
        meta_only = False
        if len(md) < int(self.cfg["min_main_chars"]):
            fallback = "\n\n".join(x for x in (f"# {title}" if title else "", desc) if x)
            if len(fallback) > len(md):
                md = fallback
                result.truncated = False
                meta_only = True
        elif linky > 0.5 and desc and desc not in md:
            md = f"{desc}\n\n{md}"
            result.truncated = False

        # 只有元数据时明确告知，避免模型把 SEO 简介当成正文（登录墙 / 纯 JS 页常见）
        if meta_only:
            md = ("> 注意：仅提取到页面标题/摘要，未取到正文，"
                  "页面可能是登录墙或纯 JS 渲染。\n\n") + md

        result.raw_chars = len(md)

        # 4.5) AJAX 页识别：HTML 很大但正文极少，说明内容靠 JS 拉取，静态抓取拿不到
        if len(md) < 300 and len(html) > 8000:
            md = (
                f"> 诊断：页面 HTML 有 {len(html)} 字符，但可提取正文仅 {len(md)} 字符。"
                "该页面很可能用 AJAX / JS 动态渲染（列表数据在脚本里异步加载），"
                "静态抓取无法获得。建议改用浏览器渲染，或直接请求其数据接口。\n\n"
            ) + md

        # 5) 正文过短提示：概览页/目录页的正文本身就短，答案通常在子页面。
        #    给模型一个明确的「怎么答」的指令，避免它只回一句「未找到」。
        short_limit = int(self.cfg["short_content_chars"])
        if not meta_only and len(md) < short_limit:
            md = (
                f"> 提示：本页正文仅 {len(md)} 字符，可能只是概览页、目录页或首页。"
                "如果答案不在这段正文里，请明确说明「本页未包含该信息，答案可能在更具体的子页面」，"
                "并指出当前页面实际提供了哪些信息；不要只回答「未找到」。\n\n"
            ) + md

        # 6) 标题前置：JS 渲染页往往只有 title 里有有效信息
        if title and title not in md[:300]:
            md = f"# {title}\n\n{md}".strip()

        if not md:
            result.error = "正文抽取结果为空（可能是纯 JS 渲染页面）"
            return result

        # 注意：truncated 由 run() 按输出上限决定，这里只管正文本身
        result.markdown = md
        result.chars = len(md)
        result.ok = True
        return result

    def _http_get(self, url: str, result: FetchResult, upgrade: bool | None = None) -> tuple[str, FetchResult]:
        cfg = self.cfg
        target = url
        do_upgrade = cfg["https_upgrade"] if upgrade is None else upgrade
        if do_upgrade and target.startswith("http://"):
            target = "https://" + target[len("http://"):]
            result.upgraded_to_https = True

        allow_private = bool(cfg["allow_private_hosts"])
        ensure_public_url(target, allow_private=allow_private)

        ua_cfg = str(cfg.get("ua") or "desktop")
        if ua_cfg == "desktop":
            ua = DEFAULT_UA_DESKTOP
        elif ua_cfg == "mobile":
            ua = DEFAULT_UA_MOBILE
        else:
            ua = ua_cfg
        headers = {
            "User-Agent": ua,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Accept-Encoding": "gzip, deflate",
        }
        if cfg.get("referer"):
            headers["Referer"] = str(cfg["referer"])
        if cfg.get("cookie"):
            headers["Cookie"] = str(cfg["cookie"])
        with self._client(timeout=cfg["timeout"], follow_redirects=False, headers=headers) as client:
            for _ in range(int(cfg["max_redirects"]) + 1):
                response = client.get(target)
                if response.is_redirect and response.headers.get("location"):
                    nxt = urljoin(target, response.headers["location"])
                    try:
                        ensure_public_url(nxt, allow_private=allow_private)
                    except (BlockedTargetError, ValueError) as exc:
                        # 公网页面把你往内网引 = 典型 SSRF，必须拦住
                        result.error = f"重定向目标被拒绝：{exc}"
                        result.redirects.append(nxt)
                        return "", result
                    result.redirects.append(nxt)
                    target = nxt
                    continue
                break
            else:
                raise RuntimeError("重定向次数超限")

            result.status = response.status_code
            result.final_url = str(response.url)
            result.content_type = response.headers.get("content-type", "")
            body = self._decode(response.content[: int(cfg["max_bytes"])], result.content_type)
            if response.status_code >= 400:
                # 4xx/5xx 的响应体常常本身有信息（404 页、403 说明、429 提示），
                # 保留正文并打标，交给调用方判断，而不是直接丢空
                result.error = f"HTTP {response.status_code}"
            return body, result

    @staticmethod
    def _decode(raw: bytes, ctype: str) -> str:
        """字符集嗅探：header → meta → utf-8 → gb18030 → latin-1。"""
        candidates: list[str] = []
        match = re.search(r"charset=([\w-]+)", ctype or "", re.I)
        if match:
            candidates.append(match.group(1))
        head = raw[:4096].decode("ascii", "ignore")
        match = re.search(r"charset=[\"']?([\w-]+)", head, re.I)
        if match:
            candidates.append(match.group(1))
        candidates += ["utf-8", "gb18030"]
        for enc in candidates:
            try:
                return raw.decode(enc, "strict")
            except (UnicodeDecodeError, LookupError):
                continue
        return raw.decode("utf-8", "replace")

    # -- 杂项

    def purge_cache(self) -> int:
        return self._cache.purge()
