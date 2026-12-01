"""粘贴链接导入做菜视频：抖音 / 小红书 / B 站的分享链接 → 视频地址、标题、文案、封面。

服务器只负责「解析分享页」拿到元数据和视频直链，视频本身由手机下载，然后走和相册视频一样的本地处理。
只允许这几个平台的域名（不做通用代理）。
"""
from __future__ import annotations

import json
import re
import time
from urllib.parse import urlparse

import httpx

UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
      "(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1")
HOSTS = ("douyin.com", "iesdouyin.com", "xiaohongshu.com", "xhslink.com", "xhslink.cn", "rednote.com", "bilibili.com", "b23.tv")
URL_RE = re.compile(r"https?://[A-Za-z0-9.\-]+(?:/[^\s，。！？、一-鿿]*)?")
_hits: dict[str, list[float]] = {}
DEBUG: dict = {}   # 最近一次解析的诊断信息（/api/resolve?debug=1 时一起返回）


class LinkError(Exception):
    pass


def rate_ok(ip: str, per_min: int = 12) -> bool:
    now = time.time()
    xs = [t for t in _hits.get(ip, []) if now - t < 60]
    xs.append(now)
    _hits[ip] = xs
    return len(xs) <= per_min


def find_url(text: str) -> str:
    """分享文案里夹着链接（「3.06 复制打开抖音，看看【xx的作品】… https://v.douyin.com/xxxx/ …」），把它抠出来。"""
    for u in URL_RE.findall(text or ""):
        host = (urlparse(u).hostname or "").lower()
        if any(host == h or host.endswith("." + h) for h in HOSTS):
            return u.rstrip(".,)）】")
    raise LinkError("没找到抖音、小红书或 B 站的链接。把分享出来的整段文字粘贴进来就行")


def _get(client: httpx.Client, url: str, **kw) -> httpx.Response:
    host = (urlparse(url).hostname or "").lower()
    if not any(host == h or host.endswith("." + h) for h in HOSTS):
        raise LinkError("只支持抖音、小红书、B 站的链接")
    r = client.get(url, **kw)
    if r.status_code >= 400:
        raise LinkError(f"打不开这个链接（{r.status_code}），可能是私密或已删除的内容")
    return r


def _json_after(html: str, marker: str) -> dict:
    """从页面脚本里取出 `marker = {...}` 这一段 JSON（小红书的 undefined 换成 null）。"""
    m = re.search(re.escape(marker) + r"\s*=\s*\{", html)
    if not m:
        return {}
    j = m.end() - 1
    depth, k, in_str, esc = 0, j, False, False
    while k < len(html):
        c = html[k]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                break
        k += 1
    raw = re.sub(r"\bundefined\b", "null", html[j:k + 1])
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {}


def _walk(o, key: str):
    """在嵌套 JSON 里找第一个叫 key 的字段。"""
    if isinstance(o, dict):
        if key in o:
            return o[key]
        for v in o.values():
            r = _walk(v, key)
            if r is not None:
                return r
    elif isinstance(o, list):
        for v in o:
            r = _walk(v, key)
            if r is not None:
                return r
    return None


def _douyin(client: httpx.Client, url: str) -> dict:
    r = _get(client, url)
    m = re.search(r"/(?:video|note|share/video|share/note)/(\d{8,})", str(r.url)) or re.search(r"(\d{15,})", str(r.url))
    if not m:
        raise LinkError("没认出这是哪条抖音视频")
    vid = m.group(1)
    pr = _get(client, f"https://www.iesdouyin.com/share/video/{vid}/")
    page = pr.text
    data = _json_after(page, "window._ROUTER_DATA")
    DEBUG.update({"final": str(pr.url), "len": len(page), "parsed": bool(data),
                  "info": json.dumps(_walk(data, "videoInfoRes"), ensure_ascii=False)[:900]})
    filt = _walk(data, "filter_list")
    if filt and not _walk(data, "item_list"):
        reason = filt[0].get("detail_msg") or filt[0].get("filter_reason") if isinstance(filt, list) and filt and isinstance(filt[0], dict) else ""
        raise LinkError("抖音不让看这条视频" + (f"：{reason}" if reason else "（可能是地区限制或已删除）"))
    item = (_walk(data, "item_list") or [None])[0] or {}
    if not item:
        raise LinkError("抖音没有返回这条视频的信息（可能需要登录或已删除）")
    v = item.get("video") or {}
    play = ((v.get("play_addr") or {}).get("url_list") or [None])[0]
    cover = ((v.get("cover") or {}).get("url_list") or [None])[0]
    images = [(x.get("url_list") or [None])[0] for x in (item.get("images") or []) if isinstance(x, dict)]
    return {"platform": "抖音", "title": "", "text": item.get("desc") or "", "author": (item.get("author") or {}).get("nickname", ""),
            "video": play if not images else None, "images": [i for i in images if i][:9], "cover": cover,
            "duration": round((v.get("duration") or 0) / 1000), "headers": {"User-Agent": UA, "Referer": "https://www.douyin.com/"}}


DESKTOP_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/130.0.0.0 Safari/537.36")


def _https(u):
    return ("https://" + u[7:]) if isinstance(u, str) and u.startswith("http://") else u


def _find_note(o, d: int = 0):
    """电脑版在 note.noteDetailMap[id].note，手机版在 noteData.data.noteData：找一个同时有标题和视频 / 图片的字典。"""
    if d > 10:
        return None
    if isinstance(o, dict):
        if "desc" in o and ("video" in o or "imageList" in o) and ("title" in o or "type" in o):
            return o
        for v in o.values():
            r = _find_note(v, d + 1)
            if r:
                return r
    elif isinstance(o, list):
        for v in o[:20]:
            r = _find_note(v, d + 1)
            if r:
                return r
    return None


def _xhs(client: httpx.Client, url: str) -> dict:
    state, tried = {}, []
    for ua in (DESKTOP_UA, UA):   # 电脑版页面带完整的笔记数据，手机版有时只给登录页
        r = _get(client, url, headers={"User-Agent": ua, "Referer": "https://www.xiaohongshu.com/"})
        html = r.text
        state = _json_after(html, "window.__INITIAL_STATE__")
        tried.append({"final": str(r.url)[:160], "len": len(html), "state": bool(state)})
        if _find_note(state):
            break
    DEBUG["xhs"] = tried
    note = _find_note(state) or {}
    DEBUG["xhs_keys"] = list(state.keys())[:20] if isinstance(state, dict) else []
    if not note or not isinstance(note, dict):
        raise LinkError("小红书没有返回笔记内容（可能需要登录，或者链接不完整：请用 App 里「分享 → 复制链接」的整段）")
    stream = _walk(note.get("video") or {}, "h264") or _walk(note.get("video") or {}, "h265") or []
    video = None
    if isinstance(stream, list) and stream:
        video = _https(stream[0].get("masterUrl") or (stream[0].get("backupUrls") or [None])[0])
    images = []
    for im in note.get("imageList") or []:
        u = im.get("urlDefault") or im.get("url") or ((im.get("infoList") or [{}])[-1]).get("url")
        if u:
            images.append(_https(u if u.startswith("http") else "https:" + u))
    tags = " ".join("#" + t.get("name", "") for t in note.get("tagList") or [] if isinstance(t, dict))
    return {"platform": "小红书", "title": note.get("title") or "", "text": ((note.get("desc") or "") + " " + tags).strip(),
            "author": (note.get("user") or {}).get("nickname") or (note.get("user") or {}).get("nickName", ""),
            "video": video, "images": [] if video else images[:9], "cover": images[0] if images else None,
            "duration": round((_walk(note.get("video") or {}, "duration") or 0) / 1000) if isinstance(_walk(note.get("video") or {}, "duration"), (int, float)) else 0,
            "headers": {"User-Agent": UA, "Referer": "https://www.xiaohongshu.com/"}}


def _bili(client: httpx.Client, url: str) -> dict:
    r = _get(client, url)
    m = re.search(r"(BV[0-9A-Za-z]{10})", str(r.url)) or re.search(r"(BV[0-9A-Za-z]{10})", url)
    a = re.search(r"/av(\d+)", str(r.url)) or re.search(r"/av(\d+)", url)
    if not m and not a:
        raise LinkError("没认出这是哪个 B 站视频")
    key = {"bvid": m.group(1)} if m else {"aid": a.group(1)}
    hdr = {"Referer": "https://www.bilibili.com/"}
    vr = client.get("https://api.bilibili.com/x/web-interface/view", params=key, headers=hdr)
    DEBUG.update({"bili_view": vr.status_code, "head": vr.text[:300]})
    info = vr.json().get("data") or {}
    bvid = info.get("bvid") or key.get("bvid")
    if not info:
        raise LinkError("B 站没有返回这个视频的信息")
    play = client.get("https://api.bilibili.com/x/player/playurl",
                      params={"bvid": bvid, "cid": info.get("cid"), "qn": 16, "platform": "html5", "high_quality": 0},
                      headers={"Referer": "https://www.bilibili.com/"}).json().get("data") or {}
    video = ((play.get("durl") or [{}])[0]).get("url")
    return {"platform": "B站", "title": info.get("title") or "", "text": info.get("desc") or "", "author": (info.get("owner") or {}).get("name", ""),
            "video": video, "images": [], "cover": info.get("pic"), "duration": info.get("duration") or 0,
            "headers": {"User-Agent": UA, "Referer": "https://www.bilibili.com/"}}


def resolve(text: str) -> dict:
    url = find_url(text)
    host = (urlparse(url).hostname or "").lower()
    with httpx.Client(headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"}, follow_redirects=True, timeout=12) as c:
        try:
            if "douyin" in host:
                out = _douyin(c, url)
            elif "xiaohongshu" in host or "xhslink" in host or "rednote" in host:
                out = _xhs(c, url)
            else:
                out = _bili(c, url)
        except httpx.HTTPError as e:
            raise LinkError(f"连不上{host}：{type(e).__name__}") from e
    if not out.get("video") and not out.get("images"):
        raise LinkError("这条内容里没有找到视频或图片")
    out["url"] = url
    out["text"] = re.sub(r"\s+", " ", out["text"])[:1500]
    if out["duration"] and out["duration"] > 15 * 60:
        raise LinkError("视频太长了（超过 15 分钟）")
    return out
