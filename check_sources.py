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
SOURCES_FILE = "sources.txt"           # 候选直播源清单（m3u/txt）
VOD_SOURCES_FILE = "vod_sources.txt"   # 候选点播采集站清单（苹果CMS JSON接口，无JAR）
BASE_TV_JSON = "tv.json"               # 仓库中的基础 tv.json
FALLBACK_LIVE_FILE = "live.m3u"        # 仓库中的兜底 live.m3u
DIST_DIR = "dist"

PAGES_BASE_URL = "https://sable-chen.github.io/family-hub"
LIVE_PAGES_URL = f"{PAGES_BASE_URL}/live.m3u"
TV_JSON_PAGES_URL = f"{PAGES_BASE_URL}/tv.json"

# 黑名单关键字（命中频道名、原始网址、跳转后网址、分片网址任意一项均剔除）
BLACKLIST_KEYWORDS = [
    "264788.xyz",
    "支持作者",
    "telegram",
    "盗版",
    "加群",
]

# 直播测速参数
FETCH_TIMEOUT = 12               # 拉取播放列表/接口超时（秒）
STREAM_TIMEOUT = 5               # 拉取 m3u8 或直链首包超时（秒）
SEGMENT_TIMEOUT = 5              # 单个 ts 分片测速超时（秒）
SEGMENT_READ_BYTES = 512 * 1024  # 每个分片最多读取 512KB 用于算持续速度
MAX_SEGMENT_TRIES = 3            # 单个视频最多尝试几个分片（跳过 404）
MAX_WORKERS = 12                 # 并发测速线程数
MAX_TEST_PER_SOURCE = 100        # 每个直播源最多抽测频道数（优先测央视和卫视）
MAX_LINES_PER_CHANNEL = 3        # 每个频道最多保留几条最快备用线路
MIN_VALID_CHANNELS = 3           # 至少测通多少个频道才覆盖线上 live.m3u

# 点播测速参数（参考 25175/tvyuan：简洁无 JAR、真分片测速、多试视频、置顶优先）
MAX_VOD_VIDEO_TRIES = 3          # 每个采集站最多抽测几部影片（防单个过期视频误判）
MAX_VOD_SITES = 10               # tv.json 最多保留几个最快的无 JAR 点播站
MIN_VALID_VOD_SITES = 1          # 至少测通几个点播站才覆盖 tv.json 中的 sites

# 直播直链兜底阈值（非 m3u8 的 flv/mp4/ts 直链）
DIRECT_READ_BYTES = 256 * 1024
MIN_MEDIA_BYTES = 2048           # 有效媒体至少读取字节数（防空包/提示页）

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
# =====================================================


def is_blacklisted(text: str) -> bool:
    low = (text or "").lower()
    return any(kw.lower() in low for kw in BLACKLIST_KEYWORDS)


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
    """读取每行 `名称|网址` 或 `[置顶]名称|网址` 的清单文件。"""
    entries = []
    skip_set = {u.rstrip("/") for u in (skip_urls or [])}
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
            if url.rstrip("/") in skip_set:
                continue
            if url.startswith(("http://", "https://")) and not is_blacklisted(name) and not is_blacklisted(url):
                entries.append({"name": name, "url": url, "pinned": pinned})
    return entries


def open_url(url: str, timeout: int, extra_headers=None):
    headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, headers=headers)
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


def looks_like_html(data: bytes) -> bool:
    head = data[:512].decode("utf-8", errors="ignore").lstrip().lower()
    return head.startswith(("<!doctype html", "<html", "<head", "<body")) or "<html" in head[:200]


def parse_m3u_master_variants(text: str, base_url: str):
    """解析 m3u8 主列表（Master Playlist），按带宽从高到低返回子列表 URL。"""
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
    """解析 m3u8 媒体列表中的分片 URL 以及是否为短循环结束列表。"""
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
    """下载媒体字节并计算持续下载速度（KB/s）与首包延迟（ms）。"""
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
    """
    真实播放测速：
    - m3u8：跟随 Master 子列表 -> 解析媒体分片 -> 最多试 MAX_SEGMENT_TRIES 个分片（跳过 404）-> 计算 KB/s 速度
    - 直链视频（flv/mp4/ts）：直接读首段字节测速
    """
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
    # 仅对直播过滤短循环提示/广告视频（点播本身就是带 #EXT-X-ENDLIST 的列表）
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


# ------------------ 直播源解析与排序 ------------------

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
                if cur_name and not is_blacklisted(cur_name) and not is_blacklisted(ln):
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
    """自然排序：保证 CCTV1, CCTV2, ..., CCTV10, CCTV13 顺序正确。"""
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
    parsed = urllib.parse.urlsplit(base_api)
    q = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    existing_keys = {k for k, _ in q}
    for k, v in query_params.items():
        if k not in existing_keys:
            q.append((k, v))
    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(q), parsed.fragment)
    )


def extract_m3u8_from_play_url(play_url: str):
    """从苹果 CMS 的 vod_play_url 中提取去重后的播放链接，优先返回 .m3u8。"""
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
        "ok": False,
        "error": "",
        "videos_tried": 0,
        "speed_kbps": 0.0,
        "latency_ms": 0,
    }
    try:
        detail_url = build_api_url(api, {"ac": "detail", "pg": "1"})
        _, text = fetch_text(detail_url, timeout=FETCH_TIMEOUT)
        data = json.loads(text)
        vod_list = data.get("list") or []
        if not vod_list:
            list_url = build_api_url(api, {"ac": "videolist", "pg": "1"})
            _, text = fetch_text(list_url, timeout=FETCH_TIMEOUT)
            data = json.loads(text)
            vod_list = data.get("list") or []

        if not vod_list:
            st["error"] = "接口返回空列表"
            return st

        if not any(item.get("vod_play_url") for item in vod_list[:5]):
            ids = ",".join(str(item.get("vod_id", "")) for item in vod_list[:6] if item.get("vod_id"))
            if ids:
                _, dtext = fetch_text(build_api_url(api, {"ac": "detail", "ids": ids}), timeout=FETCH_TIMEOUT)
                ddata = json.loads(dtext)
                vod_list = ddata.get("list") or vod_list

        tried = 0
        last_err = "未找到可用播放链接"
        for item in vod_list:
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
    except json.JSONDecodeError:
        st["error"] = "非JSON格式"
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


def render_reports(live_stats, vod_stats, live_note, vod_note, updated_at):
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
        live_rows_html.append("<tr><td colspan='7'>暂未在 sources.txt 中启用候选直播源</td></tr>")

    vod_rows_md = []
    vod_rows_html = []
    for st in sorted(vod_stats, key=lambda x: (x["pinned"], x["ok"], x["speed_kbps"], -x["latency_ms"]), reverse=True):
        pin = "置顶 " if st["pinned"] else ""
        status_text = "可用" if st["ok"] else f"未通过（{st['error']}）"
        speed_text = f"{st['speed_kbps']} KB/s" if st["ok"] else "-"
        lat_text = f"{st['latency_ms']} ms" if st["ok"] else "-"
        vod_rows_md.append(
            f"| {pin}{st['name']} | {status_text} | {speed_text} | {lat_text} | {st['videos_tried']} |"
        )
        vod_rows_html.append(
            "<tr>"
            f"<td>{html.escape(pin + st['name'])}</td>"
            f"<td>{html.escape(status_text)}</td>"
            f"<td><b>{speed_text}</b></td>"
            f"<td>{lat_text}</td>"
            f"<td>{st['videos_tried']}</td>"
            "</tr>"
        )
    if not vod_rows_html:
        vod_rows_html.append("<tr><td colspan='5'>暂未在 vod_sources.txt 中启用候选点播接口</td></tr>")

    md = (
        f"## 家庭电视源自动检测报告（{updated_at}）\n\n"
        f"- **直播结果**：{live_note}\n"
        f"- **点播结果**：{vod_note}\n\n"
        "### 一、直播源分片测速\n\n"
        "| 来源名称 | 状态 | 解析 | 抽测 | 测通 | 平均速度 | 平均延迟 |\n"
        "| :--- | :--- | :---: | :---: | :---: | :---: | :---: |\n"
        + ("\n".join(live_rows_md) if live_rows_md else "| （未启用） | - | 0 | 0 | 0 | - | - |")
        + "\n\n### 二、点播采集站真分片测速（简洁无 JAR）\n\n"
        "| 站点名称 | 状态 | 实测速度 | 延迟 | 抽测影片数 |\n"
        "| :--- | :--- | :---: | :---: | :---: |\n"
        + ("\n".join(vod_rows_md) if vod_rows_md else "| （未启用） | - | - | - | 0 |")
        + "\n\n> 提示：GitHub 检测机房在海外，部分仅限国内宽带或封锁海外 IP 的源可能在此失败，最终以家里电视实播为准。\n"
    )

    page_html = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>家庭电视源自动检测报告</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", sans-serif; padding: 14px; max-width: 900px; margin: auto; color: #222; background: #f5f7fa; }}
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
    <h2>家庭电视源自动检测报告（升级版）</h2>
    <p>更新时间：{html.escape(updated_at)}</p>
    <p><b>直播：</b>{html.escape(live_note)}</p>
    <p><b>点播：</b>{html.escape(vod_note)}</p>
    <p class="tip">
      电视固定总入口：<code>{html.escape(TV_JSON_PAGES_URL)}</code><br>
      优选直播输出：<code>{html.escape(LIVE_PAGES_URL)}
