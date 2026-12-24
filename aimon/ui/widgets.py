"""各页面共用的控件：卡片、开关行、下拉框、趋势图、文本框。"""
from __future__ import annotations

import math
import re
import tkinter as tk
from collections import Counter
from collections.abc import Callable
from tkinter import font as tkfont
from tkinter import ttk

from PIL import Image

from ..records import split_counts
from .theme import get, photo, rounded


def raise_window(win: tk.Toplevel) -> None:
    win.deiconify()
    win.lift()
    win.attributes("-topmost", True)
    win.after(300, lambda: win.winfo_exists() and win.attributes("-topmost", False))
    win.focus_force()


_TOKEN = re.compile(r"\n|[ \t]+|[（「『“《]*(?:[\u2e80-\u9fff\uff00-\uffef]|[^\s\u2e80-\u9fff\uff00-\uffef（「『“《]+)[，。、；：？！）」』”》…]*|\S")


def wrap(text: str, width: int, measure: Callable[[str], int]) -> str:
    """按宽度换行。Tk 自带的换行只在空格处断开，中英文混排时会把半行留空；这里在汉字之间也能断，标点不出现在行首。"""
    lines, line = [], ""
    for tok in _TOKEN.findall(text):
        if tok == "\n":
            lines.append(line)
            line = ""
        elif measure(line + tok.rstrip()) <= width:
            line += tok
        else:
            if line.strip():
                lines.append(line.rstrip())
                line = ""
            tok = tok.lstrip()
            while measure(tok) > width and len(tok) > 1:        # 单个词就超过一行（例如很长的路径）：硬断开
                n = next((i for i in range(len(tok) - 1, 0, -1) if measure(tok[:i]) <= width), 1)
                lines.append(tok[:n])
                tok = tok[n:]
            line = tok
    return "\n".join([*lines, line])


class Para(ttk.Label):
    """自动换行的说明文字。width 是初始宽度；放进会拉伸的布局（fill="x"）后按实际宽度重新换行。"""

    def __init__(self, master, text: str = "", width: int = 400, **kw):
        super().__init__(master, justify="left", **kw)
        self._text, self._width = text, get().px(width)
        self._reflow()
        self.bind("<Configure>", self._resized)

    def configure(self, cnf=None, **kw):
        if "text" in kw:
            self._text = kw.pop("text")
            self._reflow()
        return super().configure(cnf, **kw) if cnf or kw else None

    @property
    def text(self) -> str:
        return self._text

    def _resized(self, e) -> None:
        if e.width > get().px(80) and abs(e.width - self._width) > 1:
            self._width = e.width
            self._reflow()

    def _reflow(self) -> None:
        f = tkfont.Font(font=get().style.lookup(self.cget("style") or "TLabel", "font") or "TkDefaultFont")
        s = wrap(self._text, self._width, f.measure)
        if s != self.cget("text"):
            super().configure(text=s)


def card(master: tk.Misc, title: str = "", pad: int = 14) -> ttk.Frame:
    f = ttk.Frame(master, style="Panel.TFrame", padding=get().px(pad))
    if title:
        ttk.Label(f, text=title, style="Card.Head.TLabel").pack(anchor="w", pady=(0, get().px(6)))
    return f


def switch_row(master: tk.Misc, text: str, desc: str, var: tk.BooleanVar, command: Callable[[], None] | None = None,
               wrap: int = 460) -> ttk.Checkbutton:
    """左边标题和说明，右边开关。点文字也能切换。"""
    px = get().px
    row = ttk.Frame(master, style="Card.TFrame")
    row.pack(fill="x", pady=px(4))
    sw = ttk.Checkbutton(row, variable=var, style="Card.TCheckbutton", command=command or (lambda: None))
    sw.pack(side="right", padx=(px(12), 0))
    labels = [ttk.Label(row, text=text, style="Card.TLabel")]
    if desc:
        labels.append(Para(row, desc, wrap, style="Card.Small.TLabel"))
    for lb in labels:
        lb.pack(anchor="w", fill="x")
        lb.bind("<Button-1>", lambda _e: sw.invoke())
    return sw


class Combo(ttk.Combobox):
    """只读下拉框。弹出的列表是普通 tk 控件，不跟随 ttk 主题，每次弹出前按当前主题上色。"""

    def __init__(self, master, **kw):
        super().__init__(master, state="readonly", postcommand=self._paint, **kw)
        self.bind("<<ComboboxSelected>>", lambda _e: self.selection_clear(), add="+")

    def _paint(self) -> None:
        p = get().p
        lst = self.tk.call("ttk::combobox::PopdownWindow", self) + ".f.l"
        self.tk.call(lst, "configure", "-background", p.card, "-foreground", p.text, "-selectbackground", p.select,
                     "-selectforeground", p.text, "-highlightthickness", 0, "-borderwidth", 0, "-font", "TkDefaultFont")


class ThemedText(tk.Text):
    """跟随主题的多行文本框。"""

    def __init__(self, master, field: bool = True, **kw):
        super().__init__(master, relief="flat", borderwidth=0, font=kw.pop("font", "TkDefaultFont"), **kw)
        self._field = field
        self.paint()
        self.bind("<<ThemeChanged>>", lambda _e: self.paint(), add="+")

    def paint(self) -> None:
        p = get().p
        self.configure(background=p.field if self._field else p.card, foreground=p.text, insertbackground=p.text,
                       selectbackground=p.accent, selectforeground="#ffffff", highlightthickness=1 if self._field else 0,
                       highlightbackground=p.field_border, highlightcolor=p.accent)


class ThemedList(tk.Listbox):
    def __init__(self, master, **kw):
        super().__init__(master, relief="flat", borderwidth=get().px(6), activestyle="none", **kw)
        self.paint()
        self.bind("<<ThemeChanged>>", lambda _e: self.paint(), add="+")

    def paint(self) -> None:
        p = get().p
        self.configure(background=p.field, foreground=p.text, selectbackground=p.select, selectforeground=p.text,
                       highlightthickness=1, highlightbackground=p.field_border, highlightcolor=p.accent)


def table(master: tk.Misc, columns: list[tuple[str, str, int, str]], height: int = 5) -> ttk.Treeview:
    """columns：(键, 标题, 宽度, 对齐)。"""
    px = get().px
    t = ttk.Treeview(master, columns=[c[0] for c in columns], show="headings", height=height, selectmode="browse")
    for i, (key, text, w, anchor) in enumerate(columns):
        t.heading(key, text=text, anchor=anchor)
        t.column(key, width=px(w), minwidth=px(40), anchor=anchor, stretch=i == 0)
    return t


def nice_ticks(top: int, n: int = 4) -> list[int]:
    """从 0 开始、覆盖 top 的整数刻度（步长取 1 / 2 / 5 × 10ⁿ）。"""
    if top <= 0:
        return [0, 1]
    raw = max(1.0, top / n)
    mag = 10 ** math.floor(math.log10(raw))
    step = next(int(m * mag) for m in (1, 2, 5, 10) if m * mag >= raw and m * mag >= 1)
    return list(range(0, step * math.ceil(top / step) + 1, step))


class TrendChart(tk.Canvas):
    """按时段堆叠的柱状图：不一致在最下面（各时段之间可以直接比高度），往上是一致、其他。鼠标悬停显示数值。"""

    SERIES = (("不一致", "bad"), ("一致", "accent"), ("其他", "other"))

    def __init__(self, master, height: int = 170):
        super().__init__(master, height=get().px(height), highlightthickness=0, borderwidth=0)
        self.data: list[tuple[str, Counter]] = []
        self._img: tk.PhotoImage | None = None
        self._hover = -1
        self._geo = (0.0, 0.0, 0.0, 0.0)        # 绘图区左、右、上、下
        self.bind("<Configure>", lambda _e: self.draw())
        self.bind("<<ThemeChanged>>", lambda _e: self.draw())
        self.bind("<Motion>", self._motion)
        self.bind("<Leave>", lambda _e: self._set_hover(-1))

    def set_data(self, data: list[tuple[str, Counter]]) -> None:
        self.data = data
        self.draw()

    def draw(self) -> None:
        self.delete("all")
        t = get()
        p, px = t.p, t.px
        self.configure(background=p.card)
        w, h = self.winfo_width(), self.winfo_height()
        if w < px(100) or h < px(60) or not self.data:
            return
        parts = [split_counts(c) for _, c in self.data]
        top = max(map(sum, parts))
        ticks = nice_ticks(top)
        x0, x1, y0, y1 = px(38), w - px(4), px(8), h - px(22)
        self._geo = (x0, x1, y0, y1)
        y = lambda v: y1 - (y1 - y0) * v / ticks[-1]  # noqa: E731
        if top:
            for v in ticks[1:]:
                self.create_line(x0, y(v), x1, y(v), fill=p.grid)
                self.create_text(x0 - px(6), y(v), text=f"{v:,}", anchor="e", fill=p.muted, font="AMSmall")
            self.create_text(x0 - px(6), y1, text="0", anchor="e", fill=p.muted, font="AMSmall")
        self.create_line(x0, y1, x1, y1, fill=p.axis)

        band = (x1 - x0) / len(self.data)
        bar = min(px(24), max(2, round(band * 0.6)))
        plot = Image.new("RGBA", (x1 - x0, y1 - y0), (0, 0, 0, 0))
        gap = 2
        for i, vals in enumerate(parts):
            left, base = round(band * i + (band - bar) / 2), y1 - y0
            shown = [(v, key) for v, (_, key) in zip(vals, self.SERIES) if v]
            for j, (v, key) in enumerate(shown):
                hh = max(2, round((y1 - y0) * v / ticks[-1]) - (gap if j else 0))
                last = j == len(shown) - 1
                r = min(px(4), bar / 2, hh) if last else 0      # 只有柱子顶端是圆角，基线一侧是直角
                seg = rounded(bar, hh + math.ceil(r), r, getattr(p, key)).crop((0, 0, bar, hh)) if r else \
                    Image.new("RGBA", (bar, hh), getattr(p, key))
                if base - hh < 0:
                    seg = seg.crop((0, hh - base, bar, hh))
                    hh = base
                plot.paste(seg, (left, base - hh), seg)
                base -= hh + gap
        self._img = photo(plot)
        self.create_image(x0, y0, image=self._img, anchor="nw")

        every = max(1, math.ceil(px(44) / band))
        for i, (label, _) in enumerate(self.data):
            if (len(self.data) - 1 - i) % every == 0:
                self.create_text(x0 + band * (i + .5), y1 + px(5), text=label, anchor="n", fill=p.muted, font="AMSmall")
        if not top:
            self.create_text((x0 + x1) / 2, (y0 + y1) / 2, text="这段时间还没有记录", fill=p.muted)
        self._draw_hover()

    # ---- 悬停

    def _motion(self, e) -> None:
        x0, x1, y0, y1 = self._geo
        inside = self.data and x0 <= e.x < x1 and y0 - 4 <= e.y <= y1 + 4
        self._set_hover(int((e.x - x0) / ((x1 - x0) / len(self.data))) if inside else -1)

    def _set_hover(self, i: int) -> None:
        if i != self._hover:
            self._hover = i
            self.delete("tip")
            self._draw_hover()

    def _draw_hover(self) -> None:
        i = self._hover
        if not 0 <= i < len(self.data):
            return
        t = get()
        p, px = t.p, t.px
        x0, x1, y0, y1 = self._geo
        band = (x1 - x0) / len(self.data)
        label, counts = self.data[i]
        cx = x0 + band * (i + .5)
        self.create_line(cx, y0, cx, y1, fill=p.axis, tags="tip")
        self.tag_lower("tip")
        vals = split_counts(counts)
        lh, bw = px(18), px(116)
        bh = lh * 4 + px(12)
        bx = cx + px(14) if cx + px(14) + bw < x1 else cx - px(14) - bw
        by = min(y0 + px(4), y1 - bh)
        self.create_rectangle(bx, by, bx + bw, by + bh, fill=p.card, outline=p.field_border, tags="tip")
        self.create_text(bx + px(10), by + px(6), text=label, anchor="nw", fill=p.muted, font="AMSmall", tags="tip")
        for j, ((name, key), v) in enumerate(zip(self.SERIES, vals), 1):
            yy = by + px(6) + lh * j
            self.create_rectangle(bx + px(10), yy + px(3), bx + px(18), yy + px(11), fill=getattr(p, key), outline="", tags="tip")
            self.create_text(bx + px(24), yy, text=name, anchor="nw", fill=p.text, font="AMSmall", tags="tip")
            self.create_text(bx + bw - px(10), yy, text=f"{v:,}", anchor="ne", fill=p.text, font="AMSmall", tags="tip")


class Legend(tk.Canvas):
    """趋势图的图例。"""

    def __init__(self, master):
        super().__init__(master, height=get().px(18), width=get().px(190), highlightthickness=0, borderwidth=0)
        self.bind("<<ThemeChanged>>", lambda _e: self.draw())
        self.draw()

    def draw(self) -> None:
        self.delete("all")
        t = get()
        self.configure(background=t.p.card)
        x = t.px(2)
        for name, key in TrendChart.SERIES:
            self.create_rectangle(x, t.px(5), x + t.px(9), t.px(14), fill=getattr(t.p, key), outline="")
            item = self.create_text(x + t.px(14), t.px(9), text=name, anchor="w", fill=t.p.muted, font="AMSmall")
            x = self.bbox(item)[2] + t.px(14)
        self.configure(width=x)
