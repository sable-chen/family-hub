import concurrent.futures
import datetime
import html
import json
import os
import re
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request

# ================== 可按需调整的配置 ==================
SOURCES_FILE = "sources.txt"           # 混合清单：直播源 / 点播接口 / 聚合JSON 都能直接往里贴
VOD_SOURCES_FILE = "vod_sources.txt"   # 兼容保留：单独贴点播接口也会合并检测
BASE_TV_JSON = "tv.json"               # 仓库中的基础 tv.json
FALLBACK_LIVE_FILE = "live.m3u"        # 仓库中的兜底 live.m3u
DIST_DIR = "dist"

PAGES_BASE_URL = "https://sable-chen.github.io/family-hub"
LIVE_PAGES_URL = f"{PAGES_BASE_URL}/live.m3u"
TV_JSON_PAGES_URL = f"{PAGES_BASE_URL}/tv.json"

# 黑名单关键字（自动解码 URL 后匹配；同时拦截盗版弹窗源、引流与成人/伦理站）
BLACKLIST_KEYWORDS = [
    # 防盗版弹窗与引流
    "264788.xyz",
    "支持作者",
    "telegram",
    "盗版",
    "加群",
    "公众号",
    "example.com",
    # 成人/伦理域名与关键字（适配家庭老人场景）
    "18+",
    "18.json",
    "/18/",
    "rose/18",
    "18+2023",
    "成人",
    "伦理",
    "里番",
    "擦边",
    "福利片",
    "午夜",
    "三级",
    "限制级",
    "无码",
    "有码",
    "偷拍",
    "情色",
    "色情",
    "麻豆",
    "抖阴",
    "porn",
    "xxx",
    "jable",
    "madouse",
    "hongniuzy",
    "moduapi",
    "moduzy",
    "360zy",
    "ckzy",
    "fhapi9",
    "shayuapi",
    "vnzyz",
    "xyezy",
    "f-1.cc",
    "suoni",
    "索尼",
    "㊙",
]

# 检测苹果 CMS 分类表时，若出现以下词则判定为含成人/伦理站并整站剔除
ADULT_CLASS_KEYWORDS = [
    "伦理",
    "里番",
    "成人",
    "福利",
    "三级",
    "无码",
    "有码",
    "偷拍",
    "情色",
    "色情",
    "18+",
    "av",
    "madou",
    "麻豆",
    "擦边",
    "aries",
    "㊙",
]

# 抓取与拆解上限（控制整体运行时长，避免超时）
FETCH_TIMEOUT = 12               # 拉取清单/接口超时（秒）
STREAM_TIMEOUT = 5               # 拉取 m3u8 或直链首包超时（秒）
SEGMENT_TIMEOUT = 5              # 单个分片测速超时（秒）
SEGMENT_READ_BYTES = 512 * 1024  # 每个分片最多读取 512KB 计算持续速度
MAX_SEGMENT_TRIES = 3            # 单个视频最多试几个分片（跳过 404）
MAX_WORKERS = 12                 # 直播并发测速线程数
MAX_VOD_WORKERS = 8              # 点播并发测速线程数
MAX_TEST_PER_SOURCE = 80         # 每个直播源最多抽测频道数（优先测央视和卫视）
MAX_TOTAL_LIVE_SOURCES = 12      # 合并拆解后最多测试几个直播源列表
MAX_LINES_PER_CHANNEL = 3        # 每个频道最多保留几条最快备用线路
MIN_VALID_CHANNELS = 3           # 至少测通多少个频道才覆盖线上 live.m3u

# 聚合 JSON 拆解上限
MAX_MULTI_REPO_CHILDREN = 3      # 遇到多仓 JSON（含 urls）时最多展开几个子仓
MAX_TOTAL_VOD_CANDIDATES = 28    # 合并拆解后最多测几个无 JAR 点播站
MAX_VOD_VIDEO_TRIES = 3          # 每个采集站最多抽测几部影片（防单个过期误判）
MAX_VOD_SITES = 10               # tv.json 最多保留几个最快的无 JAR 点播站
MIN_VALID_VOD_SITES = 1          # 至少测通几个点播站才覆盖 tv.json 中的 sites

# 直播直链兜底阈值（非 m3u8 的 flv/mp4/ts 直链）
DIRECT_READ_BYTES = 256 * 1024
MIN_MEDIA_BYTES = 2048

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
# =====================================================


def normalize_url(url: str) -> str:
    """支持中文域名（Punycode）和中文路径（UTF-8 百分比编码）。"""
    u = (url or "").strip()
    if not u:
        return ""
    try:
        parts = urllib.parse.urlsplit(u)
        if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
            return u
        hostname = parts.hostname or ""
        try:
            ascii_host = hostname.encode("idna").decode("ascii")
        except Exception:
            ascii_host = hostname
        if ":" in ascii_host and not ascii_host.startswith("["):
            ascii_host = f"[{ascii_host}]"
        if parts.username or parts.password:
            auth = parts.username or ""
            if parts.password:
                auth += f":{parts.password}"
            netloc = f"{auth}@{ascii_host}"
        else:
            netloc = ascii_host
        if parts.port:
            netloc += f":{parts.port}"
        path = urllib.parse.quote(parts.path, safe="/%:@!$&'()*+,;=-._~")
        query = urllib.parse.quote(parts.query, safe="=&%/?:@!$'()*+,;-._~")
        frag = urllib.parse.quote(parts.fragment, safe="%:@!$&'()*+,;=-._~/?")
        return urllib.parse.urlunsplit((parts.scheme.lower(), netloc, path, query, frag))
    except Exception:
        return u


def url_dedup_key(url: str) -> str:
    n = normalize_url(url).rstrip("/")
    return n.lower()


def is_blacklisted(text: str) -> bool:
    if not text:
        return False
    raw = str(text)
    decoded = raw
    for _ in range(2):
        nxt = urllib.parse.unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    combined = f"{raw} {decoded}".lower()
    # 去掉 www. 前缀以防子域名变体漏网
    combined_no_www = re.sub(r"(https?://)www\.", r"\1", combined)
    for kw in BLACKLIST_KEYWORDS:
        k = kw.lower()
        if k in combined or k in combined_no_www:
            return True
    return False


def has_adult_class(data: dict) -> bool:
    classes = data.get("class")
    if not isinstance(classes, list):
        return False
    for c in classes:
        if not isinstance(c, dict):
            continue
        tname = str(c.get("type_name") or "").strip().lower()
        if not tname:
            continue
        for kw in ADULT_CLASS_KEYWORDS:
            if kw == "av":
                if re.search(r"(^|[^a-z])av([^a-z]|$)", tname):
                    return True
            elif kw in tname:
                return True
    return False


def parse_pinned_and_name(raw_name: str, default_name: str):
    name = (raw_name or "").strip()
    pinned = False
    for prefix in ("[置顶]", "【置顶】"):
        if name.startswith(prefix):
            pinned = True
            name = name[len(prefix):].strip()
            break
    return pinned, (name or default_name)


def load_source_list(path: str, prefix: str = "源", skip_urls=None):
    """读取每行 `名称|网址`、`[置顶]名称|网址` 或直接裸网址的清单文件。"""
    entries = []
    skip_set = {url_dedup_key(u) for u in (skip_urls or [])}
    seen = set()
    if not os.path.exists(path):
        return entries
    with open(path, "r", encoding="utf-8-sig") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if "|" in line:
                raw_name, url = line.split("|", 1)
                pinned, name = parse_pinned_and_name(raw_name, f"{prefix}{len(entries) + 1}")
                url = url.strip()
            else:
                pinned = False
                name = f"{prefix}{len(entries) + 1}"
                url = line
            if not url.startswith(("http://", "https://")):
                continue
            norm = normalize_url(url)
            dk = url_dedup_key(norm)
            if dk in skip_set or dk in seen:
                continue
            if is_blacklisted(name) or is_blacklisted(url) or is_blacklisted(norm):
                continue
            seen.add(dk)
            entries.append({"name": name, "url": norm, "raw_url": url, "pinned": pinned})
    return entries


def open_url(url: str, timeout: int, extra_headers=None):
    norm = normalize_url(url)
    headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(norm, headers=headers)
    return urllib.request.urlopen(req, timeout=timeout)


def decode_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")


def fetch_text(url: str, timeout: int = FETCH_TIMEOUT):
    with open_url(url, timeout=timeout) as resp:
        final_url = resp.geturl() or url
        raw = resp.read()
    return final_url, decode_bytes(raw)


def strip_json_comments(text: str) -> str:
    """安全剔除 TVBox 配置中常见的 // 与 /* */ 注释，保留字符串内的 https:// 等内容。"""
    out = []
    i = 0
    n = len(text)
    in_str = False
    escape = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    cleaned = "".join(out)
    # 兼容对象/数组末尾多余逗号
    cleaned = re.sub(r",(\s*[}\]])", r"\1", cleaned)
    return cleaned


def try_parse_json(text: str):
    stripped = (text or "").lstrip()
    if not stripped or stripped[0] not in ("{", "["):
        return None
    for candidate in (stripped, strip_json_comments(stripped)):
        try:
            return json.loads(candidate, strict=False)
        except Exception:
            continue
    return None


def looks_like_html(data: bytes) -> bool:
    head = data[:512].decode("utf-8", errors="ignore").lstrip().lower()
    return head.startswith(("<!doctype html", "<html", "<head", "<body")) or "<html" in head[:200]


def clean_tvbox_live_url(raw_url: str, base_url: str) -> str:
    if not isinstance(raw_url, str):
        return ""
    u = raw_url.strip()
    if not u:
        return ""
    # 剔除 TVBox 附加参数（如 &&& 后面或 ;pk; 等）
    u = u.split("&&&", 1)[0].split(";", 1)[0].strip()
    if u.startswith(("clan://", "file://", "proxy://", "tvbox://", "assets://")):
        return ""
    if u.startswith("./") or u.startswith("../"):
        u = urllib.parse.urljoin(base_url, u)
    if not u.startswith(("http://", "https://")):
        return ""
    return normalize_url(u)


def is_no_jar_cms_site(site: dict) -> bool:
    """只保留不依赖外部 JAR / Python / JS 插件的苹果 CMS 站点。"""
    if not isinstance(site, dict):
        return False
    stype = site.get("type")
    if stype not in (0, 1, "0", "1"):
        return False
    api = str(site.get("api") or "").strip()
    if not api.startswith(("http://", "https://")):
        return False
    low_api = api.lower()
    if low_api.endswith((".py", ".js", ".jar")) or "csp_" in low_api:
        return False
    if site.get("jar"):
        return False
    return True


def is_vod_api_url(url: str) -> bool:
    low = (url or "").lower()
    return "/api.php/provide/vod" in low or "/provide/vod" in low


def extract_from_source(entry, live_out, vod_out, seen_live, seen_vod, agg_stats, _depth=0):
    """
    自动识别 sources.txt 中每条地址的类型：
    - 苹果 CMS 点播接口 -> 加入 vod_out
    - TVBox 聚合 JSON（单仓/多仓） -> 自动拆解出 lives 和无 JAR sites
    - M3U / TXT 直播列表 -> 加入 live_out
    """
    name = entry["name"]
    url = entry["url"]
    pinned = entry["pinned"]

    # 直接识别为苹果 CMS 点播接口
    if is_vod_api_url(url):
        dk = url_dedup_key(url)
        if dk not in seen_vod:
            seen_vod.add(dk)
            vod_out.append({"name": name, "url": url, "pinned": pinned, "from_agg": "直填"})
        agg_stats.append({
            "name": name, "kind": "点播接口", "status": "已识别",
            "live_added": 0, "vod_added": 1, "filtered": 0,
        })
        return

    try:
        final_url, text = fetch_text(url, timeout=FETCH_TIMEOUT)
    except Exception as exc:
        agg_stats.append({
            "name": name, "kind": "拉取失败", "status": type(exc).__name__,
            "live_added": 0, "vod_added": 0, "filtered": 0,
        })
        return

    if is_blacklisted(final_url):
        agg_stats.append({
            "name": name, "kind": "黑名单", "status": "已拦截",
            "live_added": 0, "vod_added": 0, "filtered": 1,
        })
        return

    data = try_parse_json(text)
    if isinstance(data, dict):
        # 情况 1：返回 JSON list -> 苹果 CMS 接口
        if isinstance(data.get("list"), list) and "sites" not in data and "lives" not in data:
            if has_adult_class(data):
                agg_stats.append({
                    "name": name, "kind": "点播接口", "status": "含成人分类已拦截",
                    "live_added": 0, "vod_added": 0, "filtered": 1,
                })
                return
            dk = url_dedup_key(url)
            if dk not in seen_vod:
                seen_vod.add(dk)
                vod_out.append({"name": name, "url": url, "pinned": pinned, "from_agg": "直填"})
            agg_stats.append({
                "name": name, "kind": "点播接口", "status": "已识别",
                "live_added": 0, "vod_added": 1, "filtered": 0,
            })
            return

        # 情况 2：TVBox 单仓 JSON（含 sites 或 lives）
        if "sites" in data or "lives" in data:
            live_added = 0
            vod_added = 0
            filtered = 0

            for lv in (data.get("lives") or []):
                if not isinstance(lv, dict):
                    continue
                if lv.get("type") not in (None, 0, "0"):
                    continue
                lv_name = str(lv.get("name") or f"{name}直播").strip()
                lv_url = clean_tvbox_live_url(lv.get("url") or "", final_url)
                if not lv_url:
                    continue
                if is_blacklisted(lv_name) or is_blacklisted(lv_url):
                    filtered += 1
                    continue
                dk = url_dedup_key(lv_url)
                if dk == url_dedup_key(LIVE_PAGES_URL) or dk in seen_live:
                    continue
                seen_live.add(dk)
                live_out.append({
                    "name": lv_name, "url": lv_url, "pinned": pinned,
                    "prefetched_text": None, "from_agg": name,
                })
                live_added += 1

            for site in (data.get("sites") or []):
                if not is_no_jar_cms_site(site):
                    continue
                s_name = str(site.get("name") or site.get("key") or "未命名站").strip()
                s_key = str(site.get("key") or "")
                s_api = normalize_url(str(site.get("api") or "").strip())
                if is_blacklisted(s_name) or is_blacklisted(s_key) or is_blacklisted(s_api):
                    filtered += 1
                    continue
                dk = url_dedup_key(s_api)
                if dk in seen_vod:
                    continue
                seen_vod.add(dk)
                vod_out.append({
                    "name": s_name, "url": s_api, "pinned": pinned, "from_agg": name,
                })
                vod_added += 1

            agg_stats.append({
                "name": name, "kind": "单仓JSON", "status": "已自动拆解",
                "live_added": live_added, "vod_added": vod_added, "filtered": filtered,
            })
            return

        # 情况 3：TVBox 多仓 JSON（含 urls 数组）-> 最多展开 MAX_MULTI_REPO_CHILDREN 个子仓
        if isinstance(data.get("urls"), list) and _depth < 1:
            child_added = 0
            before_live = len(live_out)
            before_vod = len(vod_out)
            for child in data["urls"]:
                if child_added >= MAX_MULTI_REPO_CHILDREN:
                    break
                if not isinstance(child, dict):
                    continue
                c_name = str(child.get("name") or f"{name}-子仓{child_added + 1}").strip()
                c_url = clean_tvbox_live_url(child.get("url") or "", final_url)
                if not c_url or is_blacklisted(c_name) or is_blacklisted(c_url):
                    continue
                child_added += 1
                extract_from_source(
                    {"name": c_name, "url": c_url, "pinned": pinned},
                    live_out, vod_out, seen_live, seen_vod, agg_stats, _depth=_depth + 1,
                )
            agg_stats.append({
                "name": name, "kind": "多仓JSON", "status": f"已展开{child_added}个子仓",
                "live_added": len(live_out) - before_live,
                "vod_added": len(vod_out) - before_vod,
                "filtered": 0,
            })
            return

    # 情况 4：视为 M3U / TXT 直播列表（避免重复下载，直接带上已拉取的文本）
    head = text.lstrip()[:300].lower()
    if "<html" in head or "<!doctype html" in head:
        agg_stats.append({
            "name": name, "kind": "网页", "status": "非源格式已跳过",
            "live_added": 0, "vod_added": 0, "filtered": 0,
        })
        return

    dk = url_dedup_key(url)
    if dk != url_dedup_key(LIVE_PAGES_URL) and dk not in seen_live:
        seen_live.add(dk)
        live_out.append({
            "name": name, "url": url, "pinned": pinned,
            "prefetched_text": text, "from_agg": "直填",
        })
    agg_stats.append({
        "name": name, "kind": "直播列表", "status": "已识别",
        "live_added": 1, "vod_added": 0, "filtered": 0,
    })


# ------------------ 真视频分片测速 ------------------

def parse_m3u_master_variants(text: str, base_url: str):
    variants = []
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for i, ln in enumerate(lines):
        if ln.upper().startswith("#EXT-X-STREAM-INF"):
            bw = 0
            m = re.search(r"BANDWIDTH=(\d+)", ln, re.IGNORECASE)
            if m:
                bw = int(m.group(1))
            for j in range(i + 1, len(lines)):
                nxt = lines[j]
                if not nxt.startswith("#"):
                    sub_url = urllib.parse.urljoin(base_url, nxt)
                    if sub_url.startswith(("http://", "https://")):
                        variants.append((bw, sub_url))
                    break
    variants.sort(key=lambda x: x[0], reverse=True)
    return [u for _, u in variants]


def parse_m3u_segments(text: str, base_url: str):
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    has_endlist = any(ln.upper().startswith("#EXT-X-ENDLIST") for ln in lines)
    extinf_count = sum(1 for ln in lines if ln.upper().startswith("#EXTINF"))
    segs = []
    for ln in lines:
        if ln.startswith("#"):
            continue
        seg_url = urllib.parse.urljoin(base_url, ln)
        if seg_url.startswith(("http://", "https://")):
            segs.append(seg_url)
    return segs, has_endlist, extinf_count


def download_probe_bytes(url: str, max_bytes: int, timeout: int):
    t0 = time.monotonic()
    with open_url(url, timeout=timeout) as resp:
        final_url = resp.geturl() or url
        if is_blacklisted(final_url):
            return None, "blacklisted"
        status = getattr(resp, "status", 200)
        if status not in (200, 206):
            return None, f"http_{status}"
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if "text/html" in ctype:
            return None, "html"

        first_chunk = resp.read(min(16384, max_bytes))
        ttfb_ms = int((time.monotonic() - t0) * 1000)
        if not first_chunk or looks_like_html(first_chunk):
            return None, "html_or_empty"

        total = len(first_chunk)
        while total < max_bytes:
            if time.monotonic() - t0 > timeout:
                break
            chunk = resp.read(min(32768, max_bytes - total))
            if not chunk:
                break
            total += len(chunk)

        elapsed = max(time.monotonic() - t0, 0.001)
        if total < MIN_MEDIA_BYTES:
            return None, "too_small"
        speed_kbps = round((total / 1024.0) / elapsed, 1)
        return {"speed_kbps": speed_kbps, "latency_ms": ttfb_ms, "bytes": total}, ""


def probe_media_url(url: str, is_live: bool = True, _depth: int = 0):
    if _depth > 2 or is_blacklisted(url):
        return None, "blacklisted_or_depth"

    t0 = time.monotonic()
    try:
        with open_url(url, timeout=STREAM_TIMEOUT) as resp:
            final_url = resp.geturl() or url
            if is_blacklisted(final_url):
                return None, "blacklisted_redirect"
            status = getattr(resp, "status", 200)
            if status not in (200, 206):
                return None, f"http_{status}"
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "text/html" in ctype:
                return None, "html"

            first_chunk = resp.read(65536)
            ttfb_ms = int((time.monotonic() - t0) * 1000)
            if not first_chunk or looks_like_html(first_chunk):
                return None, "html_or_empty"

            head_text = first_chunk[:512].decode("utf-8", errors="ignore").lstrip()
            is_m3u8 = head_text.startswith("#EXTM3U") or (
                "mpegurl" in ctype and "#EXT" in head_text
            )

            if not is_m3u8:
                total = len(first_chunk)
                while total < DIRECT_READ_BYTES and (time.monotonic() - t0) < SEGMENT_TIMEOUT:
                    chunk = resp.read(min(32768, DIRECT_READ_BYTES - total))
                    if not chunk:
                        break
                    total += len(chunk)
                elapsed = max(time.monotonic() - t0, 0.001)
                if total < MIN_MEDIA_BYTES:
                    return None, "too_small"
                return {
                    "speed_kbps": round((total / 1024.0) / elapsed, 1),
                    "latency_ms": ttfb_ms,
                    "bytes": total,
                    "mode": "direct",
                }, ""

            rest = resp.read(512 * 1024)
            playlist_text = decode_bytes(first_chunk + rest)
    except urllib.error.HTTPError as e:
        return None, f"http_{e.code}"
    except Exception as e:
        return None, type(e).__name__

    variants = parse_m3u_master_variants(playlist_text, final_url)
    if variants:
        last_err = "variant_failed"
        for sub_url in variants[:2]:
            res, err = probe_media_url(sub_url, is_live=is_live, _depth=_depth + 1)
            if res is not None:
                return res, ""
            last_err = err
        return None, last_err

    segs, has_endlist, extinf_count = parse_m3u_segments(playlist_text, final_url)
    if is_live and has_endlist and extinf_count <= 6:
        return None, "short_loop_warning"
    if not segs:
        return None, "no_segments"

    candidates = list(reversed(segs[-MAX_SEGMENT_TRIES:])) if is_live else segs[:MAX_SEGMENT_TRIES]
    last_err = "segment_failed"
    for seg_url in candidates:
        if is_blacklisted(seg_url):
            last_err = "blacklisted_seg"
            continue
        try:
            res, err = download_probe_bytes(seg_url, SEGMENT_READ_BYTES, SEGMENT_TIMEOUT)
            if res is not None:
                res["mode"] = "hls_ts"
                res["latency_ms"] = ttfb_ms if ttfb_ms > 0 else res["latency_ms"]
                return res, ""
            last_err = err
        except urllib.error.HTTPError as e:
            last_err = f"seg_http_{e.code}"
            continue
        except Exception as e:
            last_err = type(e).__name__
            continue
    return None, last_err


# ------------------ 直播列表解析与排序 ------------------

def parse_playlist(content: str, source_name: str, source_pinned: bool):
    items = []
    seen = set()
    lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
    if not lines:
        return items

    is_m3u = any(ln.startswith("#EXTINF") for ln in lines[:30]) or lines[0].startswith("#EXTM3U")
    if is_m3u:
        cur_name = ""
        cur_group = "未分组"
        group_re = re.compile(r'group-title="([^"]*)"', re.IGNORECASE)
        for ln in lines:
            if ln.startswith("#EXTINF"):
                m = group_re.search(ln)
                cur_group = (m.group(1).strip() if m else "未分组") or "未分组"
                cur_name = ln.rsplit(",", 1)[-1].strip() or "未命名频道"
            elif ln.startswith(("http://", "https://")):
                if cur_name and not is_blacklisted(cur_name) and not is_blacklisted(ln) and not is_blacklisted(cur_group):
                    key = (cur_name, ln)
                    if key not in seen:
                        seen.add(key)
                        items.append({
                            "name": cur_name,
                            "group": cur_group,
                            "url": ln,
                            "source": source_name,
                            "pinned": source_pinned,
                        })
                cur_name = ""
    else:
        cur_group = "未分组"
        for ln in lines:
            if "#genre#" in ln:
                cur_group = ln.split(",", 1)[0].strip() or "未分组"
                continue
            if "," in ln:
                name, url_part = ln.split(",", 1)
                name = name.strip()
                if is_blacklisted(cur_group):
                    continue
                for u in url_part.split("#"):
                    u = u.strip()
                    if u.startswith(("http://", "https://")):
                        if name and not is_blacklisted(name) and not is_blacklisted(u):
                            key = (name, u)
                            if key not in seen:
                                seen.add(key)
                                items.append({
                                    "name": name,
                                    "group": cur_group,
                                    "url": u,
                                    "source": source_name,
                                    "pinned": source_pinned,
                                })
    return items


def natural_channel_key(name: str):
    m = re.search(r"CCTV[\s\-_]*(\d+)", name.upper())
    if m:
        return (0, int(m.group(1)), name)
    parts = re.split(r"(\d+)", name)
    norm = tuple((0, int(p)) if p.isdigit() else (1, p) for p in parts if p)
    return (1, 9999, norm)


def channel_sample_priority(item):
    text = f"{item['group']} {item['name']}".upper()
    pin_rank = 0 if item.get("pinned") else 1
    if "CCTV" in text or "央视" in text:
        cat_rank = 0
    elif "卫视" in text:
        cat_rank = 1
    elif any(k in text for k in ("电影", "剧场", "影院", "影视")):
        cat_rank = 2
    elif any(k in text for k in ("少儿", "卡通", "动画")):
        cat_rank = 3
    else:
        cat_rank = 4
    return (pin_rank, cat_rank, natural_channel_key(item["name"]))


def group_sort_key(group_name: str):
    if any(k in group_name for k in ("央视", "CCTV", "国际")):
        return (0, group_name)
    if "卫视" in group_name:
        return (1, group_name)
    if any(k in group_name for k in ("电影", "影视", "剧场")):
        return (2, group_name)
    if any(k in group_name for k in ("少儿", "动画")):
        return (3, group_name)
    return (4, group_name)


def test_live_item(item):
    res, _ = probe_media_url(item["url"], is_live=True)
    if res is None:
        return None
    out = dict(item)
    out["speed_kbps"] = res["speed_kbps"]
    out["latency_ms"] = res["latency_ms"]
    out["mode"] = res["mode"]
    return out


def build_m3u(grouped_channels):
    lines = ["#EXTM3U"]
    for group in sorted(grouped_channels.keys(), key=group_sort_key):
        for ch_name in sorted(grouped_channels[group].keys(), key=natural_channel_key):
            entries = sorted(
                grouped_channels[group][ch_name],
                key=lambda x: (0 if x.get("pinned") else 1, -x["speed_kbps"], x["latency_ms"]),
            )
            for entry in entries[:MAX_LINES_PER_CHANNEL]:
                safe_group = group.replace('"', "")
                lines.append(f'#EXTINF:-1 group-title="{safe_group}",{ch_name}')
                lines.append(entry["url"])
    return "\n".join(lines) + "\n"


# ------------------ 点播采集站真分片测速 ------------------

def build_api_url(base_api: str, query_params: dict) -> str:
    parsed = urllib.parse.urlsplit(normalize_url(base_api))
    q = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    existing_keys = {k for k, _ in q}
    for k, v in query_params.items():
        if k not in existing_keys:
            q.append((k, v))
    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(q), parsed.fragment)
    )


def extract_m3u8_from_play_url(play_url: str):
    m3u8_urls = []
    other_urls = []
    seen = set()
    if not play_url:
        return []
    groups = play_url.split("$$$")
    groups.sort(key=lambda g: 0 if "m3u8" in g.lower() else 1)
    for grp in groups:
        for ep in grp.split("#"):
            parts = ep.split("$")
            cand = parts[-1].strip() if parts else ""
            if not cand.startswith(("http://", "https://")) or cand in seen or is_blacklisted(cand):
                continue
            seen.add(cand)
            if ".m3u8" in cand.lower():
                m3u8_urls.append(cand)
            else:
                other_urls.append(cand)
            if len(m3u8_urls) >= 4:
                return m3u8_urls
    return (m3u8_urls + other_urls)[:4]


def make_site_key(name: str, url: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", name).strip("_").lower()
    host = urllib.parse.urlsplit(url).hostname or "site"
    host_slug = re.sub(r"[^a-zA-Z0-9]+", "_", host).strip("_").lower()
    base = slug if slug else host_slug
    return f"vod_{base[:24]}"


def test_vod_source(entry):
    name = entry["name"]
    api = entry["url"]
    pinned = entry["pinned"]
    st = {
        "name": name,
        "api": api,
        "pinned": pinned,
        "from_agg": entry.get("from_agg", "直填"),
        "ok": False,
        "error": "",
        "videos_tried": 0,
        "speed_kbps": 0.0,
        "latency_ms": 0,
    }
    try:
        detail_url = build_api_url(api, {"ac": "detail", "pg": "1"})
        _, text = fetch_text(detail_url, timeout=FETCH_TIMEOUT)
        data = try_parse_json(text)
        if not isinstance(data, dict):
            st["error"] = "非JSON格式"
            return st
        if has_adult_class(data):
            st["error"] = "含成人分类已拦截"
            return st

        vod_list = data.get("list") or []
        if not vod_list:
            list_url = build_api_url(api, {"ac": "videolist", "pg": "1"})
            _, text = fetch_text(list_url, timeout=FETCH_TIMEOUT)
            data = try_parse_json(text) or {}
            if has_adult_class(data):
                st["error"] = "含成人分类已拦截"
                return st
            vod_list = data.get("list") or []

        if not vod_list:
            st["error"] = "接口返回空列表"
            return st

        if not any(isinstance(item, dict) and item.get("vod_play_url") for item in vod_list[:5]):
            ids = ",".join(
                str(item.get("vod_id", "")) for item in vod_list[:6] if isinstance(item, dict) and item.get("vod_id")
            )
            if ids:
                _, dtext = fetch_text(build_api_url(api, {"ac": "detail", "ids": ids}), timeout=FETCH_TIMEOUT)
                ddata = try_parse_json(dtext) or {}
                if has_adult_class(ddata):
                    st["error"] = "含成人分类已拦截"
                    return st
                vod_list = ddata.get("list") or vod_list

        # 再扫一遍首批影片的分类名，双重拦截成人/伦理站
        for item in vod_list[:10]:
            if isinstance(item, dict):
                tname = str(item.get("type_name") or "").lower()
                if any(kw in tname for kw in ("伦理", "里番", "成人", "福利", "三级", "无码", "擦边")):
                    st["error"] = "含成人分类已拦截"
                    return st

        tried = 0
        last_err = "未找到可用播放链接"
        for item in vod_list:
            if not isinstance(item, dict):
                continue
            if tried >= MAX_VOD_VIDEO_TRIES:
                break
            title = (item.get("vod_name") or "").strip()
            if is_blacklisted(title):
                continue
            play_urls = extract_m3u8_from_play_url(item.get("vod_play_url") or "")
            if not play_urls:
                continue
            tried += 1
            for purl in play_urls[:2]:
                res, err = probe_media_url(purl, is_live=False)
                if res is not None:
                    st["ok"] = True
                    st["videos_tried"] = tried
                    st["speed_kbps"] = res["speed_kbps"]
                    st["latency_ms"] = res["latency_ms"]
                    st["error"] = ""
                    return st
                last_err = err
        st["videos_tried"] = tried
        st["error"] = last_err
    except urllib.error.HTTPError as e:
        st["error"] = f"HTTP_{e.code}"
    except Exception as exc:
        st["error"] = type(exc).__name__
    return st


# ------------------ 兜底读写与生成报告 ------------------

def load_base_tv_json():
    if os.path.exists(BASE_TV_JSON):
        try:
            with open(BASE_TV_JSON, "r", encoding="utf-8-sig") as f:
                return json.load(f)
        except Exception:
            pass
    try:
        _, text = fetch_text(TV_JSON_PAGES_URL, timeout=10)
        return json.loads(text)
    except Exception:
        return {
            "spider": "",
            "wallpaper": "",
            "lives": [
                {
                    "name": "家庭直播（自动优选）",
                    "type": 0,
                    "url": LIVE_PAGES_URL,
                    "playerType": 1,
                    "epg": "http://epg.51zmt.top:8000/api/diyp/?ch={name}&date={date}",
                }
            ],
            "sites": [],
            "parses": [],
        }


def fallback_copy_live():
    dst = os.path.join(DIST_DIR, "live.m3u")
    if os.path.exists(FALLBACK_LIVE_FILE):
        shutil.copy2(FALLBACK_LIVE_FILE, dst)
        return
    try:
        _, prev = fetch_text(LIVE_PAGES_URL, timeout=10)
        if "#EXTINF" in prev:
            with open(dst, "w", encoding="utf-8") as f:
                f.write(prev)
            return
    except Exception:
        pass
    with open(dst, "w", encoding="utf-8") as f:
        f.write("#EXTM3U\n")


def copy_static_files():
    os.makedirs(DIST_DIR, exist_ok=True)
    for fname in ("README.md", "sources.txt", "vod_sources.txt"):
        if os.path.exists(fname):
            shutil.copy2(fname, os.path.join(DIST_DIR, fname))


def render_reports(agg_stats, live_stats, vod_stats, live_note, vod_note, updated_at):
    agg_rows_html = []
    agg_rows_md = []
    for st in agg_stats:
        agg_rows_md.append(
            f"| {st['name']} | {st['kind']} | {st['status']} | {st['live_added']} | {st['vod_added']} | {st['filtered']} |"
        )
        agg_rows_html.append(
            "<tr>"
            f"<td>{html.escape(st['name'])}</td>"
            f"<td>{html.escape(st['kind'])}</td>"
            f"<td>{html.escape(st['status'])}</td>"
            f"<td>{st['live_added']}</td>"
            f"<td>{st['vod_added']}</td>"
            f"<td>{st['filtered']}</td>"
            "</tr>"
        )
    if not agg_rows_html:
        agg_rows_html.append("<tr><td colspan='6'>暂未在 sources.txt 中启用任何来源</td></tr>")

    live_rows_md = []
    live_rows_html = []
    for st in sorted(live_stats, key=lambda x: (x["pinned"], x["ok"], x["passed"], x["avg_kbps"]), reverse=True):
        pin = "置顶 " if st["pinned"] else ""
        status_text = "正常" if st["ok"] else f"拉取失败（{st['error']}）"
        speed_text = f"{st['avg_kbps']} KB/s" if st["passed"] > 0 else "-"
        lat_text = f"{st['avg_ms']} ms" if st["passed"] > 0 else "-"
        live_rows_md.append(
            f"| {pin}{st['name']} | {status_text} | {st['parsed']} | {st['tested']} | {st['passed']} | {speed_text} | {lat_text} |"
        )
        live_rows_html.append(
            "<tr>"
            f"<td>{html.escape(pin + st['name'])}</td>"
            f"<td>{html.escape(status_text)}</td>"
            f"<td>{st['parsed']}</td>"
            f"<td>{st['tested']}</td>"
            f"<td><b>{st['passed']}</b></td>"
            f"<td>{speed_text}</td>"
            f"<td>{lat_text}</td>"
            "</tr>"
        )
    if not live_rows_html:
        live_rows_html.append("<tr><td colspan='7'>暂未获取到可测的直播源列表</td></tr>")

    vod_rows_md = []
    vod_rows_html = []
    for st in sorted(vod_stats, key=lambda x: (x["pinned"], x["ok"], x["speed_kbps"], -x["latency_ms"]), reverse=True):
        pin = "置顶 " if st["pinned"] else ""
        status_text = "可用" if st["ok"] else f"未通过（{st['error']}）"
        speed_text = f"{st['speed_kbps']} KB/s" if st["ok"] else "-"
        lat_text = f"{st['latency_ms']} ms" if st["ok"] else "-"
        vod_rows_md.append(
            f"| {pin}{st['name']} | {st['from_agg']} | {status_text} | {speed_text} | {lat_text} | {st['videos_tried']} |"
        )
        vod_rows_html.append(
            "<tr>"
            f"<td>{html.escape(pin + st['name'])}</td>"
            f"<td>{html.escape(st['from_agg'])}</td>"
            f"<td>{html.escape(status_text)}</td>"
            f"<td><b>{speed_text}</b></td>"
            f"<td>{lat_text}</td>"
            f"<td>{st['videos_tried']}</td>"
            "</tr>"
        )
    if not vod_rows_html:
        vod_rows_html.append("<tr><td colspan='6'>暂未获取到可测的点播接口</td></tr>")

    md = (
        f"## 家庭电视源自动检测报告（{updated_at}）\n\n"
        f"- **直播结果**：{live_note}\n"
        f"- **点播结果**：{vod_note}\n\n"
        "### 一、来源自动识别与拆解\n\n"
        "| 填入来源 | 类型 | 状态 | 拆出直播 | 拆出点播 | 拦截剔除 |\n"
        "| :--- | :---: | :---: | :---: | :---: | :---: |\n"
        + ("\n".join(agg_rows_md) if agg_rows_md else "| （未启用） | - | - | 0 | 0 | 0 |")
        + "\n\n### 二、直播源真实分片测速\n\n"
        "| 来源名称 | 状态 | 解析 | 抽测 | 测通 | 平均速度 | 平均延迟 |\n"
        "| :--- | :--- | :---: | :---: | :---: | :---: | :---: |\n"
        + ("\n".join(live_rows_md) if live_rows_md else "| （未启用） | - | 0 | 0 | 0 | - | - |")
        + "\n\n### 三、点播采集站真分片测速（简洁无 JAR）\n\n"
        "| 站点名称 | 所属来源 | 状态 | 实测速度 | 延迟 | 抽测影片数 |\n"
        "| :--- | :---: | :--- | :---: | :---: | :---: |\n"
        + ("\n".join(vod_rows_md) if vod_rows_md else "| （未启用） | - | - | - | - | 0 |")
        + "\n\n> 提示：GitHub 检测机房在海外，部分仅限国内宽带或封锁海外 IP 的源可能在此失败，最终以家里电视实播为准。\n"
    )

    page_html = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>家庭电视源自动检测报告</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", sans-serif; padding: 14px; max-width: 960px; margin: auto; color: #222; background: #f5f7fa; }}
  .card {{ background: #fff; border-radius: 12px; padding: 16px; margin-bottom: 14px; box-shadow: 0 2px 8px rgba(0,0,0,.06); overflow-x: auto; }}
  h2, h3 {{ margin: 0 0 10px 0; }}
  p {{ margin: 6px 0; font-size: 14px; line-height: 1.6; }}
  table {{ width: 100%; border-collapse: collapse; margin-top: 8px; font-size: 13px; }}
  th, td {{ border-bottom: 1px solid #eee; padding: 8px 6px; text-align: left; white-space: nowrap; }}
  th {{ background: #f9fafb; color: #555; }}
  code {{ background: #eef1f5; padding: 2px 6px; border-radius: 4px; word-break: break-all; }}
  .tip {{ color: #666; font-size: 13px; }}
</style>
</head>
<body>
  <div class="card">
    <h2>家庭电视源自动检测报告（全自动混填版）</h2>
    <p>更新时间：{html.escape(updated_at)}</p>
    <p><b>直播：</b>{html.escape(live_note)}</p>
    <p><b>点播：</b>{html.escape(vod_note)}</p>
    <p class="tip">
      电视固定总入口：<code>{html.escape(TV_JSON_PAGES_URL)}</code><br>
      优选直播输出：<code>{html.escape(LIVE_PAGES_URL)}</code>
    </p>
  </div>
  <div class="card">
    <h3>一、来源自动识别与拆解（已内置黑名单与成人过滤）</h3>
    <table>
      <tr><th>填入来源</th><th>类型</th><th>状态</th><th>拆出直播</th><th>拆出点播</th><th>拦截剔除</th></tr>
      {"".join(agg_rows_html)}
    </table>
  </div>
  <div class="card">
    <h3>二、直播源真实分片测速</h3>
    <table>
      <tr><th>来源名称</th><th>状态</th><th>解析</th><th>抽测</th><th>测通</th><th>平均速度</th><th>平均延迟</th></tr>
      {"".join(live_rows_html)}
    </table>
  </div>
  <div class="card">
    <h3>三、点播采集站真分片测速（无 JAR 简洁版，最多保留前 {MAX_VOD_SITES} 个）</h3>
    <table>
      <tr><th>站点名称</th><th>所属来源</th><th>状态</th><th>实测速度</th><th>延迟</th><th>抽测影片数</th></tr>
      {"".join(vod_rows_html)}
    </table>
    <p class="tip">提示：检测运行在海外服务器，部分国内宽带专用或屏蔽海外 IP 的站点在此可能显示未通过，实播以家里电视网络为准。</p>
  </div>
</body>
</html>
"""
    return md, page_html


def main():
    copy_static_files()
    tz_cst = datetime.timezone(datetime.timedelta(hours=8))
    updated_at = datetime.datetime.now(tz_cst).strftime("%Y-%m-%d %H:%M 北京时间")

    # 1. 读取 sources.txt（直播/点播/单仓JSON/多仓JSON 混填自动识别）+ 兼容 vod_sources.txt
    mixed_entries = load_source_list(SOURCES_FILE, prefix="来源", skip_urls=[LIVE_PAGES_URL, TV_JSON_PAGES_URL])
    extra_vod_entries = load_source_list(VOD_SOURCES_FILE, prefix="点播站")

    live_candidates = []
    vod_candidates = []
    seen_live = set()
    seen_vod = set()
    agg_stats = []

    for entry in mixed_entries:
        extract_from_source(entry, live_candidates, vod_candidates, seen_live, seen_vod, agg_stats)

    for entry in extra_vod_entries:
        dk = url_dedup_key(entry["url"])
        if dk not in seen_vod:
            seen_vod.add(dk)
            vod_candidates.append({
                "name": entry["name"],
                "url": entry["url"],
                "pinned": entry["pinned"],
                "from_agg": "vod_sources",
            })

    # 置顶优先排序并截断上限，防止超大规模聚合跑超时
    live_candidates.sort(key=lambda x: 0 if x.get("pinned") else 1)
    live_candidates = live_candidates[:MAX_TOTAL_LIVE_SOURCES]

    vod_candidates.sort(key=lambda x: 0 if x.get("pinned") else 1)
    vod_candidates = vod_candidates[:MAX_TOTAL_VOD_CANDIDATES]

    # 2. 直播源真分片测速
    live_stats = []
    all_live_passed = []

    for src in live_candidates:
        st = {
            "name": src["name"],
            "pinned": src["pinned"],
            "ok": False,
            "error": "",
            "parsed": 0,
            "tested": 0,
            "passed": 0,
            "avg_kbps": 0.0,
            "avg_ms": 0,
        }
        try:
            text = src.get("prefetched_text")
            if text is None:
                _, text = fetch_text(src["url"], timeout=FETCH_TIMEOUT)
            parsed = parse_playlist(text, src["name"], src["pinned"])
            st["ok"] = True
            st["parsed"] = len(parsed)

            parsed.sort(key=channel_sample_priority)
            candidates = parsed[:MAX_TEST_PER_SOURCE]
            st["tested"] = len(candidates)

            passed = []
            if candidates:
                with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
                    for res in ex.map(test_live_item, candidates):
                        if res is not None:
                            passed.append(res)
            st["passed"] = len(passed)
            if passed:
                st["avg_kbps"] = round(sum(x["speed_kbps"] for x in passed) / len(passed), 1)
                st["avg_ms"] = int(sum(x["latency_ms"] for x in passed) / len(passed))
                all_live_passed.extend(passed)
        except Exception as exc:
            st["error"] = type(exc).__name__
        live_stats.append(st)

    grouped = {}
    unique_names = set()
    for item in all_live_passed:
        grp = item["group"]
        ch = item["name"]
        grouped.setdefault(grp, {}).setdefault(ch, [])
        if not any(x["url"] == item["url"] for x in grouped[grp][ch]):
            grouped[grp][ch].append(item)
            unique_names.add(ch)

    if len(unique_names) < MIN_VALID_CHANNELS:
        fallback_copy_live()
        if not live_candidates:
            live_note = "暂未启用直播源（或未从聚合 JSON 中拆出直播源），已保留现有 live.m3u。"
        else:
            live_note = f"本轮有效频道不足 {MIN_VALID_CHANNELS} 个（实测 {len(unique_names)} 个），已保留现有 live.m3u，未清空电视。"
    else:
        m3u_content = build_m3u(grouped)
        with open(os.path.join(DIST_DIR, "live.m3u"), "w", encoding="utf-8") as f:
            f.write(m3u_content)
        total_lines = m3u_content.count("#EXTINF:")
        live_note = f"已更新 live.m3u：保留 {len(unique_names)} 个频道、{total_lines} 条最快可用线路（每个台最多 {MAX_LINES_PER_CHANNEL} 条）。"

    # 3. 点播采集站真分片测速（简洁无 JAR 版，写入 tv.json）
    vod_stats = []
    if vod_candidates:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(MAX_VOD_WORKERS, len(vod_candidates))) as ex:
            vod_stats = list(ex.map(test_vod_source, vod_candidates))

    vod_passed = [v for v in vod_stats if v["ok"]]
    vod_passed.sort(key=lambda x: (0 if x["pinned"] else 1, -x["speed_kbps"], x["latency_ms"]))
    selected_vod = vod_passed[:MAX_VOD_SITES]

    tv_data = load_base_tv_json()
    if len(selected_vod) >= MIN_VALID_VOD_SITES:
        new_sites = []
        used_keys = set()
        for idx, v in enumerate(selected_vod, 1):
            base_key = make_site_key(v["name"], v["api"])
            key = base_key
            if key in used_keys:
                key = f"{base_key}_{idx}"
            used_keys.add(key)
            new_sites.append({
                "key": key,
                "name": v["name"],
                "type": 1,
                "api": v["api"],
                "searchable": 1,
                "quickSearch": 1,
                "filterable": 1,
            })
        tv_data["sites"] = new_sites
        tv_data["spider"] = ""
        vod_note = f"已按真分片速度更新 tv.json：保留 {len(new_sites)} 个最快可用点播站（置顶优先，无 JAR）。"
    else:
        if not vod_candidates:
            vod_note = "暂未启用点播接口（或未从聚合 JSON 中拆出无 JAR 接口），已保留现有 tv.json 中的站点配置。"
        else:
            vod_note = "本轮没有测通的点播接口（常见原因：海外检测 IP 被站点拦截或含成人分类被过滤），已保留现有 tv.json 中的站点配置。"

    existing_lives = tv_data.get("lives") or []
    other_lives = [lv for lv in existing_lives if url_dedup_key(lv.get("url", "")) != url_dedup_key(LIVE_PAGES_URL)]
    first_epg = (
        (existing_lives[0].get("epg") if existing_lives else "")
        or "http://epg.51zmt.top:8000/api/diyp/?ch={name}&date={date}"
    )
    primary_live = {
        "name": "家庭直播（自动优选）",
        "type": 0,
        "url": LIVE_PAGES_URL,
        "playerType": 1,
        "epg": first_epg,
    }
    tv_data["lives"] = [primary_live] + other_lives[:2]

    with open(os.path.join(DIST_DIR, "tv.json"), "w", encoding="utf-8") as f:
        json.dump(tv_data, f, ensure_ascii=False, indent=2)
        f.write("\n")

    md, page_html = render_reports(agg_stats, live_stats, vod_stats, live_note, vod_note, updated_at)
    with open(os.path.join(DIST_DIR, "index.html"), "w", encoding="utf-8") as f:
        f.write(page_html)

    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a", encoding="utf-8") as f:
            f.write(md)

    print(md)


if __name__ == "__main__":
    main()
