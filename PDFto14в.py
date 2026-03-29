#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PDF & EPUB Toolkit v4.1 Pro
• Главное меню со всеми утилитами
• Визуальный конструктор (Canvas, асинхронная загрузка, drag-and-drop)
• Мульти-выбор (Ctrl/Shift), Undo/Redo, Поиск, Экспорт
• Кэширование превью, логирование
• Совместимо с Python 3.8+
"""

import os
import sys
import re
import json
import hashlib
import logging
import threading
import tempfile
from pathlib import Path
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from queue import Queue, Empty
from typing import Optional, List, Dict, Tuple, Any

from tkinter import filedialog, messagebox, simpledialog, ttk
import tkinter as tk
import webbrowser

# PDF/EPUB библиотеки
from pypdf import PdfReader, PdfWriter
from ebooklib import epub, ITEM_DOCUMENT
import weasyprint
import fitz  # PyMuPDF
from PIL import Image, ImageTk


# ===================================================================
# КОНФИГУРАЦИЯ
# ===================================================================

class Config:
    """Глобальные настройки приложения"""
    THUMBNAIL_ZOOM_SMALL = 0.12
    THUMBNAIL_ZOOM_MEDIUM = 0.18
    THUMBNAIL_ZOOM_LARGE = 0.25
    COLUMNS = 4
    MAX_PAGES_FOR_FULL_PREVIEW = 200

    CACHE_DIR = Path.home() / ".pdftoolkit" / "cache"
    CACHE_MAX_SIZE_MB = 500

    MAX_WORKERS = 2
    UI_UPDATE_BATCH = 15
    UNDO_STACK_SIZE = 20

    SELECTION_COLOR = "#0078D7"
    SELECTION_BG = "#ebf5fb"
    THUMB_WIDTH = 120
    THUMB_HEIGHT = 170
    PADDING = 15


# ===================================================================
# ЛОГИРОВАНИЕ
# ===================================================================

def setup_logging():
    log_dir = Config.CACHE_DIR / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        handlers=[
            logging.FileHandler(log_dir / "app.log", encoding='utf-8', mode='a'),
            logging.StreamHandler(sys.stdout)
        ]
    )
    return logging.getLogger(__name__)


logger = setup_logging()


# ===================================================================
# КОНТЕКСТНЫЙ МЕНЕДЖЕР ДЛЯ PDF
# ===================================================================

@contextmanager
def safe_pdf_open(path: str, mode: str = "r"):
    doc = None
    try:
        doc = fitz.open(path) if mode == "r" else fitz.Document()
        logger.debug(f"Открыт: {path}")
        yield doc
    except fitz.FileDataError as e:
        logger.error(f"Повреждён: {path}: {e}")
        raise ValueError(f"Файл повреждён: {path}")
    except Exception as e:
        logger.exception(f"Ошибка {path}: {e}")
        raise
    finally:
        if doc and not doc.is_closed:
            doc.close()


# ===================================================================
# КЭШИРОВАНИЕ МИНИАТЮР
# ===================================================================

class ThumbnailCache:
    def __init__(self, cache_dir: Path = None):
        self.cache_dir = cache_dir or Config.CACHE_DIR / "thumbnails"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._memory_cache: Dict[str, Any] = {}
        self.index: Dict[str, Any] = {}
        self._lock = threading.Lock()
        self._load_index()

    def _load_index(self):
        idx_file = self.cache_dir / "index.json"
        if idx_file.exists():
            try:
                with open(idx_file, 'r', encoding='utf-8') as f:
                    self.index = json.load(f)
            except:
                self.index = {}

    def _save_index(self):
        try:
            with self._lock:
                with open(self.cache_dir / "index.json", 'w', encoding='utf-8') as f:
                    json.dump(self.index, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.warning(f"Кэш индекс: {e}")

    def _get_key(self, path: str, idx: int, zoom: float) -> str:
        st = os.stat(path)
        data = f"{path}:{st.st_mtime}:{idx}:{zoom}"
        return hashlib.md5(data.encode()).hexdigest()

    def get(self, path: str, idx: int, zoom: float) -> Optional[ImageTk.PhotoImage]:
        key = self._get_key(path, idx, zoom)
        if key in self._memory_cache:
            return self._memory_cache[key]
        f = self.cache_dir / f"{key}.png"
        if f.exists():
            try:
                img = Image.open(f)
                tk_img = ImageTk.PhotoImage(img)
                self._memory_cache[key] = tk_img
                if len(self._memory_cache) > 50:
                    self._memory_cache.pop(next(iter(self._memory_cache)))
                return tk_img
            except:
                pass
        return None

    def save(self, path: str, idx: int, zoom: float, img: Image.Image) -> Optional[ImageTk.PhotoImage]:
        key = self._get_key(path, idx, zoom)
        f = self.cache_dir / f"{key}.png"
        try:
            if img.mode != 'RGB':
                img = img.convert('RGB')
            img.save(f, "PNG", optimize=True)
            tk_img = ImageTk.PhotoImage(img)
            with self._lock:
                self._memory_cache[key] = tk_img
                self.index[key] = {'path': path, 'page': idx, 'zoom': zoom, 'ts': os.path.getmtime(f)}
            self._save_index()
            self._cleanup()
            return tk_img
        except Exception as e:
            logger.error(f"Кэш сохранение: {e}")
            return ImageTk.PhotoImage(img)

    def _cleanup(self):
        try:
            total = sum(s.stat().st_size for s in self.cache_dir.glob("*.png"))
            if total > Config.CACHE_MAX_SIZE_MB * 1024 * 1024:
                files = sorted([(f, f.stat().st_mtime) for f in self.cache_dir.glob("*.png")], key=lambda x: x[1])
                to_del = [f.stem for f, _ in files[:len(files) // 3]]
                for k in to_del:
                    cache_file = self.cache_dir / f"{k}.png"
                    if cache_file.exists():
                        cache_file.unlink()
                    self.index.pop(k, None)
                self._save_index()
        except Exception as e:
            logger.warning(f"Кэш очистка: {e}")


# ===================================================================
# ИСТОРИЯ ДЕЙСТВИЙ (UNDO/REDO)
# ===================================================================

class Action:
    def __init__(self, name: str):
        self.name = name

    def execute(self, ctx):
        raise NotImplementedError

    def undo(self, ctx):
        raise NotImplementedError


class ReorderAction(Action):
    def __init__(self, old_order: List[int], new_order: List[int]):
        super().__init__("Перемещение")
        self.old, self.new = old_order, new_order

    def execute(self, ctx):
        ctx._apply_order(self.new)

    def undo(self, ctx):
        ctx._apply_order(self.old)


class RotateAction(Action):
    def __init__(self, indices: List[int], old_rots: List[int], new_rots: List[int]):
        super().__init__("Вращение")
        self.indices, self.old_rots, self.new_rots = indices, old_rots, new_rots

    def execute(self, ctx):
        for i, r in zip(self.indices, self.new_rots):
            if 0 <= i < len(ctx.pages):
                ctx.pages[i].rotation = r

    def undo(self, ctx):
        for i, r in zip(self.indices, self.old_rots):
            if 0 <= i < len(ctx.pages):
                ctx.pages[i].rotation = r


class DeleteAction(Action):
    def __init__(self, indices: List[int], data: List[Dict]):
        super().__init__("Удаление")
        self.indices, self.data = sorted(indices, reverse=True), data

    def execute(self, ctx):
        pass

    def undo(self, ctx):
        for i, d in zip(sorted(self.indices), self.data):
            ctx.pages.insert(i, d)
        ctx._refresh()


class InsertAction(Action):
    def __init__(self, inserted: List[int], src_path: str, src_indices: List[int]):
        super().__init__("Вставка")
        self.inserted, self.src_path, self.src_indices = inserted, src_path, src_indices

    def execute(self, ctx):
        pass

    def undo(self, ctx):
        for i in sorted(self.inserted, reverse=True):
            if 0 <= i < len(ctx.pages):
                ctx.pages.pop(i)


class ActionHistory:
    def __init__(self, max_steps: int = Config.UNDO_STACK_SIZE):
        self.undo_stack: List[Action] = []
        self.redo_stack: List[Action] = []
        self.max = max_steps
        self._lock = threading.Lock()

    def push(self, a: Action):
        with self._lock:
            self.undo_stack.append(a)
            if len(self.undo_stack) > self.max:
                self.undo_stack.pop(0)
            self.redo_stack.clear()

    def undo(self, ctx) -> bool:
        with self._lock:
            if not self.undo_stack:
                return False
            a = self.undo_stack.pop()
            a.undo(ctx)
            self.redo_stack.append(a)
            return True

    def redo(self, ctx) -> bool:
        with self._lock:
            if not self.redo_stack:
                return False
            a = self.redo_stack.pop()
            a.execute(ctx)
            self.undo_stack.append(a)
            return True

    def can_undo(self):
        return bool(self.undo_stack)

    def can_redo(self):
        return bool(self.redo_stack)

    def clear(self):
        with self._lock:
            self.undo_stack.clear()
            self.redo_stack.clear()


# ===================================================================
# АСИНХРОННАЯ ЗАГРУЗКА МИНИАТЮР
# ===================================================================

class AsyncPDFLoader:
    def __init__(self, pdf_path: str, zoom: float, cache: ThumbnailCache):
        self.path, self.zoom, self.cache = pdf_path, zoom, cache
        self.queue: Queue = Queue()
        self.running = True
        self.executor = ThreadPoolExecutor(max_workers=Config.MAX_WORKERS)
        self.executor.submit(self._load)

    def _load(self):
        try:
            with safe_pdf_open(self.path) as doc:
                mat = fitz.Matrix(self.zoom, self.zoom)
                for i in range(doc.page_count):
                    if not self.running:
                        break
                    page = doc[i]
                    pix = page.get_pixmap(matrix=mat, alpha=False)
                    img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                    cached = self.cache.get(self.path, i, self.zoom)
                    if not cached:
                        cached = self.cache.save(self.path, i, self.zoom, img)
                    self.queue.put((i, cached))
        except Exception as e:
            logger.error(f"Loader error: {e}")

    def stop(self):
        self.running = False
        self.executor.shutdown(wait=False)


# ===================================================================
# МОДЕЛЬ СТРАНИЦЫ
# ===================================================================

class PageData:
    def __init__(self, filepath: str, page_num: int, rotation: int = 0):
        self.filepath = filepath
        self.page_num = page_num
        self.rotation = rotation
        self.photo: Optional[ImageTk.PhotoImage] = None
        self.drawn = False
        self.rect_id = None
        self.img_id = None
        self.text_id = None
        self.selected = False


# ===================================================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# ===================================================================

def parse_page_spec(spec: str, total: int):
    if not spec.strip():
        raise ValueError("Не указаны страницы")
    pages = set()
    for part in spec.replace(" ", "").split(","):
        if '-' in part:
            s, e = map(int, part.split('-'))
            if s < 1 or e < 1 or s > total or e > total or s > e:
                raise ValueError(f"Неверный диапазон: {part}")
            pages.update(range(s - 1, e))
        else:
            n = int(part)
            if n < 1 or n > total:
                raise ValueError(f"Страница {n} вне диапазона")
            pages.add(n - 1)
    return sorted(pages)


def extract_selected_pages(pdf_path: str, spec: str):
    """🔥 ИСПРАВЛЕНО: вынос re.sub() из f-string"""
    with safe_pdf_open(pdf_path) as doc:
        total = doc.page_count
        sel = parse_page_spec(spec, total)
        if not sel:
            raise ValueError("Нет выбранных страниц")
        writer = PdfWriter()
        for i in sel:
            writer.add_page(doc.load_page(i))
        base, ext = os.path.splitext(pdf_path)
        # 🔥 Выносим выражение с обратным слэшем из f-string
        safe_spec = re.sub(r'[<>:"/\\|?*]', '_', spec)
        out = f"{base}_pages_{safe_spec}{ext}"
        with open(out, 'wb') as f:
            writer.write(f)
        return out


def extract_pages(pdf_path, per_file):
    reader = PdfReader(pdf_path)
    base, ext = os.path.splitext(pdf_path)
    for i in range(0, len(reader.pages), per_file):
        w = PdfWriter()
        for j in range(per_file):
            if i + j < len(reader.pages):
                w.add_page(reader.pages[i + j])
        out = f"{base}_part_{i // per_file + 1}{ext}"
        with open(out, 'wb') as f:
            w.write(f)


def combine_pdfs(pdf_list, output_path):
    w = PdfWriter()
    for p in pdf_list:
        r = PdfReader(p)
        for pg in r.pages:
            w.add_page(pg)
    with open(output_path, 'wb') as f:
        w.write(f)


def extract_pages_from_folder(folder_path, page_spec):
    src = Path(folder_path)
    safe_spec = page_spec.replace(',', '_').replace('-', '_')
    out_dir = src / f"pages_{safe_spec}"
    out_dir.mkdir(exist_ok=True)
    cnt = 0
    for pdf in src.glob("*.pdf"):
        try:
            r = PdfReader(pdf)
            sel = parse_page_spec(page_spec, len(r.pages))
            if not sel:
                continue
            w = PdfWriter()
            for i in sel:
                w.add_page(r.pages[i])
            with open(out_dir / pdf.name, 'wb') as f:
                w.write(f)
            cnt += 1
        except Exception as e:
            logger.error(f"{pdf}: {e}")
    return cnt


def epub_to_pdf(epub_path: str, pdf_path: str):
    """🔥 ИСПРАВЛЕНО: вынос separator из f-string"""
    book = epub.read_epub(epub_path)
    parts = [it.get_body_content().decode('utf-8', errors='ignore')
             for it in book.get_items_of_type(ITEM_DOCUMENT)]

    # 🔥 Выносим строку с обратными слэшами из f-string
    separator = '<hr style="page-break-after:always;">'
    html = f"<html><head><meta charset='utf-8'></head><body>{separator.join(parts)}</body></html>"

    weasyprint.HTML(string=html).write_pdf(pdf_path)


# ===================================================================
# ВИЗУАЛЬНЫЙ КОНСТРУКТОР (ОТДЕЛЬНОЕ ОКНО)
# ===================================================================

class VisualConstructor(tk.Toplevel):
    """Отдельное окно визуального конструктора PDF"""

    def __init__(self, parent):
        super().__init__(parent)
        self.title("Визуальный конструктор PDF v4.1")
        self.geometry("1100x800")
        self.transient(parent)

        self.pages: List[PageData] = []
        self.loaders: List[AsyncPDFLoader] = []
        self.drag_data: Optional[Dict] = None
        self.selected_indices: set = set()
        self.history = ActionHistory()
        self.cache = ThumbnailCache()

        # Заглушка для миниатюр
        img = Image.new("RGB", (Config.THUMB_WIDTH, Config.THUMB_HEIGHT), "#f0f0f0")
        self.dummy = ImageTk.PhotoImage(img)

        self._setup_ui()
        self._bind_hotkeys()

    def _bind_hotkeys(self):
        self.bind("<Control-z>", lambda e: self.undo())
        self.bind("<Control-y>", lambda e: self.redo())
        self.bind("<Delete>", lambda e: self._delete_selected())

    def _setup_ui(self):
        # Toolbar
        tb = ttk.Frame(self)
        tb.pack(fill=tk.X, padx=5, pady=2)

        ttk.Button(tb, text="📂 Открыть", command=self._open_pdf).pack(side=tk.LEFT, padx=2)
        ttk.Button(tb, text="💾 Сохранить", command=self._save_pdf).pack(side=tk.LEFT, padx=2)
        ttk.Button(tb, text="➕ Вставить", command=self._insert_pdf).pack(side=tk.LEFT, padx=2)
        ttk.Button(tb, text="↶ Отмена", command=self.undo).pack(side=tk.LEFT, padx=2)
        ttk.Button(tb, text="↷ Повтор", command=self.redo).pack(side=tk.LEFT, padx=2)
        ttk.Button(tb, text="↺ Влево", command=lambda: self._rotate_selected(-90)).pack(side=tk.LEFT, padx=2)
        ttk.Button(tb, text="↻ Вправо", command=lambda: self._rotate_selected(90)).pack(side=tk.LEFT, padx=2)
        ttk.Button(tb, text="❌ Удалить", command=self._delete_selected).pack(side=tk.LEFT, padx=2)
        ttk.Button(tb, text="📤 Экспорт", command=self._export_selected).pack(side=tk.LEFT, padx=2)
        ttk.Button(tb, text="✖ Очистить", command=self._clear_all).pack(side=tk.LEFT, padx=2)

        # Поиск
        ttk.Label(tb, text="🔍").pack(side=tk.RIGHT, padx=2)
        self.search_var = tk.StringVar()
        search_entry = ttk.Entry(tb, textvariable=self.search_var, width=20)
        search_entry.pack(side=tk.RIGHT, padx=2)
        search_entry.bind("<KeyRelease>", lambda e: self._layout())

        # Canvas
        self.canvas = tk.Canvas(self, bg="#e8e8e8", highlightthickness=0)
        vsb = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=vsb.set)

        vsb.pack(side=tk.RIGHT, fill=tk.Y)
        self.canvas.pack(fill=tk.BOTH, expand=True, padx=5, pady=5)

        self.canvas.bind("<Configure>", self._on_resize)
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        self.canvas.bind("<Button-4>", lambda e: self.canvas.yview_scroll(-1, "units"))
        self.canvas.bind("<Button-5>", lambda e: self.canvas.yview_scroll(1, "units"))

        # Статус
        self.status_var = tk.StringVar(value="Готов")
        ttk.Label(self, textvariable=self.status_var, relief=tk.SUNKEN, anchor=tk.W).pack(side=tk.BOTTOM, fill=tk.X)

    def _on_wheel(self, e):
        if e.delta:
            self.canvas.yview_scroll(int(-e.delta / 120), "units")

    def _on_resize(self, e):
        if hasattr(self, '_resize_timer'):
            self.after_cancel(self._resize_timer)
        self._resize_timer = self.after(100, lambda: self._layout())

    def _get_zoom(self):
        n = len(self.pages)
        if n > 100:
            return Config.THUMBNAIL_ZOOM_SMALL
        if n > 50:
            return Config.THUMBNAIL_ZOOM_MEDIUM
        return Config.THUMBNAIL_ZOOM_LARGE

    def _open_pdf(self):
        path = filedialog.askopenfilename(filetypes=[("PDF", "*.pdf")])
        if path:
            self._add_pdf(path)

    def _add_pdf(self, path: str):
        try:
            with safe_pdf_open(path) as doc:
                count = doc.page_count
        except Exception as e:
            messagebox.showerror("Ошибка", f"Не удалось открыть: {e}")
            return

        added = []
        for i in range(count):
            pg = PageData(path, i)
            self.pages.append(pg)
            added.append(pg)

        self._layout()

        loader = AsyncPDFLoader(path, self._get_zoom(), self.cache)
        self.loaders.append(loader)
        self._process_loader(loader, added)
        self.status_var.set(f"Открыто: {os.path.basename(path)} ({count} стр.)")

    def _process_loader(self, loader, added):
        try:
            for _ in range(Config.UI_UPDATE_BATCH):
                idx, photo = loader.queue.get_nowait()
                pg = next((p for p in added if p.page_num == idx), None)
                if pg:
                    pg.photo = photo
                    if pg.drawn and pg.img_id:
                        self.canvas.itemconfig(pg.img_id, image=photo)
        except Empty:
            pass
        if loader.running or not loader.queue.empty():
            self.after(20, lambda: self._process_loader(loader, added))
        elif loader in self.loaders:
            self.loaders.remove(loader)

    def _layout(self):
        self.canvas.delete("all")
        col, row, max_y = 0, 0, 0
        pad, tw, th = Config.PADDING, Config.THUMB_WIDTH, Config.THUMB_HEIGHT
        search = self.search_var.get().strip().lower()

        for i, pg in enumerate(self.pages):
            if search and not self._matches(pg, search):
                continue

            x = pad + col * (tw + pad)
            y = pad + row * (th + pad + 25)

            fill = Config.SELECTION_BG if pg.selected else "white"
            outline = Config.SELECTION_COLOR if pg.selected else "#ccc"

            rect_id = self.canvas.create_rectangle(x, y, x + tw, y + th, fill=fill, outline=outline, width=2)
            img_id = self.canvas.create_image(x + tw / 2, y + th / 2, image=pg.photo or self.dummy)
            text_id = self.canvas.create_text(x + tw / 2, y + th + 12, text=str(pg.page_num + 1), fill="#333",
                                              font=("Arial", 9))

            pg.rect_id = rect_id
            pg.img_id = img_id
            pg.text_id = text_id
            pg.drawn = True

            for iid in (rect_id, img_id, text_id):
                self.canvas.tag_bind(iid, "<Button-1>", lambda e, idx=i: self._on_click(idx, e))
                self.canvas.tag_bind(iid, "<B1-Motion>", self._on_drag)
                self.canvas.tag_bind(iid, "<ButtonRelease-1>", self._on_drop)
                self.canvas.tag_bind(iid, "<Button-3>", lambda e, idx=i: self._on_rclick(idx, e))
                self.canvas.tag_bind(iid, "<Button-2>", lambda e, idx=i: self._on_rclick(idx, e))

            col += 1
            if col >= Config.COLUMNS:
                col, row = 0, row + 1
            max_y = max(max_y, y + th + 30)

        self.canvas.config(scrollregion=(0, 0, self.canvas.winfo_width(), max_y + 30))

    def _matches(self, pg: PageData, text: str) -> bool:
        if not text:
            return True
        if text.isdigit() and str(pg.page_num + 1) == text:
            return True
        try:
            with safe_pdf_open(pg.filepath) as doc:
                return text in doc[pg.page_num].get_text("text").lower()
        except:
            return False

    def _on_click(self, idx: int, event):
        ctrl = event.state & 0x0004 or event.state & 0x0008
        shift = event.state & 0x0001

        if shift and self.selected_indices:
            last = max(self.selected_indices)
            for i in range(min(last, idx), max(last, idx) + 1):
                self._toggle_select(i, True)
        elif ctrl:
            self._toggle_select(idx, not self.pages[idx].selected)
        else:
            self._clear_selection()
            self._toggle_select(idx, True)

    def _toggle_select(self, idx: int, state: bool):
        if 0 <= idx < len(self.pages):
            self.pages[idx].selected = state
            if state:
                self.selected_indices.add(idx)
            else:
                self.selected_indices.discard(idx)
            pg = self.pages[idx]
            if pg.drawn:
                fill = Config.SELECTION_BG if state else "white"
                outline = Config.SELECTION_COLOR if state else "#ccc"
                self.canvas.itemconfig(pg.rect_id, fill=fill, outline=outline)

    def _clear_selection(self):
        for i in list(self.selected_indices):
            if i < len(self.pages) and self.pages[i].drawn:
                pg = self.pages[i]
                pg.selected = False
                self.canvas.itemconfig(pg.rect_id, fill="white", outline="#ccc")
        self.selected_indices.clear()

    def _on_drag(self, event):
        if not self.drag_data:
            return
        dx, dy = event.x - self.drag_data["x"], event.y - self.drag_data["y"]
        pg = self.pages[self.drag_data["idx"]]
        if pg.drawn:
            self.canvas.move(pg.rect_id, dx, dy)
            self.canvas.move(pg.img_id, dx, dy)
            self.canvas.move(pg.text_id, dx, dy)
        self.drag_data["x"], self.drag_data["y"] = event.x, event.y

    def _on_drop(self, event):
        if not self.drag_data:
            return
        idx = self.drag_data["idx"]
        pg = self.pages[idx]
        if pg.drawn:
            self.canvas.itemconfig(pg.rect_id, outline="#ccc")
            coords = self.canvas.coords(pg.rect_id)
            if coords:
                cx, cy = (coords[0] + coords[2]) / 2, (coords[1] + coords[3]) / 2
                col = int((cx - Config.PADDING) // (Config.THUMB_WIDTH + Config.PADDING))
                row = int((cy - Config.PADDING) // (Config.THUMB_HEIGHT + Config.PADDING + 25))
                col = max(0, min(col, Config.COLUMNS - 1))
                row = max(0, row)
                new_idx = max(0, min(row * Config.COLUMNS + col, len(self.pages) - 1))
                if new_idx != idx:
                    old_order = list(range(len(self.pages)))
                    self.pages.insert(new_idx, self.pages.pop(idx))
                    new_order = list(range(len(self.pages)))
                    self.history.push(ReorderAction(old_order, new_order))
                    self._layout()
        self.drag_data = None

    def _on_rclick(self, idx: int, event):
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label="↻ Повернуть вправо", command=lambda: self._rotate_selected(90))
        menu.add_command(label="↺ Повернуть влево", command=lambda: self._rotate_selected(-90))
        menu.add_separator()
        menu.add_command(label="📤 Экспортировать...", command=lambda: self._export_selected())
        menu.add_separator()
        menu.add_command(label="❌ Удалить", command=lambda: self._delete_selected())
        menu.tk_popup(event.x_root, event.y_root)

    def _rotate_selected(self, angle: int):
        if not self.selected_indices:
            return
        indices = sorted(self.selected_indices)
        old_rots = [self.pages[i].rotation for i in indices]
        new_rots = [(r + angle) % 360 for r in old_rots]
        for i, r in zip(indices, new_rots):
            self.pages[i].rotation = r
        self.history.push(RotateAction(indices, old_rots, new_rots))
        self._refresh_thumbs(indices)

    def _refresh_thumbs(self, indices):
        zoom = self._get_zoom()
        for i in indices:
            if i < len(self.pages):
                pg = self.pages[i]
                try:
                    with safe_pdf_open(pg.filepath) as doc:
                        page = doc[pg.page_num]
                        page.set_rotation(pg.rotation)
                        mat = fitz.Matrix(zoom, zoom)
                        pix = page.get_pixmap(matrix=mat)
                        img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                        pg.photo = self.cache.save(pg.filepath, pg.page_num, zoom, img)
                        if pg.drawn and pg.img_id:
                            self.canvas.itemconfig(pg.img_id, image=pg.photo)
                except Exception as e:
                    logger.error(f"Refresh thumb {i}: {e}")

    def _delete_selected(self):
        if not self.selected_indices:
            return
        indices = sorted(self.selected_indices)
        if len(indices) > 1:
            if not messagebox.askyesno("Подтверждение", f"Удалить {len(indices)} страниц?"):
                return
        data = [self.pages[i].__dict__.copy() for i in indices]
        for i in reversed(indices):
            if 0 <= i < len(self.pages):
                pg = self.pages.pop(i)
                if pg.drawn:
                    self.canvas.delete(pg.rect_id, pg.img_id, pg.text_id)
        self.history.push(DeleteAction(indices, data))
        self.selected_indices.clear()
        self._layout()

    def _export_selected(self):
        if not self.selected_indices:
            return
        out = filedialog.asksaveasfilename(defaultextension=".pdf", filetypes=[("PDF", "*.pdf")])
        if not out:
            return
        try:
            writer = PdfWriter()
            for i in sorted(self.selected_indices):
                pg = self.pages[i]
                with safe_pdf_open(pg.filepath) as doc:
                    page = doc.load_page(pg.page_num)
                    page.set_rotation(pg.rotation)
                    writer.add_page(page)
            with open(out, 'wb') as f:
                writer.write(f)
            messagebox.showinfo("Готово", f"Экспортировано {len(self.selected_indices)} страниц")
        except Exception as e:
            messagebox.showerror("Ошибка", f"Экспорт: {e}")

    def _insert_pdf(self):
        path = filedialog.askopenfilename(filetypes=[("PDF", "*.pdf")])
        if not path:
            return

        try:
            with safe_pdf_open(path) as doc:
                count = doc.page_count
        except Exception as e:
            messagebox.showerror("Ошибка", f"Не удалось открыть: {e}")
            return

        sel = simpledialog.askstring("Выбор страниц", f"Введите страницы (1-{count}):", initialvalue="1")
        if not sel:
            return
        try:
            indices = parse_page_spec(sel, count)
        except Exception as e:
            messagebox.showerror("Ошибка", str(e))
            return

        insert_pos = max(self.selected_indices) + 1 if self.selected_indices else len(self.pages)

        inserted = []
        for src_idx in indices:
            pg = PageData(path, src_idx)
            self.pages.insert(insert_pos, pg)
            inserted.append(insert_pos)
            insert_pos += 1

        self.history.push(InsertAction(inserted, path, indices))
        self._layout()

        loader = AsyncPDFLoader(path, self._get_zoom(), self.cache)
        self.loaders.append(loader)
        added = [self.pages[i] for i in inserted]
        self._process_loader(loader, added)

    def _save_pdf(self):
        if not self.pages:
            messagebox.showwarning("Пусто", "Нет страниц для сохранения.")
            return
        out = filedialog.asksaveasfilename(defaultextension=".pdf", filetypes=[("PDF", "*.pdf")])
        if not out:
            return
        try:
            writer = fitz.open()
            open_docs = {}
            for pg in self.pages:
                if pg.filepath not in open_docs:
                    open_docs[pg.filepath] = fitz.open(pg.filepath)
                doc = open_docs[pg.filepath]
                writer.insert_pdf(doc, from_page=pg.page_num, to_page=pg.page_num)
                out_page = writer[-1]
                out_page.set_rotation(pg.rotation)
            writer.save(out, garbage=3, deflate=True)
            writer.close()
            for d in open_docs.values():
                d.close()
            messagebox.showinfo("Готово", "Файл сохранён!")
        except Exception as e:
            messagebox.showerror("Ошибка", f"Сохранение: {e}")

    def undo(self):
        if self.history.undo(self):
            self._layout()

    def redo(self):
        if self.history.redo(self):
            self._layout()

    def _apply_order(self, order: List[int]):
        new_pages = [self.pages[i] for i in order]
        self.pages = new_pages
        self._layout()

    def _refresh(self):
        self._layout()

    def _clear_all(self):
        if not self.pages or not messagebox.askyesno("Очистить", "Удалить все страницы?"):
            return
        for l in self.loaders:
            l.stop()
        self.loaders.clear()
        self.canvas.delete("all")
        self.pages.clear()
        self.selected_indices.clear()
        self.history.clear()
        self.status_var.set("Готов")

    def destroy(self):
        for l in self.loaders:
            l.stop()
        super().destroy()


# ===================================================================
# ГЛАВНОЕ ПРИЛОЖЕНИЕ
# ===================================================================

class PdfApp:
    def __init__(self, root):
        self.root = root
        self.root.title("PDF & EPUB Toolkit v4.1 Pro")
        self.root.geometry("650x780")
        self.root.minsize(600, 650)

        # Центрирование
        self.root.update_idletasks()
        x = (self.root.winfo_screenwidth() - self.root.winfo_reqwidth()) // 2
        y = (self.root.winfo_screenheight() - self.root.winfo_reqheight()) // 2
        self.root.geometry(f"+{x}+{y}")

        main = tk.Frame(root, padx=20, pady=20)
        main.pack(fill=tk.BOTH, expand=True)

        tk.Label(main, text="PDF & EPUB Toolkit v4.1 Pro",
                 font=("Arial", 16, "bold"), fg="#2c3e50").pack(pady=(0, 20))

        btn_frame = tk.Frame(main)
        btn_frame.pack(fill=tk.X, pady=5)

        # Кнопка конструктора
        btn_constructor = tk.Button(
            btn_frame,
            text="✨ ВИЗУАЛЬНЫЙ КОНСТРУКТОР PDF ✨\n(Просмотр, вращение, удаление, вставка, drag-and-drop)",
            command=self.open_constructor,
            width=45,
            height=3,
            bg="#8e44ad",
            fg="white",
            font=("Arial", 11, "bold"),
            relief=tk.RAISED,
            bd=3
        )
        btn_constructor.pack(pady=(0, 15))
        btn_constructor.bind("<Enter>", lambda e, b=btn_constructor: b.config(bg="#9b59b6"))
        btn_constructor.bind("<Leave>", lambda e, b=btn_constructor: b.config(bg="#8e44ad"))

        tk.Label(btn_frame, text="Быстрые автоматические утилиты:", fg="#7f8c8d", font=("Arial", 9, "italic")).pack(
            pady=(5, 5))

        # Кнопки утилит
        buttons = [
            ("Разделить PDF на фрагменты", self.split_pdf, "#3498db"),
            ("Вырезать указанные страницы из PDF", self.extract_custom_pages, "#e74c3c"),
            ("Вырезать страницы из всех PDF в папке", self.extract_pages_from_folder, "#9b59b6"),
            ("Собрать PDF-файлы в один", self.merge_pdfs, "#2ecc71"),
            ("Конвертировать EPUB в PDF", self.convert_epub_to_pdf, "#f39c12"),
        ]

        for text, command, color in buttons:
            btn = tk.Button(
                btn_frame, text=text, command=command, width=45, height=2,
                bg=color, fg="white", font=("Arial", 10, "bold"), relief=tk.RAISED, bd=2
            )
            btn.pack(pady=4)
            btn.bind("<Enter>", lambda e, b=btn, c=color: b.config(bg=self._lighten_color(c)))
            btn.bind("<Leave>", lambda e, b=btn, c=color: b.config(bg=c))

        # Статус бар
        self.status = tk.Label(main, text="Готов к работе", bd=1, relief=tk.SUNKEN, anchor=tk.W)
        self.status.pack(fill=tk.X, side=tk.BOTTOM, pady=(20, 0))

        # Email
        email_frame = tk.Frame(main, bd=1, relief=tk.SUNKEN, bg="#f9f9f9")
        email_frame.pack(fill=tk.X, side=tk.BOTTOM, pady=(10, 0))
        email = "89296513323@yandex.ru"
        email_lbl = tk.Label(email_frame, text=f"Вопросы и предложения: {email}", fg="blue", cursor="hand2",
                             bg="#f9f9f9", font=("Arial", 9))
        email_lbl.pack(pady=8)
        email_lbl.bind("<Button-1>", lambda e: webbrowser.open(f"mailto:{email}"))

    def _lighten_color(self, color, factor=0.7):
        if color.startswith('#'):
            rgb = tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))
            light_rgb = tuple(min(255, int(c + (255 - c) * factor)) for c in rgb)
            return f'#{light_rgb[0]:02x}{light_rgb[1]:02x}{light_rgb[2]:02x}'
        return color

    def update_status(self, message):
        self.status.config(text=message)
        self.root.update_idletasks()

    def open_constructor(self):
        VisualConstructor(self.root)

    # ------------------------------------------------------------------------
    # УТИЛИТЫ
    # ------------------------------------------------------------------------

    def split_pdf(self):
        self.update_status("Выбор PDF файла для разделения...")
        path = filedialog.askopenfilename(filetypes=[("PDF files", "*.pdf")])
        if not path:
            self.update_status("Готов к работе")
            return
        n = simpledialog.askinteger("Страницы", "Сколько страниц в каждом фрагменте?", initialvalue=2, minvalue=1)
        if n is None:
            self.update_status("Готов к работе")
            return
        try:
            self.update_status("Разделение PDF...")
            extract_pages(path, n)
            messagebox.showinfo("Готово", "Файлы созданы рядом с исходным.")
            self.update_status("Готов к работе")
        except Exception as e:
            messagebox.showerror("Ошибка", str(e))
            self.update_status("Ошибка")

    def extract_custom_pages(self):
        self.update_status("Выбор PDF файла...")
        pdf_path = filedialog.askopenfilename(filetypes=[("PDF files", "*.pdf")])
        if not pdf_path:
            self.update_status("Готов к работе")
            return
        try:
            reader = PdfReader(pdf_path)
            total = len(reader.pages)
        except Exception as e:
            messagebox.showerror("Ошибка", f"Не удалось прочитать PDF:\n{e}")
            self.update_status("Ошибка")
            return
        spec = simpledialog.askstring("Выбор страниц",
                                      f"Введите страницы (от 1 до {total}):\nПримеры:\n  • Одна: 5\n  • Несколько: 1,3,7\n  • Диапазон: 4-10\n  • Комбинация: 1,3-5,12",
                                      initialvalue="1")
        if not spec:
            self.update_status("Готов к работе")
            return
        try:
            self.update_status("Вырезание страниц...")
            output_path = extract_selected_pages(pdf_path, spec)
            messagebox.showinfo("Готово", f"Сохранено:\n{os.path.basename(output_path)}")
            self.update_status("Готов к работе")
        except Exception as e:
            messagebox.showerror("Ошибка", f"Не удалось вырезать страницы:\n{e}")
            self.update_status("Ошибка")

    def extract_pages_from_folder(self):
        self.update_status("Выбор папки с PDF файлами...")
        folder = filedialog.askdirectory(title="Выберите папку с PDF-файлами")
        if not folder:
            self.update_status("Готов к работе")
            return
        spec = simpledialog.askstring("Выбор страниц",
                                      "Введите страницы для вырезания из каждого PDF (например, 1,3,5-8):",
                                      initialvalue="1")
        if not spec:
            self.update_status("Готов к работе")
            return
        try:
            self.update_status("Обработка PDF файлов в папке...")
            count = extract_pages_from_folder(folder, spec)
            messagebox.showinfo("Готово", f"Обработано {count} файлов.\nРезультат — в подпапке 'pages_{spec}'.")
            self.update_status("Готов к работе")
        except Exception as e:
            messagebox.showerror("Ошибка", str(e))
            self.update_status("Ошибка")

    def merge_pdfs(self):
        self.update_status("Выбор PDF файлов для объединения...")
        paths = filedialog.askopenfilenames(filetypes=[("PDF files", "*.pdf")])
        if not paths or len(paths) < 2:
            messagebox.showwarning("Внимание", "Выберите хотя бы два PDF-файла.")
            self.update_status("Готов к работе")
            return
        out = filedialog.asksaveasfilename(defaultextension=".pdf", filetypes=[("PDF files", "*.pdf")])
        if not out:
            self.update_status("Готов к работе")
            return
        try:
            self.update_status("Объединение PDF файлов...")
            combine_pdfs(paths, out)
            messagebox.showinfo("Готово", f"Файл сохранён:\n{os.path.basename(out)}")
            self.update_status("Готов к работе")
        except Exception as e:
            messagebox.showerror("Ошибка", str(e))
            self.update_status("Ошибка")

    def convert_epub_to_pdf(self):
        self.update_status("Выбор EPUB файла...")
        epub_path = filedialog.askopenfilename(filetypes=[("EPUB files", "*.epub")])
        if not epub_path:
            self.update_status("Готов к работе")
            return
        pdf_path = filedialog.asksaveasfilename(defaultextension=".pdf", filetypes=[("PDF files", "*.pdf")],
                                                title="Сохранить PDF как...")
        if not pdf_path:
            self.update_status("Готов к работе")
            return
        if not pdf_path.lower().endswith('.pdf'):
            pdf_path += '.pdf'
        try:
            self.update_status("Конвертация EPUB в PDF...")
            epub_to_pdf(epub_path, pdf_path)
            messagebox.showinfo("Готово", f"EPUB успешно преобразован в PDF:\n{os.path.basename(pdf_path)}")
            self.update_status("Готов к работе")
        except Exception as e:
            messagebox.showerror("Ошибка", f"Не удалось конвертировать EPUB:\n{e}")
            self.update_status("Ошибка")


# ===================================================================
# ЗАПУСК
# ===================================================================

if __name__ == "__main__":
    Config.CACHE_DIR.mkdir(parents=True, exist_ok=True)

    root = tk.Tk()


    def on_closing():
        if messagebox.askokcancel("Выход", "Завершить работу?"):
            root.destroy()


    root.protocol("WM_DELETE_WINDOW", on_closing)

    app = PdfApp(root)
    root.mainloop()