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
import sys
import urllib.parse
import urllib.request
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


def main() -> int:
    parser = argparse.ArgumentParser(description="渲染 Kindle 学习看板静态页")
    parser.add_argument("--cli-json", type=Path, help="lark-cli +record-list 导出的 JSON 文件")
    parser.add_argument("--out", type=Path, default=Path("site/index.html"), help="输出 HTML 路径")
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
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
