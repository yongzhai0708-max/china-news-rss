#!/usr/bin/env python3
"""抓取全国性媒体新闻，合并生成 RSS 2.0。

来源（2026-12-31 实测可抓）：
- 中新网社会/生活/国内：官方 RSS 直接聚合，封面图去文章页补。
- 澎湃新闻：公开 contentapi（hotNews + editorHandpicked），带 pic。
- 新京报：首页解析 detail 链接标题与配图，时间取链接内时间戳。
未选：观察者网/环球网（争议性）、财新（付费墙）、界面（商业财经）。
"""
import hashlib
import html
import json
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path
from xml.sax.saxutils import escape

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
CST = timezone(timedelta(hours=8))
BASE = Path(__file__).resolve().parent
OUT = BASE / "china-news.xml"
REPO_RAW = ("https://raw.githubusercontent.com/"
            "yongzhai0708-max/china-news-rss/main/images/")
MAX_ITEMS = 150


def fetch(url, timeout=20):
    try:
        r = subprocess.run(
            ["curl", "-sL", "--max-time", str(timeout), "-A", UA,
             "-w", "\n%{http_code}", url],
            capture_output=True, timeout=timeout + 10)
        out = r.stdout.decode("utf-8", "ignore")
        body, _, code = out.rpartition("\n")
        return int(code or 0), body
    except Exception:
        return 0, ""


def clean_title(raw):
    t = html.unescape(re.sub(r"<[^>]+>", "", raw or ""))
    return re.sub(r"\s+", " ", t).strip()


# ---------- 中新网官方 RSS ----------
def scrape_chinanews():
    feeds = [("中新网·社会", "https://www.chinanews.com.cn/rss/society.xml"),
             ("中新网·生活", "https://www.chinanews.com.cn/rss/life.xml"),
             ("中新网·国内", "https://www.chinanews.com.cn/rss/china.xml")]
    items = []
    for name, url in feeds:
        code, body = fetch(url)
        if code != 200:
            print(f"[{name}] HTTP {code}", file=sys.stderr)
            continue
        try:
            root = ET.fromstring(body)
        except ET.ParseError:
            print(f"[{name}] XML 解析失败", file=sys.stderr)
            continue
        n = 0
        for it in root.findall(".//item"):
            title = clean_title(it.findtext("title"))
            link = (it.findtext("link") or "").strip()
            if not title or not link:
                continue
            try:
                date = parsedate_to_datetime(it.findtext("pubDate"))
            except Exception:
                date = datetime.now(CST)
            items.append({"title": title, "link": link, "source": name,
                          "date": date})
            n += 1
        print(f"[{name}] {n} 条", file=sys.stderr)

    # 封面图：文章页 og:image 或正文第一张图
    def fill_image(item):
        code, body = fetch(item["link"], timeout=15)
        if code == 200:
            m = re.search(r'property="og:image"\s+content="([^"]+)"', body)
            if not m:
                m = re.search(
                    r'<img[^>]+src="(https?://[^"]+?\.(?:jpe?g|png|webp)'
                    r'(?:\?[^"]*)?)"', body, re.I)
            if m and "logo" not in m.group(1):
                item["image"] = html.unescape(m.group(1))
        return item

    with ThreadPoolExecutor(max_workers=8) as ex:
        items = list(ex.map(fill_image, items))
    return items


# ---------- 澎湃新闻公开 API ----------
def scrape_thepaper():
    code, body = fetch(
        "https://cache.thepaper.cn/contentapi/wwwIndex/rightSidebar")
    if code != 200:
        print(f"[澎湃新闻] HTTP {code}", file=sys.stderr)
        return []
    try:
        data = json.loads(body)["data"]
    except Exception:
        print("[澎湃新闻] JSON 解析失败", file=sys.stderr)
        return []
    items = {}
    for key in ("editorHandpicked", "hotNews"):
        for it in data.get(key) or []:
            cid = str(it.get("contId") or "")
            title = clean_title(it.get("name"))
            if not cid or not title or cid in items:
                continue
            ts = it.get("pubTimeLong")
            date = (datetime.fromtimestamp(ts / 1000, CST) if ts
                    else datetime.now(CST))
            item = {"title": title,
                    "link": f"https://www.thepaper.cn/newsDetail_forward_{cid}",
                    "source": "澎湃新闻", "date": date}
            pic = it.get("pic") or it.get("smallPic")
            if pic:
                item["image"] = pic.split("?")[0]
            items[cid] = item
    print(f"[澎湃新闻] {len(items)} 条", file=sys.stderr)
    return list(items.values())


# ---------- 新京报首页 ----------
def scrape_bjnews():
    code, body = fetch("https://www.bjnews.com.cn/")
    if code != 200:
        print(f"[新京报] HTTP {code}", file=sys.stderr)
        return []
    images = {}
    for m in re.finditer(
            r'href="(https?://www\.bjnews\.com\.cn/detail/\d+\.html)"'
            r'[^>]*>\s*<img src="([^"]+)"', body):
        images[m.group(1)] = html.unescape(m.group(2)).split("?")[0]
    items = {}
    for m in re.finditer(
            r'href="(https?://www\.bjnews\.com\.cn/detail/(\d+)\.html)"'
            r'[^>]*>\s*([^<\s][^<]{5,80})</a>', body):
        url, did, title = m.group(1), m.group(2), clean_title(m.group(3))
        if url in items or len(title) < 6:
            continue
        # detail id 前 13 位是毫秒时间戳
        try:
            date = datetime.fromtimestamp(int(did[:13]) / 1000, CST)
            if not (datetime.now(CST) - timedelta(days=3) <= date
                    <= datetime.now(CST) + timedelta(hours=1)):
                date = datetime.now(CST)
        except Exception:
            date = datetime.now(CST)
        item = {"title": title, "link": url, "source": "新京报",
                "date": date}
        if url in images:
            item["image"] = images[url]
        items[url] = item
    print(f"[新京报] {len(items)} 条", file=sys.stderr)
    return list(items.values())


def main():
    all_items = scrape_chinanews() + scrape_thepaper() + scrape_bjnews()

    seen_links, seen_titles, deduped = set(), set(), []
    for i in sorted(all_items, key=lambda x: x["date"], reverse=True):
        if i["link"] in seen_links or i["title"] in seen_titles:
            continue
        seen_links.add(i["link"])
        seen_titles.add(i["title"])
        deduped.append(i)
    deduped = deduped[:MAX_ITEMS]

    # 封面图下载到仓库 images/ 再引用 raw 地址，绕开各站防盗链
    img_dir = BASE / "images"
    img_dir.mkdir(exist_ok=True)
    keep = set()

    def download(i):
        src = i.get("image")
        if not src:
            return
        name = hashlib.md5(src.encode()).hexdigest()[:16] + ".jpg"
        dest = img_dir / name
        if not dest.exists():
            tmp = img_dir / (name + ".tmp")
            subprocess.run(
                ["curl", "-sL", "--max-time", "15", "-A", UA,
                 "-e", i["link"], "-o", str(tmp), src],
                capture_output=True, timeout=25)
            try:  # 压到宽 800 的 JPG，控制仓库体积
                from PIL import Image
                im = Image.open(tmp).convert("RGB")
                if im.width > 800:
                    im = im.resize((800, int(im.height * 800 / im.width)))
                im.save(dest, "JPEG", quality=75)
            except Exception:
                pass
            tmp.unlink(missing_ok=True)
        if dest.exists() and dest.stat().st_size > 2000:
            i["_img_name"] = name
            i["image"] = REPO_RAW + name
        else:
            dest.unlink(missing_ok=True)
            i.pop("image", None)

    with ThreadPoolExecutor(max_workers=10) as ex:
        list(ex.map(download, deduped))
    keep = {i["_img_name"] for i in deduped if i.get("_img_name")}
    for f in img_dir.iterdir():
        if f.name not in keep:
            f.unlink()

    now = datetime.now(CST)
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">',
        "<channel>",
        "<title>全国新闻（中新网+澎湃新闻+新京报）</title>",
        "<link>https://www.chinanews.com.cn/</link>",
        "<description>中新网社会/生活/国内、澎湃新闻、新京报合并订阅，"
        "日常向全国新闻。</description>",
        "<language>zh-cn</language>",
        f"<lastBuildDate>{format_datetime(now)}</lastBuildDate>",
    ]
    for i in deduped:
        lines += [
            "<item>",
            f"<title>[{escape(i['source'])}] {escape(i['title'])}</title>",
            f"<link>{escape(i['link'])}</link>",
            f'<guid isPermaLink="true">{escape(i["link"])}</guid>',
            f"<pubDate>{format_datetime(i['date'])}</pubDate>",
            f"<source>{escape(i['source'])}</source>",
        ]
        img = i.get("image")
        if img:
            ext = img.rsplit(".", 1)[-1].lower()
            mime = {"jpg": "image/jpeg", "jpeg": "image/jpeg",
                    "png": "image/png", "gif": "image/gif",
                    "webp": "image/webp"}.get(ext, "image/jpeg")
            lines += [
                f'<enclosure url="{escape(img)}" type="{mime}"/>',
                f'<media:content url="{escape(img)}" medium="image" '
                f'type="{mime}"/>',
                f"<description>{escape('<img src=\"' + img + '\"/>')}"
                f"</description>",
            ]
        lines.append("</item>")
    lines += ["</channel>", "</rss>", ""]
    OUT.write_text("\n".join(lines), encoding="utf-8")
    with_img = sum(1 for i in deduped if i.get("image"))
    print(f"共 {len(deduped)} 条，带图 {with_img} 条 -> {OUT}",
          file=sys.stderr)
    if deduped:
        print(f"最新: {deduped[0]['date']:%Y-%m-%d %H:%M} "
              f"[{deduped[0]['source']}] {deduped[0]['title']}",
              file=sys.stderr)


if __name__ == "__main__":
    main()
