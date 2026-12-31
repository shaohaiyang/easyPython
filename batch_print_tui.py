#!/usr/bin/env python3
"""Batch PDF/image printing TUI.

Defaults:
- Printer: last used printer from log; if no log/empty, first available printer
- Page size: A5 (toggle A4)
- Directory: current working directory
- Files: all PDF and image files found under the selected directory
"""

from __future__ import annotations

import curses
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import List, Optional

DEFAULT_PRINTER_FALLBACK = "HP_LaserJet_Pro_MFP_4104_FA9053@HP24FBE3FA9053.local"
PAGE_SIZES = ["A5", "A4"]
SUPPORTED_EXTS = {".pdf", ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".gif", ".webp"}
LOG_PATH = Path.home() / ".cache" / "batch_print_tui" / "print.log"
SEND_INTERVAL_SEC = 0.5


def find_printable_files(root: Path) -> List[Path]:
    root = root.expanduser().resolve()
    if not root.exists() or not root.is_dir():
        return []
    files = [p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in SUPPORTED_EXTS]
    # Stable sort by relative name
    return sorted(set(files), key=lambda x: str(x.relative_to(root)).lower())


def list_all_printers() -> List[str]:
    names: List[str] = []
    # Prefer lpstat -e (lists all destinations/classes)
    try:
        proc = subprocess.run(["lpstat", "-e"], capture_output=True, text=True)
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                name = line.strip()
                if name:
                    names.append(name)
    except Exception:
        pass
    if not names:
        try:
            proc = subprocess.run(["lpstat", "-a"], capture_output=True, text=True)
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    parts = line.split()
                    if parts:
                        names.append(parts[0].strip())
        except Exception:
            pass
    # Deduplicate while preserving order
    seen = set()
    out = []
    for n in names:
        if n not in seen:
            seen.add(n)
            out.append(n)
    return out


def get_printer_statuses() -> dict[str, str]:
    statuses: dict[str, str] = {}
    try:
        proc = subprocess.run(["lpstat", "-p"], capture_output=True, text=True)
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                # examples:
                # printer NAME is idle.  enabled since ...
                # printer NAME disabled since ...
                parts = line.split()
                if len(parts) >= 4 and parts[0] == "printer":
                    name = parts[1]
                    lower = line.lower()
                    if "disabled" in lower:
                        statuses[name] = "disabled"
                    elif "idle" in lower:
                        statuses[name] = "idle"
                    elif "processing" in lower:
                        statuses[name] = "processing"
                    else:
                        statuses[name] = "unknown"
    except Exception:
        pass
    return statuses


def get_system_default_printer() -> Optional[str]:
    try:
        proc = subprocess.run(["lpstat", "-d"], capture_output=True, text=True)
        if proc.returncode == 0:
            # "system default destination: NAME" or "no system default destination"
            for line in proc.stdout.splitlines():
                if ":" in line:
                    _, val = line.split(":", 1)
                    val = val.strip()
                    if val and "no system default" not in line.lower():
                        return val
    except Exception:
        pass
    return None


def read_last_used_printer(log_path: Path) -> Optional[str]:
    try:
        if not log_path.exists():
            return None
        # Read last non-empty line efficiently enough for small logs
        lines = log_path.read_text(errors="ignore").splitlines()
        for line in reversed(lines):
            line = line.strip()
            if not line:
                continue
            # format: ts \t printer=... \t size=... \t file=... \t status=... \t msg=...
            for part in line.split("\t"):
                part = part.strip()
                if part.startswith("printer="):
                    val = part[len("printer="):].strip()
                    if val:
                        return val
            # fallback: if old/simple format, ignore
        return None
    except Exception:
        return None


def append_log(log_path: Path, printer: str, page_size: str, file_path: Path, ok: bool, msg: str) -> None:
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().isoformat(timespec="seconds")
        status = "ok" if ok else "fail"
        # keep message single-line
        clean_msg = " ".join(str(msg).split())
        line = f"{ts}\tprinter={printer}\tpagesize={page_size}\tfile={file_path}\tstatus={status}\tmsg={clean_msg}\n"
        with log_path.open("a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        # Logging must not break printing
        pass


def pick_default_printer(printers: List[str], statuses: dict[str, str], last_used: Optional[str]) -> str:
    if last_used and last_used in printers:
        return last_used
    # If no log/empty, default to an available printer
    # Prefer enabled/idle printers
    for name in printers:
        if statuses.get(name) == "idle":
            return name
    for name in printers:
        if statuses.get(name) not in ("disabled",):
            return name
    # Prefer system default if present
    sys_default = get_system_default_printer()
    if sys_default and sys_default in printers:
        return sys_default
    if printers:
        return printers[0]
    return DEFAULT_PRINTER_FALLBACK


@dataclass
class AppState:
    printers: List[str] = field(default_factory=list)
    printer_statuses: dict[str, str] = field(default_factory=dict)
    printer: str = DEFAULT_PRINTER_FALLBACK
    page_size: str = "A5"
    directory: Path = field(default_factory=lambda: Path.cwd())
    files: List[Path] = field(default_factory=list)
    selected: List[bool] = field(default_factory=list)
    cursor: int = 0
    top: int = 0
    status: str = "就绪。"
    last_result: List[str] = field(default_factory=list)
    log_scroll: int = 0  # 0 = follow tail; positive = lines scrolled up from tail
    log_path: Path = LOG_PATH

    def refresh_printers(self, prefer_log: bool = False) -> None:
        self.printers = list_all_printers()
        self.printer_statuses = get_printer_statuses()
        last_used = read_last_used_printer(self.log_path)
        chosen = pick_default_printer(self.printers, self.printer_statuses, last_used)
        if prefer_log:
            self.printer = chosen
        else:
            # Keep current selection if still valid
            if self.printer not in self.printers:
                self.printer = chosen
        # If no printers discovered, keep fallback but show it
        if not self.printers:
            self.printers = [self.printer]
        # Ensure printer is in list
        if self.printer not in self.printers:
            self.printers.insert(0, self.printer)

    def refresh_files(self) -> None:
        self.files = find_printable_files(self.directory)
        self.selected = [True] * len(self.files)
        self.cursor = 0
        self.top = 0
        if not self.files:
            self.status = f"未在 {self.directory} 下找到可打印文件（PDF/图片）。"
        else:
            self.status = f"找到 {len(self.files)} 个可打印文件（默认全选）。"

    def cycle_printer(self, step: int = 1) -> None:
        if not self.printers:
            self.printers = [self.printer]
        if self.printer not in self.printers:
            self.printers.insert(0, self.printer)
        idx = self.printers.index(self.printer)
        self.printer = self.printers[(idx + step) % len(self.printers)]
        st = self.printer_statuses.get(self.printer, "")
        suffix = f" ({st})" if st else ""
        self.status = f"已选择打印机: {self.printer}{suffix}"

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

    def scroll_log(self, delta: int, visible_lines: int) -> None:
        # delta > 0 means scroll up (older), delta < 0 scroll down (newer)
        max_offset = max(0, len(self.last_result) - max(1, visible_lines))
        self.log_scroll = max(0, min(max_offset, self.log_scroll + delta))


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


def print_files(state: AppState, on_update=None) -> List[str]:
    results: List[str] = []
    chosen = [(p, i) for i, (p, sel) in enumerate(zip(state.files, state.selected), start=1) if sel]
    if not chosen:
        return ["没有选中任何文件。"]

    def emit(line: str) -> None:
        results.append(line)
        if on_update:
            on_update(results)

    for idx, (path, _) in enumerate(chosen, start=1):
        emit(f"[{idx}/{len(chosen)}] 准备: {path.name}")
        to_print, tmp_path, warn = prepare_for_print(path, state.page_size)
        if warn:
            emit(f"[{idx}/{len(chosen)}] 注意 {path.name}: {warn}")
        cmd = build_print_cmd(state.printer, state.page_size, to_print)
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True)
        except Exception as e:
            msg = str(e)
            emit(f"[{idx}/{len(chosen)}] 失败 {path.name}: {msg}")
            append_log(state.log_path, state.printer, state.page_size, path, False, msg)
            if tmp_path and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except Exception:
                    pass
            if idx < len(chosen):
                time.sleep(SEND_INTERVAL_SEC)
            continue

        if proc.returncode == 0:
            msg = proc.stdout.strip() or "已提交"
            emit(f"[{idx}/{len(chosen)}] 成功 {path.name}: {msg}")
            append_log(state.log_path, state.printer, state.page_size, path, True, msg)
        else:
            err = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
            emit(f"[{idx}/{len(chosen)}] 失败 {path.name}: {err}")
            emit(f"    命令: {' '.join(cmd)}")
            append_log(state.log_path, state.printer, state.page_size, path, False, err)

        if tmp_path and tmp_path.exists():
            try:
                tmp_path.unlink()
            except Exception:
                pass

        if idx < len(chosen):
            time.sleep(SEND_INTERVAL_SEC)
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


def printer_label(state: AppState) -> str:
    st = state.printer_statuses.get(state.printer)
    if st:
        return f"{state.printer} [{st}]"
    return state.printer


def draw(stdscr: "curses.window", state: AppState) -> None:
    stdscr.erase()
    h, w = stdscr.getmaxyx()
    if h < 12 or w < 40:
        _safe_addnstr(stdscr, 0, 0, "窗口太小，请放大终端。", max(0, w - 1))
        stdscr.refresh()
        return

    title = " 批量 PDF/图片 打印 (TUI) "
    _safe_addnstr(stdscr, 0, 0, title.center(max(0, w - 1), "=")[: max(0, w - 1)], max(0, w - 1), curses.A_BOLD)

    info_lines = [
        f"打印机 : {printer_label(state)}  (c切换, 共{len(state.printers)}台)",
        f"纸张   : {state.page_size}  (s 切换 A4/A5)",
        f"目录   : {state.directory}",
        f"文件数 : {len(state.files)}  已选: {sum(state.selected)}  间隔: {int(SEND_INTERVAL_SEC*1000)}ms",
    ]
    for i, line in enumerate(info_lines, start=1):
        _safe_addnstr(stdscr, i, 0, line, max(0, w - 1))

    help_y = 1 + len(info_lines)
    help_line = "↑/↓移动 空格选择 a全选 d改目录 c切换打印机 l列表 s纸张 p打印 r刷新 [/]日志滚动 q退出"
    _safe_addnstr(stdscr, help_y, 0, help_line, max(0, w - 1), curses.A_DIM)

    list_y = help_y + 2
    footer_h = 7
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

    # scrollable log area
    log_title_y = status_y + 2
    max_lines = h - (log_title_y + 1)
    if max_lines < 1:
        stdscr.refresh()
        return
    total = len(state.last_result)
    max_offset = max(0, total - max_lines)
    offset = min(state.log_scroll, max_offset)
    state.log_scroll = offset
    start_idx = max(0, total - max_lines - offset)
    end_idx = max(0, total - offset)
    visible = state.last_result[start_idx:end_idx]
    pos = "跟随" if offset == 0 else f"上滚{offset}行"
    _safe_addnstr(stdscr, log_title_y, 0, f"打印信息(可滚动,{pos}, {len(visible)}/{total}):", max(0, w - 1), curses.A_DIM)
    for i, line in enumerate(visible[: max(0, h - (log_title_y + 1))]):
        y = log_title_y + 1 + i
        if y >= h:
            break
        _safe_addnstr(stdscr, y, 0, line, max(0, w - 1))

    stdscr.refresh()


def run(stdscr: "curses.window") -> None:
    curses.curs_set(0)
    stdscr.keypad(True)
    state = AppState()
    state.refresh_printers(prefer_log=True)
    state.refresh_files()
    last_used = read_last_used_printer(state.log_path)
    if last_used and last_used in state.printers:
        state.status = f"已从日志选择上次打印机: {state.printer}。找到 {len(state.files)} 个可打印文件（默认全选）。"
    elif not state.log_path.exists() or (state.log_path.exists() and state.log_path.stat().st_size == 0):
        state.status = f"未找到日志，默认使用可用打印机: {state.printer}。找到 {len(state.files)} 个可打印文件（默认全选）。"
    else:
        state.status = f"日志中的上次打印机不可用，已默认: {state.printer}。找到 {len(state.files)} 个可打印文件（默认全选）。"

    while True:
        draw(stdscr, state)
        ch = stdscr.get_wch()
        h, _ = stdscr.getmaxyx()
        list_y = 1 + 4 + 2
        view_h = max(1, h - list_y - 7)
        log_lines = max(1, h - (h - 7 + 3))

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
        elif ch in ("c", "C"):
            state.cycle_printer(1)
        elif ch in ("l", "L"):
            state.last_result = []
            state.last_result.append(f"打印机列表（共 {len(state.printers)} 台，当前: {state.printer}）:")
            for n in state.printers:
                mark = "*" if n == state.printer else " "
                st = state.printer_statuses.get(n, "")
                st_txt = f" [{st}]" if st else ""
                state.last_result.append(f" {mark} {n}{st_txt}")
            if not state.log_path.exists() or state.log_path.stat().st_size == 0:
                state.last_result.append(f"日志: {state.log_path} (无/空，将默认使用可用打印机)")
            else:
                last = read_last_used_printer(state.log_path)
                state.last_result.append(f"日志: {state.log_path}")
                state.last_result.append(f"上次使用打印机: {last or '(无法解析)'}")
            state.log_scroll = 0
            state.status = "已列出所有打印机。"
        elif ch in ("r", "R"):
            state.refresh_printers()
            state.refresh_files()
            state.status = f"已刷新。打印机 {len(state.printers)} 台，文件 {len(state.files)} 个。"
        elif ch in ("[", "{"):
            state.scroll_log(1, log_lines)
        elif ch in ("]", "}"):
            state.scroll_log(-1, log_lines)
        elif ch in ("d", "D"):
            new_dir = prompt_input(stdscr, "目录路径: ", str(state.directory))
            if new_dir is None:
                state.status = "已取消目录修改。"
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
                state.log_scroll = 0
                continue
            state.status = f"正在打印 {selected_count} 个文件到 {state.printer} ({state.page_size})..."
            state.last_result = []
            state.log_scroll = 0
            draw(stdscr, state)

            def on_update(lines: List[str]) -> None:
                state.last_result = list(lines)
                # keep following tail unless user scrolled up
                draw(stdscr, state)

            state.last_result = print_files(state, on_update=on_update)
            ok = sum(1 for line in state.last_result if " 成功 " in line)
            fail = sum(1 for line in state.last_result if " 失败 " in line)
            state.status = f"打印完成：成功 {ok}，失败 {fail}，共 {len(state.last_result)} 条日志。"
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
