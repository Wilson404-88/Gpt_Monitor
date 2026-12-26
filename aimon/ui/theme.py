"""界面主题：浅色 / 深色两套颜色，基于 ttk 的 clam 主题重画按钮、输入框、开关、卡片等控件。

圆角控件用 PIL 画成九宫格图片（4 倍尺寸画好再缩小，边缘平滑），不需要第三方界面库。
切换主题用 ttk 的 theme_use，它会给所有控件发 <<ThemeChanged>>；自己画的控件据此重画。
"""
from __future__ import annotations

import base64
import ctypes
import io
import sys
import tkinter as tk
from dataclasses import dataclass
from tkinter import font as tkfont
from tkinter import ttk

from PIL import Image, ImageDraw, ImageFont

UI_FONT = "Microsoft YaHei UI"
NUM_FONT = "Segoe UI Semibold"
ICON_FONT_FILE = "segmdl2.ttf"          # Segoe MDL2 Assets，Windows 10 / 11 自带
ICONS = {"overview": "\ue80f", "records": "\ue81c", "health": "\ue9d9", "settings": "\ue713", "pause": "\ue769",
         "play": "\ue768", "ok": "\ue73e", "warn": "\ue7ba", "fail": "\ue711", "info": "\ue946", "search": "\ue721"}


@dataclass(frozen=True)
class Palette:
    dark: bool
    bg: str             # 页面底色
    side: str           # 侧栏底色
    card: str
    border: str
    field: str          # 输入框底色
    field_border: str
    text: str
    muted: str
    hover: str
    select: str
    accent: str
    accent_hover: str
    accent_press: str
    good: str           # 状态色：图形用
    warn: str
    bad: str
    good_text: str      # 状态色：文字用，对比度更高
    warn_text: str
    bad_text: str
    bad_row: str        # 表格行底色
    warn_row: str
    grid: str
    axis: str
    other: str          # 图表里的「其他」：中性灰
    thumb: str          # 滚动条、关闭状态的开关


LIGHT = Palette(False, "#f5f6f8", "#eceef2", "#ffffff", "#e2e5ea", "#ffffff", "#c9ced6", "#191919", "#626770",
                "#e9ecf1", "#d9e8fb", "#257de0", "#2370cd", "#1b64be", "#0aac23", "#fbb315", "#dc3c3d",
                "#0a6e1a", "#835300", "#bd2b2c", "#fdeaea", "#fff5db", "#e7e7e7", "#c2c2c2", "#b3b8c0", "#a9afb9")
DARK = Palette(True, "#131415", "#1a1b1d", "#1f2123", "#303336", "#27292c", "#45494e", "#ededed", "#a2a7ae",
               "#2a2d31", "#1f3a5a", "#338ced", "#519ced", "#2370cd", "#0aac23", "#fbb315", "#e5484a",
               "#5fce68", "#f2bd4b", "#ff8484", "#3b2224", "#362d17", "#303030", "#4a4a4a", "#6b7079", "#5a5f66")

STATUS_TAGS = {"mismatch": ("bad_text", "bad_row"), "no_response_model": ("warn_text", "warn_row"),
               "error": ("muted", None), "incomplete": ("muted", None)}


def system_is_dark() -> bool:
    if sys.platform != "win32":
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            return winreg.QueryValueEx(k, "AppsUseLightTheme")[0] == 0
    except OSError:
        return False


def photo(img: Image.Image) -> tk.PhotoImage:
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return tk.PhotoImage(data=base64.b64encode(buf.getvalue()))


def rounded(w: int, h: int, r: float, fill: str, border: str | None = None, line: int = 1, corner: str | None = None) -> Image.Image:
    """圆角矩形。corner 是圆角外侧的底色，None 为透明。"""
    k = 4
    img = Image.new("RGBA", (w * k, h * k), corner or (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    box = (0, 0, w * k - 1, h * k - 1)
    if border:
        d.rounded_rectangle(box, r * k, fill=border)
        n = line * k
        d.rounded_rectangle((n, n, w * k - 1 - n, h * k - 1 - n), max(0, r * k - n), fill=fill)
    else:
        d.rounded_rectangle(box, r * k, fill=fill)
    return img.resize((w, h), Image.LANCZOS)


def _widen(img: Image.Image, w: int) -> Image.Image:
    sw, sh = img.size
    if w <= sw:
        return img
    m = sw // 2
    out = Image.new(img.mode, (w, sh))
    out.paste(img.crop((0, 0, m, sh)), (0, 0))
    out.paste(img.crop((m, 0, m + 1, sh)).resize((w - sw + 1, sh), Image.NEAREST), (m, 0))
    out.paste(img.crop((m + 1, 0, sw, sh)), (w - sw + m + 1, 0))
    return out


def stretch(img: Image.Image, w: int, h: int) -> Image.Image:
    """把圆角矩形正中间的一列、一行复制多份，放大到 w × h。圆角不超过边长的一半时，四角和边框的像素都不变。"""
    t = Image.Transpose.TRANSPOSE
    return _widen(_widen(img, w).transpose(t), h).transpose(t)


class Theme:
    """整个程序共用一个实例（见 get）。mode：system / light / dark。"""

    def __init__(self, root: tk.Misc, mode: str = "system"):
        self.root = root
        self.scale = max(1.0, root.winfo_fpixels("1i") / 96)
        self.style = ttk.Style(root)
        self._images: dict[str, list[tk.PhotoImage]] = {}      # 必须保留引用，否则图片被回收、控件变空白
        self._icons: dict[tuple, tk.PhotoImage] = {}
        self.p = LIGHT
        self.mode = mode
        # 必须保留 Font 对象：它被回收时会把 Tk 里的同名字体一起删掉，界面随之退回宋体
        self._fonts = [tkfont.Font(root, name=name, family=family, size=size, weight=weight, exists=name in tkfont.names(root))
                       for name, family, size, weight in (
                           ("AMTitle", UI_FONT, 15, "bold"), ("AMHead", UI_FONT, 10, "bold"), ("AMNav", UI_FONT, 10, "normal"),
                           ("AMSmall", UI_FONT, 8, "normal"), ("AMNum", NUM_FONT, 18, "normal"))]
        self.set_mode(mode)

    def px(self, v: float) -> int:
        return max(1, round(v * self.scale))

    # ---- 切换

    def set_mode(self, mode: str) -> None:
        self.mode = mode if mode in ("light", "dark") else "system"
        self.sync_system()

    def sync_system(self) -> bool:
        """按当前模式选用浅色或深色，变了才切换。返回是否切换了。"""
        dark = system_is_dark() if self.mode == "system" else self.mode == "dark"
        name = "aimon-dark" if dark else "aimon-light"
        if self.style.theme_use() == name:
            return False
        self.p = DARK if dark else LIGHT
        if name in self.style.theme_names():
            self.style.theme_use(name)
        else:
            self.style.theme_create(name, parent="clam")
            self.style.theme_use(name)
            self._build(name)
        return True

    # ---- 图标

    def icon(self, name: str, color: str, size: float = 16) -> tk.PhotoImage:
        """按当前主题的颜色画一个系统图标字体里的图标。color 是 Palette 的字段名或 #rrggbb。"""
        c = color if color.startswith("#") else getattr(self.p, color)
        n = self.px(size)
        key = (name, c, n)
        if key not in self._icons:
            img = Image.new("RGBA", (n, n), (0, 0, 0, 0))
            try:
                f = ImageFont.truetype(ICON_FONT_FILE, n)
                ImageDraw.Draw(img).text((n / 2, n / 2), ICONS[name], font=f, fill=c, anchor="mm")
            except OSError:         # 精简版系统没有这个字体：留空，文字仍在
                pass
            self._icons[key] = photo(img)
        return self._icons[key]

    # ---- 样式

    def _build(self, name: str) -> None:
        p, s, px = self.p, self.style, self.px
        keep = self._images[name] = []

        def img(im: Image.Image) -> tk.PhotoImage:
            ph = photo(im)
            keep.append(ph)
            return ph

        # 圆角控件的九宫格底图：ttk 用底图中间（去掉 border）的部分平铺填满控件。底图只有 size 大时，中间只剩几像素，
        # 一张卡片要贴上千次，每次切换页面都卡顿约 1 秒。所以按 size 画好后再拉宽（卡片和横幅用 panel，其余用 ctl），
        # 控件的最小尺寸由 element_create 的 width / height 指定，仍是 size
        def tile(im: Image.Image, wh: tuple[int, int]) -> tk.PhotoImage:
            return img(stretch(im, *wh))

        r = px(6)
        size = px(20)
        panel, ctl = (px(128), px(128)), (px(120), px(40))
        s.configure(".", background=p.bg, foreground=p.text, fieldbackground=p.field, bordercolor=p.border, troughcolor=p.bg,
                    lightcolor=p.bg, darkcolor=p.bg, selectbackground=p.accent, selectforeground="#ffffff", insertcolor=p.text,
                    focuscolor=p.accent, font="TkDefaultFont")
        s.map(".", foreground=[("disabled", p.other)])

        # 容器与文字：页面底色、卡片、侧栏各一套
        for prefix, bg in (("", p.bg), ("Card.", p.card), ("Side.", p.side)):
            s.configure(f"{prefix}TFrame", background=bg)
            s.configure(f"{prefix}TLabel", background=bg, foreground=p.text)
            for kind, fg, font in (("Muted", p.muted, "TkDefaultFont"), ("Small", p.muted, "AMSmall"), ("Head", p.text, "AMHead"),
                                   ("Title", p.text, "AMTitle"), ("Num", p.text, "AMNum"), ("Good", p.good_text, "TkDefaultFont"),
                                   ("Warn", p.warn_text, "TkDefaultFont"), ("Bad", p.bad_text, "TkDefaultFont")):
                s.configure(f"{prefix}{kind}.TLabel", background=bg, foreground=fg, font=font)
        cr = px(8)
        s.element_create("AMCard.bg", "image", tile(rounded(size, size, cr, p.card, p.border, 1, p.bg), panel), border=cr,
                         width=size, height=size, sticky="nsew")
        s.layout("Panel.TFrame", [("AMCard.bg", {"sticky": "nsew"})])
        s.configure("Panel.TFrame", background=p.card)
        for kind, fill in (("Bad", p.bad_row), ("Warn", p.warn_row)):
            s.element_create(f"AM{kind}.bg", "image", tile(rounded(size, size, cr, fill, None, 1, p.bg), panel), border=cr,
                             width=size, height=size, sticky="nsew")
            s.layout(f"{kind}Banner.TFrame", [(f"AM{kind}.bg", {"sticky": "nsew"})])
            s.configure(f"{kind}Banner.TFrame", background=fill)
            s.configure(f"{kind}Banner.TLabel", background=fill, foreground=p.text)
        s.configure("Line.TFrame", background=p.border)

        # 按钮
        def button(style: str, normal, hover, press, disabled, corner: str, fg: str, fg_dis: str, pad=(16, 7), border=None):
            el = f"AM{style}.border"
            mk = lambda c, b=border: tile(rounded(size, size, r, c, b, 1, corner), ctl)  # noqa: E731
            s.element_create(el, "image", mk(normal), ("disabled", mk(disabled)), ("pressed", mk(press)), ("active", mk(hover)),
                             ("focus", mk(normal, p.accent)), border=r, padding=0, width=size, height=size, sticky="nsew")
            s.layout(style, [(el, {"sticky": "nsew", "children": [
                ("Button.padding", {"sticky": "nsew", "children": [("Button.label", {"sticky": "nsew"})]})]})])
            s.configure(style, foreground=fg, background=corner, padding=(px(pad[0]), px(pad[1])), anchor="center", font="TkDefaultFont")
            s.map(style, foreground=[("disabled", fg_dis)], background=[])
        for prefix, corner in (("", p.bg), ("Card.", p.card), ("BadBanner.", p.bad_row), ("WarnBanner.", p.warn_row)):
            button(f"{prefix}TButton", p.card if not p.dark else p.field, p.hover, p.select, p.bg, corner, p.text, p.other,
                   border=p.field_border)
            button(f"{prefix}Accent.TButton", p.accent, p.accent_hover, p.accent_press, p.thumb, corner, "#ffffff", "#ffffff")

        # 侧栏导航、分段选择：都是单选按钮，选中时底色不同
        def tool(style: str, corner: str, selected: str, fg_sel: str, pad, font, anchor):
            el = f"AM{style}.border"
            mk = lambda c: tile(rounded(size, size, r, c, None, 1, corner), ctl)  # noqa: E731
            s.element_create(el, "image", mk(corner), ("selected", mk(selected)), ("active", mk(p.hover)), border=r, padding=0,
                             width=size, height=size, sticky="nsew")
            s.layout(style, [(el, {"sticky": "nsew", "children": [
                ("Toolbutton.padding", {"sticky": "nsew", "children": [("Toolbutton.label", {"sticky": "nsew"})]})]})])
            s.configure(style, background=corner, foreground=p.muted, padding=pad, font=font, anchor=anchor)
            s.map(style, foreground=[("selected", fg_sel)], background=[])
        tool("Nav.Toolbutton", p.side, p.card if not p.dark else p.hover, p.text, (px(14), px(9)), "AMNav", "w")
        tool("Seg.Toolbutton", p.bg, p.select, p.text, (px(14), px(6)), "TkDefaultFont", "center")

        # 开关、单选
        def switch(on: bool, track: str, knob: str = "#ffffff") -> tk.PhotoImage:
            w, h, k = px(36), px(20), 4
            im = rounded(w * k, h * k, h * k / 2, track).copy()
            m, d = px(3) * k, h * k - 2 * px(3) * k
            x = w * k - m - d if on else m
            ImageDraw.Draw(im).ellipse((x, m, x + d, m + d), fill=knob)
            return img(im.resize((w, h), Image.LANCZOS))

        def radio(on: bool) -> tk.PhotoImage:
            n, k = px(16), 4
            im = Image.new("RGBA", (n * k, n * k), (0, 0, 0, 0))
            d = ImageDraw.Draw(im)
            d.ellipse((0, 0, n * k - 1, n * k - 1), fill=p.accent if on else p.field_border)
            m = (px(4.5) if on else px(1.4)) * k
            d.ellipse((m, m, n * k - 1 - m, n * k - 1 - m), fill="#ffffff" if on else p.field)
            return img(im.resize((n, n), Image.LANCZOS))
        s.element_create("AMSwitch.ind", "image", switch(False, p.thumb), ("disabled", "selected", switch(True, p.select)),
                         ("disabled", switch(False, p.border)), ("selected", switch(True, p.accent)), sticky="")
        s.element_create("AMRadio.ind", "image", radio(False), ("selected", radio(True)), width=px(24), sticky="w")
        for prefix, bg in (("", p.bg), ("Card.", p.card)):
            for style, ind in ((f"{prefix}TCheckbutton", "AMSwitch.ind"), (f"{prefix}TRadiobutton", "AMRadio.ind")):
                s.layout(style, [("Checkbutton.padding", {"sticky": "nswe", "children": [
                    (ind, {"side": "left", "sticky": ""}), ("Checkbutton.focus", {"side": "left", "sticky": "", "children": [
                        ("Checkbutton.label", {"sticky": "nswe"})]})]})])
                s.configure(style, background=bg, foreground=p.text, padding=px(3), focuscolor=bg)
                if style.endswith("TRadiobutton"):      # 圆点和文字之间留空
                    s.layout(style, [("Checkbutton.padding", {"sticky": "nswe", "children": [
                        (ind, {"side": "left", "sticky": ""}), ("Checkbutton.label", {"side": "left", "sticky": "nswe"})]})])
                s.map(style, background=[], foreground=[("disabled", p.other)], focuscolor=[("focus", p.accent)])

        # 输入框、下拉框
        fld = lambda b, n=1, c=p.field: tile(rounded(size, size, r, c, b, n, p.card), ctl)  # noqa: E731
        s.element_create("AMField.bg", "image", fld(p.field_border), ("focus", fld(p.accent, px(1.5))),
                         ("readonly", fld(p.field_border)), border=r, padding=0, width=size, height=size, sticky="nsew")
        s.layout("TEntry", [("AMField.bg", {"sticky": "nswe", "children": [
            ("Entry.padding", {"sticky": "nswe", "children": [("Entry.textarea", {"sticky": "nswe"})]})]})])
        s.configure("TEntry", padding=(px(10), px(6)), foreground=p.text, insertcolor=p.text, background=p.card)
        s.configure("Field.TLabel", background=p.field, foreground=p.other if p.dark else p.muted)
        n, k = px(10), 4
        arrow = Image.new("RGBA", (n * 2 * k, n * k), (0, 0, 0, 0))
        w = px(1.4) * k
        ImageDraw.Draw(arrow).line([(n * k * .35, n * k * .3), (n * k * .85, n * k * .75), (n * k * 1.35, n * k * .3)], fill=p.muted, width=w, joint="curve")
        s.element_create("AMCombo.arrow", "image", img(arrow.resize((n * 2, n), Image.LANCZOS)), sticky="")
        s.layout("TCombobox", [("AMField.bg", {"sticky": "nswe", "children": [
            ("AMCombo.arrow", {"side": "right", "sticky": ""}),
            ("Combobox.padding", {"sticky": "nswe", "children": [("Combobox.textarea", {"sticky": "nswe"})]})]})])
        s.configure("TCombobox", padding=(px(10), px(6), px(2), px(6)), foreground=p.text, background=p.card)
        s.map("TCombobox", foreground=[("readonly", p.text)], selectbackground=[("readonly", p.field)],
              selectforeground=[("readonly", p.text)], fieldbackground=[("readonly", p.field)])

        # 表格、滚动条
        line = tkfont.nametofont("TkDefaultFont").metrics("linespace")
        s.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        s.configure("Treeview", background=p.card, fieldbackground=p.card, foreground=p.text, rowheight=int(line * 1.65), borderwidth=0)
        s.map("Treeview", background=[("selected", p.select)], foreground=[("selected", p.text)])
        s.configure("Treeview.Heading", background=p.card, foreground=p.muted, relief="flat", borderwidth=0, padding=(px(4), px(5)),
                    font="TkDefaultFont")
        s.map("Treeview.Heading", background=[("active", p.hover)], relief=[])
        for o, st in (("Vertical", "ns"), ("Horizontal", "ew")):
            s.layout(f"{o}.TScrollbar", [(f"{o}.Scrollbar.trough", {"sticky": st, "children": [
                (f"{o}.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
            s.configure(f"{o}.TScrollbar", background=p.thumb, troughcolor=p.card, bordercolor=p.card, lightcolor=p.thumb,
                        darkcolor=p.thumb, borderwidth=0, arrowsize=px(9), width=px(9), relief="flat", gripcount=0)
            s.map(f"{o}.TScrollbar", background=[("active", p.muted), ("disabled", p.card)],
                  lightcolor=[("disabled", p.card)], darkcolor=[("disabled", p.card)])


_theme: Theme | None = None


def get(root: tk.Misc | None = None, mode: str = "system") -> Theme:
    global _theme
    if _theme is None:
        assert root is not None
        _theme = Theme(root, mode)
    return _theme


def reset() -> None:
    """根窗口销毁后调用（测试里会先后创建多个根窗口）。"""
    global _theme
    _theme = None


def dress_window(win: tk.Toplevel) -> None:
    """窗口底色和标题栏跟随主题，切换主题时自动更新。"""
    def paint(_e=None):
        t = get()
        win.configure(background=t.p.bg)
        if sys.platform != "win32":
            return
        try:
            hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
            v = ctypes.c_int(int(t.p.dark))
            # 20 = DWMWA_USE_IMMERSIVE_DARK_MODE（Windows 10 2004 以后）；旧系统不认，忽略返回值
            ctypes.windll.dwmapi.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), 20, ctypes.byref(v), ctypes.sizeof(v))
        except (AttributeError, OSError):
            pass
    win.update_idletasks()
    paint()
    win.bind("<<ThemeChanged>>", lambda e: paint() if e.widget is win else None, add="+")
