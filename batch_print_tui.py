#!/usr/bin/env python3
"""Batch PDF/image printing TUI.

Defaults:
- Printer: HP_LaserJet_Pro_MFP_4104_FA9053@HP24FBE3FA9053.local
- Page size: A5 (toggle A4)
- Directory: current working directory
- Files: all PDF and image files found under the selected directory
"""

from __future__ import annotations

import curses
import os
import subprocess
import tempfile
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

DEFAULT_PRINTER = "HP_LaserJet_Pro_MFP_4104_FA9053@HP24FBE3FA9053.local"
PAGE_SIZES = ["A5", "A4"]
SUPPORTED_EXTS = {".pdf", ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".gif", ".webp"}


def find_printable_files(root: Path) -> List[Path]:
    root = root.expanduser().resolve()
    if not root.exists() or not root.is_dir():
        return []
    files = [p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in SUPPORTED_EXTS]
    # Stable sort by relative name
    return sorted(set(files), key=lambda x: str(x.relative_to(root)).lower())


@dataclass
class AppState:
    printer: str = DEFAULT_PRINTER
    page_size: str = "A5"
    directory: Path = field(default_factory=lambda: Path.cwd())
    files: List[Path] = field(default_factory=list)
    selected: List[bool] = field(default_factory=list)
    cursor: int = 0
    top: int = 0
    status: str = "就绪。"
    last_result: List[str] = field(default_factory=list)

    def refresh_files(self) -> None:
        self.files = find_printable_files(self.directory)
        self.selected = [True] * len(self.files)
        self.cursor = 0
        self.top = 0
        if not self.files:
            self.status = f"未在 {self.directory} 下找到可打印文件（PDF/图片）。"
        else:
            self.status = f"找到 {len(self.files)} 个可打印文件（默认全选）。"

    def toggle_page_size(self) -> None:
        i = PAGE_SIZES.index(self.page_size) if self.page_size in PAGE_SIZES else 0
        self.page_size = PAGE_SIZES[(i + 1) % len(PAGE_SIZES)]
        self.status = f"纸张大小已切换为 {self.page_size}。"

    def visible_range(self, height: int) -> tuple[int, int]:
        if height <= 0:
            return 0, 0
        top = min(self.top, max(0, len(self.files) - height))
        self.top = top
        return top, min(len(self.files), top + height)

    def move_cursor(self, delta: int, view_height: int) -> None:
        if not self.files:
            return
        self.cursor = max(0, min(len(self.files) - 1, self.cursor + delta))
        if self.cursor < self.top:
            self.top = self.cursor
        elif view_height > 0 and self.cursor >= self.top + view_height:
            self.top = self.cursor - view_height + 1

    def toggle_current(self) -> None:
        if self.files and 0 <= self.cursor < len(self.selected):
            self.selected[self.cursor] = not self.selected[self.cursor]

    def toggle_all(self) -> None:
        if not self.files:
            return
        target = not all(self.selected)
        self.selected = [target] * len(self.files)
        self.status = "已全选。" if target else "已全部取消选择。"


def prompt_input(stdscr: "curses.window", prompt: str, initial: str = "") -> Optional[str]:
    curses.echo()
    curses.curs_set(1)
    h, w = stdscr.getmaxyx()
    line_y = h - 2
    stdscr.move(line_y, 0)
    stdscr.clrtoeol()
    max_prompt = max(10, w - 4)
    shown = prompt[:max_prompt]
    stdscr.addnstr(line_y, 0, shown, w - 1)
    stdscr.refresh()

    win = curses.newwin(1, max(1, w - len(shown) - 1), line_y, min(len(shown), w - 2))
    win.keypad(True)
    buf = list(initial)

    def redraw() -> None:
        win.erase()
        text = "".join(buf)
        # show tail if too long
        avail = max(1, w - len(shown) - 2)
        display = text[-avail:]
        win.addnstr(0, 0, display, avail)
        win.move(0, min(len(display), avail - 1))
        win.refresh()

    redraw()
    while True:
        ch = win.get_wch()
        if isinstance(ch, str) and ch in ("\n", "\r"):
            break
        if ch in (curses.KEY_BACKSPACE, "\b", "\x7f"):
            if buf:
                buf.pop()
            redraw()
            continue
        if ch == "\x1b":  # ESC cancel
            curses.noecho()
            curses.curs_set(0)
            return None
        if isinstance(ch, str) and ch.isprintable():
            buf.append(ch)
            redraw()
            continue
        # ignore other keys
    curses.noecho()
    curses.curs_set(0)
    return "".join(buf).strip()


PAGE_SIZES_PT = {"A4": (595.0, 842.0), "A5": (420.0, 595.0)}


def prepare_for_print(path: Path, page_size: str) -> tuple[Path, Optional[Path], Optional[str]]:
    """Return (path_to_print, temp_file_to_cleanup, warning).
    Images are converted to a single-page PDF for reliable printing."""
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return path, None, None
    if suffix not in SUPPORTED_EXTS:
        return path, None, None

    try:
        from PIL import Image, ImageOps
    except Exception as e:
        return path, None, f"未安装 Pillow，按原图直接打印: {e}"

    page_w_pt, page_h_pt = PAGE_SIZES_PT.get(page_size, (420.0, 595.0))
    try:
        with Image.open(path) as im:
            # Handle alpha and palette modes
            im = ImageOps.exif_transpose(im)
            if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                bg = Image.new("RGB", im.size, "white")
                rgba = im.convert("RGBA")
                bg.paste(rgba, mask=rgba.split()[-1])
                im = bg
            elif im.mode != "RGB":
                im = im.convert("RGB")
            else:
                im = im.copy()

            # Keep selected page orientation/size (A4/A5) to match lp -o PageSize.
            # Image is scaled to fit inside the page with margins.

            dpi = 200
            page_w_px = max(1, int(page_w_pt / 72 * dpi))
            page_h_px = max(1, int(page_h_pt / 72 * dpi))
            margin = int(0.2 / 2.54 * dpi)  # ~0.2 inch margin
            target_w = max(1, page_w_px - margin * 2)
            target_h = max(1, page_h_px - margin * 2)

            im.thumbnail((target_w, target_h), Image.LANCZOS)
            canvas = Image.new("RGB", (page_w_px, page_h_px), "white")
            x = (page_w_px - im.size[0]) // 2
            y = (page_h_px - im.size[1]) // 2
            canvas.paste(im, (x, y))

            fd, tmp_name = tempfile.mkstemp(prefix="batch_print_", suffix=".pdf")
            os.close(fd)
            tmp_path = Path(tmp_name)
            # Save as PDF with page size in points
            canvas.save(tmp_path, "PDF", resolution=dpi)
        return tmp_path, tmp_path, None
    except Exception as e:
        return path, None, f"图片转PDF失败，将直接打印原图: {e}"


def build_print_cmd(printer: str, page_size: str, path: Path) -> List[str]:
    cmd = [
        "lp",
        "-d", printer,
        "-o", f"PageSize={page_size}",
        "-o", "fit-to-page",
    ]
    # For images printed directly (fallback), ask CUPS to scale.
    if path.suffix.lower() in {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".gif", ".webp"}:
        cmd += ["-o", "print-scaling=auto-fit", "-o", "position=center"]
    cmd.append(str(path))
    return cmd


def print_files(state: AppState) -> List[str]:
    results = []
    chosen = [(p, i) for i, (p, sel) in enumerate(zip(state.files, state.selected), start=1) if sel]
    if not chosen:
        return ["没有选中任何文件。"]
    for idx, (path, _) in enumerate(chosen, start=1):
        to_print, tmp_path, warn = prepare_for_print(path, state.page_size)
        if warn:
            results.append(f"[{idx}/{len(chosen)}] 注意 {path.name}: {warn}")
        cmd = build_print_cmd(state.printer, state.page_size, to_print)
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True)
        except Exception as e:
            results.append(f"[{idx}/{len(chosen)}] 失败 {path.name}: {e}")
            if tmp_path and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except Exception:
                    pass
            continue
        if proc.returncode == 0:
            msg = proc.stdout.strip() or "已提交"
            results.append(f"[{idx}/{len(chosen)}] 成功 {path.name}: {msg}")
        else:
            err = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
            results.append(f"[{idx}/{len(chosen)}] 失败 {path.name}: {err}")
            results.append(f"    命令: {' '.join(cmd)}")
        if tmp_path and tmp_path.exists():
            try:
                tmp_path.unlink()
            except Exception:
                pass
    return results


def _safe_addnstr(win: "curses.window", y: int, x: int, s: str, n: int, attr: int = 0) -> None:
    """Add string but never raise on bottom-right corner / bounds."""
    try:
        h, w = win.getmaxyx()
    except Exception:
        return
    if y < 0 or y >= h or x < 0 or x >= w:
        return
    max_n = w - x
    if y == h - 1:
        # Avoid writing into the bottom-right cell, which raises in curses.
        max_n = w - x - 1
    n = min(n, max_n)
    if n <= 0:
        return
    try:
        win.addnstr(y, x, s, n, attr)
    except curses.error:
        # Ignore curses edge-case write errors (e.g. bottom-right corner).
        pass


def draw(stdscr: "curses.window", state: AppState) -> None:
    stdscr.erase()
    h, w = stdscr.getmaxyx()
    if h < 10 or w < 40:
        _safe_addnstr(stdscr, 0, 0, "窗口太小，请放大终端。", max(0, w - 1))
        stdscr.refresh()
        return

    title = " 批量 PDF/图片 打印 (TUI) "
    _safe_addnstr(stdscr, 0, 0, title.center(max(0, w - 1), "=")[: max(0, w - 1)], max(0, w - 1), curses.A_BOLD)

    info_lines = [
        f"打印机 : {state.printer}",
        f"纸张   : {state.page_size}  (s 切换 A4/A5)",
        f"目录   : {state.directory}",
        f"文件数 : {len(state.files)}  已选: {sum(state.selected)}",
    ]
    for i, line in enumerate(info_lines, start=1):
        _safe_addnstr(stdscr, i, 0, line, max(0, w - 1))

    help_y = 1 + len(info_lines)
    help_line = "↑/↓移动  空格选择  a全选/全不选  d改目录  s切换纸张  p打印  r刷新  q退出"
    _safe_addnstr(stdscr, help_y, 0, help_line, max(0, w - 1), curses.A_DIM)

    list_y = help_y + 2
    footer_h = 5
    view_h = max(1, h - list_y - footer_h)
    _safe_addnstr(stdscr, list_y - 1, 0, " 可打印文件列表 (PDF/图片) ".ljust(max(0, w - 1), "-"), max(0, w - 1))

    start, end = state.visible_range(view_h)
    if not state.files:
        _safe_addnstr(stdscr, list_y, 2, "(无可打印文件)", max(0, w - 3))
    else:
        for row, idx in enumerate(range(start, end)):
            path = state.files[idx]
            mark = "[x]" if state.selected[idx] else "[ ]"
            try:
                rel = path.relative_to(state.directory)
            except Exception:
                rel = path.name
            line = f"{mark} {rel}"
            attr = curses.A_REVERSE if idx == state.cursor else curses.A_NORMAL
            _safe_addnstr(stdscr, list_y + row, 0, line, max(0, w - 1), attr)

    status_y = h - footer_h
    try:
        stdscr.hline(status_y, 0, "-", max(0, w - 1))
    except curses.error:
        pass
    _safe_addnstr(stdscr, status_y + 1, 0, f"状态: {state.status}", max(0, w - 1))

    # show last few result lines
    max_lines = h - (status_y + 2)
    for i, line in enumerate(state.last_result[-max_lines:]):
        y = status_y + 2 + i
        if y >= h:
            break
        _safe_addnstr(stdscr, y, 0, line, max(0, w - 1))

    stdscr.refresh()


def run(stdscr: "curses.window") -> None:
    curses.curs_set(0)
    stdscr.keypad(True)
    state = AppState()
    state.refresh_files()

    while True:
        draw(stdscr, state)
        ch = stdscr.get_wch()
        h, _ = stdscr.getmaxyx()
        list_y = 1 + 4 + 2
        view_h = max(1, h - list_y - 5)

        if ch in ("q", "Q"):
            return
        elif ch == curses.KEY_UP or ch == "k":
            state.move_cursor(-1, view_h)
        elif ch == curses.KEY_DOWN or ch == "j":
            state.move_cursor(1, view_h)
        elif ch == curses.KEY_PPAGE:
            state.move_cursor(-view_h, view_h)
        elif ch == curses.KEY_NPAGE:
            state.move_cursor(view_h, view_h)
        elif ch in (" ",):
            state.toggle_current()
            state.move_cursor(1, view_h)
        elif ch in ("a", "A"):
            state.toggle_all()
        elif ch in ("s", "S"):
            state.toggle_page_size()
        elif ch in ("r", "R"):
            state.refresh_files()
        elif ch in ("d", "D"):
            new_dir = prompt_input(stdscr, "目录路径: ", str(state.directory))
            if new_dir is None:
                state.status = "已取消目录修改."
            elif new_dir == "":
                state.status = "目录未更改。"
            else:
                p = Path(new_dir).expanduser()
                if not p.is_absolute():
                    p = (state.directory / p).resolve()
                else:
                    p = p.resolve()
                if p.exists() and p.is_dir():
                    state.directory = p
                    state.refresh_files()
                else:
                    state.status = f"目录无效: {p}"
        elif ch in ("p", "P"):
            selected_count = sum(state.selected)
            if selected_count == 0:
                state.status = "没有选中任何文件，无法打印。"
                state.last_result = []
                continue
            state.status = f"正在打印 {selected_count} 个文件到 {state.printer} ({state.page_size})..."
            state.last_result = []
            draw(stdscr, state)
            state.last_result = print_files(state)
            ok = sum(1 for line in state.last_result if " 成功 " in line)
            fail = sum(1 for line in state.last_result if " 失败 " in line)
            state.status = f"打印完成：成功 {ok}，失败 {fail}，共 {len(state.last_result)}。"
        elif ch in ("g",):
            state.move_cursor(-10**9, view_h)
        elif ch in ("G",):
            state.move_cursor(10**9, view_h)


def main() -> int:
    try:
        curses.wrapper(run)
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
