"""自定义鼠标连点器（带可视化配置界面）

功能：
- 自动读取本机屏幕分辨率
- 坐标支持两种模式：像素 / 屏幕百分比（百分比模式下，换分辨率后配置依然可用）
- 可配置多个点击点，每个点可设置点击次数和点击后等待时间
- 全局热键：F6 开始/停止，F8 捕获当前鼠标位置并添加到列表
- 支持保存 / 读取 JSON 配置
- 安全保护：运行时把鼠标快速移到屏幕任意角落可强制中断（PyAutoGUI failsafe）
"""
import ctypes
import json
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter import font as tkfont

# 必须在创建任何窗口之前设置 DPI 感知，否则高缩放比例下坐标会与真实分辨率不一致
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

import pyautogui  # noqa: E402
from pynput import keyboard  # noqa: E402

pyautogui.PAUSE = 0  # 取消 pyautogui 每次调用后的默认 0.1 秒停顿
pyautogui.FAILSAFE = True

HOTKEY_TOGGLE = keyboard.Key.f6
HOTKEY_CAPTURE = keyboard.Key.f8

MODE_PIXEL = "pixel"
MODE_PERCENT = "percent"


def screen_size():
    """返回当前主屏幕的真实分辨率 (宽, 高)。"""
    size = pyautogui.size()
    return int(size.width), int(size.height)


class ClickerApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("自定义连点器")
        self.root.resizable(False, False)

        self.points = []  # 每项: {"x": float, "y": float, "clicks": int, "delay": float}
        self.mode = MODE_PIXEL
        self.running = False
        self.stop_event = threading.Event()
        self.worker = None
        self.msg_queue = queue.Queue()
        self.capture_countdown = False

        self._build_ui()
        self._start_hotkey_listener()
        self.root.after(100, self._poll_queue)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        pad = {"padx": 6, "pady": 4}
        w, h = screen_size()
        # 高分屏缩放下，Treeview 行高/列宽、换行宽度等按像素写死的值需要手动放大
        scale = max(self.root.winfo_fpixels("1i") / 96.0, 1.0)
        font_height = tkfont.nametofont("TkDefaultFont").metrics("linespace")
        ttk.Style().configure("Treeview", rowheight=int(font_height + 8 * scale))
        self.status_wrap = int(560 * scale)

        # 分辨率与坐标模式
        top = ttk.LabelFrame(self.root, text="屏幕与坐标模式")
        top.grid(row=0, column=0, sticky="ew", **pad)
        self.res_var = tk.StringVar()
        ttk.Label(top, textvariable=self.res_var).grid(row=0, column=0, **pad)
        ttk.Button(top, text="刷新分辨率", command=self._refresh_resolution).grid(row=0, column=1, **pad)
        self.mode_var = tk.StringVar(value=MODE_PIXEL)
        ttk.Radiobutton(top, text="像素坐标", value=MODE_PIXEL, variable=self.mode_var,
                        command=self._on_mode_change).grid(row=0, column=2, **pad)
        ttk.Radiobutton(top, text="百分比坐标 (0-100)", value=MODE_PERCENT, variable=self.mode_var,
                        command=self._on_mode_change).grid(row=0, column=3, **pad)
        self._set_resolution_text(w, h)

        # 点击点列表
        mid = ttk.LabelFrame(self.root, text="点击点列表（按顺序执行）")
        mid.grid(row=1, column=0, sticky="ew", **pad)
        cols = ("idx", "x", "y", "clicks", "delay")
        self.tree = ttk.Treeview(mid, columns=cols, show="headings", height=8, selectmode="browse")
        for col, text, width in (("idx", "#", 40), ("x", "X", 90), ("y", "Y", 90),
                                 ("clicks", "点击次数", 90), ("delay", "点击后等待(秒)", 130)):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=int(width * scale), anchor="center")
        self.tree.grid(row=0, column=0, rowspan=6, **pad)
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        for i, (text, cmd) in enumerate((("上移", lambda: self._move_selected(-1)),
                                         ("下移", lambda: self._move_selected(1)),
                                         ("删除选中", self._delete_selected),
                                         ("清空列表", self._clear_points))):
            ttk.Button(mid, text=text, command=cmd, width=10).grid(row=i, column=1, **pad)

        # 编辑表单
        form = ttk.LabelFrame(self.root, text="添加 / 修改点击点")
        form.grid(row=2, column=0, sticky="ew", **pad)
        self.x_var = tk.StringVar(value="0")
        self.y_var = tk.StringVar(value="0")
        self.clicks_var = tk.StringVar(value="1")
        self.delay_var = tk.StringVar(value="1.0")
        self.x_label = ttk.Label(form, text="X:")
        self.y_label = ttk.Label(form, text="Y:")
        self.x_label.grid(row=0, column=0, **pad)
        ttk.Entry(form, textvariable=self.x_var, width=9).grid(row=0, column=1, **pad)
        self.y_label.grid(row=0, column=2, **pad)
        ttk.Entry(form, textvariable=self.y_var, width=9).grid(row=0, column=3, **pad)
        ttk.Label(form, text="点击次数:").grid(row=0, column=4, **pad)
        ttk.Entry(form, textvariable=self.clicks_var, width=6).grid(row=0, column=5, **pad)
        ttk.Label(form, text="点击后等待(秒):").grid(row=0, column=6, **pad)
        ttk.Entry(form, textvariable=self.delay_var, width=6).grid(row=0, column=7, **pad)

        ttk.Button(form, text="添加为新点", command=self._add_from_form).grid(row=1, column=0, columnspan=2, **pad)
        ttk.Button(form, text="修改选中点", command=self._update_selected).grid(row=1, column=2, columnspan=2, **pad)
        ttk.Button(form, text="捕获当前鼠标位置 (F8)", command=self._capture_now).grid(
            row=1, column=4, columnspan=2, **pad)
        ttk.Button(form, text="3 秒后捕获", command=self._capture_delayed).grid(
            row=1, column=6, columnspan=2, **pad)

        # 运行参数
        opt = ttk.LabelFrame(self.root, text="运行参数")
        opt.grid(row=3, column=0, sticky="ew", **pad)
        self.loops_var = tk.StringVar(value="0")
        self.gap_var = tk.StringVar(value="0.5")
        self.start_delay_var = tk.StringVar(value="3")
        self.move_var = tk.StringVar(value="0.1")
        for col, (text, var) in enumerate((("循环次数(0=无限):", self.loops_var),
                                           ("每轮间隔(秒):", self.gap_var),
                                           ("启动前延迟(秒):", self.start_delay_var),
                                           ("鼠标移动耗时(秒):", self.move_var))):
            ttk.Label(opt, text=text).grid(row=0, column=col * 2, **pad)
            ttk.Entry(opt, textvariable=var, width=6).grid(row=0, column=col * 2 + 1, **pad)

        # 控制区
        ctrl = ttk.Frame(self.root)
        ctrl.grid(row=4, column=0, sticky="ew", **pad)
        self.start_btn = ttk.Button(ctrl, text="开始 (F6)", command=self.toggle_run, width=14)
        self.start_btn.grid(row=0, column=0, **pad)
        ttk.Button(ctrl, text="保存配置", command=self._save_config).grid(row=0, column=1, **pad)
        ttk.Button(ctrl, text="读取配置", command=self._load_config).grid(row=0, column=2, **pad)

        self.status_var = tk.StringVar(value="就绪。F6 开始/停止，F8 捕获鼠标位置。运行时将鼠标甩到屏幕角落可紧急停止。")
        ttk.Label(self.root, textvariable=self.status_var, foreground="#444", wraplength=self.status_wrap).grid(
            row=5, column=0, sticky="w", **pad)

        self._update_axis_labels()

    # ------------------------------------------------------- 分辨率与坐标转换
    def _set_resolution_text(self, w, h):
        self.res_var.set(f"当前分辨率: {w} x {h}")

    def _refresh_resolution(self):
        w, h = screen_size()
        self._set_resolution_text(w, h)
        self.status_var.set(f"已刷新分辨率: {w} x {h}")

    def _update_axis_labels(self):
        suffix = "(px)" if self.mode == MODE_PIXEL else "(%)"
        self.x_label.config(text=f"X{suffix}:")
        self.y_label.config(text=f"Y{suffix}:")

    def _fmt(self, value):
        return str(int(round(value))) if self.mode == MODE_PIXEL else f"{value:.2f}"

    @staticmethod
    def _convert(value, axis_len, src, dst):
        """在像素与百分比之间转换一个坐标分量。"""
        if src == dst:
            return value
        span = max(axis_len - 1, 1)
        if src == MODE_PIXEL:  # 像素 -> 百分比
            return value / span * 100.0
        return float(round(value / 100.0 * span))  # 百分比 -> 像素

    def _on_mode_change(self):
        new_mode = self.mode_var.get()
        if new_mode == self.mode:
            return
        w, h = screen_size()
        for p in self.points:
            p["x"] = self._convert(p["x"], w, self.mode, new_mode)
            p["y"] = self._convert(p["y"], h, self.mode, new_mode)
        try:
            fx = self._convert(float(self.x_var.get()), w, self.mode, new_mode)
            fy = self._convert(float(self.y_var.get()), h, self.mode, new_mode)
        except ValueError:
            fx = fy = 0.0
        self.mode = new_mode
        self.x_var.set(self._fmt(fx))
        self.y_var.set(self._fmt(fy))
        self._update_axis_labels()
        self._refresh_tree()

    def _to_pixel(self, point):
        """把点转换为屏幕上的实际像素坐标。"""
        w, h = screen_size()
        if self.mode == MODE_PIXEL:
            x, y = point["x"], point["y"]
        else:
            x = point["x"] / 100.0 * (w - 1)
            y = point["y"] / 100.0 * (h - 1)
        return min(max(int(round(x)), 0), w - 1), min(max(int(round(y)), 0), h - 1)

    # ------------------------------------------------------------ 列表操作
    def _refresh_tree(self, select=None):
        self.tree.delete(*self.tree.get_children())
        for i, p in enumerate(self.points):
            self.tree.insert("", "end", iid=str(i),
                             values=(i + 1, self._fmt(p["x"]), self._fmt(p["y"]), p["clicks"], p["delay"]))
        if select is not None and 0 <= select < len(self.points):
            self.tree.selection_set(str(select))
            self.tree.see(str(select))

    def _selected_index(self):
        sel = self.tree.selection()
        return int(sel[0]) if sel else None

    def _read_form(self):
        """读取并校验表单，失败时弹窗并返回 None。"""
        try:
            x = float(self.x_var.get())
            y = float(self.y_var.get())
            clicks = int(self.clicks_var.get())
            delay = float(self.delay_var.get())
        except ValueError:
            messagebox.showerror("输入错误", "X、Y、点击次数、等待时间必须是数字（点击次数为整数）。")
            return None
        if clicks < 1 or delay < 0:
            messagebox.showerror("输入错误", "点击次数必须 >= 1，等待时间必须 >= 0。")
            return None
        w, h = screen_size()
        if self.mode == MODE_PIXEL:
            if not (0 <= x < w and 0 <= y < h):
                messagebox.showerror("输入错误", f"坐标超出屏幕范围 (0-{w - 1}, 0-{h - 1})。")
                return None
        elif not (0 <= x <= 100 and 0 <= y <= 100):
            messagebox.showerror("输入错误", "百分比坐标必须在 0 到 100 之间。")
            return None
        return {"x": x, "y": y, "clicks": clicks, "delay": delay}

    def _add_from_form(self):
        point = self._read_form()
        if point:
            self.points.append(point)
            self._refresh_tree(select=len(self.points) - 1)

    def _update_selected(self):
        idx = self._selected_index()
        if idx is None:
            messagebox.showinfo("提示", "请先在列表中选中要修改的点。")
            return
        point = self._read_form()
        if point:
            self.points[idx] = point
            self._refresh_tree(select=idx)

    def _delete_selected(self):
        idx = self._selected_index()
        if idx is not None:
            del self.points[idx]
            self._refresh_tree(select=min(idx, len(self.points) - 1))

    def _clear_points(self):
        if self.points and messagebox.askyesno("确认", "确定清空所有点击点吗？"):
            self.points.clear()
            self._refresh_tree()

    def _move_selected(self, offset):
        idx = self._selected_index()
        if idx is None:
            return
        new = idx + offset
        if 0 <= new < len(self.points):
            self.points[idx], self.points[new] = self.points[new], self.points[idx]
            self._refresh_tree(select=new)

    def _on_select(self, _event=None):
        idx = self._selected_index()
        if idx is None:
            return
        p = self.points[idx]
        self.x_var.set(self._fmt(p["x"]))
        self.y_var.set(self._fmt(p["y"]))
        self.clicks_var.set(str(p["clicks"]))
        self.delay_var.set(str(p["delay"]))

    # --------------------------------------------------------------- 捕获
    def _capture_now(self):
        """读取当前鼠标位置，按当前模式换算后追加到列表（点击次数/等待时间取表单值）。"""
        pos = pyautogui.position()
        w, h = screen_size()
        x = self._convert(float(pos.x), w, MODE_PIXEL, self.mode)
        y = self._convert(float(pos.y), h, MODE_PIXEL, self.mode)
        self.x_var.set(self._fmt(x))
        self.y_var.set(self._fmt(y))
        try:
            clicks = max(int(self.clicks_var.get()), 1)
            delay = max(float(self.delay_var.get()), 0.0)
        except ValueError:
            clicks, delay = 1, 1.0
        self.points.append({"x": x, "y": y, "clicks": clicks, "delay": delay})
        self._refresh_tree(select=len(self.points) - 1)
        self.status_var.set(f"已捕获鼠标位置: ({pos.x}, {pos.y}) 像素")

    def _capture_delayed(self, remaining=3):
        if remaining > 0:
            self.status_var.set(f"{remaining} 秒后捕获鼠标位置，请把鼠标移到目标处...")
            self.root.after(1000, lambda: self._capture_delayed(remaining - 1))
        else:
            self._capture_now()

    # ------------------------------------------------------------ 配置文件
    def _collect_config(self):
        return {
            "mode": self.mode,
            "points": self.points,
            "loops": self.loops_var.get(),
            "round_gap": self.gap_var.get(),
            "start_delay": self.start_delay_var.get(),
            "move_duration": self.move_var.get(),
        }

    def _save_config(self):
        path = filedialog.asksaveasfilename(defaultextension=".json", filetypes=[("JSON", "*.json")],
                                            initialfile="clicker_config.json")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(self._collect_config(), f, ensure_ascii=False, indent=2)
            self.status_var.set(f"配置已保存: {path}")
        except OSError as e:
            messagebox.showerror("保存失败", str(e))

    def _load_config(self):
        path = filedialog.askopenfilename(filetypes=[("JSON", "*.json")])
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            mode = cfg.get("mode", MODE_PIXEL)
            if mode not in (MODE_PIXEL, MODE_PERCENT):
                raise ValueError("无效的坐标模式")
            points = [{"x": float(p["x"]), "y": float(p["y"]),
                       "clicks": max(int(p.get("clicks", 1)), 1),
                       "delay": max(float(p.get("delay", 0)), 0.0)} for p in cfg.get("points", [])]
        except (OSError, ValueError, KeyError, TypeError) as e:
            messagebox.showerror("读取失败", f"配置文件无效: {e}")
            return
        self.mode = mode
        self.mode_var.set(mode)
        self.points = points
        self.loops_var.set(str(cfg.get("loops", "0")))
        self.gap_var.set(str(cfg.get("round_gap", "0.5")))
        self.start_delay_var.set(str(cfg.get("start_delay", "3")))
        self.move_var.set(str(cfg.get("move_duration", "0.1")))
        self._update_axis_labels()
        self._refresh_tree()
        self.status_var.set(f"配置已读取: {path}")

    # ------------------------------------------------------------ 运行控制
    def toggle_run(self):
        if self.running:
            self.stop()
        else:
            self.start()

    def start(self):
        if self.running:
            return
        if not self.points:
            messagebox.showinfo("提示", "请先添加至少一个点击点。")
            return
        try:
            loops = int(self.loops_var.get())
            gap = float(self.gap_var.get())
            start_delay = float(self.start_delay_var.get())
            move_dur = float(self.move_var.get())
            if loops < 0 or gap < 0 or start_delay < 0 or move_dur < 0:
                raise ValueError
        except ValueError:
            messagebox.showerror("输入错误", "运行参数必须是非负数字，循环次数必须是整数。")
            return

        pixel_points = [(*self._to_pixel(p), p["clicks"], p["delay"]) for p in self.points]
        self.stop_event.clear()
        self.running = True
        self.start_btn.config(text="停止 (F6)")
        self.root.iconify()  # 最小化窗口，避免遮挡点击目标
        self.worker = threading.Thread(
            target=self._run, args=(pixel_points, loops, gap, start_delay, move_dur), daemon=True)
        self.worker.start()

    def stop(self):
        self.stop_event.set()
        self.status_var.set("正在停止...")

    def _sleep(self, seconds):
        """可被停止事件打断的等待，被打断时返回 False。"""
        return not self.stop_event.wait(seconds) if seconds > 0 else not self.stop_event.is_set()

    def _run(self, points, loops, gap, start_delay, move_dur):
        """点击线程：不直接操作界面，只通过队列发送状态。"""
        try:
            if start_delay > 0:
                self.msg_queue.put(("status", f"{start_delay:g} 秒后开始点击..."))
            if not self._sleep(start_delay):
                return
            rounds = 0
            while loops == 0 or rounds < loops:
                rounds += 1
                for i, (x, y, clicks, delay) in enumerate(points, 1):
                    if self.stop_event.is_set():
                        return
                    total = "无限" if loops == 0 else loops
                    self.msg_queue.put(("status", f"运行中: 第 {rounds}/{total} 轮, 第 {i}/{len(points)} 点 ({x}, {y})"))
                    pyautogui.moveTo(x, y, duration=move_dur)
                    pyautogui.click(x=x, y=y, clicks=clicks, interval=0.05, button="left")
                    if not self._sleep(delay):
                        return
                if not self._sleep(gap):
                    return
            self.msg_queue.put(("status", f"已完成 {rounds} 轮点击。"))
        except pyautogui.FailSafeException:
            self.msg_queue.put(("status", "鼠标移到了屏幕角落，已触发紧急停止。"))
        except Exception as e:  # 防止线程静默退出
            self.msg_queue.put(("status", f"运行出错: {e}"))
        finally:
            self.msg_queue.put(("done", None))

    # ------------------------------------------------------- 热键与消息队列
    def _start_hotkey_listener(self):
        def on_press(key):
            if key == HOTKEY_TOGGLE:
                self.msg_queue.put(("toggle", None))
            elif key == HOTKEY_CAPTURE:
                self.msg_queue.put(("capture", None))

        self.listener = keyboard.Listener(on_press=on_press)
        self.listener.daemon = True
        self.listener.start()

    def _poll_queue(self):
        try:
            while True:
                kind, payload = self.msg_queue.get_nowait()
                if kind == "status":
                    # 停止过程中不要用旧的运行状态覆盖提示
                    if not (self.stop_event.is_set() and str(payload).startswith("运行中")):
                        self.status_var.set(payload)
                elif kind == "done":
                    self.running = False
                    self.start_btn.config(text="开始 (F6)")
                    self.root.deiconify()
                    if self.stop_event.is_set() and self.status_var.get() == "正在停止...":
                        self.status_var.set("已停止。")
                elif kind == "toggle":
                    self.toggle_run()
                elif kind == "capture":
                    if not self.running:
                        self._capture_now()
        except queue.Empty:
            pass
        self.root.after(100, self._poll_queue)

    def _on_close(self):
        self.stop_event.set()
        self.listener.stop()
        self.root.destroy()


def main():
    root = tk.Tk()
    ClickerApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
