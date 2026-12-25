#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
qimao_utils.py — 纯算法工具模块（文件解析、章节筛选、自然排序、排期计算、分卷名规范化）

说明：
本模块整合了改编自 rockbenben/fanqie-publisher（MIT License, Copyright (c) 2026 rockbenben）
的纯文本解析、自然排序、排期计算与分卷名匹配算法，使 qimao-publisher 无需依赖外部目录即可独立运行。
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

logger = logging.getLogger("qimao")

# ---------------------------------------------------------------------------
# 章节号筛选与压缩
# ---------------------------------------------------------------------------


def _spec_int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def parse_chapter_spec(raw: str) -> list[tuple[int, int]] | None:
    """解析章节筛选表达式 → 区间列表 [(lo, hi), ...]；非法返回 None。

    支持逗号分隔的单号与范围混用: "1,3,5-10"（范围亦可用 ~，
    分隔符兼容 , ; 、以及 NFKC 归一后的全角逗号/分号）。
    """
    intervals: list[tuple[int, int]] = []
    for token in re.split(r"[,;、]", raw):
        token = token.strip()
        if not token:
            continue
        m = re.match(r"^(\d+)\s*[-~]\s*(\d+)$", token)
        if m:
            lo, hi = int(m.group(1)), int(m.group(2))
            if lo > hi:
                lo, hi = hi, lo
            intervals.append((lo, hi))
            continue
        if token.isdigit():
            n = int(token)
            intervals.append((n, n))
            continue
        return None
    return intervals


def filter_by_chapter_spec(items: list, spec: str | None, key=lambda x: x) -> tuple[list, bool]:
    """按章节号表达式筛选。spec 支持 "30" / "5-10" / "1,3,5-10" / "≥30" / "<=30"。

    返回 (筛选后的 items, 是否生效)。spec 非法时抛 ValueError。
    """
    if not spec:
        return items, False
    raw = unicodedata.normalize("NFKC", str(spec)).strip()
    if not raw:
        return items, False
    op = None
    m = re.match(r"^(≤|<=|≥|>=|<|>)\s*(\d+)$", raw)
    if m:
        op, raw = m.group(1), m.group(2)
    if raw.isdigit():
        n = int(raw)
        ops = {
            None: lambda v: v == n,
            "≤": lambda v: v <= n,
            "<=": lambda v: v <= n,
            "<": lambda v: v < n,
            "≥": lambda v: v >= n,
            ">=": lambda v: v >= n,
            ">": lambda v: v > n,
        }
        hit = ops[op]
        kept = [x for x in items if (v := _spec_int(key(x))) is not None and hit(v)]
        return kept, True
    intervals = parse_chapter_spec(raw)
    if not intervals:
        raise ValueError(f"章节号筛选格式错误: {spec}（应为 30 / 5-10 / 1,3,5-10）")
    kept = [
        x
        for x in items
        if (v := _spec_int(key(x))) is not None and any(lo <= v <= hi for lo, hi in intervals)
    ]
    return kept, True


def compress_chapter_nums(nums) -> str:
    """把章节号集合压缩成筛选表达式: [79, 80, 81, 83] -> "79-81,83"；单章写作 "83-83"。"""
    uniq = sorted(set(nums))
    parts: list[str] = []
    i = 0
    while i < len(uniq):
        j = i
        while j + 1 < len(uniq) and uniq[j + 1] == uniq[j] + 1:
            j += 1
        parts.append(str(uniq[i]) if i == j else f"{uniq[i]}-{uniq[j]}")
        i = j + 1
    out = ",".join(parts)
    if out.isdigit():
        out = f"{out}-{out}"
    return out


# ---------------------------------------------------------------------------
# MD / TXT 章节文件自然排序与解析
# ---------------------------------------------------------------------------

_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3,
    "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
    "十": 10, "百": 100, "千": 1000,
}
_CN_NUM_CHARS = "".join(_CN_DIGITS)
_SORT_TOKEN_RE = re.compile(rf"(\d+|[{_CN_NUM_CHARS}]+)")
_CN_CHAPTER_NUM_RE = re.compile(rf"^第([{_CN_NUM_CHARS}]+)[章回节话]")
_CN_CHAPTER_PREFIX_RE = re.compile(
    rf"^第[{_CN_NUM_CHARS}]+[章回节话][\s:：_\-]*", re.IGNORECASE
)
_PREFIX_PATTERNS = (
    re.compile(r"^第\s*\d+\s*[章回节话][\s:：_\-]*", re.IGNORECASE),
    _CN_CHAPTER_PREFIX_RE,
    re.compile(r"^\d+[\s:：_\-]+", re.IGNORECASE),
    re.compile(r"^chapter[\s_\-]*\d+[\s_\-]*", re.IGNORECASE),
)


def _cn_to_int(cn: str) -> int:
    """中文数字转阿拉伯数字: 十六->16, 一百二十三->123, 二十->20。"""
    result, current = 0, 0
    for ch in cn:
        val = _CN_DIGITS.get(ch)
        if val is None:
            return 0
        if val >= 10:
            if current == 0:
                current = 1
            result += current * val
            current = 0
        else:
            current = val
    result += current
    return result


def natural_sort_key(path: Path):
    """自然排序: 001 < 2 < 10；中文数字（第一章 < 第二章 < 第十章）按数值排。"""
    parts = _SORT_TOKEN_RE.split(path.name)
    if (
        len(parts) >= 3
        and parts[0] == ""
        and parts[1]
        and all(c in _CN_NUM_CHARS for c in parts[1])
    ):
        parts = [parts[1] + parts[2]] + parts[3:]
    key = []
    for i, s in enumerate(parts):
        if i % 2 == 0:
            key.append(s.lower())
        elif s.isdecimal():
            key.append(int(s))
        else:
            key.append(_cn_to_int(s))
    return (tuple(key), path.name)


def _extract_chapter_num(text: str) -> str | None:
    """从文本中提取章节号（纯数字字符串，自动去前导零）。"""
    m = re.match(r"^(\d+)(?=$|[\s:：_\-.、章回节话])", text)
    if m:
        return str(int(m.group(1)))
    m = re.match(r"^第\s*(\d+)\s*[章回节话]", text)
    if m:
        return str(int(m.group(1)))
    m = _CN_CHAPTER_NUM_RE.match(text)
    if m:
        num = _cn_to_int(m.group(1))
        if num > 0:
            return str(num)
    m = re.match(r"^chapter[_\-\s]*(\d+)", text, re.IGNORECASE)
    if m:
        return str(int(m.group(1)))
    return None


def _strip_chapter_prefix(text: str) -> str:
    """去掉标题中的章节号前缀，只保留标题文字。"""
    original = text.strip()
    for pat in _PREFIX_PATTERNS:
        cleaned = pat.sub("", original).strip()
        if cleaned and cleaned != original:
            return cleaned
    return original


def parse_md_file(fp: Path) -> tuple[str | None, str, str]:
    """解析单个章节文件（.md / .txt），返回 (chapter_num, title, content)。"""
    try:
        text = fp.read_text(encoding="utf-8-sig").strip()
    except UnicodeDecodeError:
        text = fp.read_text(encoding="gbk", errors="replace").strip()
        if "\ufffd" in text:
            logger.warning(f"{fp.name}: 编码异常，部分内容可能损坏")
    lines = text.split("\n")

    heading = None
    content_start = 0
    if lines:
        first = lines[0].strip()
        if first.startswith("# "):
            heading = first[2:].strip()
            content_start = 1

    content = "\n".join(lines[content_start:]).strip()
    chapter_num = _extract_chapter_num(fp.stem)
    if chapter_num is None and heading:
        chapter_num = _extract_chapter_num(heading)

    if heading:
        title = _strip_chapter_prefix(heading)
    else:
        title = _strip_chapter_prefix(fp.stem)
    if not title:
        title = fp.stem
    return chapter_num, title, content


def parse_md_files(files: list[Path]) -> tuple[list[Path], list[tuple[str | None, str, str]]]:
    """解析多个章节文件，跳过无法读取的文件，返回对齐的 (files, parsed)。"""
    kept_files: list[Path] = []
    parsed: list[tuple[str | None, str, str]] = []
    for f in files:
        try:
            parsed.append(parse_md_file(f))
            kept_files.append(f)
        except OSError as e:
            logger.warning(f"跳过无法读取的文件 {f.name}: {e}")
    return kept_files, parsed


def get_md_files(directory: Path) -> list[Path]:
    """扫描目录及直接子目录中的 .md / .txt 章节文件，并按自然排序返回。"""
    exts = (".md", ".txt")
    files: list[Path] = []
    subdirs: list[Path] = []
    for item in directory.iterdir():
        if item.is_dir():
            subdirs.append(item)
        elif item.is_file() and item.suffix.lower() in exts:
            files.append(item)
    files.sort(key=natural_sort_key)
    subdirs.sort(key=natural_sort_key)
    for sub in subdirs:
        try:
            sub_files = [
                f for f in sub.iterdir()
                if f.is_file() and f.suffix.lower() in exts
            ]
        except OSError:
            logger.warning(f"无法访问子文件夹: {sub.name}")
            continue
        sub_files.sort(key=natural_sort_key)
        files.extend(sub_files)
    return files


def deduplicate_titles(
    parsed_chapters: list[tuple[str | None, str, str]],
) -> list[tuple[str | None, str, str]]:
    """检测并处理重复标题：为重名章节追加「（章号）」或「（序号）」后缀。"""
    title_counts = Counter(title for _, title, _ in parsed_chapters)
    dup_titles = {t for t, c in title_counts.items() if c > 1}
    if not dup_titles:
        return parsed_chapters

    used: set[str] = {t for _, t, _ in parsed_chapters if t not in dup_titles}
    seen: dict[str, int] = {}
    result: list[tuple[str | None, str, str]] = []
    for chapter_num, title, content in parsed_chapters:
        if title not in dup_titles:
            result.append((chapter_num, title, content))
            continue
        suffix = chapter_num if chapter_num else str(seen.get(title, 1))
        new_title = f"{title}（{suffix}）"
        seen[title] = seen.get(title, 1) + 1
        while new_title in used:
            new_title = f"{title}（{seen[title]}）"
            seen[title] += 1
        used.add(new_title)
        result.append((chapter_num, new_title, content))
    return result


# ---------------------------------------------------------------------------
# 定时发布排期计算
# ---------------------------------------------------------------------------


def validate_times(raw: str) -> list[str]:
    """解析、校验、排序、去重时间字符串（兼容全角标点与单位数小时）。"""
    raw = raw.replace("\uff0c", ",").replace("\uff1b", ",").replace(";", ",")
    result: list[str] = []
    for t in raw.split(","):
        t = t.strip().replace("\uff1a", ":")
        m = re.match(r"^(\d{1,2}):(\d{2})$", t)
        if not m:
            continue
        h, mi = int(m.group(1)), int(m.group(2))
        if 0 <= h <= 23 and 0 <= mi <= 59:
            result.append(f"{h:02d}:{mi:02d}")
    return list(dict.fromkeys(sorted(result)))


def compute_schedule(
    file_count: int, start_date: str, pub_time: str, per_day: int
) -> list[tuple[str, str]]:
    """计算每章的定时发布 (YYYY-MM-DD, HH:MM)，保证同日时刻唯一且严格递增。"""
    per_day = max(1, per_day)
    base = datetime.strptime(start_date, "%Y-%m-%d")
    times = validate_times(pub_time)
    if not times:
        times = ["08:00"]
    effective = max(per_day, len(times))
    if len(times) < effective:
        n_times = len(times)
        cap_global = datetime.strptime("23:59", "%H:%M")
        parsed_times = [datetime.strptime(t, "%H:%M") for t in times]
        expanded: list[str] = []
        for t_idx in range(n_times):
            count = effective // n_times + (1 if t_idx < effective % n_times else 0)
            base_t = parsed_times[t_idx]
            slot_cap = (
                parsed_times[t_idx + 1] - timedelta(minutes=1)
                if t_idx + 1 < n_times
                else cap_global
            )
            for j in range(count):
                nxt = base_t + timedelta(minutes=j)
                if nxt > slot_cap:
                    nxt = slot_cap
                expanded.append(nxt.strftime("%H:%M"))
        times = expanded

    schedule: list[tuple[str, str]] = []
    for i in range(file_count):
        day_offset = i // effective
        d = base + timedelta(days=day_offset)
        slot = i % effective
        schedule.append((d.strftime("%Y-%m-%d"), times[slot]))

    day_last = 24 * 60 - 1

    def _to_min(t: str) -> int:
        return int(t[:2]) * 60 + int(t[3:])

    def _to_hhmm(m: int) -> str:
        return f"{m // 60:02d}:{m % 60:02d}"

    fixed: list[tuple[str, str]] = []
    adjusted = False
    saturated = False
    i = 0
    n = len(schedule)
    while i < n:
        j = i
        d = schedule[i][0]
        while j < n and schedule[j][0] == d:
            j += 1
        ideals = [_to_min(t) for _, t in schedule[i:j]]
        mins = list(ideals)
        for k in range(1, len(mins)):
            if mins[k] <= mins[k - 1]:
                mins[k] = mins[k - 1] + 1
        if mins and mins[-1] > day_last:
            mins[-1] = day_last
            for k in range(len(mins) - 2, -1, -1):
                if mins[k] >= mins[k + 1]:
                    mins[k] = mins[k + 1] - 1
            if mins[0] < 0:
                saturated = True
                cur = 0
                for k in range(len(mins)):
                    m = min(max(ideals[k], cur), day_last)
                    mins[k] = m
                    cur = m + 1
        if mins != ideals:
            adjusted = True
        for m in mins:
            fixed.append((d, _to_hhmm(max(0, min(m, day_last)))))
        i = j

    if saturated:
        logger.warning(
            "排期：当天章节过多，一天 24 小时排不下唯一时刻，部分章节时刻可能重复，"
            "平台可能拒绝。建议减少每天章数或拉开发布时间点。"
        )
    elif adjusted:
        logger.warning(
            "排期：个别时刻冲突/临近午夜，已自动微调以保证同日时刻唯一且顺序不乱。"
        )
    return fixed


# ---------------------------------------------------------------------------
# 分卷名解析、规范化与精确匹配
# ---------------------------------------------------------------------------

_LEADING_NUM_RE = re.compile(r"^\d+[\s._\-、]+")
_VOL_PREFIX_RE = re.compile(
    r"^(?:第\s*[一二三四五六七八九十百千万零〇\d]+\s*卷|卷\s*[一二三四五六七八九十百千万零〇\d]+)"
    r"[\s:：·•._\-—]+"
)
_CHAPTER_RANGE_RE = re.compile(r"[（(]\s*第?\s*\d+\s*[-–—~～至]\s*\d+\s*章\s*[)）]\s*$")
_PURE_VOL_ORDINAL_RE = re.compile(
    r"^(?:第\s*([一二三四五六七八九十百千万零〇\d]+)\s*卷|卷\s*([一二三四五六七八九十百千万零〇\d]+)|(\d+))$"
)
_PREFIX_VOL_ORDINAL_RE = re.compile(
    r"^(?:第\s*([一二三四五六七八九十百千万零〇\d]+)\s*卷|卷\s*([一二三四五六七八九十百千万零〇\d]+))"
    r"(?:$|[\s:：·•._\-—])"
)


def _parse_cn_or_int(token: str) -> int | None:
    token = (token or "").strip()
    if not token:
        return None
    if token.isdigit():
        val = int(token)
        return val if val > 0 else None
    val = _cn_to_int(token)
    return val if val > 0 else None


def extract_volume_ordinal(raw_name: str) -> int | None:
    """仅当输入本身是纯卷序号（如 '第一卷'/'卷一'/'第2卷'/'2'）时返回正整数序号。"""
    s = (raw_name or "").strip()
    if not s:
        return None
    m = _PURE_VOL_ORDINAL_RE.match(s)
    if not m:
        return None
    tok = m.group(1) or m.group(2) or m.group(3)
    return _parse_cn_or_int(tok)


def extract_prefix_volume_ordinal(full_name: str) -> int | None:
    """从完整分卷名前缀提取卷序号（如 '第二卷：归途续篇' -> 2），没有前缀则返回 None。"""
    s = (full_name or "").strip()
    if not s:
        return None
    m = _PREFIX_VOL_ORDINAL_RE.match(s)
    if not m:
        return None
    tok = m.group(1) or m.group(2)
    return _parse_cn_or_int(tok)


def normalize_full_volume_name(raw_name: str) -> str:
    """规范化完整分卷名用于精确对比：统一中英文冒号、移除空白并小写化。"""
    s = (raw_name or "").strip()
    if not s:
        return ""
    s = s.replace(":", "：")
    s = re.sub(r"\s+", "", s)
    return s.lower()


def extract_pure_volume_name(raw_name: str) -> str:
    """仅去掉目录排序号、卷号和明确的章节范围，保留副标题与完整长度。"""
    name = _LEADING_NUM_RE.sub("", raw_name.strip()).strip()
    return _CHAPTER_RANGE_RE.sub("", _VOL_PREFIX_RE.sub("", name)).strip()


def normalize_volume_key(name: str) -> str:
    return normalize_full_volume_name(_VOL_PREFIX_RE.sub("", name.strip()))


def volume_names_match(existing_full_name: str, target_name: str) -> bool:
    """严格判断平台分卷名与目标卷名是否精确一致（禁止子串模糊匹配）。"""
    if not existing_full_name or not target_name:
        return False
    if normalize_full_volume_name(existing_full_name) == normalize_full_volume_name(target_name):
        return True
    target_name = _LEADING_NUM_RE.sub("", target_name.strip()).strip()
    target_ord = extract_volume_ordinal(target_name)
    if target_ord is not None:
        ex_ord = extract_prefix_volume_ordinal(existing_full_name)
        return ex_ord is not None and ex_ord == target_ord
    ordinal = extract_prefix_volume_ordinal(target_name)
    if ordinal is not None and extract_prefix_volume_ordinal(existing_full_name) != ordinal:
        return False
    ka = normalize_volume_key(existing_full_name)
    kb = normalize_volume_key(target_name)
    return bool(ka and kb and ka == kb)


def volume_target(raw: str) -> str:
    """去掉排序编号，明确写出的卷号保留到提交和对账。"""
    name = _LEADING_NUM_RE.sub("", raw.strip()).strip()
    ordinal = extract_prefix_volume_ordinal(name)
    pure = extract_pure_volume_name(raw)
    if ordinal is None:
        return pure
    return f"第{ordinal}卷" + (f"：{pure}" if pure and not extract_volume_ordinal(name) else "")


def build_target_volumes_for_files(
    files: list[Path], base_dir: Path | None = None
) -> list[str | None]:
    """根据子目录名决定每个章节的目标分卷，普通平铺目录不主动切卷。"""
    base_resolved = Path(base_dir).resolve() if base_dir else None
    targets: list[str | None] = []
    for fp in files:
        fp_path = Path(fp)
        parent = fp_path.parent
        vol_name: str | None = None
        if base_resolved is not None:
            try:
                rel = fp_path.resolve().relative_to(base_resolved)
                if len(rel.parts) >= 2:
                    vol_name = volume_target(rel.parts[0]) or None
                else:
                    bname = base_resolved.name
                    if re.search(r"(^\d+[_.\-\s]|卷|番外)", bname):
                        vol_name = volume_target(bname) or None
            except ValueError:
                pass
        else:
            pname = parent.name
            if re.search(r"(^\d+[_.\-\s]|卷|番外)", pname):
                vol_name = volume_target(pname) or None
        targets.append(vol_name)
    return targets
