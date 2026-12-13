#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
mswb_gui.py — MSWB 存档工具 图形界面
====================================
把 mswb.py 的能力包成窗口：备份 / 恢复 / 本地库解析 / 白板文件导出 / 迁移转换。
依赖：Python 3.8+ 自带 tkinter，无第三方包。
"""

import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mswb  # noqa: E402

APP_TITLE = "MSWB 存档工具"
SUB_TITLE = "微软白板存档 · 备份 / 校验 / 迁移 / 导入导出"
FONT = ("Microsoft YaHei UI", 9)
FONT_B = ("Microsoft YaHei UI", 9, "bold")
FONT_T = ("Microsoft YaHei UI", 15, "bold")


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_TITLE + " v" + mswb.VERSION)
        self.geometry("1000x760")
        self.minsize(900, 660)
        try:
            self.iconbitmap(default="")
        except Exception:
            pass
        self.q = queue.Queue()
        self.busy = False
        self.stores = []
        self.files = []
        self._style()
        self._layout()
        self.refresh_sources()
        self.after(120, self.refresh_quick)
        self.after(80, self._poll)

    # ---------------- 外观 ----------------
    def _style(self):
        st = ttk.Style(self)
        for theme in ("vista", "winnative", "clam"):
            if theme in st.theme_names():
                st.theme_use(theme)
                break
        st.configure(".", font=FONT)
        st.configure("Treeview", rowheight=26, font=FONT)
        st.configure("Treeview.Heading", font=FONT_B)
        st.configure("TNotebook.Tab", padding=(16, 8), font=FONT)
        st.configure("TButton", padding=(10, 5))
        st.configure("Accent.TButton", padding=(12, 6), font=FONT_B)
        st.configure("Title.TLabel", font=FONT_T)
        st.configure("Sub.TLabel", font=FONT)
        st.configure("Hint.TLabel", foreground="#5f6672")

    def _layout(self):
        head = tk.Frame(self, bg="#1f6feb", height=64)
        head.pack(fill="x")
        head.pack_propagate(False)
        tk.Label(head, text=APP_TITLE, font=FONT_T, bg="#1f6feb", fg="#ffffff").pack(
            side="left", padx=18, pady=(10, 0), anchor="n")
        tk.Label(head, text=SUB_TITLE, font=FONT, bg="#1f6feb", fg="#cfe0ff").pack(
            side="left", padx=(6, 0), pady=(16, 0), anchor="n")
        tk.Label(head, text="v" + mswb.VERSION, font=FONT, bg="#1f6feb",
                 fg="#cfe0ff").pack(side="right", padx=18)

        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=10, pady=(8, 0))

        self.tab_quick = ttk.Frame(self.nb, padding=10)
        self.tab_backup = ttk.Frame(self.nb, padding=10)
        self.tab_store = ttk.Frame(self.nb, padding=10)
        self.tab_file = ttk.Frame(self.nb, padding=10)
        self.tab_conv = ttk.Frame(self.nb, padding=10)
        self.nb.add(self.tab_quick, text="① 一键（推荐）")
        self.nb.add(self.tab_backup, text="高级 · 备份恢复")
        self.nb.add(self.tab_store, text="高级 · 本地库")
        self.nb.add(self.tab_file, text="高级 · 白板文件")
        self.nb.add(self.tab_conv, text="高级 · 迁移包")

        self._build_quick()
        self._build_backup()
        self._build_store()
        self._build_file()
        self._build_conv()

        self.bind_all("<Control-Tab>", self._next_tab)
        for _i in range(5):
            self.bind_all("<Alt-Key-%d>" % (_i + 1),
                          lambda e, i=_i: self.nb.select(i))

        bottom = ttk.Frame(self, padding=(10, 6))
        bottom.pack(fill="both")
        logf = ttk.Frame(bottom)
        logf.pack(fill="both", expand=True)
        self.log = tk.Text(logf, height=9, wrap="word", font=("Consolas", 9),
                           bg="#0f1720", fg="#d7e3f4", insertbackground="#d7e3f4",
                           relief="flat", padx=10, pady=8)
        sb = ttk.Scrollbar(logf, command=self.log.yview)
        self.log.configure(yscrollcommand=sb.set)
        self.log.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        st = ttk.Frame(self, padding=(10, 0, 10, 8))
        st.pack(fill="x")
        self.prog = ttk.Progressbar(st, mode="indeterminate", length=180)
        self.prog.pack(side="right")
        self.status = ttk.Label(st, text="就绪", style="Hint.TLabel")
        self.status.pack(side="left")

    # ---------------- 工具方法 ----------------
    def w(self, msg, tag=None):
        self.log.insert("end", msg + "\n", tag or ())
        self.log.see("end")

    def _next_tab(self, event=None):
        n = len(self.nb.tabs())
        cur = self.nb.index(self.nb.select())
        self.nb.select((cur + 1) % n)
        return "break"

    def run(self, fn, label="处理中", done=None):
        if self.busy:
            messagebox.showinfo("请稍候", "当前还有任务在跑，等它结束再来。")
            return
        self.busy = True
        self.status.configure(text=label)
        self.prog.start(12)
        self.w("── %s ──" % label)

        def logfn(m):
            self.q.put(("log", m))

        def work():
            try:
                r = fn(logfn)
                self.q.put(("done", r, done))
            except Exception as e:  # noqa: BLE001
                self.q.put(("err", "%s: %s" % (e.__class__.__name__, e)))

        threading.Thread(target=work, daemon=True).start()

    def _poll(self):
        try:
            while True:
                item = self.q.get_nowait()
                if item[0] == "log":
                    self.w("· " + str(item[1]))
                elif item[0] == "done":
                    self.busy = False
                    self.prog.stop()
                    self.status.configure(text="就绪")
                    if item[2]:
                        item[2](item[1])
                elif item[0] == "err":
                    self.busy = False
                    self.prog.stop()
                    self.status.configure(text="出错")
                    self.w("✗ " + item[1])
                    messagebox.showerror("出错了", item[1])
        except queue.Empty:
            pass
        self.after(80, self._poll)

    # ---------------- ① 一键 ----------------
    def _build_quick(self):
        f = self.tab_quick
        tk.Label(f, text="白板存档 · 一键操作", font=("Microsoft YaHei UI", 18, "bold"),
                 anchor="w").pack(fill="x")
        self.lbl_state = tk.Label(f, text="正在检查…", font=FONT, fg="#3a4250",
                                  justify="left", anchor="w")
        self.lbl_state.pack(fill="x", pady=(8, 16))

        grid = tk.Frame(f)
        grid.pack(fill="x")
        grid.columnconfigure(0, weight=1, uniform="q")
        grid.columnconfigure(1, weight=1, uniform="q")
        self._big_btn(grid, "① 保存存档",
                      "把现在的白板完整存一份。\n卸载、重装、换机之前先点这个。",
                      self.quick_backup, 0, 0, "#1f6feb")
        self._big_btn(grid, "② 还原存档",
                      "选一个以前的时间点，\n把白板恢复成那一天的样子。",
                      self.quick_restore, 0, 1, "#0b8f4d")
        self._big_btn(grid, "③ 拷到别的电脑",
                      "把最近那份存档打成<br>一个文件，放到桌面。",
                      self.quick_pack, 1, 0, "#6a4bd8")
        self._big_btn(grid, "④ 从别的电脑导入",
                      "选那个文件，自动校验，<br>再还原到这台电脑。",
                      self.quick_import, 1, 1, "#b8621b")
        self._big_btn(grid, "⑤ 合并两份存档",
                      "把两份存档合成一份（原来两份不动）。\n"
                      "机器 A 的板子 + 机器 B 的板子，一次带走。",
                      self.quick_merge, 2, 0, "#0f7b8a", colspan=2)

        bar = ttk.Frame(f)
        bar.pack(fill="x", pady=(18, 0))
        ttk.Button(bar, text="刷新状态", command=self.refresh_quick).pack(side="left")
        ttk.Button(bar, text="打开存档文件夹",
                   command=lambda: self._open(mswb.default_out_dir())).pack(side="left", padx=8)
        ttk.Button(bar, text="这工具能做什么 / 不能做什么",
                   command=self._show_about).pack(side="left")
        ttk.Button(bar, text="版本兼容性自检",
                   command=self._show_doctor).pack(side="left", padx=8)

        ttk.Label(f, text="一句话：官方白板没有“导出/导入”按钮，本工具管的是整份本地库；"
                         "两台机器的板子都想留下，就点 ⑤ 合并。",
                  style="Hint.TLabel").pack(anchor="w", pady=(16, 0))

    def _big_btn(self, parent, title, desc, cmd, r, c, color, colspan=1):
        box = tk.Frame(parent, bg=color, bd=0)
        box.grid(row=r, column=c, columnspan=colspan, padx=8, pady=8, sticky="nsew")
        b = tk.Button(box, text=title, font=("Microsoft YaHei UI", 14, "bold"),
                      bg=color, fg="#ffffff", activebackground=color, activeforeground="#ffffff",
                      relief="flat", bd=0, padx=20, pady=12, command=cmd, cursor="hand2")
        b.pack(fill="x")
        tk.Label(box, text=desc.replace("<br>", ""), font=FONT, bg=color, fg="#eef3ff",
                 justify="left", padx=20, pady=10).pack(fill="x")

    def _open(self, path):
        try:
            os.startfile(path)
        except Exception as e:  # noqa: BLE001
            messagebox.showinfo("打不开", "%s\n%s" % (path, e))

    def refresh_quick(self):
        stores = mswb.find_stores()
        baks = list_local_backups()
        if stores:
            line1 = "本机白板数据：%d 个库，共 %s" % (
                len(stores), mswb.human_size(sum(s["bytes"] for s in stores)))
        else:
            line1 = "本机没找到白板数据（白板还没打开过，或者已经卸载）"
        if baks:
            b = baks[0]
            line2 = "最近存档：%s（%d 个文件，%s）　共 %d 份" % (
                fmt_time(b["mtime"]), b["files"], mswb.human_size(b["bytes"]), len(baks))
        else:
            line2 = "还没有存档 —— 先点“① 保存存档”。"
        self.lbl_state.configure(text=line1 + "\n" + line2)

    def quick_backup(self):
        def job(log):
            arc, _z, idx = mswb.do_backup(make_zip=True, progress=log)
            v = mswb.do_verify(arc)
            return arc, idx, v

        def done(r):
            arc, idx, v = r
            self.refresh_quick()
            self.w("✓ 存档：%s（%d 个文件，%s）" % (arc, idx["files"],
                                                 mswb.human_size(idx["bytes"])))
            ok = not v["problems"]
            msg = ("已经存好了：\n\n%s\n\n%d 个文件，%s\n校验：完好 %d，不符 %d，缺失 %d\n\n%s"
                   % (arc, idx["files"], mswb.human_size(idx["bytes"]),
                      v["ok"], v["bad"], v["missing"],
                      "这份存档可以用。" if ok else "这份存档有问题，先别依赖它，把这段发我。"))
            if messagebox.askyesno("保存完成", msg + "\n\n现在打开文件夹看看吗？"):
                self._open(arc)

        self.run(job, "正在保存存档（十几秒）", done)

    def _choose_backup(self, cands, title="要还原到哪一份？"):
        top = tk.Toplevel(self)
        top.title("选一份存档")
        top.transient(self)
        top.grab_set()
        ttk.Label(top, text=title + "越靠上越新。", font=FONT_B).pack(
            anchor="w", padx=14, pady=(12, 4))
        lb = tk.Listbox(top, height=min(10, max(3, len(cands))), width=72, font=FONT,
                        activestyle="none")
        for c in cands:
            lb.insert("end", "%s    %s    %d 个文件" % (
                fmt_time(c["mtime"]), mswb.human_size(c["bytes"]), c["files"]))
        lb.selection_set(0)
        lb.pack(padx=14, pady=6, fill="both", expand=True)
        picked = {"i": None}

        def ok():
            sel = lb.curselection()
            picked["i"] = sel[0] if sel else 0
            top.destroy()

        bar = ttk.Frame(top)
        bar.pack(fill="x", padx=14, pady=(0, 12))
        ttk.Button(bar, text="取消", command=top.destroy).pack(side="right")
        ttk.Button(bar, text="就用这份", style="Accent.TButton", command=ok).pack(
            side="right", padx=8)
        lb.bind("<Double-Button-1>", lambda e: ok())
        top.wait_window()
        return picked["i"]

    def _ask_keep(self):
        """True=融合保留现有；False=整库替换；None=取消。"""
        return messagebox.askyesnocancel(
            "这台电脑上现在的白板怎么办",
            "是：两份都留下（融合，推荐）\n"
            "　　存档里的板子并进来，现在有的一个不动\n\n"
            "否：整库替换成存档里的\n"
            "　　现在这台机器上的白板会被换掉（会先另存一份）\n\n"
            "取消：什么都不做")

    def _apply(self, path, label):
        if whiteboard_running():
            if not messagebox.askyesno(
                    "白板还开着",
                    "放回去之前必须完全退出微软白板。\n\n要我帮你退出吗？\n（没保存的笔迹会丢）"):
                return
            if not close_whiteboard():
                messagebox.showwarning("退不掉", "白板没退干净，请手动退出后再试。")
                return
        keep = self._ask_keep()
        if keep is None:
            return
        if not messagebox.askyesno(
                "确认" + label,
                "将把这份存档%s本机白板数据：\n\n%s\n\n当前数据会自动另存一份，可回退。继续吗？"
                % ("融合进" if keep else "覆盖", path)):
            return

        def job(log):
            v = mswb.do_verify(path)
            if v["problems"]:
                raise RuntimeError("这份存档校验不通过（不符 %d，缺失 %d），不敢用。"
                                   % (v["bad"], v["missing"]))
            return mswb.do_restore(path, yes=True, progress=log, keep_existing=keep)

        def done(res):
            self.refresh_quick()
            lines = []
            for x in res:
                if x.get("merge"):
                    lines.append("%s\n　并入 %d 个对象，复核 %d 一致 / %d 不符"
                                 % (x["dest"], x["files"],
                                    x.get("checked", 0) - x.get("bad", 0), x.get("bad", 0)))
                else:
                    lines.append("%s\n　%d 个文件，复核 %d 一致 / %d 不符"
                                 % (x["dest"], x["files"],
                                    x.get("checked", 0) - x.get("bad", 0), x.get("bad", 0)))
            messagebox.showinfo(label + "完成", "\n\n".join(lines) + "\n\n现在打开微软白板看看。")

        self.run(job, "正在" + label, done)

    def quick_restore(self):
        cands = list_local_backups()
        if not cands:
            messagebox.showinfo("还没有存档", "先点“① 保存存档”。")
            return
        if len(cands) == 1:
            c = cands[0]
        else:
            i = self._choose_backup(cands)
            if i is None:
                return
            c = cands[i]
        self._apply(c["path"], "还原")

    def quick_merge(self):
        cands = list_local_backups()
        if len(cands) < 2:
            messagebox.showinfo(
                "需要两份存档",
                "这个功能是把两份存档合成一份。\n现在只有 %d 份，先各机器都存一份再来。"
                % len(cands))
            return
        i = self._choose_backup(cands, "第一份（A）：")
        if i is None:
            return
        a = cands[i]
        rest = [c for j, c in enumerate(cands) if j != i]
        k = self._choose_backup(rest, "第二份（B）：")
        if k is None:
            return
        b = rest[k]
        if not messagebox.askyesno(
                "确认融合",
                "把这两份合成一份新存档（原来两份不动）：\n\n"
                "A　%s（%s）\nB　%s（%s）\n\n继续吗？"
                % (fmt_time(a["mtime"]), mswb.human_size(a["bytes"]),
                   fmt_time(b["mtime"]), mswb.human_size(b["bytes"]))):
            return

        def job(log):
            st = mswb.do_merge_archives(a["path"], b["path"], progress=log)
            v = mswb.do_verify(st["out"])
            return st, v

        def done(r):
            st, v = r
            self.refresh_quick()
            ok = not v["problems"]
            msg = ("合成好了：\n%s\n\n文件 %d 个，%s\n校验：完好 %d，不符 %d，缺失 %d\n\n%s"
                   % (st["out"], st["files"], mswb.human_size(st["bytes"]),
                      v["ok"], v["bad"], v["missing"],
                      ("这份新存档可以用。\n以后想用它：点 ② 还原，或 ④ 导入 → 选“否”再选这个文件夹。"
                       if ok else "这份新存档有问题，先别用，把这段发我。")))
            if messagebox.askyesno("融合完成", msg + "\n\n现在就用它放到本机白板吗？"):
                self._apply(st["out"], "放置")

        self.run(job, "正在融合两份存档", done)

    def quick_pack(self):
        cands = [c for c in list_local_backups() if c["kind"] == "目录"]
        if not cands:
            messagebox.showinfo("还没有存档", "先点“① 保存存档”。")
            return
        c = cands[0]
        desk = os.path.join(os.path.expanduser("~"), "Desktop")
        if not os.path.isdir(desk):
            desk = mswb.default_out_dir()
        out = os.path.join(desk, "白板存档-%s.mswbpack" % time.strftime("%Y%m%d-%H%M"))
        n = 1
        while os.path.exists(out):
            out = os.path.join(desk, "白板存档-%s(%d).mswbpack" % (time.strftime("%Y%m%d-%H%M"), n))
            n += 1

        def job(log):
            return mswb.do_pack(c["path"], out, progress=log)

        def done(p):
            messagebox.showinfo(
                "已打包",
                "文件放到了：\n%s\n\n大小 %s\n\n拷到新电脑，打开本工具点“④ 从别的电脑导入”。"
                % (p, mswb.human_size(os.path.getsize(p))))

        self.run(job, "正在打包", done)

    def quick_import(self):
        src = messagebox.askyesnocancel(
            "导入什么",
            "是：选打包文件（.mswbpack / .zip）\n"
            "否：选存档文件夹（⑤ 融合出来的就是文件夹）\n"
            "取消：不导入")
        if src is None:
            return
        if src:
            p = filedialog.askopenfilename(
                title="选白板存档文件",
                filetypes=[("白板存档", "*.mswbpack"), ("压缩包", "*.zip"),
                           ("全部文件", "*.*")])
        else:
            p = filedialog.askdirectory(title="选存档文件夹（里面要有 index.json）")
        if not p:
            return
        self._apply(p, "导入")

    def _show_doctor(self):
        try:
            r = mswb.doctor()
        except Exception as e:  # noqa: BLE001
            messagebox.showwarning("自检失败", str(e))
            return
        lines = []
        for s in r["stores"]:
            lines.append("%s / %s" % (s["package"].split("_")[0], s["name"]))
            lines.append("　文件 %d（ldb %d），%s" % (s["files"], s["ldb"],
                                                mswb.human_size(s["bytes"])))
            lines.append("　键 %s 个，比较器 %s" % (s["keys"], s["comparator"] or "没读到"))
            if s["log"]:
                lines.append("　日志 %s：%d 条，%s" % (
                    s["log"], s["log_records"],
                    "收尾干净（可融合）" if s["log_clean"] else "尾部不干净（融合会被拒绝）"))
            else:
                lines.append("　日志：没有（融合不可用）")
        vers = "、".join(sorted({v["version"] for v in r["versions"] if v["version"]})) or "未知"
        if r["warnings"]:
            body = "有 %d 条要注意：\n\n%s" % (len(r["warnings"]), "\n".join("· " + w for w in r["warnings"]))
        else:
            body = "全部正常。"
        messagebox.showinfo(
            "版本兼容性自检",
            "白板版本：%s\n工具验证过的版本：%s\n\n%s\n\n%s"
            % (vers, r["tested"], "\n".join(lines) or "（没找到本地库）", body))

    def _show_about(self):
        top = tk.Toplevel(self)
        top.title("这个工具能做什么")
        top.geometry("760x620")
        top.transient(self)
        txt = tk.Text(top, wrap="word", font=("Microsoft YaHei UI", 9),
                      bg="#ffffff", relief="flat", padx=14, pady=12)
        sb = ttk.Scrollbar(top, command=txt.yview)
        txt.configure(yscrollcommand=sb.set)
        txt.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        txt.insert("end", ABOUT)
        txt.configure(state="disabled")
    # ---------------- ① 备份与恢复 ----------------
    def _build_backup(self):
        f = self.tab_backup
        ttk.Label(f, text="本机数据源", font=FONT_B, style="TLabel").pack(anchor="w")
        ttk.Label(f, text="微软白板应用的本地库（LevelDB + 图片资产）与磁盘上的 .whiteboard 文件。"
                         "这是官方应用唯一的数据面。",
                  style="Hint.TLabel").pack(anchor="w", pady=(2, 6))

        cols = ("kind", "name", "size", "path")
        self.tv = ttk.Treeview(f, columns=cols, show="headings", height=8)
        for c, t, w in (("kind", "类型", 78), ("name", "名称", 215),
                        ("size", "大小", 82), ("path", "路径", 520)):
            self.tv.heading(c, text=t)
            self.tv.column(c, width=w, anchor="w", stretch=(c == "path"))
        self.tv.pack(fill="both", expand=True)

        bar = ttk.Frame(f)
        bar.pack(fill="x", pady=8)
        ttk.Button(bar, text="重新扫描", command=self.refresh_sources).pack(side="left")
        self.var_zip = tk.BooleanVar(value=True)
        ttk.Checkbutton(bar, text="同时打包成 zip", variable=self.var_zip).pack(side="left", padx=12)
        ttk.Button(bar, text="选择备份位置…", command=self.pick_backup_dir).pack(side="left")
        self.lbl_out = ttk.Label(bar, text=mswb.default_out_dir(), style="Hint.TLabel")
        self.lbl_out.pack(side="left", padx=8)
        ttk.Button(bar, text="立即备份", style="Accent.TButton",
                   command=self.do_backup).pack(side="right")

        ttk.Separator(f).pack(fill="x", pady=10)
        ttk.Label(f, text="恢复 / 校验", font=FONT_B).pack(anchor="w")
        ttk.Label(f, text="选一个备份目录或 zip：先校验完整性，再恢复到本机白板应用的本地库。",
                  style="Hint.TLabel").pack(anchor="w", pady=(2, 6))
        row = ttk.Frame(f)
        row.pack(fill="x")
        self.var_arc = tk.StringVar()
        ttk.Entry(row, textvariable=self.var_arc).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="浏览…", command=self.pick_archive).pack(side="left", padx=6)
        ttk.Button(row, text="校验", command=self.do_verify).pack(side="left")
        ttk.Button(row, text="恢复", command=self.do_restore).pack(side="left", padx=6)

    def refresh_sources(self):
        for i in self.tv.get_children():
            self.tv.delete(i)
        self.stores = mswb.find_stores()
        self.files = mswb.find_board_files()
        for s in self.stores:
            self.tv.insert("", "end", values=("本地库", s["package"] + "\\" + s["name"],
                                              mswb.human_size(s["bytes"]), s["path"]))
        for x in self.files:
            try:
                r = mswb.classify_board_file(x["path"])
                tag = {"native": "白板·原生", "synthetic": "白板·合成",
                       "container-only": "白板·空壳", "corrupt": "白板·损坏",
                       "not-fluid": "白板·非容器"}.get(r["verdict"], "白板文件")
            except Exception:  # noqa: BLE001
                tag = "白板文件"
            self.tv.insert("", "end", values=(tag, os.path.basename(x["path"]),
                                              mswb.human_size(x["size"]), x["path"]))
        msg = "找到 %d 个本地库、%d 个白板文件" % (len(self.stores), len(self.files))
        if mswb.FOREIGN_SKIPPED["count"]:
            msg += "（另有 %d 个 .zclboard 未收录）" % mswb.FOREIGN_SKIPPED["count"]
        self.status.configure(text=msg)

    def pick_backup_dir(self):
        d = filedialog.askdirectory(title="选择备份位置")
        if d:
            self.lbl_out.configure(text=d)

    def pick_archive(self):
        p = filedialog.askopenfilename(title="选择备份",
                                       filetypes=[("备份包", "*.zip"), ("目录里的 manifest", "manifest.json"),
                                                  ("全部文件", "*.*")])
        if p:
            if os.path.basename(p).lower() == "manifest.json":
                p = os.path.dirname(p)
            self.var_arc.set(p)

    def do_backup(self):
        out = self.lbl_out.cget("text")
        zipit = self.var_zip.get()
        files = self.files

        def job(log):
            arc, z, idx = mswb.do_backup(out_root=out, stores=self.stores,
                                         board_files=files, make_zip=zipit, progress=log)
            return arc, z, idx

        def done(r):
            arc, z, idx = r
            self.w("✓ 备份完成：%s" % arc)
            self.w("  %d 个文件，%s" % (idx["files"], mswb.human_size(idx["bytes"])))
            if z:
                self.w("  压缩包：%s" % z)
            if messagebox.askyesno("备份完成", "备份已保存到：\n%s\n\n现在打开这个文件夹吗？" % arc):
                os.startfile(os.path.dirname(arc))

        self.run(job, "正在备份（本地库较大时需要一会儿）", done)

    def do_verify(self):
        arc = self.var_arc.get().strip()
        if not arc:
            messagebox.showinfo("提示", "先选一个备份目录或 zip。")
            return

        def job(log):
            return mswb.do_verify(arc)

        def done(r):
            msg = "条目 %d 个，共 %s\n完好 %d　不符 %d　缺失 %d" % (
                r["entries"], mswb.human_size(r["bytes"]), r["ok"], r["bad"], r["missing"])
            for k, rel in r["problems"][:10]:
                self.w("  ! %s：%s" % (k, rel))
            if r["problems"]:
                messagebox.showwarning("校验结果", msg + "\n\n有问题，详见日志。")
            else:
                messagebox.showinfo("校验结果", msg + "\n\n备份完整，可以放心。")

        self.run(job, "正在校验（逐个算 SHA-256）", done)

    def do_restore(self):
        arc = self.var_arc.get().strip()
        if not arc:
            messagebox.showinfo("提示", "先选一个备份目录或 zip。")
            return
        if not messagebox.askyesno(
                "确认恢复",
                "恢复会用备份里的数据覆盖本机白板应用的本地库。\n\n"
                "· 请先完全退出 Microsoft Whiteboard（任务栏也要退干净）\n"
                "· 工具会先把现有数据另存一份 .pre-restore-时间戳\n\n继续吗？"):
            return

        def job(log):
            return mswb.do_restore(arc, yes=True, force=False, progress=log)

        def done(r):
            for x in r:
                self.w("✓ %s → %s（%d 个文件）" % (x["store"], x["dest"], x["files"]))
            messagebox.showinfo("恢复完成", "已恢复。若白板应用还显示旧内容，彻底退出后重开。")

        self.run(job, "正在恢复", done)

    # ---------------- ② 本地库 ----------------
    def _build_store(self):
        f = self.tab_store
        ttk.Label(f, text="解析白板应用的本地库（只读）", font=FONT_B).pack(anchor="w")
        ttk.Label(f, text="本地库是 LevelDB：键值记录 + 一堆以 X 开头的图片文件。"
                         "工具自己实现了解析器，不依赖微软的 DLL，也不会改动原库。",
                  style="Hint.TLabel").pack(anchor="w", pady=(2, 8))

        row = ttk.Frame(f)
        row.pack(fill="x")
        ttk.Label(row, text="库目录：").pack(side="left")
        ttk.Button(row, text="刷新", width=8, command=self.fill_stores).pack(side="right")
        ttk.Button(row, text="浏览…", width=8, command=self.pick_store).pack(side="right", padx=6)
        self.var_store = tk.StringVar()
        self.cb_store = ttk.Combobox(row, textvariable=self.var_store)
        self.cb_store.pack(side="left", fill="x", expand=True, padx=6)

        row2 = ttk.Frame(f)
        row2.pack(fill="x", pady=8)
        ttk.Button(row2, text="只看统计", command=self.store_stats).pack(side="left")
        ttk.Button(row2, text="导出（键值 + 文本 + 图片资产）", style="Accent.TButton",
                   command=self.store_dump).pack(side="left", padx=8)
        ttk.Button(row2, text="打开导出目录", command=self.open_export_dir).pack(side="left")

        self.txt_store = tk.Text(f, height=18, wrap="word", font=("Consolas", 9),
                                 bg="#ffffff", relief="solid", borderwidth=1, padx=10, pady=8)
        self.txt_store.pack(fill="both", expand=True, pady=(6, 0))
        self.export_dir = None
        self.fill_stores()

    def fill_stores(self):
        vals = ["%s  |  %s" % (s["package"] + "\\" + s["name"], s["path"]) for s in mswb.find_stores()]
        self.cb_store["values"] = vals
        if vals and not self.var_store.get():
            self.var_store.set(vals[0])

    def pick_store(self):
        d = filedialog.askdirectory(title="选择 SURFACE-* 本地库目录")
        if d:
            self.var_store.set(d)

    def _store_path(self):
        v = self.var_store.get().strip()
        if "  |  " in v:
            v = v.split("  |  ")[-1]
        return v

    def store_stats(self):
        p = self._store_path()
        if not os.path.isdir(p):
            messagebox.showinfo("提示", "请先选择一个存在的库目录。")
            return

        def job(log):
            kv = mswb.read_leveldb(p)
            return kv

        def done(kv):
            total = sum(len(v) for v in kv.values())
            sizes = sorted(((len(v), k.hex()) for k, v in kv.items()), reverse=True)[:10]
            lines = ["库目录：%s" % p,
                     "键数量：%d" % len(kv),
                     "值总字节：%s" % mswb.human_size(total),
                     "",
                     "最大的 10 条记录："]
            for n, k in sizes:
                lines.append("  %10s  key=%s" % (mswb.human_size(n), k))
            self.txt_store.delete("1.0", "end")
            self.txt_store.insert("end", "\n".join(lines))

        self.run(job, "正在读 LevelDB", done)

    def store_dump(self):
        p = self._store_path()
        if not os.path.isdir(p):
            messagebox.showinfo("提示", "请先选择一个存在的库目录。")
            return

        def job(log):
            return mswb.do_dump(p, None, progress=log)

        def done(st):
            self.export_dir = st["out"]
            self.txt_store.delete("1.0", "end")
            self.txt_store.insert("end", json.dumps(st, ensure_ascii=False, indent=2)[:4000])
            messagebox.showinfo("导出完成", "已导出到：\n%s\n\n键 %d 个，文本 %d 条，图片资产 %d 个。"
                                % (st["out"], st["keys"], st["texts"], st["assets"]))

        self.run(job, "正在导出本地库（键值可能很多，稍等）", done)

    def open_export_dir(self):
        if self.export_dir and os.path.isdir(self.export_dir):
            os.startfile(self.export_dir)
        else:
            messagebox.showinfo("提示", "还没有导出过，或目录已不存在。")

    # ---------------- ③ 白板文件 ----------------
    def _build_file(self):
        f = self.tab_file
        ttk.Label(f, text="打开 .whiteboard 文件", font=FONT_B).pack(anchor="w")
        ttk.Label(f, text="先甄别再分析：官方应用没有文件导入导出，磁盘上的 .whiteboard 未必是真的。"
                         "本工具按结构判定它是原生容器、自造合成，还是空壳/损坏。",
                  style="Hint.TLabel").pack(anchor="w", pady=(2, 8))

        row = ttk.Frame(f)
        row.pack(fill="x")
        self.var_file = tk.StringVar()
        ttk.Entry(row, textvariable=self.var_file).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="浏览…", command=self.pick_board).pack(side="left", padx=6)

        row2 = ttk.Frame(f)
        row2.pack(fill="x", pady=8)
        ttk.Button(row2, text="甄别真伪", style="Accent.TButton",
                   command=self.file_check).pack(side="left")
        ttk.Button(row2, text="结构明细", command=self.file_info).pack(side="left", padx=8)
        ttk.Button(row2, text="导出全部（JSON / 报告 / SVG）",
                   command=self.file_export).pack(side="left")
        ttk.Button(row2, text="渲染预览图", command=self.file_preview).pack(side="left", padx=8)
        ttk.Button(row2, text="重建 .whiteboard", command=self.file_rebuild).pack(side="left")

        self.txt_file = tk.Text(f, height=18, wrap="none", font=("Consolas", 9),
                                bg="#ffffff", relief="solid", borderwidth=1, padx=10, pady=8)
        sb = ttk.Scrollbar(f, command=self.txt_file.yview)
        self.txt_file.configure(yscrollcommand=sb.set)
        self.txt_file.pack(side="left", fill="both", expand=True, pady=(6, 0))
        sb.pack(side="right", fill="y", pady=(6, 0))

    def pick_board(self):
        p = filedialog.askopenfilename(
            title="选择白板文件",
            filetypes=[("微软白板", "*.whiteboard"), ("全部文件", "*.*")])
        if p:
            self.var_file.set(p)

    def _file(self):
        p = self.var_file.get().strip().strip('"')
        if not os.path.isfile(p):
            messagebox.showinfo("提示", "请先选一个存在的白板文件。")
            return None
        return p

    def file_check(self):
        p = self._file()
        if not p:
            return

        def job(log):
            return mswb.classify_board_file(p)

        def done(r):
            self.txt_file.delete("1.0", "end")
            self.txt_file.insert("end", "判定：%s\n\n" % r["verdict_text"])
            for e in r["evidence"]:
                self.txt_file.insert("end", "· %s\n" % e)
            if r["texts"]:
                self.txt_file.insert("end", "\n文本：%s\n" % " / ".join(r["texts"]))
            if r["verdict"] == "synthetic":
                self.txt_file.insert(
                    "end", "\n含义：结构合规，但画布对象不是应用导出的原生对象，"
                           "官方应用读不到它的几何。\n")
            self.w("甄别 %s → %s" % (os.path.basename(p), r["verdict"]))

        self.run(job, "正在甄别", done)

    def file_info(self):
        p = self._file()
        if not p:
            return

        def job(log):
            return mswb.Whiteboard(p).summary_info()

        def done(info):
            self.txt_file.delete("1.0", "end")
            self.txt_file.insert("end", json.dumps(info, ensure_ascii=False, indent=2))

        self.run(job, "正在分析", done)

    def file_export(self):
        p = self._file()
        if not p:
            return
        out = filedialog.askdirectory(title="导出到哪个文件夹")
        if not out:
            return

        def job(log):
            return export_any(p, out, log)

        def done(paths):
            self.w("✓ 导出 %d 个文件到 %s" % (len(paths), out))
            for x in paths:
                self.w("  " + x)
            if messagebox.askyesno("导出完成", "已导出 %d 个文件到：\n%s\n\n现在打开文件夹吗？"
                                    % (len(paths), out)):
                os.startfile(out)

        self.run(job, "正在导出", done)

    def file_preview(self):
        p = self._file()
        if not p:
            return

        def job(log):
            tmp = os.path.join(os.environ.get("TEMP", os.path.expanduser("~")), "mswb_preview")
            os.makedirs(tmp, exist_ok=True)
            return export_svg_of(p, tmp, log)

        def done(svg):
            if not svg:
                messagebox.showinfo("预览", "这个文件没有可渲染的几何内容。")
                return
            png = svg[:-4] + ".png"
            ok, msg = mswb.svg_to_png(svg, png, 1400, 1000)
            if ok:
                os.startfile(png)
            else:
                os.startfile(svg)

        self.run(job, "正在生成预览", done)

    def file_rebuild(self):
        p = self._file()
        if not p or not p.lower().endswith(".whiteboard"):
            messagebox.showinfo("提示", "只有 .whiteboard 可以重建。")
            return
        out = filedialog.asksaveasfilename(title="另存为", defaultextension=".whiteboard",
                                           filetypes=[("微软白板", "*.whiteboard")])
        if not out:
            return

        def job(log):
            wb = mswb.Whiteboard(p)
            with open(out, "wb") as f:
                f.write(wb.rebuild_bytes())
            wb2 = mswb.Whiteboard(out)
            same = json.dumps(wb.data, sort_keys=True, ensure_ascii=False) == \
                json.dumps(wb2.data, sort_keys=True, ensure_ascii=False)
            return out, same

        def done(r):
            out, same = r
            messagebox.showinfo("重建完成", "%s\n\n往返一致性：%s"
                                % (out, "通过（内容零丢失）" if same else "不一致，请反馈"))

        self.run(job, "正在重建", done)

    # ---------------- ④ 迁移包 ----------------
    def _build_conv(self):
        f = self.tab_conv
        ttk.Label(f, text="迁移包：把一台机器的白板状态搬到另一台", font=FONT_B).pack(anchor="w")
        ttk.Label(f, text="官方应用没有“导出/导入”按钮，所以这里把整库快照打成一个 .mswbpack："
                         "换机、重装、换硬盘时，先展开校验，再写回本机。",
                  style="Hint.TLabel").pack(anchor="w", pady=(2, 10))

        box = ttk.LabelFrame(f, text="① 打包（在这台机器上）", padding=10)
        box.pack(fill="x")
        r1 = ttk.Frame(box)
        r1.pack(fill="x")
        ttk.Label(r1, text="备份目录/zip：", width=12).pack(side="left")
        self.var_pack_src = tk.StringVar()
        ttk.Entry(r1, textvariable=self.var_pack_src).pack(side="left", fill="x", expand=True)
        ttk.Button(r1, text="用上面选的备份", command=self.use_arc).pack(side="left", padx=6)
        ttk.Button(r1, text="浏览…", command=self.pick_archive_for_pack).pack(side="left")
        r2 = ttk.Frame(box)
        r2.pack(fill="x", pady=(8, 0))
        ttk.Button(r2, text="打包成 .mswbpack…", style="Accent.TButton",
                   command=self.do_pack).pack(side="left")
        ttk.Label(r2, text="包里有逐文件 SHA-256，换机后可自证完整",
                  style="Hint.TLabel").pack(side="left", padx=10)

        box2 = ttk.LabelFrame(f, text="② 展开（在那台机器上）", padding=10)
        box2.pack(fill="x", pady=12)
        r3 = ttk.Frame(box2)
        r3.pack(fill="x")
        ttk.Label(r3, text="迁移包：", width=12).pack(side="left")
        self.var_unpack_src = tk.StringVar()
        ttk.Entry(r3, textvariable=self.var_unpack_src).pack(side="left", fill="x", expand=True)
        ttk.Button(r3, text="浏览…", command=self.pick_pack).pack(side="left", padx=6)
        r4 = ttk.Frame(box2)
        r4.pack(fill="x", pady=(8, 0))
        ttk.Button(r4, text="展开并校验…", style="Accent.TButton",
                   command=self.do_unpack).pack(side="left")
        ttk.Label(r4, text="展开后会逐个文件比对 SHA-256，全通过再让你恢复",
                  style="Hint.TLabel").pack(side="left", padx=10)

        tip = ("顺序（换机器）：\n"
               "1. 旧机：立即备份 → 打包成 .mswbpack，拷到 U 盘/网盘\n"
               "2. 新机：装好微软白板并至少打开一次（生成同名本地库目录）→ 完全退出\n"
               "3. 新机：展开并校验 → 写着“完好 N / 不符 0 / 缺失 0” → 再点①页的“恢复”\n"
               "4. 重开微软白板，看板子是否回来；工具会先把新机原数据另存 .pre-restore-时间戳\n\n"
               "注意：白板列表本身来自微软云端。恢复只还原本地缓存，云端若已是新状态，"
               "应用可能再次以云端为准——这也是它没有“导入”功能的原因。")
        ttk.Label(f, text=tip, style="Hint.TLabel", justify="left").pack(anchor="w", pady=10)

    def use_arc(self):
        p = self.var_arc.get().strip()
        if p:
            self.var_pack_src.set(p)

    def pick_archive_for_pack(self):
        p = filedialog.askopenfilename(
            title="选择备份（zip 或 manifest.json）",
            filetypes=[("备份 zip", "*.zip"), ("manifest.json", "manifest.json"),
                       ("全部文件", "*.*")])
        if not p:
            return
        if os.path.basename(p).lower() == "manifest.json":
            p = os.path.dirname(p)
        self.var_pack_src.set(p)

    def pick_pack(self):
        p = filedialog.askopenfilename(title="选择迁移包",
                                       filetypes=[("迁移包", "*.mswbpack"), ("全部文件", "*.*")])
        if p:
            self.var_unpack_src.set(p)

    def do_pack(self):
        arc = self.var_pack_src.get().strip().strip('"')
        if not arc:
            messagebox.showinfo("提示", "先选一个备份目录或 zip。")
            return
        out = filedialog.asksaveasfilename(title="保存迁移包", defaultextension=".mswbpack",
                                           filetypes=[("迁移包", "*.mswbpack")])
        if not out:
            return

        def job(log):
            return mswb.do_pack(arc, out, progress=log)

        def done(p):
            self.w("✓ 迁移包：%s（%s）" % (p, mswb.human_size(os.path.getsize(p))))
            messagebox.showinfo("打包完成", "%s\n\n%s" % (p, mswb.human_size(os.path.getsize(p))))

        self.run(job, "正在打包", done)

    def do_unpack(self):
        pack = self.var_unpack_src.get().strip().strip('"')
        if not pack:
            messagebox.showinfo("提示", "先选一个 .mswbpack。")
            return

        def job(log):
            return mswb.do_unpack(pack, progress=log)

        def done(r):
            root, v = r
            msg = "展开到：%s\n\n完好 %d　不符 %d　缺失 %d" % (
                root, v["ok"], v["bad"], v["missing"])
            if v["missing"] or v["bad"]:
                messagebox.showwarning("校验不通过", msg + "\n\n包不完整，别拿去恢复。")
            else:
                messagebox.showinfo("校验通过", msg + "\n\n可以到①页用这个目录做恢复。")
                self.var_arc.set(root)

        self.run(job, "正在展开并校验", done)

    # ---------------- 说明 ----------------


ABOUT = """MSWB 存档工具 v%s
微软白板存档 · 备份 / 校验 / 迁移 / 甄别

一、先说清楚这台机器上的三个事实（都实测过）
   1. 官方「Microsoft Whiteboard」（本机 20.11214 版）**没有任何文件式的导入/导出**：
      AppxManifest 里没有 .whiteboard 的文件关联，程序里也搜不到 .whiteboard 的读写路径。
      它的白板只存在两处：应用本地库（LevelDB 原生对象库 + 图片资产）和微软云端。
   2. 所以“把官方白板导出、再导回官方白板”在现实中只有一个可靠形态：
      **把本地库整库快照下来，再整库写回**（同机回滚 / 换机迁移）。这就是本工具的①和④。
   3. 磁盘上的 .whiteboard 文件属于**另一代产品**（Fluid 容器，web 版在用），
      本机的 UWP 应用读不了它。自己用生成器造出来的 .whiteboard 也属于这一类，
      格式合规但对象不是应用导出的原生对象——第③页会明确标成“合成”。

二、备份里有什么
   store/   应用本地库（LevelDB 键值库 + 以 X 开头的图片资产），逐字节复制
   boards/  磁盘上找到的 .whiteboard 文件（不是官方产物，仅作留档）
   manifest.json   每个文件的来源路径、大小、修改时间、SHA-256
   index.json      汇总信息
   迁移包 .mswbpack 就是上面这一坨压成单文件，附同样的校验清单。

三、为什么能读微软的私有格式（读得了 ≠ 能改）
   .whiteboard 是微软 Fluid 框架的容器文件（ODSP 快照）：
     { id, trees:[{entries}], blobs:[{content(base64), encoding}], ops }
   白板内容在 blobs 里那个 header blob 中，base64 解码后是 SharedTree 快照（0.0.2）：
     { version, currentTree:{definition, identifier, traits, payload}, edits }
   容器、树、对象数量、文本、内嵌图片都能无损读出，也能原样重建（往返一致）。
   但**画布对象的几何**（KernelMain/Sqink 等内核子结构）没有公开 schema，
   所以本工具不会假装能把任意 .whiteboard 渲染成图。

四、诚实的边界
   · 不做“假装成功”：不能转的会直接说不能转，不生成打不开的文件糊弄人。
   · 恢复会覆盖本地库，所以每次恢复前自动另存 .pre-restore-时间戳。
   · 白板列表过去由云端主导。个人版云同步停掉之后，本地库很可能就是唯一数据源；
     但这一条我没法在本机验证——官方应用现在停在“登录以使用”页面，进不去。
   · ⑤ 融合：把另一份存档里“这台机器没有的对象”追加进库的日志（LevelDB journal），
     对象并集完整、逐对象可核对。但**应用如何把对象组织成“白板列表”没有公开 schema**，
     所以“两边板子是否都出现在列表里”必须在目标机上打开应用亲眼确认；
     不成就用备份回退（每次融合前都自动留 .pre-restore-时间戳，两侧原存档也从不改动）。
   · SVG 进官方应用：官方没有 SVG 通道，能走的是「插入 → 图片」；
     本工具第③页旁边的 `mswb svg` 命令可把 SVG 渲成高分辨率 PNG 供插入。
     想要“可编辑墨迹”，只能靠应用内的图像转墨迹（存在 ConvertImageToInk 命令），
     这一步本工具不伪造。

五、关于 .zclboard
   那是另一款白板（银河白板 / ZCL）的自有存档，与微软格式无关。本工具一律不读、不备份、不转。

六、命令行
   图形界面能做的事，命令行都能做，方便写脚本：
     mswb scan / backup / verify / restore / pack / unpack / dump / check / info / export / build / svg / selftest
""" % mswb.VERSION


# ---------------------------------------------------------------------------
# 一键页用的小工具
# ---------------------------------------------------------------------------
NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def fmt_time(ts):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def whiteboard_running():
    try:
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq WhiteboardWRT.exe", "/NH"],
                           capture_output=True, text=True, timeout=15,
                           creationflags=NO_WINDOW)
        return "WhiteboardWRT" in (r.stdout or "")
    except Exception:  # noqa: BLE001
        return False


def close_whiteboard():
    """结束白板进程，返回是否已退干净。"""
    try:
        subprocess.run(["taskkill", "/IM", "WhiteboardWRT.exe", "/F"],
                       capture_output=True, timeout=20, creationflags=NO_WINDOW)
    except Exception:  # noqa: BLE001
        pass
    for _ in range(20):
        if not whiteboard_running():
            return True
        time.sleep(0.3)
    return not whiteboard_running()


def list_local_backups():
    """默认备份目录里的所有存档，按时间从新到旧。目录优先，同名 zip 不重复列。"""
    root = mswb.default_out_dir()
    out, stems = [], set()
    if not os.path.isdir(root):
        return out
    try:
        names = os.listdir(root)
    except OSError:
        return out
    for n in names:
        p = os.path.join(root, n)
        low = n.lower()
        if not (low.startswith("mswb-backup-") or low.startswith("mswb-merged-")):
            continue
        if os.path.isdir(p) and os.path.isfile(os.path.join(p, mswb.MANIFEST_NAME)):
            kind = "目录"
            stems.add(os.path.splitext(n)[0].lower())
        elif n.lower().endswith(".zip"):
            kind = "zip"
        else:
            continue
        try:
            mt = int(os.stat(p).st_mtime)
        except OSError:
            continue
        files = bytes_ = 0
        if kind == "目录":
            try:
                with open(os.path.join(p, mswb.INDEX_NAME), encoding="utf-8") as f:
                    j = json.load(f)
                files, bytes_ = j.get("files", 0), j.get("bytes", 0)
            except Exception:  # noqa: BLE001
                pass
        out.append({"path": p, "kind": kind, "mtime": mt, "files": files, "bytes": bytes_})
    out = [x for x in out
           if not (x["kind"] == "zip"
                   and os.path.splitext(os.path.basename(x["path"]))[0].lower() in stems)]
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out


# ---------------------------------------------------------------------------
# 供界面调用的动作
# ---------------------------------------------------------------------------
def export_any(path, outdir, log):
    """导出白板文件的全部可导出内容，返回生成的文件列表。"""
    stem = os.path.splitext(os.path.basename(path))[0]
    made = []
    wb = mswb.Whiteboard(path)
    ir = os.path.join(outdir, stem + ".board.json")
    with open(ir, "w", encoding="utf-8") as f:
        json.dump(wb.export_ir(), f, ensure_ascii=False, indent=1)
    made.append(ir)
    rep = os.path.join(outdir, stem + ".report.md")
    with open(rep, "w", encoding="utf-8") as f:
        f.write(mswb.render_report(wb.summary_info(), wb))
    made.append(rep)
    svg = wb.export_svg()
    if svg:
        sp = os.path.join(outdir, stem + ".svg")
        with open(sp, "w", encoding="utf-8") as f:
            f.write(svg)
        made.append(sp)
    txts = wb.text_content()
    if txts:
        tp = os.path.join(outdir, stem + ".strings.txt")
        with open(tp, "w", encoding="utf-8") as f:
            f.write("\n".join(txts))
        made.append(tp)
    for bid, kind, raw in wb.media():
        mp = os.path.join(outdir, "%s-%s.%s" % (stem, bid[:8], kind))
        with open(mp, "wb") as f:
            f.write(raw)
        made.append(mp)
    return made


def export_svg_of(path, outdir, log):
    stem = os.path.splitext(os.path.basename(path))[0]
    out = os.path.join(outdir, stem + ".svg")
    svg = mswb.Whiteboard(path).export_svg()
    if not svg:
        return None
    with open(out, "w", encoding="utf-8") as f:
        f.write(svg)
    return out


def main():
    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()
