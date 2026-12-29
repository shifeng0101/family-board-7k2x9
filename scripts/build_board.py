#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
孩子学习看板 -> Kindle 墨水屏静态页渲染器。

两种数据来源：
1. 飞书开放平台（GitHub Actions 定时任务）：
   环境变量 FEISHU_APP_ID / FEISHU_APP_SECRET / FEISHU_APP_TOKEN / FEISHU_TABLE_ID
2. 本地 lark-cli 导出的 JSON（调试）：
   python build_board.py --cli-json ../seeds/latest-records.json

只使用 Python 标准库，便于在 GitHub Actions 上直接运行。
"""

from __future__ import annotations

import argparse
import html
import json
import os
import shutil
import struct
import subprocess
import sys
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

CN_TZ = timezone(timedelta(hours=8))
WEEKDAYS = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]

CATEGORY_NOTICE = "老师通知"
CATEGORY_HOMEWORK = "今日作业"
CATEGORY_TODO = "待完成"
CATEGORY_GOOD = "好词好句"


@dataclass
class BoardItem:
    content: str
    category: str
    dt: datetime | None
    done: bool
    pinned: bool
    author: str

    @property
    def time_label(self) -> str:
        if self.dt is None:
            return ""
        if self.dt.date() == datetime.now(CN_TZ).date():
            return self.dt.strftime("%H:%M")
        return self.dt.strftime("%m-%d %H:%M")


# ------------------------- 数据解析 -------------------------

def _as_text(value: Any) -> str:
    """兼容飞书富文本数组、单选字符串/数组、数字等单元格形态。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, bool):
        return "是" if value else ""
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, dict):
        for key in ("text", "name", "full_text"):
            if value.get(key):
                return str(value[key]).strip()
        return ""
    if isinstance(value, list):
        parts = [_as_text(v) for v in value]
        return "".join(p for p in parts if p).strip()
    return str(value).strip()


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, list):
        return any(_as_bool(v) for v in value)
    if isinstance(value, str):
        return value in ("true", "True", "1", "是")
    return False


def _as_dt(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    # 飞书 OpenAPI 日期字段通常是毫秒时间戳
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 10_000_000_000:  # 毫秒
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=CN_TZ)
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return _as_dt(int(text))
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = datetime.strptime(text[:10], "%Y-%m-%d")
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=CN_TZ)
    return dt.astimezone(CN_TZ)


def normalize_record(fields: dict[str, Any]) -> BoardItem | None:
    content = _as_text(fields.get("内容"))
    if not content:
        return None
    return BoardItem(
        content=content,
        category=_as_text(fields.get("栏目")) or "未分类",
        dt=_as_dt(fields.get("日期")),
        done=_as_bool(fields.get("完成")),
        pinned=_as_bool(fields.get("置顶")),
        author=_as_text(fields.get("提交人")),
    )


def parse_cli_matrix(payload: dict[str, Any]) -> list[BoardItem]:
    data = payload.get("data", payload)
    names = data.get("fields") or []
    rows = data.get("data") or []
    items: list[BoardItem] = []
    for row in rows:
        fields = {name: row[i] if i < len(row) else None for i, name in enumerate(names)}
        item = normalize_record(fields)
        if item:
            items.append(item)
    return items


def parse_api_records(records: Iterable[dict[str, Any]]) -> list[BoardItem]:
    items: list[BoardItem] = []
    for rec in records:
        fields = rec.get("fields", {}) if isinstance(rec, dict) else {}
        item = normalize_record(fields)
        if item:
            items.append(item)
    return items


# ------------------------- 飞书 API -------------------------

def _http_json(url: str, payload: dict[str, Any] | None = None,
               headers: dict[str, str] | None = None) -> dict[str, Any]:
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
    req.add_header("Content-Type", "application/json; charset=utf-8")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = resp.read().decode("utf-8")
    result = json.loads(body)
    if result.get("code", 0) not in (0, None):
        raise RuntimeError(f"飞书接口返回错误: code={result.get('code')} msg={result.get('msg')}")
    return result


def fetch_from_api() -> list[BoardItem]:
    app_id = os.environ["FEISHU_APP_ID"]
    app_secret = os.environ["FEISHU_APP_SECRET"]
    app_token = os.environ["FEISHU_APP_TOKEN"]
    table_id = os.environ["FEISHU_TABLE_ID"]

    token_resp = _http_json(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        {"app_id": app_id, "app_secret": app_secret},
    )
    token = token_resp["tenant_access_token"]
    auth = {"Authorization": f"Bearer {token}"}

    records: list[dict[str, Any]] = []
    page_token = ""
    while True:
        query = {"page_size": "100"}
        if page_token:
            query["page_token"] = page_token
        url = (
            f"https://open.feishu.cn/open-apis/bitable/v1/apps/"
            f"{app_token}/tables/{table_id}/records?"
            + urllib.parse.urlencode(query)
        )
        resp = _http_json(url, headers=auth)
        data = resp.get("data", {})
        records.extend(data.get("items", []) or [])
        if not data.get("has_more"):
            break
        page_token = data.get("page_token", "")
        if not page_token:
            break
    return parse_api_records(records)


def load_cli_json(path: Path) -> list[BoardItem]:
    raw = path.read_text(encoding="utf-8-sig")
    payload = json.loads(raw)
    return parse_cli_matrix(payload)


# ------------------------- 筛选与排序 -------------------------

def _pinned_key(item: BoardItem) -> int:
    return 0 if item.pinned else 1


def select_sections(items: list[BoardItem], now: datetime) -> list[tuple[str, list[BoardItem]]]:
    today = now.date()
    good_days = int(os.environ.get("GOOD_DAYS", "3"))
    notice_days = int(os.environ.get("NOTICE_DAYS", "7"))
    todo_days = int(os.environ.get("TODO_DAYS", "30"))
    homework_days = int(os.environ.get("HOMEWORK_DAYS", "7"))

    homework: list[BoardItem] = []
    for x in items:
        if x.category != CATEGORY_HOMEWORK:
            continue
        if x.done:
            # 已完成作业只保留当天，避免历史完成项长期占据 Kindle 屏幕。
            if x.dt is not None and x.dt.date() == today:
                homework.append(x)
        else:
            # 未完成作业需要跨天保留；置顶项和未填日期项不按时间淘汰。
            if (
                x.pinned
                or x.dt is None
                or x.dt >= now - timedelta(days=homework_days)
            ):
                homework.append(x)
    homework.sort(key=lambda x: (x.done, _pinned_key(x), x.dt or now))

    todo = [
        x for x in items
        if x.category == CATEGORY_TODO and not x.done
        and (x.pinned or x.dt is None or x.dt >= now - timedelta(days=todo_days))
    ]
    todo.sort(key=lambda x: (_pinned_key(x), x.dt or now))

    notices = [
        x for x in items
        if x.category == CATEGORY_NOTICE
        and (x.pinned or x.dt is None or x.dt >= now - timedelta(days=notice_days))
    ]
    notices.sort(key=lambda x: (_pinned_key(x), -(x.dt.timestamp() if x.dt else 0)))

    good = [
        x for x in items
        if x.category == CATEGORY_GOOD
        and (x.dt is None or x.dt >= now - timedelta(days=good_days))
    ]
    good.sort(key=lambda x: (_pinned_key(x), -(x.dt.timestamp() if x.dt else 0)))

    return [
        (CATEGORY_NOTICE, notices),
        (CATEGORY_HOMEWORK, homework),
        (CATEGORY_TODO, todo),
        (CATEGORY_GOOD, good),
    ]


# ------------------------- 渲染 -------------------------

def render_item(item: BoardItem, show_checkbox: bool) -> str:
    classes = ["item"]
    if item.done:
        classes.append("done")

    box = ""
    if show_checkbox:
        box = '<span class="box">{}</span>'.format("☑" if item.done else "☐")

    pin = '<span class="pin">置顶</span>' if item.pinned else ""
    text = html.escape(item.content).replace("\n", "<br>")

    meta_parts = []
    if item.author:
        meta_parts.append(html.escape(item.author))
    if item.time_label:
        meta_parts.append(item.time_label)
    meta = '<div class="meta">{}</div>'.format(" · ".join(meta_parts)) if meta_parts else ""

    return (
        '<div class="{cls}">{box}{pin}'
        '<span class="text">{text}</span>{meta}</div>'
    ).format(
        cls=" ".join(classes),
        box=box,
        pin=pin,
        text=text,
        meta=meta,
    )


def render_html(sections: list[tuple[str, list[BoardItem]]], now: datetime) -> str:
    visible = [(title, rows) for title, rows in sections if rows]
    if visible:
        blocks = []
        for title, rows in visible:
            show_checkbox = title in (CATEGORY_HOMEWORK, CATEGORY_TODO)
            body = "\n".join(render_item(x, show_checkbox) for x in rows)
            blocks.append(
                '<section class="section">'
                '<h2 class="section-title">{title}</h2>'
                '{body}</section>'.format(title=html.escape(title), body=body)
            )
        content = "\n".join(blocks)
    else:
        content = '<div class="empty">今天还没有新内容<br>提交后下拉刷新看看吧</div>'

    date_text = "{}月{}日 {}".format(now.month, now.day, WEEKDAYS[now.weekday()])
    updated = now.strftime("%H:%M")
    refresh = int(os.environ.get("REFRESH_SECONDS", "600"))

    return TEMPLATE.replace("__DATE__", date_text) \
        .replace("__UPDATED__", updated) \
        .replace("__REFRESH__", str(refresh)) \
        .replace("__CONTENT__", content)


TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=758, initial-scale=1.0">
<meta http-equiv="refresh" content="__REFRESH__">
<title>学习看板</title>
<style>
  * { box-sizing: border-box; -webkit-text-size-adjust: 100%; }
  html, body { margin: 0; padding: 0; background: #ffffff; color: #000000; }
  body {
    width: 702px;
    padding: 30px 28px 36px 28px;
    font-family: "Noto Sans CJK SC", "Source Han Sans SC", "Microsoft YaHei", "PingFang SC", sans-serif;
    font-size: 34px;
    line-height: 1.55;
    word-wrap: break-word;
  }
  .header { border-bottom: 6px solid #000; padding-bottom: 16px; margin-bottom: 22px; }
  h1 { font-size: 52px; line-height: 1.2; margin: 0 0 10px 0; font-weight: 800; }
  .date { font-size: 30px; font-weight: 700; }
  .updated { font-size: 22px; color: #555; margin-top: 8px; }
  .section { margin-bottom: 28px; }
  .section-title {
    font-size: 40px;
    line-height: 1.25;
    font-weight: 800;
    margin: 0 0 12px 0;
    padding: 6px 0 6px 16px;
    border-left: 14px solid #000;
    border-bottom: 3px solid #000;
  }
  .item { padding: 15px 0; border-bottom: 2px dashed #999; }
  .item:last-child { border-bottom: none; }
  .box { font-size: 38px; margin-right: 12px; font-weight: 700; }
  .pin {
    display: inline-block;
    border: 3px solid #000;
    font-size: 23px;
    font-weight: 700;
    padding: 0 8px;
    margin-right: 10px;
    line-height: 1.4;
  }
  .text { display: inline; }
  .done .text { color: #777; text-decoration: line-through; }
  .meta { font-size: 22px; color: #555; margin-top: 6px; margin-left: 50px; }
  .empty { font-size: 34px; text-align: center; margin-top: 130px; line-height: 2; }
  .footer {
    margin-top: 26px;
    border-top: 3px solid #000;
    padding-top: 12px;
    font-size: 22px;
    color: #555;
  }
</style>
</head>
<body>
  <header class="header">
    <h1>学习看板</h1>
    <div class="date">__DATE__</div>
    <div class="updated">更新于 __UPDATED__ · 每 10 分钟自动刷新</div>
  </header>
  <main>
__CONTENT__
  </main>
  <footer class="footer">如长时间未更新，请在 Kindle 菜单中选择“刷新”。</footer>
</body>
</html>
"""


SCREEN_WIDTH = 758
SCREEN_HEIGHT = 1024
SCREEN_LIMITS = {
    CATEGORY_NOTICE: 3,
    CATEGORY_HOMEWORK: 5,
    CATEGORY_TODO: 5,
    CATEGORY_GOOD: 4,
}

SCREEN_TEMPLATE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=758, initial-scale=1">
<title>Kindle 学习看板</title>
<style>
  * { box-sizing: border-box; -webkit-text-size-adjust: 100%; }
  html, body {
    margin: 0;
    padding: 0;
    width: 758px;
    height: 1024px;
    background: #fff;
    color: #000;
    overflow: hidden;
  }
  #screen {
    width: 758px;
    height: 1024px;
    padding: 24px 26px 18px 26px;
    font-family: "Noto Sans CJK SC", "Source Han Sans SC", "Microsoft YaHei", "PingFang SC", sans-serif;
    font-size: 32px;
    line-height: 1.28;
    background: #fff;
    overflow: hidden;
    display: flex;
    flex-direction: column;
  }
  main { flex: 1 1 auto; min-height: 0; overflow: hidden; }
  .header {
    border-bottom: 5px solid #000;
    padding-bottom: 12px;
    margin-bottom: 12px;
    display: flex;
    align-items: flex-end;
    justify-content: space-between;
    gap: 18px;
  }
  h1 {
    font-size: 1.48em;
    line-height: 1;
    margin: 0;
    font-weight: 900;
    letter-spacing: 0.04em;
  }
  .date-box { text-align: right; font-weight: 800; line-height: 1.15; }
  .date-main { font-size: 0.82em; white-space: nowrap; }
  .updated { font-size: 0.48em; color: #444; margin-top: 7px; white-space: nowrap; }
  .section { margin-top: 13px; }
  .section-title {
    display: flex;
    align-items: center;
    gap: 10px;
    font-size: 0.86em;
    line-height: 1.1;
    font-weight: 900;
    margin: 0 0 7px 0;
    padding: 5px 9px 5px 12px;
    border-left: 0.34em solid #000;
    border-bottom: 3px solid #000;
  }
  .count { font-size: 0.72em; font-weight: 700; color: #333; }
  .item { padding: 7px 0; border-bottom: 2px dashed #aaa; }
  .item:last-child { border-bottom: none; }
  .item.done .text { color: #777; text-decoration: line-through; }
  .row { display: flex; align-items: flex-start; gap: 10px; }
  .box {
    flex: 0 0 auto;
    width: 1.02em;
    height: 1.02em;
    border: 0.07em solid #000;
    margin-top: 0.10em;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    font-size: 0.82em;
    font-weight: 900;
    line-height: 1;
  }
  .box.checked { background: #000; color: #fff; }
  .pin {
    flex: 0 0 auto;
    border: 2px solid #000;
    font-size: 0.62em;
    font-weight: 900;
    line-height: 1.25;
    padding: 0.08em 0.35em;
    margin-top: 0.12em;
  }
  .text { flex: 1 1 auto; font-weight: 650; word-break: break-word; }
  .meta {
    margin-top: 2px;
    margin-left: 1.42em;
    font-size: 0.58em;
    color: #555;
    line-height: 1.25;
  }
  .more {
    padding-top: 5px;
    font-size: 0.62em;
    color: #444;
    font-weight: 700;
  }
  .empty {
    margin-top: 210px;
    text-align: center;
    font-size: 1.05em;
    line-height: 1.9;
    font-weight: 700;
  }
  .footer {
    margin-top: 12px;
    border-top: 3px solid #000;
    padding-top: 7px;
    font-size: 0.56em;
    color: #555;
    display: flex;
    justify-content: space-between;
    gap: 12px;
  }
</style>
</head>
<body>
<div id="screen">
  <header class="header">
    <h1>孩子学习看板</h1>
    <div class="date-box">
      <div class="date-main">__DATE__</div>
      <div class="updated">更新 __UPDATED__</div>
    </div>
  </header>
  <main>
__CONTENT__
  </main>
  <footer class="footer">
    <span>飞书表单录入 · 定时自动刷新</span>
    <span>__WEEKDAY__</span>
  </footer>
</div>
<script>
(function () {
  function fit() {
    var el = document.getElementById('screen');
    var main = document.querySelector('main');
    var size = 32;
    el.style.fontSize = size + 'px';

    function overflow() {
      return main.scrollHeight > main.clientHeight + 2;
    }

    while (size < 42) {
      size += 0.5;
      el.style.fontSize = size + 'px';
      if (overflow()) {
        size -= 0.5;
        el.style.fontSize = size + 'px';
        break;
      }
    }

    while (overflow() && size > 17) {
      size -= 0.5;
      el.style.fontSize = size + 'px';
    }

    document.body.setAttribute('data-ready', '1');
  }
  if (document.readyState === 'complete') fit();
  else window.addEventListener('load', fit);
})();
</script>
</body>
</html>
"""


def render_screen_item(item: BoardItem, show_checkbox: bool) -> str:
    classes = ["item"]
    if item.done:
        classes.append("done")

    box = ""
    if show_checkbox:
        checked_class = " checked" if item.done else ""
        mark = "✓" if item.done else ""
        box = f'<span class="box{checked_class}">{mark}</span>'

    pin = '<span class="pin">置顶</span>' if item.pinned else ""
    text = html.escape(item.content).replace("\n", "<br>")

    meta_parts = []
    if item.author:
        meta_parts.append(html.escape(item.author))
    if item.time_label:
        meta_parts.append(html.escape(item.time_label))
    meta = '<div class="meta">{}</div>'.format(" · ".join(meta_parts)) if meta_parts else ""

    return (
        f'<div class="{" ".join(classes)}">'
        f'<div class="row">{box}{pin}<span class="text">{text}</span></div>'
        f'{meta}</div>'
    )


def render_screen_html(sections: list[tuple[str, list[BoardItem]]], now: datetime) -> str:
    blocks = []
    visible_count = 0

    for title, rows in sections:
        if not rows:
            continue

        limit = SCREEN_LIMITS.get(title, 4)
        shown = rows[:limit]
        hidden_count = len(rows) - len(shown)
        show_checkbox = title in (CATEGORY_HOMEWORK, CATEGORY_TODO)

        items_html = "\n".join(render_screen_item(item, show_checkbox) for item in shown)
        more_html = ""
        if hidden_count > 0:
            more_html = f'<div class="more">还有 {hidden_count} 条未显示，请在飞书表格查看。</div>'

        blocks.append(
            f'<section class="section">'
            f'<h2 class="section-title">{html.escape(title)}'
            f'<span class="count">{len(rows)}</span></h2>'
            f'{items_html}{more_html}</section>'
        )
        visible_count += len(shown)

    if not blocks:
        content = '<div class="empty">今天还没有内容<br>请从飞书表单添加作业或通知</div>'
    else:
        content = "\n".join(blocks)

    weekday = WEEKDAYS[now.weekday()].replace("星期", "周")
    date_text = f"{now.month}月{now.day}日 {weekday}"
    updated_text = now.strftime("%H:%M")

    return (
        SCREEN_TEMPLATE
        .replace("__DATE__", html.escape(date_text))
        .replace("__WEEKDAY__", html.escape(weekday))
        .replace("__UPDATED__", html.escape(updated_text))
        .replace("__CONTENT__", content)
    )


def ensure_linux_cjk_fonts() -> None:
    """GitHub runner 通常已有中文字体；缺失时尝试安装 Noto CJK。"""
    if not sys.platform.startswith("linux"):
        return

    has_font = False
    if shutil.which("fc-list"):
        try:
            output = subprocess.check_output(
                ["fc-list", ":lang=zh"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=20,
            )
            has_font = bool(output.strip())
        except (subprocess.SubprocessError, OSError):
            has_font = False

    if has_font:
        return

    apt_get = shutil.which("apt-get")
    if not apt_get:
        return

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        prefix: list[str] = []
    elif shutil.which("sudo"):
        prefix = ["sudo"]
    else:
        return

    env = os.environ.copy()
    env["DEBIAN_FRONTEND"] = "noninteractive"
    subprocess.run(prefix + [apt_get, "update", "-qq"], check=False, env=env, timeout=180)
    subprocess.run(
        prefix + [apt_get, "install", "-y", "-qq", "fonts-noto-cjk"],
        check=False,
        env=env,
        timeout=300,
    )


def find_screenshot_browser() -> str | None:
    candidates = [
        os.environ.get("CHROME_BIN", ""),
        shutil.which("google-chrome"),
        shutil.which("google-chrome-stable"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return candidate
    return None


def convert_to_kindle_gray_png(png_path: Path) -> None:
    """Convert an 8-bit RGB/RGBA PNG into the grayscale format old Kindle eips expects.

    The PW2-era eips decoder mishandles 24-bit RGB PNGs: it consumes each RGB
    channel as a separate gray pixel, producing a horizontally zoomed/cropped
    image. Color type 0 (8-bit grayscale) is the compatible output format.
    """
    data = png_path.read_bytes()
    signature = b"\x89PNG\r\n\x1a\n"
    if not data.startswith(signature):
        raise RuntimeError(f"{png_path} 不是有效 PNG，无法转换为 Kindle 灰度图。")

    pos = len(signature)
    width = height = bit_depth = color_type = interlace = 0
    idat = bytearray()

    while pos + 12 <= len(data):
        length = int.from_bytes(data[pos:pos + 4], "big")
        chunk_type = data[pos + 4:pos + 8]
        chunk_data = data[pos + 8:pos + 8 + length]
        if len(chunk_data) != length:
            raise RuntimeError("PNG 数据块不完整，无法转换为 Kindle 灰度图。")

        if chunk_type == b"IHDR":
            (
                width,
                height,
                bit_depth,
                color_type,
                _compression,
                _filter_method,
                interlace,
            ) = struct.unpack(">IIBBBBB", chunk_data)
        elif chunk_type == b"IDAT":
            idat.extend(chunk_data)
        elif chunk_type == b"IEND":
            break

        pos += 12 + length

    if width <= 0 or height <= 0:
        raise RuntimeError("PNG 尺寸无效，无法转换为 Kindle 灰度图。")
    if interlace != 0 or bit_depth != 8 or color_type not in (0, 2, 4, 6):
        raise RuntimeError(
            f"暂不支持将 bit_depth={bit_depth}, color_type={color_type}, "
            f"interlace={interlace} 的 PNG 转为 Kindle 灰度图。"
        )
    if color_type == 0:
        return

    channels = {2: 3, 4: 2, 6: 4}[color_type]
    stride = width * channels
    raw = zlib.decompress(bytes(idat))
    expected_size = height * (stride + 1)
    if len(raw) < expected_size:
        raise RuntimeError("PNG 解压后数据长度异常，无法转换为 Kindle 灰度图。")

    def paeth(left: int, above: int, upper_left: int) -> int:
        estimate = left + above - upper_left
        dist_left = abs(estimate - left)
        dist_above = abs(estimate - above)
        dist_upper_left = abs(estimate - upper_left)
        if dist_left <= dist_above and dist_left <= dist_upper_left:
            return left
        if dist_above <= dist_upper_left:
            return above
        return upper_left

    pixels = bytearray()
    previous = bytearray(stride)
    offset = 0

    for _y in range(height):
        filter_type = raw[offset]
        offset += 1
        line = bytearray(raw[offset:offset + stride])
        offset += stride

        for i in range(stride):
            left = line[i - channels] if i >= channels else 0
            above = previous[i]
            upper_left = previous[i - channels] if i >= channels else 0

            if filter_type == 1:
                line[i] = (line[i] + left) & 0xFF
            elif filter_type == 2:
                line[i] = (line[i] + above) & 0xFF
            elif filter_type == 3:
                line[i] = (line[i] + ((left + above) // 2)) & 0xFF
            elif filter_type == 4:
                line[i] = (line[i] + paeth(left, above, upper_left)) & 0xFF
            elif filter_type != 0:
                raise RuntimeError(f"遇到不支持的 PNG 过滤器类型：{filter_type}")

        pixels.extend(line)
        previous = line

    gray_rows = bytearray()
    for y in range(height):
        gray_rows.append(0)  # 每行使用 PNG filter 0。
        row_start = y * stride
        for x in range(width):
            i = row_start + x * channels

            if color_type == 2:
                red, green, blue = pixels[i], pixels[i + 1], pixels[i + 2]
                alpha = 255
            elif color_type == 6:
                red, green, blue, alpha = (
                    pixels[i],
                    pixels[i + 1],
                    pixels[i + 2],
                    pixels[i + 3],
                )
            else:  # color_type == 4：灰度 + Alpha。
                value = pixels[i]
                alpha = pixels[i + 1]
                red = green = blue = value

            if alpha != 255:
                # 截图背景为白色；将透明区域合成到白底，避免墨水屏出现黑块。
                alpha_ratio = alpha / 255.0
                red = round(red * alpha_ratio + 255 * (1 - alpha_ratio))
                green = round(green * alpha_ratio + 255 * (1 - alpha_ratio))
                blue = round(blue * alpha_ratio + 255 * (1 - alpha_ratio))

            luminance = (299 * red + 587 * green + 114 * blue) // 1000
            gray_rows.append(max(0, min(255, luminance)))

    def png_chunk(chunk_type: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + payload) & 0xFFFFFFFF
        return (
            len(payload).to_bytes(4, "big")
            + chunk_type
            + payload
            + crc.to_bytes(4, "big")
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    encoded = (
        signature
        + png_chunk(b"IHDR", ihdr)
        + png_chunk(b"IDAT", zlib.compress(bytes(gray_rows), 9))
        + png_chunk(b"IEND", b"")
    )
    png_path.write_bytes(encoded)


def render_png(screen_html: Path, png_path: Path) -> None:
    ensure_linux_cjk_fonts()
    browser = find_screenshot_browser()
    if not browser:
        raise RuntimeError("未找到 Chrome/Chromium/Edge，无法生成 PNG。")

    png_path.parent.mkdir(parents=True, exist_ok=True)
    if png_path.exists():
        png_path.unlink()

    base_args = [
        browser,
        "--disable-gpu",
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--hide-scrollbars",
        "--force-device-scale-factor=1",
        f"--window-size={SCREEN_WIDTH},{SCREEN_HEIGHT}",
        f"--screenshot={png_path.resolve()}",
        screen_html.resolve().as_uri(),
    ]

    attempts = [
        base_args[:1] + ["--headless=new"] + base_args[1:],
        base_args[:1] + ["--headless"] + base_args[1:],
    ]

    last_error = ""
    for command in attempts:
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=90)
        except subprocess.TimeoutExpired:
            last_error = "浏览器截图超时"
            continue

        if png_path.exists() and png_path.stat().st_size > 1024:
            return

        last_error = (result.stderr or result.stdout or "截图文件未生成").strip()[-1200:]

    raise RuntimeError(f"生成 {png_path} 失败：{last_error}")


def main() -> int:
    parser = argparse.ArgumentParser(description="渲染 Kindle 学习看板静态页")
    parser.add_argument("--cli-json", type=Path, help="lark-cli +record-list 导出的 JSON 文件")
    parser.add_argument("--out", type=Path, default=Path("site/index.html"), help="输出 HTML 路径")
    parser.add_argument("--png", type=Path, default=None, help="同时输出 758×1024 PNG 看板图")
    args = parser.parse_args()

    if args.cli_json:
        items = load_cli_json(args.cli_json)
    elif os.environ.get("FEISHU_APP_ID"):
        items = fetch_from_api()
    else:
        print("错误：请提供 --cli-json，或配置 FEISHU_APP_ID 等环境变量。", file=sys.stderr)
        return 2

    now = datetime.now(CN_TZ)
    sections = select_sections(items, now)
    page = render_html(sections, now)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(page, encoding="utf-8")

    visible = sum(len(rows) for _, rows in sections)
    print(f"已生成 {args.out}，有效记录 {len(items)} 条，当前展示 {visible} 条。")

    png_path = args.png
    if png_path is None and os.environ.get("GITHUB_ACTIONS") == "true":
        png_path = args.out.parent / "board.png"

    if png_path is not None:
        screen_html = args.out.parent / "screen.html"
        screen_html.write_text(render_screen_html(sections, now), encoding="utf-8")
        render_png(screen_html, png_path)
        convert_to_kindle_gray_png(png_path)
        print(f"已生成 Kindle 灰度图片看板 {png_path}（{SCREEN_WIDTH}×{SCREEN_HEIGHT}）。")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
