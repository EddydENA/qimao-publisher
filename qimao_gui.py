#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""七猫小说作家专区批量上传工具 — 桌面图形界面 v2 (qimao_gui.py)。"""

from __future__ import annotations

import asyncio
import logging
import queue
import threading
import tkinter as tk
from datetime import datetime, timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk

import qimao_upload as qm


class QueueLogHandler(logging.Handler):
    def __init__(self, q: queue.Queue):
        super().__init__()
        self.q = q

    def emit(self, record):
        self.q.put(self.format(record))


class QimaoPublisherGUI:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("七猫小说批量上传工具 v2 (qimao-publisher)")
        self.root.geometry("860x720")
        self.cfg = qm.load_config()
        self.stop_flag = {"stop": False}
        self.running = False
        self.books_map: dict[str, str] = {}

        self.log_q: queue.Queue[str] = queue.Queue()
        qm.setup_logging()
        qh = QueueLogHandler(self.log_q)
        qh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S"))
        qm.logger.addHandler(qh)

        self._build_ui()
        self._poll_logs()

    def _build_ui(self):
        pad = {"padx": 8, "pady": 5}

        # 1. 账号与作品区
        f_auth = ttk.LabelFrame(self.root, text="1. 七猫账号与作品")
        f_auth.pack(fill="x", **pad)

        row1 = ttk.Frame(f_auth)
        row1.pack(fill="x", padx=8, pady=5)
        ttk.Button(row1, text="导入 Cookie 文件…", command=self._on_import_cookie).pack(side="left", padx=(0, 6))
        ttk.Button(row1, text="浏览器登录", command=self._on_login).pack(side="left", padx=(0, 6))
        ttk.Button(row1, text="刷新作品列表", command=self._on_refresh_books).pack(side="left", padx=(0, 12))

        self.lbl_auth = ttk.Label(
            row1,
            text="✓ 已就绪 (.qimao_auth_state.json)" if qm.AUTH_FILE.exists() else "未导入登录态",
            foreground="green" if qm.AUTH_FILE.exists() else "red",
        )
        self.lbl_auth.pack(side="left")

        row2 = ttk.Frame(f_auth)
        row2.pack(fill="x", padx=8, pady=(0, 6))
        ttk.Label(row2, text="作品 ID:").pack(side="left")
        self.var_book_id = tk.StringVar(value=str(self.cfg.get("book_id", "")))
        self.cmb_book = ttk.Combobox(row2, textvariable=self.var_book_id, width=38)
        self.cmb_book.pack(side="left", padx=6)
        ttk.Button(row2, text="作品体检 (Audit)", command=self._on_audit).pack(side="left", padx=(0, 6))
        ttk.Button(row2, text="查看章节/草稿", command=self._on_check_chapters).pack(side="left")

        # 2. 章节目录与范围
        f_src = ttk.LabelFrame(self.root, text="2. 本地章节目录与筛选")
        f_src.pack(fill="x", **pad)

        r_dir = ttk.Frame(f_src)
        r_dir.pack(fill="x", padx=8, pady=5)
        ttk.Label(r_dir, text="章节目录:").pack(side="left")
        self.var_dir = tk.StringVar(value=str(self.cfg.get("chapters_dir", "")))
        ttk.Entry(r_dir, textvariable=self.var_dir).pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(r_dir, text="选择目录…", command=self._on_pick_dir).pack(side="left")

        r_flt = ttk.Frame(f_src)
        r_flt.pack(fill="x", padx=8, pady=(0, 6))
        ttk.Label(r_flt, text="章节范围(留空=全部):").pack(side="left")
        self.var_chapters = tk.StringVar(value="1-5")
        ttk.Entry(r_flt, textvariable=self.var_chapters, width=22).pack(side="left", padx=6)
        ttk.Label(r_flt, text="示例: 1-5  或  1,3,5-20  或  ≥100", foreground="#666").pack(side="left")

        # 3. 发布模式与七猫安全选项
        f_mode = ttk.LabelFrame(self.root, text="3. 上传模式与七猫安全规则")
        f_mode.pack(fill="x", **pad)

        r_m1 = ttk.Frame(f_mode)
        r_m1.pack(fill="x", padx=8, pady=5)
        self.var_mode = tk.StringVar(value=str(self.cfg.get("default_mode", "draft")))
        ttk.Radiobutton(r_m1, text="存草稿箱", variable=self.var_mode, value="draft").pack(side="left", padx=(0, 10))
        ttk.Radiobutton(r_m1, text="定时发布", variable=self.var_mode, value="schedule").pack(side="left", padx=(0, 10))
        ttk.Radiobutton(r_m1, text="立即发布", variable=self.var_mode, value="publish").pack(side="left", padx=(0, 10))
        ttk.Radiobutton(r_m1, text="草稿箱正序转定时发布", variable=self.var_mode, value="draft_schedule").pack(side="left", padx=(0, 10))
        ttk.Radiobutton(r_m1, text="草稿箱正序转立即发布", variable=self.var_mode, value="draft_publish").pack(side="left")

        r_m2 = ttk.Frame(f_mode)
        r_m2.pack(fill="x", padx=8, pady=4)
        tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
        self.var_auto_cont = tk.BooleanVar(value=bool(self.cfg.get("auto_continue", True)))
        ttk.Checkbutton(r_m2, text="自动从队尾次日续排", variable=self.var_auto_cont).pack(side="left", padx=(0, 10))

        ttk.Label(r_m2, text="或指定起始日:").pack(side="left")
        self.var_date = tk.StringVar(value=tomorrow)
        ttk.Entry(r_m2, textvariable=self.var_date, width=11).pack(side="left", padx=(4, 10))

        ttk.Label(r_m2, text="每天章数:").pack(side="left")
        self.var_per_day = tk.StringVar(value=str(self.cfg.get("default_per_day", 4)))
        ttk.Entry(r_m2, textvariable=self.var_per_day, width=4).pack(side="left", padx=(4, 10))

        ttk.Label(r_m2, text="时间:").pack(side="left")
        self.var_time = tk.StringVar(value=str(self.cfg.get("default_time", "08:00,12:00,18:00,21:00")))
        ttk.Entry(r_m2, textvariable=self.var_time, width=22).pack(side="left", padx=4)

        r_m3 = ttk.Frame(f_mode)
        r_m3.pack(fill="x", padx=8, pady=(4, 6))
        self.var_auto_vol = tk.BooleanVar(value=bool(self.cfg.get("auto_volume", True)))
        self.var_skip_exist = tk.BooleanVar(value=bool(self.cfg.get("skip_existing", True)))
        self.var_headless = tk.BooleanVar(value=bool(self.cfg.get("headless", False)))
        ttk.Checkbutton(r_m3, text="自动分卷(含首卷重命名)", variable=self.var_auto_vol).pack(side="left", padx=(0, 12))
        ttk.Checkbutton(r_m3, text="自动跳过平台已有章号", variable=self.var_skip_exist).pack(side="left", padx=(0, 12))
        ttk.Checkbutton(r_m3, text="无头静默运行", variable=self.var_headless).pack(side="left")

        # 4. 执行按钮区
        f_act = ttk.Frame(self.root)
        f_act.pack(fill="x", padx=8, pady=6)
        self.btn_dry = ttk.Button(f_act, text="预演检查 (不实际上传)", command=lambda: self._on_start(dry_run=True))
        self.btn_dry.pack(side="left", padx=(0, 8))
        self.btn_start = ttk.Button(f_act, text="开始执行", command=lambda: self._on_start(dry_run=False))
        self.btn_start.pack(side="left", padx=(0, 8))
        self.btn_stop = ttk.Button(f_act, text="停止", command=self._on_stop, state="disabled")
        self.btn_stop.pack(side="left")

        # 5. 日志区
        f_log = ttk.LabelFrame(self.root, text="运行日志")
        f_log.pack(fill="both", expand=True, **pad)
        self.txt_log = scrolledtext.ScrolledText(f_log, height=16, font=("Consolas", 9))
        self.txt_log.pack(fill="both", expand=True, padx=6, pady=6)

    def _poll_logs(self):
        while True:
            try:
                line = self.log_q.get_nowait()
            except queue.Empty:
                break
            self.txt_log.insert("end", line + "\n")
            self.txt_log.see("end")
        self.root.after(150, self._poll_logs)

    def _get_book_id(self) -> str:
        raw = self.var_book_id.get().strip()
        return self.books_map.get(raw, raw.split("|")[0].strip())

    def _set_running(self, state: bool):
        self.running = state
        self.btn_start.configure(state="disabled" if state else "normal")
        self.btn_dry.configure(state="disabled" if state else "normal")
        self.btn_stop.configure(state="normal" if state else "disabled")

    def _run_bg(self, coro_fn):
        if self.running:
            messagebox.showinfo("提示", "当前已有任务正在运行。")
            return
        self.stop_flag["stop"] = False
        self._set_running(True)

        def worker():
            try:
                asyncio.run(coro_fn())
            except Exception as e:
                qm.logger.error(f"执行出错: {e}")
            finally:
                self.root.after(0, lambda: self._set_running(False))

        threading.Thread(target=worker, daemon=True).start()

    def _on_import_cookie(self):
        fp = filedialog.askopenfilename(
            title="选择七猫 Cookie 文件 (cookies.txt / .json)",
            filetypes=[("文本/JSON", "*.txt *.json"), ("所有文件", "*.*")],
        )
        if not fp:
            return
        try:
            n = qm.import_cookie_to_auth_file(Path(fp))
            self.lbl_auth.configure(text=f"✓ 已导入 {n} 个 Cookie", foreground="green")
            qm.logger.info(f"已从 {fp} 导入 {n} 个 Cookie 到 .qimao_auth_state.json")
        except Exception as e:
            messagebox.showerror("导入失败", str(e))

    def _on_login(self):
        async def task():
            await qm.cmd_login()
            self.root.after(0, lambda: self.lbl_auth.configure(text="✓ 登录已保存", foreground="green"))
        self._run_bg(task)

    def _on_refresh_books(self):
        async def task():
            async with qm.async_playwright() as p:
                browser, context = await qm.create_context(p, headless=True)
                try:
                    page = await context.new_page()
                    books = await qm.fetch_books(page)
                    vals = []
                    self.books_map.clear()
                    for b in books:
                        label = f"{b['book_id']} | 《{b['title']}》 ({b['status']})"
                        self.books_map[label] = b["book_id"]
                        vals.append(label)
                    qm.logger.info(f"刷新到 {len(books)} 本七猫作品: {vals}")
                    def update_cmb():
                        self.cmb_book["values"] = vals
                        if vals:
                            self.var_book_id.set(vals[0])
                    self.root.after(0, update_cmb)
                finally:
                    await browser.close()
        self._run_bg(task)

    def _on_audit(self):
        bid = self._get_book_id()
        if not bid:
            messagebox.showwarning("提示", "请先填写作品 ID。")
            return
        self._run_bg(lambda: qm.cmd_audit(bid, headless=True))

    def _on_check_chapters(self):
        bid = self._get_book_id()
        if not bid:
            messagebox.showwarning("提示", "请先填写作品 ID。")
            return
        async def task():
            async with qm.async_playwright() as p:
                browser, context = await qm.create_context(p, headless=True)
                try:
                    page = await context.new_page()
                    pub = await qm.fetch_published_chapters(page, bid)
                    drafts = await qm.fetch_draft_chapters(page, bid)
                    qm.logger.info(f"作品 {bid} 当前平台状态：已发布/定时 {len(pub)} 章 | 草稿箱 {len(drafts)} 章")
                finally:
                    await browser.close()
        self._run_bg(task)

    def _on_pick_dir(self):
        d = filedialog.askdirectory(title="选择本地章节目录")
        if d:
            self.var_dir.set(d)

    def _on_stop(self):
        self.stop_flag["stop"] = True
        qm.logger.warning("正在停止（完成当前章节后安全退出）...")

    def _on_start(self, *, dry_run: bool):
        bid = self._get_book_id()
        cdir = Path(self.var_dir.get().strip())
        mode = self.var_mode.get()
        ch_spec = self.var_chapters.get().strip() or None
        auto_cont = self.var_auto_cont.get()
        sched_date = None if auto_cont else (self.var_date.get().strip() or None)

        if not bid:
            messagebox.showwarning("提示", "请先填写作品 ID。")
            return
        if not mode.startswith("draft_") and not cdir.is_dir():
            messagebox.showwarning("提示", "请确认本地章节目录有效。")
            return

        if not dry_run and mode in ("publish", "schedule", "draft_publish", "draft_schedule"):
            if not messagebox.askyesno(
                "发布确认",
                f"七猫平台「发布后暂不支持删除章节、调整所属分卷」。\n\n"
                f"确认执行【{mode}】操作（作品 ID={bid}，范围={ch_spec or '全部'}）吗？",
            ):
                return

        self.cfg.update({
            "book_id": bid,
            "chapters_dir": str(cdir).replace("\\", "/"),
            "default_mode": mode if not mode.startswith("draft_") else "draft",
            "default_per_day": int(self.var_per_day.get() or 4),
            "default_time": self.var_time.get().strip(),
            "auto_volume": self.var_auto_vol.get(),
            "auto_continue": auto_cont,
            "skip_existing": self.var_skip_exist.get(),
            "headless": self.var_headless.get(),
        })
        qm.save_config(self.cfg)

        if mode in ("draft_schedule", "draft_publish"):
            pub_mode = "schedule" if mode == "draft_schedule" else "publish"
            async def task_drafts():
                await qm.run_publish_drafts(
                    book_id=bid,
                    mode=pub_mode,
                    chapters_spec=ch_spec,
                    schedule_date=sched_date,
                    auto_continue=auto_cont,
                    per_day=int(self.var_per_day.get() or 4),
                    pub_time=self.var_time.get().strip(),
                    headless=self.var_headless.get(),
                    delay=float(self.cfg.get("delay_between_chapters", 4)),
                    delay_jitter=float(self.cfg.get("delay_jitter", 2)),
                    dry_run=dry_run,
                    stop_flag=self.stop_flag,
                )
            self._run_bg(task_drafts)
            return

        async def task_upload():
            await qm.run_upload_batch(
                cdir,
                book_id=bid,
                mode=mode,
                chapters_spec=ch_spec,
                schedule_date=sched_date,
                auto_continue=auto_cont,
                per_day=int(self.var_per_day.get() or 4),
                pub_time=self.var_time.get().strip(),
                auto_volume=self.var_auto_vol.get(),
                skip_existing=self.var_skip_exist.get(),
                headless=self.var_headless.get(),
                delay=float(self.cfg.get("delay_between_chapters", 4)),
                delay_jitter=float(self.cfg.get("delay_jitter", 2)),
                max_retries=int(self.cfg.get("max_retries", 2)),
                dry_run=dry_run,
                stop_flag=self.stop_flag,
            )
        self._run_bg(task_upload)


def main():
    root = tk.Tk()
    QimaoPublisherGUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
