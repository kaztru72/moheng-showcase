# -*- coding: utf-8 -*-
"""影片合併工具：點選多支影片 → 依順序無縫合併成一個新檔
- 同規格影片：串流複製（零轉檔、零畫質損失、秒完成）
- 不同規格影片：自動以第一支為基準統一規格（解析度/幀率/音訊）後拼接
"""
import os
import sys
import json
import re
import queue
import shutil
import subprocess
import threading
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

try:
    import windnd
    _HAS_WINDND = True
except Exception:
    _HAS_WINDND = False   # 沒 windnd 就只能手動新增

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

_DROP_HOOK_KEEPALIVE = []   # 防回呼被 GC 回收（掛鉤存活期間必持參照）


def _hook_dropfiles_unicode(tkwindow_or_hwnd, func):
    """自製寬字元拖放掛鉤：
    windnd 預設走 ANSI（DragQueryFile＋Big5 解碼），路徑含 Big5 以外字元
    （簡體字等）會變成「?」→ ffprobe 找不到檔 →「無法讀取」。
    改用 DragQueryFileW 直接取 Unicode 路徑，緩衝 32768 字兼顧超長路徑。
    失敗時擲例外，由呼叫端退回 windnd（force_unicode=True）。"""
    import ctypes
    from ctypes import wintypes

    WM_DROPFILES = 0x233
    GWL_WNDPROC = -4

    hwnd = tkwindow_or_hwnd.winfo_id() if getattr(tkwindow_or_hwnd, "winfo_id", None) \
        else tkwindow_or_hwnd

    user32 = ctypes.windll.user32
    shell32 = ctypes.windll.shell32
    shell32.DragQueryFileW.argtypes = [wintypes.WPARAM, wintypes.UINT,
                                       wintypes.LPWSTR, wintypes.UINT]
    shell32.DragQueryFileW.restype = wintypes.UINT
    shell32.DragFinish.argtypes = [wintypes.WPARAM]

    try:
        get_ptr = user32.GetWindowLongPtrW
        set_ptr = user32.SetWindowLongPtrW
    except AttributeError:   # 32 位元 Python 沒有 Ptr 版
        get_ptr = user32.GetWindowLongW
        set_ptr = user32.SetWindowLongW
    # 必要步驟：DragAcceptFiles 沒開＝系統不會投遞 WM_DROPFILES
    # （滑鼠拖曳會顯示禁止游標、什麼都不會發生）。
    # 注意：以 PostMessage 合成訊息的測試會繞過此檢查（假綠燈），
    # 驗證拖拽必須走真實使用者操作路徑。
    shell32.DragAcceptFiles(hwnd, True)
    get_ptr.argtypes = [ctypes.c_ssize_t, ctypes.c_int]
    get_ptr.restype = ctypes.c_ssize_t
    set_ptr.argtypes = [ctypes.c_ssize_t, ctypes.c_int, ctypes.c_ssize_t]
    set_ptr.restype = ctypes.c_ssize_t

    WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_ssize_t,
                                 ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t)

    old_proc = get_ptr(hwnd, GWL_WNDPROC)

    def wnd_proc(h, msg, wp, lp):
        if msg == WM_DROPFILES:
            count = shell32.DragQueryFileW(wp, 0xFFFFFFFF, None, 0)
            buf = ctypes.create_unicode_buffer(32768)
            files = []
            for i in range(count):
                shell32.DragQueryFileW(wp, i, buf, len(buf))
                files.append(buf.value)
            try:
                func(files)
            except Exception:
                pass   # WNDPROC 內擲例外會整包崩掉，一切吞掉（UI 交給佇列輪詢）
            shell32.DragFinish(wp)
            return 0
        return user32.CallWindowProcW(
            ctypes.c_ssize_t(old_proc), ctypes.c_ssize_t(h), ctypes.c_uint(msg),
            ctypes.c_size_t(wp), ctypes.c_ssize_t(lp))

    new_proc = WNDPROC(wnd_proc)
    _DROP_HOOK_KEEPALIVE.append(new_proc)
    proc_addr = ctypes.cast(new_proc, ctypes.c_void_p).value
    set_ptr(hwnd, GWL_WNDPROC, proc_addr)


def base_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".ts", ".m4v", ".flv", ".wmv"}

TOOLS = os.path.join(base_dir(), "tools")
FFMPEG = os.path.join(TOOLS, "ffmpeg.exe")
FFPROBE = os.path.join(TOOLS, "ffprobe.exe")
if not os.path.exists(FFMPEG):
    FFMPEG = "ffmpeg"
    FFPROBE = "ffprobe"


def run_cmd(args):
    p = subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", creationflags=CREATE_NO_WINDOW)
    return p.returncode, p.stdout, p.stderr


def probe(path):
    """回傳影片摘要 dict"""
    code, out, err = run_cmd([FFPROBE, "-v", "quiet", "-print_format", "json",
                              "-show_streams", "-show_entries", "format=duration",
                              path])
    if code != 0:
        raise RuntimeError("無法讀取：%s\n%s" % (os.path.basename(path), err[:200]))
    j = json.loads(out)
    v = a = None
    for s in j.get("streams", []):
        if v is None and s.get("codec_type") == "video":
            v = {"codec": s.get("codec_name"), "w": s.get("width"), "h": s.get("height"),
                 "pix_fmt": s.get("pix_fmt"), "fps": s.get("r_frame_rate", "30/1")}
        if a is None and s.get("codec_type") == "audio":
            a = {"codec": s.get("codec_name"), "sr": s.get("sample_rate"),
                 "ch": s.get("channels", 2)}
    dur = float(j.get("format", {}).get("duration", 0) or 0)
    return {"v": v, "a": a, "dur": dur}


def fps_num(fps_str):
    try:
        n, d = fps_str.split("/")
        return round(int(n) / int(d), 3)
    except Exception:
        return 30.0


def same_specs(metas):
    v0, a0 = metas[0]["v"], metas[0]["a"]
    for m in metas[1:]:
        if not m["v"] or not v0:
            return False
        if (m["v"]["codec"], m["v"]["w"], m["v"]["h"], m["v"].get("pix_fmt"),
            fps_num(m["v"]["fps"])) != \
           (v0["codec"], v0["w"], v0["h"], v0.get("pix_fmt"), fps_num(v0["fps"])):
            return False
        ka = (m["a"] or {}).get("codec"), (m["a"] or {}).get("sr")
        kb = (a0 or {}).get("codec"), (a0 or {}).get("sr")
        if ka != kb:
            return False
    return True


def make_list_file(paths, workdir):
    lst = os.path.join(workdir, "concat_list.txt")
    with open(lst, "w", encoding="utf-8") as f:
        for p in paths:
            f.write("file '%s'\n" % p.replace("\\", "/").replace("'", "'\\''"))
    return lst


class App:
    def __init__(self, root):
        self.root = root
        root.title("影片無縫合併工具")
        root.geometry("640x520")
        root.minsize(560, 460)
        self.paths = []
        self.custom_order = []   # 自訂順序基準＝拖入順序＋手動上下移結果
        self.durations = {}      # 時長快取 {path: 秒}
        self.sort_mode = None    # None/custom/name/dur
        self.sort_desc = False
        self.running = False

        f_top = ttk.Frame(root, padding=8)
        f_top.pack(fill="x")
        ttk.Button(f_top, text="＋ 新增影片", command=self.add_files).pack(side="left")
        ttk.Button(f_top, text="↑ 上移", width=8, command=lambda: self.move(-1)).pack(side="left", padx=4)
        ttk.Button(f_top, text="↓ 下移", width=8, command=lambda: self.move(1)).pack(side="left", padx=4)
        ttk.Button(f_top, text="✕ 移除選取", command=self.remove_sel).pack(side="left", padx=4)
        ttk.Button(f_top, text="清空", command=self.clear).pack(side="left", padx=4)

        f_sort = ttk.Frame(root, padding=(10, 0))
        f_sort.pack(fill="x")
        ttk.Label(f_sort, text="排序：").pack(side="left")
        self.btn_order_custom = ttk.Button(f_sort, text="自訂", width=7, command=self.sort_custom)
        self.btn_order_name = ttk.Button(f_sort, text="檔名", width=7, command=self.sort_name)
        self.btn_order_dur = ttk.Button(f_sort, text="時長", width=7, command=self.sort_dur)
        self.btn_order_custom.pack(side="left", padx=(6, 2))
        self.btn_order_name.pack(side="left", padx=2)
        self.btn_order_dur.pack(side="left", padx=2)
        self._mark_sort()

        ttk.Label(root, text="合併順序（由上到下）：", padding=(10, 4)).pack(anchor="w")
        self.listbox = tk.Listbox(root, selectmode="extended", font=("Microsoft JhengHei", 11))
        self.listbox.pack(fill="both", expand=True, padx=10)

        f_out = ttk.Frame(root, padding=(10, 6))
        f_out.pack(fill="x")
        ttk.Label(f_out, text="輸出檔案：").pack(side="left")
        self.out_var = tk.StringVar()
        ttk.Entry(f_out, textvariable=self.out_var).pack(side="left", fill="x", expand=True)
        ttk.Button(f_out, text="瀏覽…", command=self.pick_out).pack(side="left", padx=4)

        self.progress = ttk.Progressbar(root, maximum=100)
        self.progress.pack(fill="x", padx=10, pady=4)
        self.status = ttk.Label(root, text="請先新增要合併的影片（順序＝清單由上到下）",
                                padding=(10, 2), wraplength=600, justify="left")
        self.status.pack(anchor="w")
        f_go = ttk.Frame(root)
        f_go.pack(pady=8)
        self.btn_go = ttk.Button(f_go, text="🎬 正常合併",
                                 command=lambda: self.go("x264"))
        self.btn_go.pack(side="left", ipadx=14, ipady=4)
        self.btn_fast = ttk.Button(f_go, text="⚡ 快速合併",
                                   command=lambda: self.go("nvenc"))
        self.btn_fast.pack(side="left", padx=(8, 0), ipadx=14, ipady=4)
        ttk.Label(root, text="⚡ 快速合併＝顯卡硬編・速度數倍・檔案略大",
                  foreground="#777777").pack()
        self.has_nvenc = None
        threading.Thread(target=self._detect_nvenc, daemon=True).start()

        self._drop_q = queue.Queue()
        hooked = False
        try:
            _hook_dropfiles_unicode(self.root, self.on_drop)   # 首選：寬字元自製掛鉤
            hooked = True
        except Exception:
            hooked = False
        if not hooked and _HAS_WINDND:
            windnd.hook_dropfiles(self.root, func=self.on_drop, force_unicode=True)
            hooked = True
        if hooked:
            self._poll_drop()
            self.status.config(text="可把影片檔直接拖進這個視窗，或按上方「＋ 新增影片」")

    # ---- GPU 偵測 ----
    def _detect_nvenc(self):
        """偵測 NVIDIA 顯卡；任何意外一律當無卡，快速模式隱藏"""
        ok = False
        try:
            exe = shutil.which("nvidia-smi") or r"C:\Windows\System32\nvidia-smi.exe"
            if exe and os.path.exists(exe):
                p = subprocess.run([exe], capture_output=True, text=True,
                                   errors="replace", creationflags=CREATE_NO_WINDOW,
                                   timeout=8)
                ok = (p.returncode == 0 and "NVIDIA" in (p.stdout or ""))
        except Exception:
            ok = False
        self.root.after(0, lambda: self._nvenc_ready(ok))

    def _nvenc_ready(self, ok):
        self.has_nvenc = ok
        if not ok:
            self.btn_fast.pack_forget()   # 對外發佈時，無卡機器不會看到死按鈕

    # ---- 清單操作 ----
    def add_files(self):
        fs = filedialog.askopenfilenames(
            title="選擇要合併的影片（可多選）",
            filetypes=[("影片檔", "*.mp4 *.mov *.mkv *.avi *.webm *.ts *.m4v *.flv *.wmv"),
                       ("所有檔案", "*.*")])
        self._add(list(fs))

    def _add(self, new_paths):
        for f in new_paths:
            self.paths.append(f)
            self.listbox.insert("end", "%d. %s" % (len(self.paths), f))
        self.custom_order.extend(new_paths)
        # 已在排序模式時，新加入的檔也自動排入（時長缺的背景補讀）
        if self.sort_mode == "name":
            self.paths.sort(key=self._natural_key, reverse=self.sort_desc)
            self.refresh()
        elif self.sort_mode == "dur":
            self.paths.sort(key=lambda p: self.durations.get(p, float("inf")),
                            reverse=self.sort_desc)
            self.refresh()
            missing = [p for p in self.paths if p not in self.durations]
            if missing:
                threading.Thread(target=self._probe_durs, args=(missing,), daemon=True).start()
        if len(self.paths) and not self.out_var.get():
            d = os.path.dirname(self.paths[0])
            self.out_var.set(os.path.join(d, "合併輸出.mp4"))

    def on_drop(self, files):
        """windnd 回呼：在 WNDPROC 內同步執行，這裡絕不能碰 Tk，
        只把路徑放進佇列就返回，UI 交給 _poll_drop 更新"""
        try:
            for b in files:
                if isinstance(b, bytes):
                    p = b.decode("mbcs", "replace")   # ANSI（Big5）路徑
                else:
                    p = str(b)
                self._drop_q.put(p)
        except Exception:
            pass   # WNDPROC 內擲例外會整包崩掉，一切吞掉

    def _poll_drop(self):
        try:
            paths = []
            while True:
                paths.append(self._drop_q.get_nowait())
        except queue.Empty:
            pass
        if paths:
            vids = [p for p in paths if os.path.splitext(p)[1].lower() in VIDEO_EXTS]
            skipped = len(paths) - len(vids)
            if vids:
                self._add(vids)
            if skipped:
                self.status.config(text="已加入 %d 支影片；略過 %d 個非影片檔" % (len(vids), skipped))
            elif vids:
                self.status.config(text="已加入 %d 支影片" % len(vids))
        self.root.after(120, self._poll_drop)

    def move(self, d):
        sel = list(self.listbox.curselection())
        if not sel:
            return
        for i in sel:
            j = i + d
            if 0 <= j < len(self.paths):
                self.paths[i], self.paths[j] = self.paths[j], self.paths[i]
        self.custom_order = list(self.paths)   # 手動調整後，這就是新的自訂順序
        self.sort_mode = "custom"
        self.refresh()
        self._mark_sort()
        for i in sel:
            j = max(0, min(len(self.paths) - 1, i + d))
            self.listbox.selection_set(j)

    def remove_sel(self):
        sel = list(self.listbox.curselection())
        for i in reversed(sel):
            del self.paths[i]
        self.custom_order = list(self.paths)
        self.refresh()

    def clear(self):
        self.paths = []
        self.custom_order = []
        self.durations = {}
        self.sort_mode = None
        self.sort_desc = False
        self.refresh()
        self._mark_sort()

    # ---- 排序 ----
    def _natural_key(self, p):
        """自然排序鍵：數字段當整數比（XXX1 < XXX20 < XXX21）"""
        name = os.path.basename(p)
        return [int(s) if s.isdigit() else s.lower() for s in re.split(r"(\d+)", name)]

    def _mark_sort(self):
        """三顆排序鈕的狀態顯示：目前模式加箭頭（升降冪）"""
        labels = {"custom": "自訂", "name": "檔名", "dur": "時長"}
        for mode, btn in (("custom", self.btn_order_custom),
                          ("name", self.btn_order_name),
                          ("dur", self.btn_order_dur)):
            t = labels[mode]
            if self.sort_mode == mode:
                t += {"custom": " ●", "name": " ▼" if self.sort_desc else " ▲",
                      "dur": " ▼" if self.sort_desc else " ▲"}[mode]
            btn.config(text=t)

    def _apply_order(self, new_order, mode, desc=False):
        self.paths = list(new_order)   # custom_order 不動：它是「還原自訂」的唯一基準
        self.sort_mode = mode
        self.sort_desc = desc
        self.refresh()
        self._mark_sort()

    def sort_custom(self):
        if self.sort_mode != "custom" or self.sort_desc:
            self._apply_order(self.custom_order, "custom")
            self.status.config(text="已回到自訂順序（拖入＋手動調整）")

    def sort_name(self):
        if self.sort_mode == "name":
            self.sort_desc = not self.sort_desc
        else:
            self.sort_desc = False
        order = sorted(self.paths, key=self._natural_key, reverse=self.sort_desc)
        self._apply_order(order, "name", self.sort_desc)
        self.status.config(text="已按檔名排序（%s・數字自動對齊 XXX1<XXX20<XXX21）"
                           % ("9→1" if self.sort_desc else "1→9"))

    def sort_dur(self):
        if self.sort_mode == "dur" and all(p in self.durations for p in self.paths):
            self.sort_desc = not self.sort_desc
            order = sorted(self.paths, key=lambda p: self.durations.get(p, float("inf")),
                           reverse=self.sort_desc)
            self._apply_order(order, "dur", self.sort_desc)
            self.status.config(text="已按時長排序（%s）" % ("長→短" if self.sort_desc else "短→長"))
            return
        missing = [p for p in self.paths if p not in self.durations]
        if missing:
            self.status.config(text="讀取影片時長中…（%d 支）" % len(missing))
            threading.Thread(target=self._probe_durs, args=(missing,), daemon=True).start()
        else:
            self._dur_apply_first()

    def _probe_durs(self, missing):
        for p in missing:
            try:
                self.durations[p] = probe(p)["dur"]
            except Exception:
                self.durations[p] = float("inf")   # 讀不到的排最後
        self.root.after(0, self._dur_apply_first)

    def _dur_apply_first(self):
        if not self.paths:
            return
        self.sort_desc = False
        order = sorted(self.paths, key=lambda p: self.durations.get(p, float("inf")))
        self._apply_order(order, "dur", False)
        self.status.config(text="已按時長排序（短→長；再點一次變長→短）")

    def refresh(self):
        self.listbox.delete(0, "end")
        for i, f in enumerate(self.paths):
            self.listbox.insert("end", "%d. %s" % (i + 1, f))

    def pick_out(self):
        p = filedialog.asksaveasfilename(defaultextension=".mp4",
                                         filetypes=[("MP4", "*.mp4")])
        if p:
            self.out_var.set(p)

    def set_status(self, s):
        self.root.after(0, lambda: self.status.config(text=s))

    def set_prog(self, v):
        self.root.after(0, lambda: self.progress.config(value=v))

    # ---- 合併 ----
    def go(self, encoder="x264"):
        if self.running:
            return
        if len(self.paths) < 2:
            messagebox.showwarning("提示", "請先加入至少兩支影片")
            return
        out = self.out_var.get().strip()
        if not out:
            messagebox.showwarning("提示", "請設定輸出檔案位置")
            return
        if os.path.abspath(out) in [os.path.abspath(p) for p in self.paths]:
            messagebox.showwarning("提示", "輸出檔不能跟來源影片同一個檔案")
            return
        self.running = True
        self.btn_go.config(state="disabled")
        self.btn_fast.config(state="disabled")
        self.progress.config(value=0)
        threading.Thread(target=self.merge, args=(list(self.paths), out, encoder),
                         daemon=True).start()

    def merge(self, paths, out, encoder="x264"):
        try:
            self.set_status("分析影片規格中…")
            metas = [probe(p) for p in paths]
            total = sum(m["dur"] for m in metas)
            same = all(m["v"] for m in metas) and same_specs(metas)
            tmp_list = None
            if same:
                self.set_status("規格一致 → 串流複製模式（無損、極快）")
                tmp_list = make_list_file(paths, os.path.dirname(out) or ".")
                cmd = [FFMPEG, "-y", "-f", "concat", "-safe", "0", "-i", tmp_list,
                       "-c", "copy", "-movflags", "+faststart", out]
            else:
                v0, a0 = metas[0]["v"], metas[0]["a"] or {"codec": "aac", "sr": 48000, "ch": 2}
                w, h = v0["w"], v0["h"]
                fps = fps_num(v0["fps"])
                sr = int(a0.get("sr") or 48000)
                self.set_status("規格不同 → 統一規格模式（%dx%d @%s，轉檔中）" % (w, h, fps))
                cmd = [FFMPEG, "-y"]
                vfilters = []
                afilters = []
                n_audio = sum(1 for m in metas if m["a"])
                for i, p in enumerate(paths):
                    cmd += ["-i", p]
                    vfilters.append(
                        "[%d:v]scale=%d:%d:force_original_aspect_ratio=decrease,"
                        "pad=%d:%d:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=%s,format=yuv420p[v%d];"
                        % (i, w, h, w, h, fps, i))
                    if not n_audio:
                        continue   # 全員沒音軌：不碰音訊
                    if metas[i]["a"]:
                        afilters.append("[%d:a]aresample=%d[a%d];" % (i, sr, i))
                    else:
                        # 沒音軌的影片：補靜音（長度對齊該片，否則 concat 會卡住）
                        afilters.append(
                            "anullsrc=channel_layout=stereo:sample_rate=%d,"
                            "atrim=0:%.3f[a%d];" % (sr, max(0.1, metas[i]["dur"]), i))
                want_audio = n_audio > 0
                # concat 輸入順序必須是 [v0][a0][v1][a1]…（每段先視後音）
                if want_audio:
                    labels = "".join("[v%d][a%d]" % (i, i) for i in range(len(paths)))
                else:
                    labels = "".join("[v%d]" % i for i in range(len(paths)))
                fc = "".join(vfilters) + "".join(afilters) + labels + \
                    "concat=n=%d:v=1:a=%d" % (len(paths), 1 if want_audio else 0)
                if want_audio:
                    fc += "[v][a]"
                    cmd += ["-filter_complex", fc, "-map", "[v]", "-map", "[a]",
                            "-c:a", "aac", "-b:a", "192k"]
                else:
                    fc += "[v]"
                    cmd += ["-filter_complex", fc, "-map", "[v]"]
                if encoder == "nvenc":
                    cmd += ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr",
                            "-cq", "20", "-b:v", "0"]
                else:
                    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"]
                cmd += ["-movflags", "+faststart", out]
            self.set_status("合併中…（總長約 %.1f 秒）" % total)
            pat = re.compile(r"time=(\d+):(\d+):(\d+\.\d+)")
            p = subprocess.Popen(cmd, stderr=subprocess.PIPE, text=True,
                                 encoding="utf-8", errors="replace",
                                 creationflags=CREATE_NO_WINDOW)
            err_lines = []
            for line in p.stderr:
                m = pat.search(line)
                if m and total > 0:
                    t = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
                    self.set_prog(min(100, t / total * 100))
                if line.strip():
                    err_lines.append(line)
                    if len(err_lines) > 40:
                        err_lines.pop(0)
            p.wait()
            if tmp_list and os.path.exists(tmp_list):
                os.remove(tmp_list)
            if p.returncode == 0 and os.path.exists(out):
                mode = "無損複製" if same else (
                    "統一規格轉檔・NVENC" if encoder == "nvenc" else "統一規格轉檔")
                self._finish()
                self.set_prog(100)
                self.set_status("✅ 完成（%s）：%s" % (mode, out))
                self.root.after(0, lambda: messagebox.showinfo(
                    "完成", "合併成功！\n\n模式：%s\n輸出：%s" % (mode, out)))
            else:
                if encoder == "nvenc":
                    # NVENC 失敗（驅動舊/編碼器被佔用）：自動退回標準模式重試
                    self.set_status("NVENC 編碼失敗 → 自動改用標準模式重試…")
                    self.set_prog(0)
                    if tmp_list and os.path.exists(tmp_list):
                        os.remove(tmp_list)
                    self.merge(paths, out, "x264")
                else:
                    err = "合併失敗（錯誤碼 %d）\n\n%s" % (
                        p.returncode, "".join(err_lines[-14:]) or "（ffmpeg 沒有輸出訊息）")
                    self.set_status("❌ 合併失敗，詳見錯誤訊息")
                    self._finish()
                    self.root.after(0, lambda: messagebox.showerror("失敗", err))
        except Exception as e:
            msg = str(e)   # except 變數離開區塊就被刪，先抓字串
            self.set_status("❌ " + msg)
            self._finish()
            self.root.after(0, lambda msg=msg: messagebox.showerror("錯誤", msg))

    def _finish(self):
        self.running = False
        self.root.after(0, lambda: (self.btn_go.config(state="normal"),
                                    self.btn_fast.config(state="normal")))


if __name__ == "__main__":
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista")
    except Exception:
        pass
    App(root)
    root.mainloop()
