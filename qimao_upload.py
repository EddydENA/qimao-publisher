#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
七猫小说作家专区（zuozhe.qimao.com）批量上传工具 — qimao_upload.py (v2 七猫规则深度适配版)

基于 rockbenben/fanqie-publisher 的核心安全架构与文件解析规范改造，
针对七猫原创作家专区实测规则 (2026-12-24) 深度强化：
  1. 认证方式：支持导入浏览器 Cookie (Netscape cookies.txt / JSON / Header) 或反检测真浏览器登录
  2. 分卷规则：
     - 七猫新书默认第 1 卷为「正文」，且前一卷未发布任何章节前，新建后续分卷会被置灰禁用。
     - 本工具支持在卷一为空时自动将默认「正文」卷**直接重命名**为目标首卷名（如「第1卷：起势」），
       并在遇到平台置灰分卷时安全降级提示，绝不死等超时。
  3. 字数与标题规则：
     - 标题硬限制 <= 20 字（不含“第N章”）；正文硬限制 1000–50000 字，低于 2000 字给温和提醒。
  4. 防错位与防倒序安全闸：
     - 七猫明文规定「发布后暂不支持删除章节、调整章节所属分卷」：
       publish / schedule / publish-drafts 模式单章失败（重试耗尽后）立刻中止整批，绝不跳章。
     - 定时发布内置「队尾防倒序检查」与「自动从队尾次日续排 (--auto-continue)」，防止新章排在旧章之前。
     - 单章提交必须拿到后端成功响应或页面明确状态变化，并保存失败截图至 errors/。
     - 整批跑完自动拉取平台真实列表对账。
  5. 全生命周期命令：
     - import-cookie / login / books / chapters / audit / upload / publish-drafts / clean-drafts

用法示例:
    python qimao_upload.py import-cookie ./cookies.txt
    python qimao_upload.py books
    python qimao_upload.py audit --book-id YOUR_BOOK_ID
    python qimao_upload.py upload "./chapters" --book-id YOUR_BOOK_ID --chapters 1-5 --draft --auto-volume
    python qimao_upload.py publish-drafts --book-id YOUR_BOOK_ID --chapters 1-3 --schedule 2026-12-25 --per-day 3 --time 08:00,12:00,18:00
    python qimao_upload.py upload "./chapters" --book-id YOUR_BOOK_ID --chapters 4-20 --auto-continue --per-day 4 --time 08:00,12:00,18:00,21:00 --auto-volume
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import random
import re
import sys
import time
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path

try:
    from playwright.async_api import async_playwright
except ImportError:
    print("请先安装依赖:\n  pip install playwright\n  playwright install chromium")
    sys.exit(1)

SCRIPT_DIR = Path(__file__).resolve().parent

from qimao_utils import (  # noqa: E402
    build_target_volumes_for_files,
    compress_chapter_nums,
    compute_schedule,
    deduplicate_titles,
    extract_pure_volume_name,
    extract_volume_ordinal,
    filter_by_chapter_spec,
    get_md_files,
    normalize_full_volume_name,
    parse_md_files,
    volume_names_match,
)

# ---------------------------------------------------------------------------
# 常量与七猫实测平台规则 (2026-12-24)
# ---------------------------------------------------------------------------
BASE_URL = "https://zuozhe.qimao.com"
INDEX_URL = f"{BASE_URL}/front/index"
LOGIN_URL = f"{BASE_URL}/front/register-login/login?redirect=%2Ffront%2Findex"
MANAGE_URL_TPL = BASE_URL + "/front/book-manage/manage?id={book_id}"
DRAFT_URL_TPL = BASE_URL + "/front/book-manage/draft?id={book_id}"
EDITOR_URL_TPL = BASE_URL + "/front/book-upload?id={book_id}&cid={cid}"

AUTH_FILE = SCRIPT_DIR / ".qimao_auth_state.json"
CONFIG_FILE = SCRIPT_DIR / "config.json"
LOG_FILE = SCRIPT_DIR / "qimao_upload.log"
ERROR_DIR = SCRIPT_DIR / "errors"

QIMAO_TITLE_MAX_LEN = 20
QIMAO_VOLUME_MAX_LEN = 20
QIMAO_WORDS_MIN = 1000
QIMAO_WORDS_RECOMMEND = 2000
QIMAO_WORDS_MAX = 50000
QIMAO_AUTHOR_SAY_MAX = 2000
DEFAULT_VOLUME_NAMES = {"正文", "默认分卷", "第一卷", "第1卷"}

PER_DAY_MIN, PER_DAY_MAX = 1, 20

DEFAULT_CONFIG = {
    "book_id": "",
    "chapters_dir": "./chapters",
    "delay_between_chapters": 4,
    "delay_jitter": 2,
    "headless": False,
    "max_retries": 2,
    "default_mode": "draft",
    "default_per_day": 4,
    "default_time": "08:00,12:00,18:00,21:00",
    "browser_timeout": 20000,
    "auto_unique": True,
    "auto_volume": True,
    "auto_continue": True,
    "skip_existing": True,
    "use_ai": False,
}

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

logger = logging.getLogger("qimao")


class PlatformLimitReached(RuntimeError):
    """触发七猫平台频率/字数/审核上限，需中止整批。"""


def setup_logging(log_file: Path | None = LOG_FILE, level: int = logging.INFO) -> None:
    if logger.handlers:
        return
    logger.setLevel(level)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    if log_file:
        fh = RotatingFileHandler(
            str(log_file), maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        fh.setLevel(logging.INFO)
        logger.addHandler(fh)


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_FILE.exists():
        try:
            loaded = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg.update(loaded)
        except Exception as e:
            logger.warning(f"读取 config.json 失败，使用默认配置: {e}")
    return cfg


def save_config(cfg: dict) -> None:
    CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


async def save_error_screenshot(page, tag: str) -> Path | None:
    try:
        ERROR_DIR.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_tag = re.sub(r"[^\w\-]+", "_", tag)[:40]
        out = ERROR_DIR / f"err_{safe_tag}_{ts}.png"
        await page.screenshot(path=str(out), full_page=False)
        logger.info(f"  已保存排错截图: {out}")
        return out
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Cookie 导入与转换
# ---------------------------------------------------------------------------
def parse_cookie_file(path: Path) -> list[dict]:
    """解析 Netscape cookies.txt、Cookie-Editor JSON、Playwright storage_state 或 Cookie 头字符串。"""
    raw = path.read_text(encoding="utf-8-sig").strip()
    if not raw:
        raise ValueError(f"Cookie 文件为空: {path}")

    if raw.startswith("{") or raw.startswith("["):
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get("cookies"), list):
            return data["cookies"]
        if isinstance(data, list):
            out = []
            for c in data:
                if not isinstance(c, dict) or not c.get("name"):
                    continue
                item = {
                    "name": str(c["name"]),
                    "value": str(c.get("value", "")),
                    "domain": c.get("domain") or ".qimao.com",
                    "path": c.get("path") or "/",
                    "httpOnly": bool(c.get("httpOnly", False)),
                    "secure": bool(c.get("secure", True)),
                    "sameSite": "Lax",
                }
                if c.get("expirationDate"):
                    item["expires"] = float(c["expirationDate"])
                elif c.get("expires"):
                    item["expires"] = float(c["expires"])
                out.append(item)
            if out:
                return out

    netscape = []
    for line in raw.splitlines():
        s = line.strip()
        if not s or (s.startswith("#") and not s.startswith("#HttpOnly_")):
            continue
        http_only = False
        if s.startswith("#HttpOnly_"):
            http_only = True
            s = s[len("#HttpOnly_"):]
        parts = s.split("\t")
        if len(parts) >= 7:
            domain, _flag, path_val, secure_s, exp_s, name, value = parts[:7]
            try:
                exp = float(exp_s)
            except ValueError:
                exp = -1
            item = {
                "name": name,
                "value": value,
                "domain": domain,
                "path": path_val or "/",
                "httpOnly": http_only,
                "secure": secure_s.upper() == "TRUE",
                "sameSite": "Lax",
            }
            if exp > 0:
                item["expires"] = exp
            netscape.append(item)
    if netscape:
        return netscape

    text = re.sub(r"^\s*cookie\s*:\s*", "", raw, flags=re.I)
    text = " ".join(line.strip() for line in text.splitlines() if line.strip())
    out = []
    for part in text.split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k, v = k.strip(), v.strip()
        if not k:
            continue
        for dom in (".qimao.com", "zuozhe.qimao.com"):
            out.append({
                "name": k,
                "value": v,
                "domain": dom,
                "path": "/",
                "httpOnly": False,
                "secure": True,
                "sameSite": "Lax",
            })
    if not out:
        raise ValueError("未能从文件中解析出任何有效 Cookie，请检查文件格式。")
    return out


def import_cookie_to_auth_file(cookie_path: Path, auth_out: Path = AUTH_FILE) -> int:
    cookies = parse_cookie_file(cookie_path)
    auth_out.write_text(
        json.dumps({"cookies": cookies, "origins": []}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return len({c["name"] for c in cookies})


# ---------------------------------------------------------------------------
# 浏览器上下文管理（Playwright 虚拟浏览器 + 反自动化特征）
# ---------------------------------------------------------------------------
async def create_context(p, *, headless: bool = False, use_chrome_channel: bool = False):
    launch_kwargs = {
        "headless": headless,
        "args": ["--disable-blink-features=AutomationControlled"],
    }
    if use_chrome_channel:
        launch_kwargs["channel"] = "chrome"
    try:
        browser = await p.chromium.launch(**launch_kwargs)
    except Exception:
        launch_kwargs.pop("channel", None)
        browser = await p.chromium.launch(**launch_kwargs)

    ctx_kwargs = {
        "viewport": {"width": 1440, "height": 900},
        "user_agent": USER_AGENT,
    }
    if AUTH_FILE.exists():
        try:
            ctx_kwargs["storage_state"] = str(AUTH_FILE)
            context = await browser.new_context(**ctx_kwargs)
        except Exception as e:
            logger.warning(f"登录态文件加载失败({e})，降级为新会话")
            ctx_kwargs.pop("storage_state", None)
            context = await browser.new_context(**ctx_kwargs)
    else:
        context = await browser.new_context(**ctx_kwargs)

    await context.add_init_script(
        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
    )
    try:
        await context.grant_permissions(["clipboard-read", "clipboard-write"], origin=BASE_URL)
    except Exception:
        pass
    return browser, context


async def dismiss_popups(page) -> None:
    """关闭七猫后台常见的非业务弹窗（时区温馨提示、新手引导等）。"""
    for sel in (
        'a.qm-btn:has-text("我知道了")',
        'button:has-text("我知道了")',
        '.qm-pop:has-text("温馨提示") .qm-pop-close-btn',
    ):
        try:
            loc = page.locator(sel).first
            if await loc.is_visible(timeout=350):
                await loc.click()
                await page.wait_for_timeout(250)
        except Exception:
            pass


async def check_logged_in(page) -> bool:
    await page.goto(INDEX_URL, wait_until="domcontentloaded", timeout=30000)
    await page.wait_for_timeout(2500)
    await dismiss_popups(page)
    return "register-login/login" not in page.url


async def visible_toasts(page) -> list[str]:
    try:
        return await page.evaluate(
            """() => [...document.querySelectorAll('.el-message, .el-notification')]
                .filter(e => e.offsetParent !== null)
                .map(e => (e.innerText || '').trim())
                .filter(Boolean)"""
        )
    except Exception:
        return []


# ---------------------------------------------------------------------------
# 作品列表 / 分卷列表 / 章节与草稿列表拉取 / 排期队列分析
# ---------------------------------------------------------------------------
async def fetch_books(page) -> list[dict]:
    captured = []

    async def on_resp(resp):
        if "/api/pc/v1/author-book/list" in resp.url:
            try:
                data = await resp.json()
                lst = (data.get("data") or {}).get("list") or []
                if lst:
                    captured.extend(lst)
            except Exception:
                pass

    handler = lambda r: asyncio.create_task(on_resp(r))
    page.on("response", handler)
    try:
        await page.goto(INDEX_URL, wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_timeout(3000)
        await dismiss_popups(page)
    finally:
        page.remove_listener("response", handler)

    if "register-login/login" in page.url:
        raise RuntimeError("未登录或 Cookie 已失效，请先重新执行 import-cookie 或 login。")

    seen = set()
    books = []
    for b in captured:
        bid = str(b.get("book_id") or "")
        if bid and bid not in seen:
            seen.add(bid)
            books.append({
                "book_id": bid,
                "title": str(b.get("title") or ""),
                "status": str(b.get("is_over_text") or ""),
            })
    return books


async def fetch_volumes(page, book_id: str) -> list[dict]:
    vols = []

    async def on_resp(resp):
        if "/api/pc/v1/book-chapter/volume-list" in resp.url:
            try:
                data = await resp.json()
                lst = (data.get("data") or {}).get("list") or []
                if lst:
                    vols.clear()
                    vols.extend(lst)
            except Exception:
                pass

    handler = lambda r: asyncio.create_task(on_resp(r))
    page.on("response", handler)
    try:
        await page.goto(MANAGE_URL_TPL.format(book_id=book_id), wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_timeout(2500)
        await dismiss_popups(page)
    finally:
        page.remove_listener("response", handler)
    return vols


def _parse_qimao_datetime(raw: str) -> datetime | None:
    s = (raw or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    m = re.search(r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?)", s)
    if m:
        return _parse_qimao_datetime(m.group(1))
    return None


async def _collect_table_rows_all_pages(page, url: str, *, is_draft: bool = False) -> list[dict]:
    """遍历章节管理页或草稿箱页全部分页，返回标准化章节记录。"""
    await page.goto(url, wait_until="domcontentloaded", timeout=30000)
    await page.wait_for_timeout(2500)
    await dismiss_popups(page)

    if "register-login/login" in page.url:
        raise RuntimeError("未登录或 Cookie 已失效。")

    rows_all = []
    seen_keys = set()
    for _ in range(300):
        page_rows = await page.evaluate("""() => {
            const trs = [...document.querySelectorAll('.el-table__body-wrapper tbody tr')];
            return trs.map(tr => [...tr.querySelectorAll('td')].map(td => (td.innerText || '').trim()));
        }""")
        for cols in page_rows:
            if not cols or len(cols) < 3:
                continue
            key = "|".join(cols[:5])
            if key in seen_keys:
                continue
            seen_keys.add(key)
            title = cols[1] if len(cols) > 1 else ""
            words = cols[2] if len(cols) > 2 else ""
            m_num = re.search(r"第\s*(\d+)\s*章", title)
            ch_num = int(m_num.group(1)) if m_num else None

            if is_draft:
                # [顺序, 章节名称, 字数, 创建时间, 操作]
                rec = {
                    "seq": cols[0],
                    "title": title,
                    "chapter_num": ch_num,
                    "words": words,
                    "created_at": cols[3] if len(cols) > 3 else "",
                    "cols": cols,
                }
            else:
                # [顺序, 章节名称, 字数, 章节类别, 所属分卷, 发布时间, 状态, 操作]
                pub_time_str = cols[5] if len(cols) > 5 else ""
                rec = {
                    "seq": cols[0],
                    "title": title,
                    "chapter_num": ch_num,
                    "words": words,
                    "category": cols[3] if len(cols) > 3 else "",
                    "volume": cols[4] if len(cols) > 4 else "",
                    "publish_time": pub_time_str,
                    "publish_dt": _parse_qimao_datetime(pub_time_str),
                    "status": cols[6] if len(cols) > 6 else "",
                    "cols": cols,
                }
            rows_all.append(rec)

        next_btn = page.locator('.el-pagination button.btn-next').first
        try:
            if not await next_btn.is_visible(timeout=500):
                break
            disabled = await next_btn.get_attribute("disabled")
            cls = await next_btn.get_attribute("class") or ""
            if disabled is not None or "disabled" in cls:
                break
            prev_first = page_rows[0][1] if page_rows and len(page_rows[0]) > 1 else ""
            await next_btn.click()
            for _ in range(20):
                await page.wait_for_timeout(250)
                cur_first = await page.evaluate(
                    """() => {
                        const td = document.querySelector('.el-table__body-wrapper tbody tr td:nth-child(2)');
                        return td ? td.innerText.trim() : '';
                    }"""
                )
                if cur_first and cur_first != prev_first:
                    break
            await page.wait_for_timeout(200)
        except Exception:
            break
    return rows_all


async def fetch_published_chapters(page, book_id: str) -> list[dict]:
    return await _collect_table_rows_all_pages(page, MANAGE_URL_TPL.format(book_id=book_id), is_draft=False)


async def fetch_draft_chapters(page, book_id: str) -> list[dict]:
    return await _collect_table_rows_all_pages(page, DRAFT_URL_TPL.format(book_id=book_id), is_draft=True)


def analyze_platform_queue(pub_rows: list[dict], *, now: datetime | None = None) -> dict:
    """分析七猫平台已有章节的排期队列尾端、审核状态、缺口与倒序。"""
    now = now or datetime.now()
    nums = [r["chapter_num"] for r in pub_rows if r.get("chapter_num") is not None]
    num_set = set(nums)
    max_num = max(nums) if nums else 0
    gaps = [i for i in range(1, max_num + 1) if i not in num_set] if max_num else []

    scheduled_rows = []
    review_pending = []
    review_rejected = []
    pub_dts = []

    for r in pub_rows:
        st = r.get("status") or ""
        dt = r.get("publish_dt")
        if dt is not None:
            pub_dts.append(dt)
            if dt > now or "定时" in st or "待发布" in st:
                scheduled_rows.append(r)
        if "审核中" in st or "待审" in st:
            review_pending.append(r)
        if any(k in st for k in ("不通过", "未通过", "退回", "驳回", "拒绝")):
            review_rejected.append(r)

    tail_dt = max(pub_dts) if pub_dts else None
    tomorrow = (now + timedelta(days=1)).strftime("%Y-%m-%d")
    if tail_dt and tail_dt.date() >= now.date():
        next_start_date = (tail_dt.date() + timedelta(days=1)).strftime("%Y-%m-%d")
    else:
        next_start_date = tomorrow

    # 检测定时排期倒序（按章号升序，发布时间应单调递增）
    order_inversions = []
    by_num = sorted([r for r in scheduled_rows if r.get("chapter_num") and r.get("publish_dt")], key=lambda x: x["chapter_num"])
    for a, b in zip(by_num, by_num[1:]):
        if b["publish_dt"] <= a["publish_dt"]:
            order_inversions.append((a["chapter_num"], a["publish_time"], b["chapter_num"], b["publish_time"]))

    return {
        "total": len(pub_rows),
        "max_chapter_num": max_num,
        "gaps": gaps,
        "scheduled_count": len(scheduled_rows),
        "review_pending": review_pending,
        "review_rejected": review_rejected,
        "tail_dt": tail_dt,
        "next_start_date": next_start_date,
        "order_inversions": order_inversions,
    }


def guard_schedule_start_date(schedule_date: str, queue_info: dict) -> None:
    """防倒序安全闸：禁止手填起始日期早于平台现有定时队列末尾日期。"""
    tail_dt = queue_info.get("tail_dt")
    if not tail_dt:
        return
    req_date = datetime.strptime(schedule_date, "%Y-%m-%d").date()
    if req_date <= tail_dt.date() and queue_info.get("scheduled_count", 0) > 0:
        raise RuntimeError(
            f"⚠ 防倒序拦截：平台已有定时章节排到 {tail_dt.strftime('%Y-%m-%d %H:%M')}，"
            f"您填写的起始日期 {schedule_date} 会导致新章节早于已有队列发布！"
            f"请改为 {queue_info['next_start_date']} 或使用 --auto-continue 自动续排。"
        )


# ---------------------------------------------------------------------------
# 编辑器操作：新建章节 / 七猫智能分卷(支持首卷重命名) / 填标题正文 / 发布
# ---------------------------------------------------------------------------
def sanitize_qimao_title(title: str) -> str:
    clean = re.sub(r"[\x00-\x1f\x7f]+", "", (title or "")).strip()
    clean = re.sub(r"\s+", " ", clean)
    if len(clean) > QIMAO_TITLE_MAX_LEN:
        logger.warning(
            f"章节名超过七猫 {QIMAO_TITLE_MAX_LEN} 字上限，已自动截断: '{clean}' -> '{clean[:QIMAO_TITLE_MAX_LEN]}'"
        )
        clean = clean[:QIMAO_TITLE_MAX_LEN]
    return clean


_CN_NUM_MAP = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_to_int(s: str) -> int | None:
    s = (s or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if "十" in s:
        parts = s.split("十", 1)
        tens = _CN_NUM_MAP.get(parts[0], 1) if parts[0] else 1
        ones = _CN_NUM_MAP.get(parts[1], 0) if parts[1] else 0
        return tens * 10 + ones
    if len(s) == 1 and s in _CN_NUM_MAP:
        return _CN_NUM_MAP[s]
    return None


def extract_qimao_volume_ordinal(raw_vol: str) -> int | None:
    """可靠解析分卷序号，兼容 '第1卷：起势' / '第一卷 起势' / '01_卷一_起势' / '卷一'。"""
    s = (raw_vol or "").strip()
    if not s:
        return None
    m = re.search(r"第\s*([0-9一二两三四五六七八九十]+)\s*[卷部篇]", s)
    if m:
        return _cn_to_int(m.group(1))
    m = re.search(r"卷\s*([0-9一二两三四五六七八九十]+)", s)
    if m:
        return _cn_to_int(m.group(1))
    m = re.match(r"^0*(\d+)[_\-\s]", s)
    if m:
        return int(m.group(1))
    return extract_volume_ordinal(s)


def normalize_qimao_volume_name(raw_vol: str) -> str:
    full = normalize_full_volume_name(raw_vol)
    if len(full) <= QIMAO_VOLUME_MAX_LEN:
        return full
    pure = extract_pure_volume_name(raw_vol)
    return pure[:QIMAO_VOLUME_MAX_LEN]


async def open_new_chapter_editor(page, context, book_id: str) -> tuple:
    """从章节管理页点击「新建章节」，进入新的 book-upload?id=...&cid=... 编辑页。"""
    await page.goto(MANAGE_URL_TPL.format(book_id=book_id), wait_until="domcontentloaded", timeout=30000)
    await page.wait_for_timeout(2000)
    await dismiss_popups(page)

    btn = page.locator('a.create-new-chapter-btn:has-text("新建章节")').first
    await btn.wait_for(state="visible", timeout=15000)

    before_pages = list(context.pages)
    await btn.click()

    editor_page = page
    for _ in range(40):
        await asyncio.sleep(0.25)
        if len(context.pages) > len(before_pages):
            editor_page = context.pages[-1]
            break
        if "/front/book-upload" in page.url:
            editor_page = page
            break

    await editor_page.wait_for_selector(
        'div.q-contenteditable.book[contenteditable="true"]', timeout=20000
    )
    await editor_page.wait_for_timeout(800)
    await dismiss_popups(editor_page)
    return editor_page, (editor_page is not page)


async def _rename_volume_row_in_dialog(dlg, page, radio_loc, new_name: str) -> bool:
    """悬停并点击分卷弹窗中某一行右侧的编辑图标（.display-button i:last-child），重命名该分卷。"""
    try:
        await radio_loc.hover()
        await page.wait_for_timeout(250)
    except Exception:
        pass
    edit_icon = radio_loc.locator('.display-button i').last
    if await edit_icon.count() == 0:
        return False
    await edit_icon.click(force=True)
    await page.wait_for_timeout(450)
    ta = dlg.locator('textarea.qm-highlight-textarea, input.el-input__inner').last
    await ta.wait_for(state="visible", timeout=4000)
    await ta.fill(new_name)
    await page.wait_for_timeout(250)
    ok_inline = dlg.locator('a:text-is("确定")').last
    await ok_inline.click()
    await page.wait_for_timeout(1200)
    return True


async def _delete_volume_row_in_dialog(dlg, page, radio_loc) -> bool:
    """如果某空卷有删除图标（.display-button 含 2 个 i，第一个为删除），悬停并点击删除。"""
    try:
        await radio_loc.hover()
        await page.wait_for_timeout(250)
    except Exception:
        pass
    icons = radio_loc.locator('.display-button i')
    if await icons.count() < 2:
        return False
    await icons.first.click(force=True)
    await page.wait_for_timeout(600)
    # 兼容可能出现的二次确认框
    for sel in ('a.qm-btn.important:has-text("确定")', 'a.qm-btn.important:has-text("确认")', 'button:has-text("确定")', 'a.qm-btn:has-text("删除")'):
        loc = page.locator(sel).last
        try:
            if await loc.is_visible(timeout=600):
                await loc.click()
                await page.wait_for_timeout(900)
                break
        except Exception:
            pass
    return True


async def ensure_editor_volume(page, target_vol_raw: str, strict_mode: bool = False) -> str:
    """
    在七猫编辑器里切换（必要时重命名默认首卷或新建）目标分卷。
    实测七猫规则：
      - 第 1 卷默认叫「正文」，在前一卷无已发布章节时，平台会禁用后续分卷（class="is-disabled"）。
      - 当目标为第 1 卷且当前首卷为默认名（「正文」等）时，先清理同名置灰重复空卷，再直接重命名首卷。
      - strict_mode=True（发布/定时模式）下，如果目标分卷仍被置灰禁用，立即抛出异常中止，严防章节被永久锁进错误分卷。
    """
    target_name = normalize_qimao_volume_name(target_vol_raw)
    target_ord = extract_qimao_volume_ordinal(target_vol_raw)

    cur_text = (await page.locator('.chapter-volume-content').first.inner_text()).strip()
    cur_name = re.sub(r"[\ue000-\uf8ff\r\n]+", "", re.sub(r"^卷[：:]\s*", "", cur_text)).strip()
    if cur_name == target_name or volume_names_match(cur_name, target_name):
        return cur_name

    await page.locator('.chapter-volume-content').first.click()
    dlg = page.locator('.volume-select-dialog').first
    await dlg.wait_for(state="visible", timeout=8000)
    await page.wait_for_timeout(400)

    async def scan_radios():
        radios = dlg.locator('.el-radio.volume-item')
        cnt = await radios.count()
        items = []
        for i in range(cnt):
            r = radios.nth(i)
            lbl = (await r.locator('.volume-name').inner_text()).strip()
            cls = (await r.get_attribute("class")) or ""
            dis = ("is-disabled" in cls) or ((await r.get_attribute("aria-disabled")) == "true")
            items.append((r, lbl, dis))
        return items

    items = await scan_radios()

    # 场景 A：目标是第 1 卷，且第一行是默认「正文」
    if target_ord == 1 and items and items[0][1] in DEFAULT_VOLUME_NAMES:
        # 先看是否已有同名的置灰空卷在后面（避免重命名冲突）
        for r, lbl, dis in items[1:]:
            if (lbl == target_name or volume_names_match(lbl, target_name)) and dis:
                logger.info(f"  检测到重复的置灰空卷「{lbl}」，先清理再重命名默认首卷...")
                await _delete_volume_row_in_dialog(dlg, page, r)
                items = await scan_radios()
                break
        if items and items[0][1] in DEFAULT_VOLUME_NAMES:
            if await _rename_volume_row_in_dialog(dlg, page, items[0][0], target_name):
                items = await scan_radios()
                logger.info(f"  已将默认首卷重命名为「{target_name}」")

    # 查找匹配项
    matched = None
    for r, lbl, dis in items:
        if lbl == target_name or volume_names_match(lbl, target_name):
            matched = (r, lbl, dis)
            break

    # 场景 B：未找到则新建分卷
    if matched is None:
        add_btn = dlg.locator(':text("新建分卷")').first
        await add_btn.click()
        await page.wait_for_timeout(500)
        ta = dlg.locator('textarea.qm-highlight-textarea').last
        await ta.wait_for(state="visible", timeout=5000)
        await ta.fill(target_name)
        await page.wait_for_timeout(250)
        await dlg.locator('a:text-is("确定")').last.click()
        await page.wait_for_timeout(1200)
        items = await scan_radios()
        for r, lbl, dis in items:
            if lbl == target_name or volume_names_match(lbl, target_name):
                matched = (r, lbl, dis)
                break

    if matched is None:
        try:
            await dlg.locator('a.qm-btn:has-text("取消")').first.click()
        except Exception:
            pass
        raise RuntimeError(f"未能定位或创建分卷「{target_name}」")

    radio, matched_label, is_disabled = matched
    if is_disabled:
        try:
            await dlg.locator('a.qm-btn:has-text("取消")').first.click()
            await dlg.wait_for(state="hidden", timeout=5000)
        except Exception:
            pass
        if strict_mode:
            raise RuntimeError(
                f"分卷「{matched_label}」被七猫置灰禁用（前一卷尚未有已发布章节）。"
                f"因七猫发布后不可修改分卷，已中止发布以防锁入错误分卷「{cur_name}」。"
            )
        logger.warning(
            f"  分卷「{matched_label}」被七猫置灰禁用（前一卷尚未有已发布章节，无法跨卷选择），草稿模式暂保持当前分卷「{cur_name}」"
        )
        return cur_name

    await radio.click()
    await page.wait_for_timeout(300)
    await dlg.locator('a.qm-btn.important:has-text("确认")').first.click()
    await dlg.wait_for(state="hidden", timeout=8000)
    await page.wait_for_timeout(400)
    logger.info(f"  已切换分卷 -> {matched_label}")
    return matched_label


async def fill_chapter(
    page,
    chapter_num: str | None,
    title: str,
    content: str,
    *,
    author_say: str | None = None,
) -> int:
    """填写章号、章节标题、正文（及可选作者有话说），并返回七猫编辑器实时识别字数。"""
    clean_title = sanitize_qimao_title(title)

    if chapter_num is not None and str(chapter_num).isdigit():
        num_input = await page.evaluate_handle("""() => {
            const inputs = [...document.querySelectorAll('input.el-input__inner')];
            for (const inp of inputs) {
                const p = inp.closest('div, span, section')?.parentElement;
                const txt = (p?.innerText || '');
                if (txt.includes('第') && txt.includes('章') && inp.offsetParent !== null) {
                    return inp;
                }
            }
            return null;
        }""")
        el = num_input.as_element()
        if el is not None:
            await el.click()
            await el.fill(str(chapter_num))
            await page.wait_for_timeout(150)

    title_box = page.locator('textarea.el-textarea__inner[placeholder*="请输入章节名称"]').first
    await title_box.wait_for(state="visible", timeout=10000)
    await title_box.click()
    await title_box.fill(clean_title)
    await page.wait_for_timeout(200)

    lines = [ln.strip() for ln in content.replace("\r\n", "\n").split("\n") if ln.strip()]

    editor = page.locator('div.q-contenteditable.book[contenteditable="true"]').first
    await editor.wait_for(state="visible", timeout=10000)
    await editor.click()
    eh = await editor.element_handle()
    # 实测 2026-12-24：七猫富文本编辑器按 <p class="js-range-dom">段落</p> 识别分段；
    # 直接赋 innerText 会被合并成一整段。必须逐段创建 <p class="js-range-dom"> 节点。
    p_count = await page.evaluate(
        """([el, paragraphs]) => {
            el.focus();
            el.innerHTML = '';
            const frag = document.createDocumentFragment();
            for (const text of paragraphs) {
                const p = document.createElement('p');
                p.className = 'js-range-dom';
                p.textContent = text;
                frag.appendChild(p);
            }
            el.appendChild(frag);
            el.dispatchEvent(new Event('input', { bubbles: true }));
            el.dispatchEvent(new Event('change', { bubbles: true }));
            return el.querySelectorAll('p').length;
        }""",
        [eh, lines],
    )
    await page.wait_for_timeout(800)
    if p_count != len(lines):
        raise RuntimeError(f"分段校验失败：期望 {len(lines)} 段，编辑器实际 {p_count} 段")

    if author_say:
        say_lines = [ln.strip() for ln in author_say.strip()[:QIMAO_AUTHOR_SAY_MAX].replace("\r\n", "\n").split("\n") if ln.strip()]
        say_box = page.locator('div.q-contenteditable[placeholder*="来和读者们说点什么吧"][contenteditable="true"]').first
        if await say_box.is_visible(timeout=1000):
            sh = await say_box.element_handle()
            await page.evaluate(
                """([el, paragraphs]) => {
                    el.focus();
                    el.innerHTML = '';
                    const frag = document.createDocumentFragment();
                    for (const text of paragraphs) {
                        const p = document.createElement('p');
                        p.textContent = text;
                        frag.appendChild(p);
                    }
                    el.appendChild(frag);
                    el.dispatchEvent(new Event('input', { bubbles: true }));
                }""",
                [sh, say_lines],
            )
            await page.wait_for_timeout(300)

    wc = 0
    try:
        wc_text = await page.locator('.words-num').first.inner_text()
        m = re.search(r"(\d+)", wc_text)
        if m:
            wc = int(m.group(1))
    except Exception:
        pass
    if wc == 0:
        raise RuntimeError("正文填入后编辑器字数仍为 0，可能未触发输入事件")
    return wc


async def save_draft_in_editor(page, *, timeout_s: float = 15.0) -> None:
    """点击「更新草稿」并等待后端成功响应或“已保存到云端”确认。"""
    verdict = {"done": False, "ok": False, "msg": ""}

    async def on_resp(resp):
        if "/book-chapter/upload-chapter" in resp.url and resp.request.method == "POST":
            try:
                body = await resp.json()
                code = body.get("code")
                if resp.status == 200 and (code in (None, 0, 200) or body.get("data")):
                    verdict["ok"] = True
                else:
                    verdict["msg"] = str(body.get("msg") or body)[:200]
            except Exception as e:
                verdict["msg"] = str(e)
            verdict["done"] = True

    handler = lambda r: asyncio.create_task(on_resp(r))
    page.on("response", handler)
    try:
        btn = page.locator('a.qm-btn:has-text("更新草稿")').first
        await btn.click()
        start_t = time.monotonic()
        deadline = start_t + timeout_s
        while time.monotonic() < deadline:
            if verdict["done"]:
                if verdict["ok"]:
                    return
                raise RuntimeError(f"存草稿失败: {verdict['msg']}")
            toasts = await visible_toasts(page)
            for t in toasts:
                if any(k in t for k in ("上限", "频繁", "超限")):
                    raise PlatformLimitReached(t)
                if any(k in t for k in ("失败", "错误", "违规")):
                    raise RuntimeError(f"存草稿被拦截: {t}")
                if "成功" in t or "已保存" in t:
                    return
            if time.monotonic() - start_t >= 3.0:
                try:
                    status_txt = (await page.locator('.save-status').first.inner_text()).strip()
                    if "已保存到云端" in status_txt:
                        return
                except Exception:
                    pass
            await page.wait_for_timeout(250)
        raise RuntimeError("等待存草稿接口响应超时")
    finally:
        page.remove_listener("response", handler)


async def _select_el_dropdown_option(page, trigger_input, target_value: str, label: str) -> None:
    await trigger_input.click()
    await page.wait_for_timeout(350)
    opt = page.locator(f'.el-select-dropdown:visible .el-select-dropdown__item:text-is("{target_value}")').last
    if await opt.count() == 0:
        alt = str(int(target_value)) if target_value.isdigit() else target_value
        opt = page.locator(f'.el-select-dropdown:visible .el-select-dropdown__item:text-is("{alt}")').last
    await opt.wait_for(state="visible", timeout=5000)
    await opt.click()
    await page.wait_for_timeout(250)
    val = (await trigger_input.input_value()).strip()
    if val != target_value and (not val.isdigit() or int(val) != int(target_value)):
        raise RuntimeError(f"设置{label}失败: 期望 {target_value}，实际读回 {val}")


async def _await_publish_outcome(page, submit_btn, dlg=None, *, timeout_s: float = 20.0) -> None:
    """点击发布/定时发布确认按钮后，严格等待后端成功响应、成功 toast 或页面跳转。"""
    verdict = {"done": False, "ok": False, "msg": ""}
    start_url = page.url

    async def on_resp(resp):
        u = resp.url
        if resp.request.method == "POST" and "/api/pc/" in u and any(
            k in u for k in ("publish", "release", "timing", "upload-chapter", "chapter")
        ):
            try:
                body = await resp.json()
                code = body.get("code")
                msg = str(body.get("msg") or "")
                if resp.status == 200 and ((code is None and "data" in body) or code in (0, 200)):
                    verdict["ok"] = True
                    verdict["done"] = True
                elif code not in (None, 0, 200):
                    verdict["ok"] = False
                    verdict["msg"] = msg or str(body)[:200]
                    verdict["done"] = True
            except Exception:
                pass

    handler = lambda r: asyncio.create_task(on_resp(r))
    page.on("response", handler)
    try:
        await submit_btn.click()
        ack_clicked = False
        reclicked_after_ack = False
        ack_time = 0.0
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if verdict["done"]:
                if verdict["ok"]:
                    await page.wait_for_timeout(800)
                    return
                if any(k in verdict["msg"] for k in ("上限", "频繁", "超限", "今日")):
                    raise PlatformLimitReached(verdict["msg"])
                raise RuntimeError(f"平台拒绝发布: {verdict['msg']}")
            if "/front/book-manage/" in page.url and page.url != start_url:
                return
            toasts = await visible_toasts(page)
            for t in toasts:
                if any(k in t for k in ("成功", "已发布", "定时成功")):
                    await page.wait_for_timeout(800)
                    return
                if any(k in t for k in ("上限", "频繁", "超限", "超出")):
                    raise PlatformLimitReached(t)
                if any(k in t for k in ("失败", "最少", "最多", "不能", "违规", "敏感", "重复", "错误")):
                    raise RuntimeError(f"发布提示错误: {t}")
            if not ack_clicked:
                ack_btn = page.locator(
                    'a:has-text("我已阅读并知晓"), button:has-text("我已阅读并知晓"), .qm-btn:has-text("我已阅读并知晓")'
                ).first
                if await ack_btn.count() > 0 and await ack_btn.is_visible():
                    logger.info("  检测到七猫重要提醒弹窗，自动点击「我已阅读并知晓」")
                    await ack_btn.click()
                    ack_clicked = True
                    ack_time = time.monotonic()
                    deadline = max(deadline, ack_time + timeout_s)
                    await page.wait_for_timeout(600)
                    continue
            elif not reclicked_after_ack and (time.monotonic() - ack_time) > 2.0:
                if await submit_btn.count() > 0 and await submit_btn.is_visible():
                    logger.info("  重要提醒已关闭，再次点击确认发布")
                    await submit_btn.click()
                    reclicked_after_ack = True
                    await page.wait_for_timeout(500)
                    continue
            await page.wait_for_timeout(250)
        raise RuntimeError("等待发布结果超时（未收到成功接口响应且未跳转）")
    finally:
        page.remove_listener("response", handler)


async def fill_and_submit_schedule_dialog(page, dlg, date_str: str, time_str: str) -> None:
    """在已打开的七猫 .timing-upload-dialog 中填写日期/时/分并提交（编辑器与草稿箱共用）。"""
    hh, mm = time_str.split(":")
    hh = f"{int(hh):02d}"
    mm = f"{int(mm):02d}"

    date_inp = dlg.locator('input[placeholder="选择日期"]').first
    await date_inp.click()
    await date_inp.fill(date_str)
    await date_inp.press("Enter")
    await page.wait_for_timeout(300)
    read_date = (await date_inp.input_value()).strip()
    if read_date != date_str:
        raise RuntimeError(f"定时日期校验失败: 期望 {date_str}，实际 {read_date}")

    hour_inp = dlg.locator('input[placeholder="小时"]').first
    min_inp = dlg.locator('input[placeholder="分钟"]').first
    await _select_el_dropdown_option(page, hour_inp, hh, "小时")
    await _select_el_dropdown_option(page, min_inp, mm, "分钟")

    submit_btn = dlg.locator('a.qm-btn.important').last
    await _await_publish_outcome(page, submit_btn, dlg)


async def publish_in_editor(
    page,
    *,
    mode: str,
    date_str: str | None = None,
    time_str: str | None = None,
    use_ai: bool = False,
) -> None:
    if mode == "draft":
        await save_draft_in_editor(page)
        return

    if mode == "schedule":
        if not date_str or not time_str:
            raise ValueError("定时发布模式必须提供 date_str 与 time_str")
        await page.locator('a.qm-btn:has-text("定时发布")').first.click()
        dlg = page.locator('.timing-upload-dialog').first
        await dlg.wait_for(state="visible", timeout=8000)
        await page.wait_for_timeout(400)
        await fill_and_submit_schedule_dialog(page, dlg, date_str, time_str)
        return

    if mode == "publish":
        await page.locator('a.qm-btn:has-text("立即发布")').first.click()
        dlg = page.locator('.timing-upload-dialog').first
        await dlg.wait_for(state="visible", timeout=8000)
        await page.wait_for_timeout(400)
        submit_btn = dlg.locator('a.qm-btn.important:has-text("确认发布")').first
        await _await_publish_outcome(page, submit_btn, dlg)
        return

    raise ValueError(f"不支持的模式: {mode}")


# ---------------------------------------------------------------------------
# 批量上传主流程（含自动续排、防倒序闸、防跳章熔断、发后平台对账）
# ---------------------------------------------------------------------------
async def run_upload_batch(
    directory: Path,
    *,
    book_id: str,
    mode: str,
    chapters_spec: str | None = None,
    schedule_date: str | None = None,
    auto_continue: bool = False,
    per_day: int = 4,
    pub_time: str = "08:00,12:00,18:00,21:00",
    auto_volume: bool = True,
    auto_unique: bool = True,
    skip_existing: bool = True,
    use_ai: bool = False,
    author_say: str | None = None,
    headless: bool = False,
    delay: float = 4.0,
    delay_jitter: float = 2.0,
    max_retries: int = 2,
    dry_run: bool = False,
    stop_flag: dict | None = None,
) -> dict:
    files = get_md_files(directory)
    if not files:
        raise RuntimeError(f"目录中没有找到 .md/.txt 章节文件: {directory}")

    files, parsed = parse_md_files(files)
    if not files:
        raise RuntimeError(f"未能成功解析任何章节文件: {directory}")

    target_vols = build_target_volumes_for_files(files, directory) if auto_volume else [None] * len(files)

    tasks = []
    for idx, ((ch_num, title, content), fp, vol) in enumerate(zip(parsed, files, target_vols)):
        num_int = int(ch_num) if (ch_num and str(ch_num).isdigit()) else (idx + 1)
        tasks.append({
            "num": num_int,
            "ch_num_str": str(ch_num) if ch_num else str(num_int),
            "title": sanitize_qimao_title(title),
            "content": content,
            "path": fp,
            "volume": vol,
            "words": len(re.sub(r"\s+", "", content)),
        })

    if auto_unique:
        deduped = deduplicate_titles([(t["ch_num_str"], t["title"], t["content"]) for t in tasks])
        for t, (_, new_t, _) in zip(tasks, deduped):
            t["title"] = sanitize_qimao_title(new_t)

    if chapters_spec:
        tasks, _ = filter_by_chapter_spec(tasks, chapters_spec, key=lambda x: x["num"])
        if not tasks:
            raise RuntimeError(f"按条件 '{chapters_spec}' 筛选后没有匹配的章节。")

    # 七猫字数规则校验
    short_hard = [t for t in tasks if t["words"] < QIMAO_WORDS_MIN]
    short_rec = [t for t in tasks if QIMAO_WORDS_MIN <= t["words"] < QIMAO_WORDS_RECOMMEND]
    long_hard = [t for t in tasks if t["words"] > QIMAO_WORDS_MAX]
    if short_hard and mode in ("publish", "schedule"):
        nums = compress_chapter_nums([t["num"] for t in short_hard])
        raise RuntimeError(f"以下章节正文字数不足七猫最低要求({QIMAO_WORDS_MIN}字)，无法发布: 第 {nums} 章")
    if long_hard:
        nums = compress_chapter_nums([t["num"] for t in long_hard])
        raise RuntimeError(f"以下章节正文字数超过七猫上限({QIMAO_WORDS_MAX}字): 第 {nums} 章")
    if short_rec:
        nums = compress_chapter_nums([t["num"] for t in short_rec])
        logger.warning(f"提示：第 {nums} 章不足七猫推荐字数({QIMAO_WORDS_RECOMMEND}字)，可正常上传但不满足单章2000字建议。")

    if dry_run:
        eff_date = schedule_date or (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
        sched_slots = compute_schedule(len(tasks), eff_date, pub_time, per_day) if mode == "schedule" else []
        logger.info(f"准备上传 {len(tasks)} 章 | 作品 ID={book_id} | 模式={mode} | 自动分卷={auto_volume}")
        for i, t in enumerate(tasks[:20]):
            slot_info = f" -> {sched_slots[i][0]} {sched_slots[i][1]}" if sched_slots else ""
            vol_info = f" [{normalize_qimao_volume_name(t['volume'])}]" if t["volume"] else ""
            logger.info(f"  [预演] 第{t['ch_num_str']}章 {t['title']} ({t['words']}字){vol_info}{slot_info}")
        if len(tasks) > 20:
            logger.info(f"  ... 共 {len(tasks)} 章（仅展示前 20 章）")
        return {"success": 0, "failed": 0, "skipped": 0, "dry_run": len(tasks)}

    if not AUTH_FILE.exists():
        raise RuntimeError("未找到七猫登录态文件 .qimao_auth_state.json，请先运行 import-cookie 或 login。")

    success_nums: list[int] = []
    skipped_nums: list[int] = []
    fail_list: list[tuple[int, str, str]] = []

    async with async_playwright() as p:
        browser, context = await create_context(p, headless=headless)
        try:
            page = await context.new_page()
            if not await check_logged_in(page):
                raise RuntimeError("七猫登录态已失效，请重新导入 Cookie 或登录。")

            # 拉取平台现有状态（用于跳过重复章 + 定时排期防倒序/自动续排）
            pub_rows = await fetch_published_chapters(page, book_id) if (mode != "draft" or skip_existing) else []
            queue_info = analyze_platform_queue(pub_rows) if pub_rows else {"next_start_date": (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d"), "scheduled_count": 0, "tail_dt": None}

            eff_schedule_date = schedule_date
            if mode == "schedule":
                if auto_continue and not eff_schedule_date:
                    eff_schedule_date = queue_info["next_start_date"]
                    logger.info(f"自动续排：起始日期设为 {eff_schedule_date}")
                if not eff_schedule_date:
                    raise ValueError("定时发布模式请指定 --schedule YYYY-MM-DD 或启用 --auto-continue")
                guard_schedule_start_date(eff_schedule_date, queue_info)

            existing_nums: set[int] = set()
            if skip_existing:
                rows = await fetch_draft_chapters(page, book_id) if mode == "draft" else pub_rows
                existing_nums = {
                    r["chapter_num"]
                    for r in rows
                    if r["chapter_num"] is not None
                    and str(r.get("words", "0")).strip() not in ("", "0")
                    and "无名称章节" not in (r.get("title") or "")
                }
                if existing_nums:
                    logger.info(f"平台已有 {len(existing_nums)} 章，将自动跳过重复章号。")

            active_tasks = []
            for t in tasks:
                if skip_existing and t["num"] in existing_nums:
                    skipped_nums.append(t["num"])
                else:
                    active_tasks.append(t)

            if not active_tasks:
                logger.info("所有目标章节均已存在于平台，无需上传。")
                return {"success": 0, "failed": 0, "skipped": len(skipped_nums)}

            sched_slots = (
                compute_schedule(len(active_tasks), eff_schedule_date, pub_time, per_day)
                if mode == "schedule"
                else []
            )

            consecutive_draft_fails = 0
            for idx, t in enumerate(active_tasks):
                if stop_flag and stop_flag.get("stop"):
                    logger.warning("收到停止信号，中止剩余章节。")
                    for rem in active_tasks[idx:]:
                        fail_list.append((rem["num"], rem["title"], "用户手动停止"))
                    break

                slot_d, slot_t = sched_slots[idx] if sched_slots else (None, None)
                slot_desc = f" ({slot_d} {slot_t})" if slot_d else ""
                logger.info(
                    f"[{idx + 1}/{len(active_tasks)}] 第{t['ch_num_str']}章 {t['title']} ({t['words']}字){slot_desc}"
                )

                ok = False
                hit_limit = False
                last_err = ""
                for attempt in range(max_retries + 1):
                    editor_page = None
                    opened_new = False
                    try:
                        editor_page, opened_new = await open_new_chapter_editor(page, context, book_id)
                        if auto_volume and t["volume"]:
                            await ensure_editor_volume(editor_page, t["volume"], strict_mode=(mode != "draft"))
                        wc = await fill_chapter(
                            editor_page, t["ch_num_str"], t["title"], t["content"], author_say=author_say
                        )
                        logger.info(f"  正文已填入，平台识别 {wc} 字")
                        await publish_in_editor(
                            editor_page,
                            mode=mode,
                            date_str=slot_d,
                            time_str=slot_t,
                            use_ai=use_ai,
                        )
                        ok = True
                        break
                    except PlatformLimitReached as le:
                        last_err = str(le)
                        hit_limit = True
                        logger.error(f"  ⚠ 触发平台上限/频控: {last_err}")
                        if editor_page:
                            await save_error_screenshot(editor_page, f"limit_ch{t['num']}")
                        break
                    except Exception as e:
                        last_err = str(e)
                        logger.warning(f"  第 {attempt + 1} 次尝试失败: {last_err}")
                        if attempt == max_retries and editor_page:
                            await save_error_screenshot(editor_page, f"ch{t['num']}")
                        if attempt < max_retries:
                            await asyncio.sleep(2 + attempt * 2)
                    finally:
                        if opened_new and editor_page is not None:
                            try:
                                await editor_page.close()
                            except Exception:
                                pass

                if ok:
                    success_nums.append(t["num"])
                    consecutive_draft_fails = 0
                    logger.info(f"  ✓ 第{t['ch_num_str']}章上传成功")
                else:
                    fail_list.append((t["num"], t["title"], last_err))
                    logger.error(f"  ✗ 第{t['ch_num_str']}章上传失败: {last_err}")
                    if hit_limit or mode in ("publish", "schedule"):
                        reason = "触发平台上限，安全中止" if hit_limit else "前章失败，安全中止（防错位）"
                        logger.error(f"⚠ {reason}，已立即中止本批剩余章节！")
                        for rem in active_tasks[idx + 1:]:
                            fail_list.append((rem["num"], rem["title"], reason))
                        break
                    else:
                        consecutive_draft_fails += 1
                        if consecutive_draft_fails >= 3:
                            logger.error("⚠ 草稿箱连续 3 章失败，触发熔断中止。")
                            for rem in active_tasks[idx + 1:]:
                                fail_list.append((rem["num"], rem["title"], "连续失败熔断"))
                            break

                if idx + 1 < len(active_tasks):
                    wait_s = max(1.0, delay + random.uniform(0, max(0.0, delay_jitter)))
                    await asyncio.sleep(wait_s)

            # 发后平台对账
            if success_nums:
                logger.info("正在拉取七猫平台真实列表进行发后对账...")
                after_rows = (
                    await fetch_draft_chapters(page, book_id)
                    if mode == "draft"
                    else await fetch_published_chapters(page, book_id)
                )
                after_nums = {r["chapter_num"] for r in after_rows if r["chapter_num"] is not None}
                missing = [n for n in success_nums if n not in after_nums]
                if missing:
                    logger.warning(
                        f"⚠ 对账发现 {len(missing)} 章日志记成功但平台上未查到: 第 {compress_chapter_nums(missing)} 章"
                    )
                else:
                    logger.info(f"✓ 平台对账全部通过：本批 {len(success_nums)} 章已确认落地！")

            await context.storage_state(path=str(AUTH_FILE))
        finally:
            await browser.close()

    if fail_list:
        failed_nums = [x[0] for x in fail_list]
        logger.warning(f"失败/未处理章号（可直接粘贴到 --chapters 补传）: {compress_chapter_nums(failed_nums)}")

    logger.info(
        f"任务结束！成功: {len(success_nums)} | 跳过: {len(skipped_nums)} | 失败/未处理: {len(fail_list)}"
    )
    return {
        "success": len(success_nums),
        "skipped": len(skipped_nums),
        "failed": len(fail_list),
        "fail_list": fail_list,
    }


# ---------------------------------------------------------------------------
# 草稿箱正序批量转发布 / 定时发布 (publish-drafts)
# ---------------------------------------------------------------------------
async def run_publish_drafts(
    *,
    book_id: str,
    mode: str,  # "publish" or "schedule"
    chapters_spec: str | None = None,
    schedule_date: str | None = None,
    auto_continue: bool = True,
    per_day: int = 4,
    pub_time: str = "08:00,12:00,18:00,21:00",
    headless: bool = False,
    delay: float = 4.0,
    delay_jitter: float = 2.0,
    dry_run: bool = False,
    stop_flag: dict | None = None,
) -> dict:
    """将七猫草稿箱中已存好的章节按章号严格正序批量转为定时发布或立即发布。"""
    if mode not in ("publish", "schedule"):
        raise ValueError("publish-drafts 仅支持 publish 或 schedule 模式")
    if not AUTH_FILE.exists():
        raise RuntimeError("未找到登录态文件 .qimao_auth_state.json")

    success_nums: list[int] = []
    fail_list: list[tuple[int, str, str]] = []

    async with async_playwright() as p:
        browser, context = await create_context(p, headless=headless)
        try:
            page = await context.new_page()
            if not await check_logged_in(page):
                raise RuntimeError("七猫登录态已失效，请重新导入 Cookie 或登录。")

            pub_rows = await fetch_published_chapters(page, book_id)
            queue_info = analyze_platform_queue(pub_rows)
            drafts = await fetch_draft_chapters(page, book_id)

            valid_drafts = [
                d for d in drafts
                if d["chapter_num"] is not None
                and str(d.get("words", "0")).strip() not in ("", "0")
                and "无名称章节" not in (d.get("title") or "")
            ]
            # 严格按章号升序（防止草稿箱默认倒序展示导致反着发！）
            valid_drafts.sort(key=lambda x: x["chapter_num"])

            if chapters_spec:
                valid_drafts, _ = filter_by_chapter_spec(valid_drafts, chapters_spec, key=lambda x: x["chapter_num"])

            if not valid_drafts:
                logger.info("草稿箱中没有匹配条件的有效章节。")
                return {"success": 0, "failed": 0}

            eff_date = schedule_date
            if mode == "schedule":
                if auto_continue and not eff_date:
                    eff_date = queue_info["next_start_date"]
                    logger.info(f"自动续排：起始日期设为 {eff_date}")
                if not eff_date:
                    raise ValueError("定时发布模式请指定 --schedule YYYY-MM-DD 或启用 --auto-continue")
                guard_schedule_start_date(eff_date, queue_info)
                sched_slots = compute_schedule(len(valid_drafts), eff_date, pub_time, per_day)
            else:
                sched_slots = []

            if dry_run:
                logger.info(f"[草稿转发布预演] 共 {len(valid_drafts)} 章，严格正序处理：")
                for i, d in enumerate(valid_drafts):
                    slot = f" -> {sched_slots[i][0]} {sched_slots[i][1]}" if sched_slots else ""
                    logger.info(f"  [预演] {d['title']} ({d['words']}字){slot}")
                return {"success": 0, "failed": 0, "dry_run": len(valid_drafts)}

            for idx, d in enumerate(valid_drafts):
                if stop_flag and stop_flag.get("stop"):
                    logger.warning("收到停止信号，中止剩余草稿。")
                    break

                slot_d, slot_t = sched_slots[idx] if sched_slots else (None, None)
                slot_desc = f" -> {slot_d} {slot_t}" if slot_d else ""
                logger.info(f"[{idx + 1}/{len(valid_drafts)}] 发布草稿 {d['title']} ({d['words']}字){slot_desc}")

                try:
                    await page.goto(DRAFT_URL_TPL.format(book_id=book_id), wait_until="domcontentloaded", timeout=30000)
                    await page.wait_for_timeout(1800)
                    await dismiss_popups(page)

                    # 在草稿箱翻页找到该标题所在行
                    target_row = None
                    for _ in range(100):
                        row_loc = page.locator(f'.el-table__body-wrapper tbody tr:has-text("{d["title"]}")').first
                        if await row_loc.is_visible(timeout=500):
                            target_row = row_loc
                            break
                        next_btn = page.locator('.el-pagination button.btn-next').first
                        if not await next_btn.is_visible(timeout=300):
                            break
                        if (await next_btn.get_attribute("disabled")) is not None or "disabled" in ((await next_btn.get_attribute("class")) or ""):
                            break
                        await next_btn.click()
                        await page.wait_for_timeout(800)

                    if target_row is None:
                        raise RuntimeError(f"草稿箱中未找到行: {d['title']}")

                    if mode == "schedule":
                        await target_row.locator('a:has-text("定时发布")').first.click()
                        dlg = page.locator('.timing-upload-dialog').first
                        await dlg.wait_for(state="visible", timeout=8000)
                        await page.wait_for_timeout(350)
                        await fill_and_submit_schedule_dialog(page, dlg, slot_d, slot_t)
                    else:
                        await target_row.locator('a:has-text("立即发布")').first.click()
                        dlg = page.locator('.timing-upload-dialog').first
                        await dlg.wait_for(state="visible", timeout=8000)
                        await page.wait_for_timeout(350)
                        submit_btn = dlg.locator('a.qm-btn.important:has-text("确认发布")').first
                        await _await_publish_outcome(page, submit_btn, dlg)

                    success_nums.append(d["chapter_num"])
                    logger.info(f"  ✓ 草稿 {d['title']} 发布成功")
                except Exception as e:
                    fail_list.append((d["chapter_num"], d["title"], str(e)))
                    logger.error(f"  ✗ 草稿 {d['title']} 发布失败: {e}")
                    await save_error_screenshot(page, f"draftpub_ch{d['chapter_num']}")
                    logger.error("⚠ 为防止章节顺序永久错位，已立即中止剩余草稿发布！")
                    for rem in valid_drafts[idx + 1:]:
                        fail_list.append((rem["chapter_num"], rem["title"], "前章失败，安全中止"))
                    break

                if idx + 1 < len(valid_drafts):
                    await asyncio.sleep(max(1.0, delay + random.uniform(0, max(0.0, delay_jitter))))

            if success_nums:
                after_pub = await fetch_published_chapters(page, book_id)
                after_nums = {r["chapter_num"] for r in after_pub if r["chapter_num"] is not None}
                missing = [n for n in success_nums if n not in after_nums]
                if missing:
                    logger.warning(f"⚠ 对账发现 {len(missing)} 章未出现在章节管理页: 第 {compress_chapter_nums(missing)} 章")
                else:
                    logger.info(f"✓ 平台对账全部通过：{len(success_nums)} 章已确认进入章节管理列表！")
        finally:
            await browser.close()

    logger.info(f"草稿转发布结束！成功: {len(success_nums)} | 失败/未处理: {len(fail_list)}")
    return {"success": len(success_nums), "failed": len(fail_list), "fail_list": fail_list}


# ---------------------------------------------------------------------------
# 作品体检 (audit) & 其他只读命令
# ---------------------------------------------------------------------------
async def cmd_audit(book_id: str, headless: bool = True) -> dict:
    async with async_playwright() as p:
        browser, context = await create_context(p, headless=headless)
        try:
            page = await context.new_page()
            if not await check_logged_in(page):
                raise RuntimeError("登录态已失效，请先 import-cookie 或 login。")
            vols = await fetch_volumes(page, book_id)
            pub = await fetch_published_chapters(page, book_id)
            drafts = await fetch_draft_chapters(page, book_id)
            info = analyze_platform_queue(pub)

            lines = [
                f"=== 七猫作品体检报告 (book_id={book_id}) ===",
                f"分卷数：{len(vols)} -> {[v.get('volume_title') for v in vols]}",
                f"章节管理总计：{info['total']} 章（最大章号：第 {info['max_chapter_num']} 章，定时待发：{info['scheduled_count']} 章）",
                f"草稿箱：{len(drafts)} 章",
                f"当前队列排到：{info['tail_dt'].strftime('%Y-%m-%d %H:%M') if info['tail_dt'] else '无排期'} | 建议下次续排起始日：{info['next_start_date']}",
            ]
            if info["gaps"]:
                lines.append(f"⚠ 检测到章号缺口 ({len(info['gaps'])} 章)：第 {compress_chapter_nums(info['gaps'])} 章")
            if info["review_rejected"]:
                bad = [r["title"] for r in info["review_rejected"][:5]]
                lines.append(f"⚠ 审核未通过 ({len(info['review_rejected'])} 章)：{bad}")
            if info["review_pending"]:
                lines.append(f"ℹ 审核中：{len(info['review_pending'])} 章")
            if info["order_inversions"]:
                lines.append(f"⚠ 定时排期倒序 ({len(info['order_inversions'])} 处)：{info['order_inversions'][:3]}")
            if not info["gaps"] and not info["review_rejected"] and not info["order_inversions"]:
                lines.append("✓ 体检正常：未发现章号缺口、审核驳回或排期倒序。")

            report = "\n".join(lines)
            print(report)
            logger.info("\n" + report)
            return info
        finally:
            await browser.close()


async def cmd_login() -> None:
    logger.info("正在启动浏览器前往七猫作家专区登录页，请在浏览器中完成登录...")
    async with async_playwright() as p:
        browser, context = await create_context(p, headless=False, use_chrome_channel=True)
        try:
            page = await context.new_page()
            await page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=30000)
            logger.info("等待登录成功（跳转到 /front/index）... 最多等待 5 分钟")
            for _ in range(300):
                await asyncio.sleep(1)
                if "/front/index" in page.url and "register-login" not in page.url:
                    await page.wait_for_timeout(1500)
                    await context.storage_state(path=str(AUTH_FILE))
                    logger.info(f"✓ 登录成功！会话已保存至 {AUTH_FILE}")
                    return
            raise RuntimeError("登录超时，请重试。")
        finally:
            await browser.close()


async def cmd_books(headless: bool = True) -> None:
    async with async_playwright() as p:
        browser, context = await create_context(p, headless=headless)
        try:
            page = await context.new_page()
            books = await fetch_books(page)
            if not books:
                print("未查到作品（或账号下暂无小说）。")
                return
            print(f"共找到 {len(books)} 本作品：")
            for b in books:
                print(f"  ID: {b['book_id']}  |  《{b['title']}》  |  {b['status']}")
        finally:
            await browser.close()


async def cmd_chapters(book_id: str, headless: bool = True) -> None:
    async with async_playwright() as p:
        browser, context = await create_context(p, headless=headless)
        try:
            page = await context.new_page()
            pub = await fetch_published_chapters(page, book_id)
            drafts = await fetch_draft_chapters(page, book_id)
            print(f"作品 ID={book_id}：已发布/定时章节 {len(pub)} 章，草稿箱 {len(drafts)} 章")
            for label, rows in (("已发布/定时", pub), ("草稿箱", drafts)):
                if rows:
                    print(f"\n[{label}] (最多显示前 15 条 / 末 5 条):")
                    show = rows if len(rows) <= 20 else rows[:15] + [{"seq": "...", "title": "...", "words": ""}] + rows[-5:]
                    for r in show:
                        extra = f" | {r.get('publish_time', '')} {r.get('status', '')}".strip() if not label.startswith("草稿") else ""
                        print(f"  {r['seq']}. {r['title']} ({r['words']}字) {extra}".rstrip())
        finally:
            await browser.close()


async def cmd_clean_drafts(book_id: str, run: bool = False, headless: bool = True) -> None:
    async with async_playwright() as p:
        browser, context = await create_context(p, headless=headless)
        try:
            page = await context.new_page()
            drafts = await fetch_draft_chapters(page, book_id)
            print(f"草稿箱当前共有 {len(drafts)} 条草稿。")
            if not run:
                print("当前为只读预览，如需真正清空请加 --run 参数。")
                return
            deleted = 0
            while True:
                await page.goto(DRAFT_URL_TPL.format(book_id=book_id), wait_until="domcontentloaded", timeout=30000)
                await page.wait_for_timeout(1500)
                await dismiss_popups(page)
                del_btn = page.locator('.el-table__body-wrapper tbody tr a:has-text("删除")').first
                if not await del_btn.is_visible(timeout=1500):
                    break
                await del_btn.click()
                await page.wait_for_timeout(3600)
                perm = page.locator('a.qm-btn:has-text("永久删除")').last
                await perm.click()
                await page.wait_for_timeout(1200)
                deleted += 1
                logger.info(f"已删除 {deleted} 条草稿...")
            print(f"清空完成，共删除 {deleted} 条草稿。")
        finally:
            await browser.close()


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="七猫小说作家专区批量上传工具 (v2)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_imp = sub.add_parser("import-cookie", help="从本地 Cookie 文件导入七猫登录态")
    p_imp.add_argument("cookie_file", help="Cookie 文件路径 (支持 Netscape cookies.txt / JSON / Header)")

    sub.add_parser("login", help="打开浏览器登录七猫作家专区并保存会话")

    p_books = sub.add_parser("books", help="列出七猫作家后台的作品列表")
    p_books.add_argument("--show", action="store_true", help="显示浏览器窗口")

    p_ch = sub.add_parser("chapters", help="查看作品的已发布章节与草稿箱")
    p_ch.add_argument("--book-id", required=True, help="作品 ID")
    p_ch.add_argument("--show", action="store_true", help="显示浏览器窗口")

    p_au = sub.add_parser("audit", help="作品只读体检（分卷/缺口/审核驳回/定时排期队列）")
    p_au.add_argument("--book-id", required=True, help="作品 ID")
    p_au.add_argument("--show", action="store_true", help="显示浏览器窗口")

    p_up = sub.add_parser("upload", help="从本地章节目录批量上传到七猫作家后台")
    p_up.add_argument("directory", help="本地章节文件夹路径")
    p_up.add_argument("--book-id", required=True, help="作品 ID")
    g_mode = p_up.add_mutually_exclusive_group()
    g_mode.add_argument("--draft", action="store_true", help="存草稿箱（默认）")
    g_mode.add_argument("--publish", action="store_true", help="立即发布")
    g_mode.add_argument("--schedule", metavar="YYYY-MM-DD", help="定时发布起始日期")
    p_up.add_argument("--auto-continue", action="store_true", help="定时发布自动从平台队尾次日续排")
    p_up.add_argument("--per-day", type=int, default=4, help="定时发布每天章数 (1-20)")
    p_up.add_argument("--time", default="08:00,12:00,18:00,21:00", help="定时发布时间点，逗号分隔")
    p_up.add_argument("--chapters", default=None, help="章节筛选范围，例如 1-5 或 1,3,5-10")
    p_up.add_argument("--author-say", default=None, help="可选：每章附带的作者有话说")
    p_up.add_argument("--auto-volume", action="store_true", default=True, help="按子文件夹自动重命名首卷/新建并切换分卷")
    p_up.add_argument("--no-auto-volume", dest="auto_volume", action="store_false", help="不自动切换分卷")
    p_up.add_argument("--no-skip-existing", dest="skip_existing", action="store_false", default=True, help="不跳过平台已有章号")
    p_up.add_argument("--headless", action="store_true", help="无头静默运行")
    p_up.add_argument("--delay", type=float, default=4.0, help="每章间隔秒数")
    p_up.add_argument("--dry-run", action="store_true", help="仅预演上传计划，不实际提交")

    p_pd = sub.add_parser("publish-drafts", help="将草稿箱中的章节按严格正序批量定时发布或立即发布")
    p_pd.add_argument("--book-id", required=True, help="作品 ID")
    g_pm = p_pd.add_mutually_exclusive_group()
    g_pm.add_argument("--publish", action="store_true", help="立即发布草稿")
    g_pm.add_argument("--schedule", metavar="YYYY-MM-DD", help="定时发布起始日期")
    p_pd.add_argument("--auto-continue", action="store_true", help="定时发布自动从平台队尾次日续排")
    p_pd.add_argument("--per-day", type=int, default=4, help="每天章数")
    p_pd.add_argument("--time", default="08:00,12:00,18:00,21:00", help="发布时间点")
    p_pd.add_argument("--chapters", default=None, help="筛选要发布的草稿章号范围")
    p_pd.add_argument("--headless", action="store_true", help="无头静默运行")
    p_pd.add_argument("--delay", type=float, default=4.0, help="每章间隔秒数")
    p_pd.add_argument("--dry-run", action="store_true", help="仅预演不实际发布")

    p_cd = sub.add_parser("clean-drafts", help="查看或清空草稿箱")
    p_cd.add_argument("--book-id", required=True, help="作品 ID")
    p_cd.add_argument("--run", action="store_true", help="确认执行删除（不加则仅预览）")
    return ap


def main() -> None:
    setup_logging()
    args = build_parser().parse_args()
    if args.cmd == "import-cookie":
        n = import_cookie_to_auth_file(Path(args.cookie_file))
        print(f"✓ 已成功导入 {n} 个 Cookie 到 {AUTH_FILE}")
        return
    if args.cmd == "login":
        asyncio.run(cmd_login())
        return
    if args.cmd == "books":
        asyncio.run(cmd_books(headless=not args.show))
        return
    if args.cmd == "chapters":
        asyncio.run(cmd_chapters(args.book_id, headless=not args.show))
        return
    if args.cmd == "audit":
        asyncio.run(cmd_audit(args.book_id, headless=not args.show))
        return
    if args.cmd == "clean-drafts":
        asyncio.run(cmd_clean_drafts(args.book_id, run=args.run))
        return
    if args.cmd == "upload":
        if args.publish:
            mode = "publish"
        elif args.schedule or args.auto_continue:
            mode = "schedule"
        else:
            mode = "draft"
        asyncio.run(
            run_upload_batch(
                Path(args.directory),
                book_id=args.book_id,
                mode=mode,
                chapters_spec=args.chapters,
                schedule_date=args.schedule,
                auto_continue=args.auto_continue,
                per_day=args.per_day,
                pub_time=args.time,
                auto_volume=args.auto_volume,
                skip_existing=args.skip_existing,
                author_say=args.author_say,
                headless=args.headless,
                delay=args.delay,
                dry_run=args.dry_run,
            )
        )
        return
    if args.cmd == "publish-drafts":
        mode = "publish" if args.publish else "schedule"
        asyncio.run(
            run_publish_drafts(
                book_id=args.book_id,
                mode=mode,
                chapters_spec=args.chapters,
                schedule_date=args.schedule,
                auto_continue=args.auto_continue or (mode == "schedule" and not args.schedule),
                per_day=args.per_day,
                pub_time=args.time,
                headless=args.headless,
                delay=args.delay,
                dry_run=args.dry_run,
            )
        )


if __name__ == "__main__":
    main()
