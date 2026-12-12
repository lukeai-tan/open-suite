"""OpenPDF Studio: local desktop PDF workstation."""
import io
import multiprocessing
import queue
import secrets
import sys
import os
import tempfile
import time
import traceback
import threading
import tkinter as tk
from tkinter import ttk, simpledialog as sd, messagebox as mb, colorchooser
import file_dialogs as fd
from pathlib import Path
import webbrowser
from versions import (save_version, list_versions, read_version, delete_version, version_file, next_removal,
                      usage, shared_files, clear_history, orphans, clear_orphan, remember_path, LIMIT as VERSION_LIMIT)

multiprocessing.freeze_support()  # in the built executable, an optimizer worker process runs from here

# Windowed executables have no standard streams. Some conversion dependencies
# write progress output; give them a real stream and retain diagnostic failures.
if '--self-test' in sys.argv and __name__ == '__main__':  # not in an optimizer worker, which imports this file
    sys.stdout = open('smoke-output.log', 'w', encoding='utf-8', buffering=1)
    sys.stderr = sys.stdout
    def test_exception(kind, value, tb):
        traceback.print_exception(kind, value, tb, file=sys.stderr)
        sys.stderr.flush()
        os._exit(1)
    sys.excepthook = test_exception
elif sys.stdout is None or sys.stderr is None:
    _log_base = os.environ.get('LOCALAPPDATA') or os.environ.get('XDG_STATE_HOME') or Path.home() / '.local' / 'state'
    _log_folder = Path(_log_base) / 'OpenPDFStudio'
    _log_folder.mkdir(parents=True, exist_ok=True)
    _log = open(_log_folder / 'app.log', 'a', encoding='utf-8', buffering=1)
    sys.stdout = sys.stdout or _log
    sys.stderr = sys.stderr or _log

import fitz
from PIL import Image, ImageTk
from core import PDF, page_numbers, images_to_pdf, office_to_pdf, removed_summary, sanitize_status, OptimizeJob
from text_tools import find_matches, replace_match, select_text, lines, search_lines, SlicedSearch
from box_tools import text_sections
from outline_tools import append_bookmarks
from inline_editor import InlineEditor
from rich_editor import RichBoxEditor
from rich_boxes import boxes, new_box, move_page
from thumbnails import Thumbnails
from pen_tools import add_stroke
from render_tools import PageCache, TextCache, pixmap_image
from ui_tools import enable_dpi_awareness
from studio_ui import build_workspace


def save_snapshot(app, label, confirm=None):
    """Save Version history's copy of the open document; no change since the
    newest version adds nothing, and a state an older version holds shares its
    file (see versions.save_version). With a password the content is
    recognised before the slow encrypted copy is made, so a state already
    stored costs no encryption."""
    if app.password:
        return save_version(app.path, lambda: app.pdf.snapshot_bytes(app.password), label,
                            key=app.pdf.snapshot_key(app.password), confirm=confirm)
    return save_version(app.path, app.pdf.snapshot_bytes(), label, confirm=confirm)


class App(tk.Tk):
    def __init__(self):
        enable_dpi_awareness()
        super().__init__()
        self.title('OpenPDF | OpenSuite')
        self.geometry(f'{min(1440, self.winfo_screenwidth()-24)}x{min(900, self.winfo_screenheight()-100)}')
        self.minsize(1000, 650)
        self.pdf = None
        self.password = ''  # of the open document; memory only, protects its saved versions
        self.path = None
        self.index = 0
        self.zoom = 1.0
        self.history = []
        self.redo_history = []
        self.dirty = False
        self.selection = None
        self.inline = None
        self.view_cache = PageCache()
        self.search_cache = TextCache()
        self.context_frame = None
        self.selected_text = ''
        self.search_query = ''
        self.search_matches = []
        self.search_position = 0
        self.search_window = None
        self.reset_find_query = None
        self.search_job = SlicedSearch(lambda tick: self.after(1, tick))
        self.search_target = 0
        self.search_report = None
        self.text_quads = []
        self.ink_points = None
        self.ink_color = '#7054d7'
        self.ink_width = tk.StringVar(value='2.5')
        self.ink_color_label = tk.StringVar(value='Ink: #7054d7')
        self.highlight_width = 12
        self.highlight_menu = None
        self.selection_mode = tk.StringVar(value='text')
        self.markup_kind = 'strikeout'
        self.author = 'OpenPDF'
        self.busy = False
        self.results = queue.Queue()
        self.status = tk.StringVar(value='Open a PDF to begin. Files stay on your computer.')
        self.test_error = None
        if '--self-test' in sys.argv:
            def record_error(kind, value, tb):
                self.test_error = value
                traceback.print_exception(kind, value, tb, file=sys.stderr)
            self.report_callback_exception = record_error
        self.page_label = tk.StringVar(value='No document')
        build_workspace(self)
        self.protocol('WM_DELETE_WINDOW', self.quit_app)
        self.bind('<Control-o>', lambda e: self.guard(self.open))
        self.bind('<Control-s>', lambda e: self.guard(self.save))
        self.bind('<Control-z>', lambda e: self.guard(self.undo))
        self.bind('<Control-y>', lambda e: self.guard(self.redo))
        self.bind('<Control-Shift-Z>', lambda e: self.guard(self.redo))
        self.bind('<Control-f>', self.find_shortcut)
        self.bind('<Control-MouseWheel>', self.wheel)
        self.bind('<Control-Button-4>', self.wheel)
        self.bind('<Control-Button-5>', self.wheel)
        self.bind('<Control-h>', lambda e: self.guard(self.highlight))
        self.bind('<Escape>', self.escape_mode)
        self.after(100, self.poll)

    def guard(self, action):
        if self.busy:
            return
        try:
            if self.inline and action != self.inline.commit:
                self.inline.commit()
            action()
        except Exception as exc:
            if '--self-test' in sys.argv:
                raise
            mb.showerror('Operation could not complete', str(exc), parent=self)
            self.status.set(str(exc))

    def require(self):
        if not self.pdf or not len(self.pdf.doc):
            raise ValueError('Open a PDF first.')

    def confirm_discard(self):
        return not self.dirty or mb.askyesno('Unsaved changes', 'Discard unsaved changes?', parent=self)

    def load(self, path):
        password = ''
        with fitz.open(path) as probe:
            if probe.needs_pass:
                password = sd.askstring('Password', 'Document password:', show='*', parent=self)
                if password is None:
                    return
        loaded = PDF(path, password)
        if self.pdf:
            self.pdf.close()
        self.pdf, self.path, self.password = loaded, path, password
        self.history, self.redo_history, self.index, self.dirty = [], [], 0, False
        self.signed_edit_warned = False
        self.search_query = ''
        if getattr(self, 'reset_find_query', None):
            self.reset_find_query()
        self.refresh()
        self.status.set(f'Opened {Path(path).name}. Drag to select text; switch to Select area for placement/cropping.')

    def ask_password(self, path):
        # For a file a tool is about to read. Window thread only: it may open a
        # dialog. '' for an unprotected file, which is not asked about; None
        # when the user cancels, which the caller treats like cancelling Open.
        if not PDF.locked(path):
            return ''
        name = Path(path).name
        password = sd.askstring('Password', f'Password for {name}:', show='*', parent=self)
        if password is None:
            return None
        if PDF.locked(path, password):
            raise ValueError(f'{name} was not opened: that is not its password.')
        return password

    def open(self):
        if not self.confirm_discard():
            return
        path = fd.askopenfilename(parent=self, filetypes=[('PDF documents', '*.pdf')])
        if path:
            self.load(path)

    def new(self):
        if not self.confirm_discard():
            return
        if self.pdf:
            self.pdf.close()
        self.pdf = PDF()
        self.password = ''
        self.pdf.doc.new_page()
        self.pdf.restore(self.pdf.bytes())  # gives undo a base now, so the first edit does not reopen the document
        self.path, self.history, self.redo_history, self.index, self.dirty = None, [], [], 0, True
        self.signed_edit_warned = False
        self.search_query = ''
        if getattr(self, 'reset_find_query', None):
            self.reset_find_query()
        self.refresh()

    def output(self, ext):
        return fd.asksaveasfilename(parent=self, defaultextension=ext, filetypes=[(ext.upper(), '*' + ext)])

    def save(self):
        self.require()
        if self.pdf.is_signed() and not mb.askyesno(
                'Signed document',
                'This PDF has a digital signature. Saving a new copy here rewrites the '
                'file and removes that signature. Sign as the last step instead. Continue?',
                parent=self):
            return
        path = self.output('.pdf')
        if path:
            self.pdf.save(path)
            self.dirty = False
            self.path = path
            self.password = ''  # the file now at self.path is unencrypted
            self.update_document_header()
            self.status.set(f'Saved {path}. Export is unencrypted; use Password export to encrypt.')

    def change(self, operation, message='Updated document. Save as to export.', dirty_pages=None):
        self.require()
        if not getattr(self, 'signed_edit_warned', False) and self.pdf.is_signed():
            self.signed_edit_warned = True
            mb.showwarning('Signed document',
                           'This PDF is digitally signed. Editing it here invalidates the '
                           'signature; saving writes an unsigned copy. Sign as the last step.',
                           parent=self)
        before = self.pdf.snapshot()
        try:
            operation()
        except Exception:
            self.pdf.restore(before)
            self.refresh()
            raise
        self.history.append(before)
        self.history = self.history[-8:]
        self.redo_history.clear()
        self.dirty = True
        self.refresh(dirty_pages=dirty_pages)
        self.status.set(message)

    def undo(self):
        if self.history:
            self.redo_history.append(self.pdf.snapshot())
            self.pdf.restore(self.history.pop())
            self.dirty = True
            self.refresh()

    def redo(self):
        if self.redo_history:
            self.history.append(self.pdf.snapshot())
            self.history = self.history[-8:]
            self.pdf.restore(self.redo_history.pop())
            self.dirty = True
            self.refresh()

    def native_sections(self):
        return self.view_cache.get(self.pdf.doc, 'sections', self.index,
                                   lambda: text_sections(self.pdf.doc[self.index]))

    def text_lines(self, index):
        return self.view_cache.get(self.pdf.doc, 'lines', index, lambda: lines(self.pdf.doc[index]))

    def search_text(self, index):
        return self.search_cache.get(self.pdf.doc, index, lambda: search_lines(self.pdf.doc[index]))

    def find_cached(self, query, page_indices=None):
        return find_matches(self.pdf.doc, query, page_indices=page_indices, line_provider=self.search_text)

    def search_document(self, position=0, jump=False):
        """Search every page for the current query in slices, nearest pages
        first, so the window stays live. When the last slice is in, `position`
        becomes the current match and the Find window, if open, is told."""
        doc, query = self.pdf.doc, self.search_query
        self.search_matches, self.search_target = [], position
        # No current match while pages are still to come: the list grows on both sides.
        self.search_position = -1 if query else 0
        if not query:
            self.search_job.cancel()
            # Opening or creating a document empties the query: the Find window must stop saying it searches.
            if self.search_report:
                self.search_report(True, jump)
            return
        def page(index):
            if self.pdf is None or self.pdf.doc is not doc or index >= len(doc):
                return []
            return self.find_cached(query, [index])
        def report(matches, done):
            if self.pdf is None or self.pdf.doc is not doc:
                self.search_job.cancel()
                return
            first = not self.search_matches
            self.search_matches = matches
            if done:
                self.search_position = min(self.search_target, max(0, len(matches) - 1))
            elif first and matches:
                self.render()
            if self.search_report:
                self.search_report(done, jump)
            elif done:
                self.render()
        pages = sorted(range(len(doc)), key=lambda index: (abs(index - self.index), index))
        self.search_job.start(pages, page, report)

    def update_document_header(self):
        name = Path(self.path).name if self.path else 'Untitled.pdf'
        self.document_label.set(name if len(name) < 30 else name[:26] + '…')
        self.save_label.set('Unsaved changes' if self.dirty else 'Saved locally')
        self.title(f'{name}{" •" if self.dirty else ""} | OpenPDF')

    def fit_page(self):
        self.require()
        page = self.pdf.doc[self.index].rect
        self.zoom = max(.3, min(3, (self.canvas.winfo_width()-50)/page.width, (self.canvas.winfo_height()-50)/page.height))
        self.render()
        self.canvas.xview_moveto(0)
        self.canvas.yview_moveto(0)

    def refresh(self, dirty_pages=None):
        self.update_document_header()
        self.index = max(0, min(self.index, len(self.pdf.doc) - 1))
        self.view_cache.sync(self.pdf.doc)
        self.view_cache.invalidate(dirty_pages)
        self.search_cache.sync(self.pdf.doc)
        self.search_cache.invalidate(dirty_pages)
        self.pages.refresh(self.pdf, self.index, dirty_pages=dirty_pages)
        if dirty_pages is None:
            self.search_document(self.search_target if self.search_job.running else self.search_position)
        elif self.search_job.running:
            self.search_job.redo(dirty_pages)
        else:
            matches = [m for m in self.search_matches if m['page'] not in dirty_pages]
            matches.extend(self.find_cached(self.search_query, sorted(dirty_pages)))
            self.search_matches = sorted(matches, key=lambda m: (m['page'], m['rect'][1], m['rect'][0]))
        self.search_position = min(self.search_position, max(0, len(self.search_matches) - 1))
        self.render()

    def render(self):
        if not self.pdf or self.inline:
            return
        self.cancel_stroke()
        self.canvas.configure(cursor='crosshair' if self.selection_mode.get() in ('pen', 'freehighlight', 'addbox') else '')
        self.hide_context()
        def raster():
            pix = self.pdf.doc[self.index].get_pixmap(matrix=fitz.Matrix(self.zoom, self.zoom), alpha=False)
            return ImageTk.PhotoImage(pixmap_image(pix))
        self.photo = self.view_cache.get(self.pdf.doc, 'image', self.index, raster, round(self.zoom, 6))
        self.canvas.delete('all')
        self.canvas.create_rectangle(25, 25, self.photo.width()+25, self.photo.height()+25, fill='#d6d2df', outline='')
        self.canvas.create_image(20, 20, anchor='nw', image=self.photo)
        self.canvas.configure(scrollregion=(0, 0, self.photo.width() + 40, self.photo.height() + 40))
        self.selection = None
        self.text_quads = []
        self.page_label.set(f'Page {self.index + 1} of {len(self.pdf.doc)} · {round(self.zoom * 100)}%')
        for n, match in enumerate(self.search_matches):
            if match['page'] != self.index:
                continue
            r = fitz.Rect(match['rect']) * self.pdf.doc[self.index].rotation_matrix
            self.canvas.create_rectangle(r.x0 * self.zoom + 20, r.y0 * self.zoom + 20,
                                         r.x1 * self.zoom + 20, r.y1 * self.zoom + 20,
                                         fill='#fbbf24', stipple='gray50', outline='#ea580c' if n == self.search_position else '',
                                         width=2, tags='search-result')
        if self.selection_mode.get() == 'edit':
            for section in self.native_sections() + boxes(self.pdf.doc[self.index]):
                r = fitz.Rect(section['rect']) * self.pdf.doc[self.index].rotation_matrix
                self.canvas.create_rectangle(r.x0 * self.zoom + 20, r.y0 * self.zoom + 20,
                                             r.x1 * self.zoom + 20, r.y1 * self.zoom + 20,
                                             outline='#60a5fa', dash=(4, 3), tags='text-box')

    def go(self, event=None):
        if self.busy or self.pages.selected() is None or not self.pdf:
            return
        target = self.pages.selected()
        if target == self.index:
            return
        if self.inline:
            try:
                self.inline.commit()
            except Exception as exc:
                self.pages.select(self.index)
                mb.showerror('Finish this edit', str(exc), parent=self)
                return
        self.index = target
        self.render()

    def reorder_page(self, source, target):
        def reorder():
            def operation():
                move_page(self.pdf.doc, source, target)
                self.index = target
            self.change(operation, f'Moved page {source + 1} to position {target + 1}. Undo restores the page order.')
        self.guard(reorder)

    def navigate(self, delta):
        if self.pdf and not self.busy:
            if self.inline:
                self.guard(self.inline.commit)
                if self.inline:
                    return
            self.index = max(0, min(len(self.pdf.doc) - 1, self.index + delta))
            self.pages.select(self.index)
            self.render()

    def scale(self, factor):
        if not self.busy:
            if self.inline:
                self.guard(self.inline.commit)
                if self.inline:
                    return
            self.zoom = max(0.3, min(3, self.zoom * factor))
            self.render()

    def wheel(self, event):
        delta = getattr(event, 'delta', 0)
        number = getattr(event, 'num', None)
        if not delta and number not in (4, 5, 6, 7):
            return 'break'
        up = number in (4, 6) or delta > 0
        if event.state & 0x4:
            self.scale(1.1 if up else 1 / 1.1)
        elif event.widget is self.canvas:
            self.canvas_scroll.wheel(event)
        return 'break'

    def find_shortcut(self, event=None):
        self.guard(self.search)
        return 'break'

    def start_selection(self, event):
        if self.busy:
            return
        self.hide_context()
        if self.inline:
            current = self.canvas.find_withtag('current')
            if current and current[0] in getattr(self.inline, 'interactive_items', {self.inline.handle}):
                return
            self.guard(self.inline.commit)
            if self.inline:
                return
        if self.selection_mode.get() in ('pen', 'freehighlight'):
            self.guard(lambda: self.begin_stroke(event))
            return
        if self.pdf and self.selection_mode.get() == 'edit':
            point = fitz.Point((self.canvas.canvasx(event.x) - 20) / self.zoom,
                               (self.canvas.canvasy(event.y) - 20) / self.zoom) * self.pdf.doc[self.index].derotation_matrix
            for box in reversed(boxes(self.pdf.doc[self.index])):
                if fitz.Rect(box['rect']).contains(point):
                    self.guard(lambda: self.begin_box(box))
                    return
            for section in reversed(self.native_sections()):
                if fitz.Rect(section['rect']).contains(point):
                    self.guard(lambda: self.begin_inline(section, point))
                    break
            return
        self.origin = (self.canvas.canvasx(event.x), self.canvas.canvasy(event.y))
        self.canvas.delete('selection')
        self.text_quads = []
        self.selection = None

    def clear_selection(self):
        if self.inline:
            self.guard(self.inline.commit)
            if self.inline:
                self.selection_mode.set('edit')
                return
        self.cancel_stroke()
        self.canvas.configure(cursor='crosshair' if self.selection_mode.get() in ('pen', 'freehighlight') else '')
        self.hide_context()
        self.canvas.delete('selection')
        self.canvas.delete('text-box')
        self.text_quads = []
        self.selection = None

    def drag_selection(self, event):
        if self.selection_mode.get() in ('pen', 'freehighlight'):
            if not self.busy:
                self.extend_stroke(event)
            return
        if self.busy or self.inline or self.selection_mode.get() == 'edit' or not hasattr(self, 'origin'):
            return
        x, y = self.origin
        x2, y2 = self.canvas.canvasx(event.x), self.canvas.canvasy(event.y)
        self.canvas.delete('selection')
        if self.selection_mode.get() in ('text', 'highlight', 'markup') and self.pdf:
            page = self.pdf.doc[self.index]
            start = fitz.Point((x - 20) / self.zoom, (y - 20) / self.zoom) * page.derotation_matrix
            end = fitz.Point((x2 - 20) / self.zoom, (y2 - 20) / self.zoom) * page.derotation_matrix
            self.text_quads, text = select_text(page, start, end, self.text_lines(self.index))
            self.selected_text = text
            for quad in self.text_quads:
                r = quad.rect * page.rotation_matrix
                self.canvas.create_rectangle(r.x0 * self.zoom + 20, r.y0 * self.zoom + 20,
                                             r.x1 * self.zoom + 20, r.y1 * self.zoom + 20,
                                             fill='#93c5fd', stipple='gray50', outline='', tags='selection')
            self.status.set(f'Selected: {text[:160]} — Highlight or Ctrl+H to mark only this selection.')
            return
        self.canvas.create_rectangle(x, y, x2, y2, outline='#2563eb', width=2, tags='selection')
        self.selection = fitz.Rect((min(x, x2) - 20) / self.zoom, (min(y, y2) - 20) / self.zoom,
                                   (max(x, x2) - 20) / self.zoom, (max(y, y2) - 20) / self.zoom)

    def edit_mode(self):
        self.require()
        if self.inline:
            self.inline.commit()
        if self.selection_mode.get() == 'edit':
            self.stop_pen()
            return
        self.selection_mode.set('edit')
        self.render()
        self.status.set('Edit text boxes: click an outlined section and type directly. Click outside to apply; Escape cancels.')

    def begin_inline(self, section, point=None):
        self.hide_context()
        self.clear_selection()
        self.inline = InlineEditor(self, section, point)

    def begin_box(self, box):
        self.hide_context()
        self.clear_selection()
        self.selection_mode.set('edit')
        self.inline = RichBoxEditor(self, box)

    def hide_context(self):
        self.canvas.delete('context')
        if self.context_frame:
            self.context_frame.destroy()
            self.context_frame = None

    def selection_popup(self, event=None):
        if self.selection_mode.get() in ('pen', 'freehighlight'):
            if self.ink_points and not self.busy:
                self.extend_stroke(event)
                points, index = list(self.ink_points), self.ink_page
                color, width = self.stroke_color, self.stroke_width
                highlight = self.selection_mode.get() == 'freehighlight'
                self.cancel_stroke()
                self.guard(lambda: self.change(lambda: add_stroke(self.pdf.doc[index], points, color, width, highlight=highlight),
                                               'Highlight added. Keep drawing; Undo removes the last stroke. Escape exits.' if highlight else
                                               'Pen stroke added. Keep drawing; Undo removes the last stroke. Escape exits Pen.', dirty_pages={index}))
            return
        if self.selection_mode.get() == 'highlight':
            if not self.busy and self.pdf and self.text_quads:
                self.guard(self.highlight)
            return
        if self.selection_mode.get() == 'markup':
            if not self.busy and self.pdf and self.text_quads:
                self.guard(self.apply_markup)
            return
        if self.selection_mode.get() == 'addbox' and self.pdf and not self.inline and not self.busy:
            def create():
                rect = self.rect()
                if rect.width < 24 or rect.height < 24:
                    raise ValueError('Drag a larger text box (at least 24 × 24 points).')
                self.begin_box(new_box(rect))
            if self.selection:
                self.guard(create)
            return
        if self.inline or self.busy or not self.text_quads or not self.pdf:
            return
        self.hide_context()
        self.context_frame = ttk.Frame(self.canvas, padding=3)
        text = self.selected_text
        def copy():
            self.clipboard_clear()
            self.clipboard_append(text)
            self.hide_context()
        def edit():
            for box in reversed(boxes(self.pdf.doc[self.index])):
                if all(fitz.Rect(box['rect']).contains(q.rect) for q in self.text_quads):
                    self.begin_box(box)
                    return
            sections = self.native_sections()
            candidates = [s for s in sections if all(fitz.Rect(s['rect']).contains(q.rect) for q in self.text_quads)]
            if len(candidates) != 1:
                raise ValueError('Select text within a single section to edit it, or use Edit text boxes.')
            self.begin_inline(candidates[0])
        def markup_menu():
            menu = tk.Menu(self, tearoff=False)
            for label, kind in [('Strikethrough', 'strikeout'), ('Underline', 'underline'), ('Squiggly', 'squiggly')]:
                menu.add_command(label=label, command=lambda k=kind: self.guard(lambda: self.markup_selected(k)))
            try:
                menu.tk_popup(self.winfo_pointerx(), self.winfo_pointery())
            finally:
                menu.grab_release()
        for title, action in [('Edit section', edit), ('Highlight', self.highlight), ('Markup ▾', markup_menu), ('Redact', self.redact), ('Copy', copy), ('Cancel', self.clear_selection)]:
            ttk.Button(self.context_frame, text=title, command=lambda a=action: self.guard(a)).pack(side='left')
        r = self.text_quads[-1].rect * self.pdf.doc[self.index].rotation_matrix
        self.canvas.create_window(max(self.canvas.canvasx(0), r.x0 * self.zoom + 20), r.y1 * self.zoom + 26,
                                  anchor='nw', window=self.context_frame, tags='context')

    def rect(self):
        self.require()
        if self.selection is None or self.selection.is_empty:
            raise ValueError('Choose Select area, then drag a rectangle on the page.')
        page = self.pdf.doc[self.index]
        r = self.selection & page.rect
        if r.is_empty:
            raise ValueError('Select an area inside the page.')
        return r * page.derotation_matrix

    def merge(self):
        self.require()
        paths = fd.askopenfilenames(parent=self, filetypes=[('PDF', '*.pdf')])
        if paths:
            passwords = {}
            for path in paths:
                passwords[path] = self.ask_password(path)
                if passwords[path] is None:
                    return  # cancelled: nothing is added
            self.change(lambda: self.pdf.merge(paths, passwords))

    def select(self):
        self.require()
        spec = sd.askstring('Extract / reorder', 'Pages in desired order (duplicates allowed), e.g. 3,1-2:', parent=self)
        if spec:
            self.change(lambda: self.pdf.select(spec))

    def split(self):
        self.require()
        folder = fd.askdirectory(parent=self)
        if folder:
            if any(Path(folder).glob('page-*.pdf')):
                raise ValueError('Choose a folder without existing page-*.pdf files.')
            self.pdf.split(folder)
            self.status.set('Exported one PDF per page.')

    def rotate(self):
        self.change(lambda: self.pdf.doc[self.index].set_rotation((self.pdf.doc[self.index].rotation + 90) % 360))

    def delete(self):
        self.require()
        if len(self.pdf.doc) == 1:
            raise ValueError('Keep at least one page.')
        self.change(lambda: self.pdf.delete_page(self.index))

    def blank(self):
        self.change(lambda: self.pdf.doc.new_page(pno=self.index + 1))

    def crop(self):
        rect = self.rect()
        page = self.pdf.doc[self.index]
        # CropBox is expressed relative to the media box, not the current crop.
        rect += (page.cropbox.x0, page.cropbox.y0, page.cropbox.x0, page.cropbox.y0)
        self.change(lambda: self.pdf.doc[self.index].set_cropbox(rect))

    def text(self):
        self.require()
        if self.pdf.doc[self.index].rotation:
            raise ValueError('Rotate the page upright before adding a text box.')
        self.clear_selection()
        self.selection_mode.set('addbox')
        self.render()
        self.status.set('Add text box: drag a rectangle on the page, then type. Drag its blue border to move it.')

    def pen_mode(self):
        self.require()
        self.pen_width_value()
        self.clear_selection()
        self.selection_mode.set('pen')
        self.render()
        self.status.set('Pen: hold the left mouse button and scribble. Draw tools change colour/thickness. Escape exits; Undo removes a stroke.')

    def pen_width_value(self):
        try:
            value = float(self.ink_width.get())
            if not .5 <= value <= 20:
                raise ValueError()
            return value
        except ValueError:
            raise ValueError('Choose a pen thickness between 0.5 and 20 points.') from None

    def pen_color(self):
        color = colorchooser.askcolor(parent=self, color=self.ink_color, title='Pen ink colour')[1]
        if color:
            self.ink_color = color
            self.ink_color_label.set('Ink: ' + color)

    def stop_pen(self):
        self.cancel_stroke()
        self.selection_mode.set('text')
        self.clear_selection()
        self.render()
        self.status.set('Text selection enabled.')

    def escape_mode(self, event=None):
        if self.ink_points:
            self.cancel_stroke()
            self.status.set('Unfinished stroke cancelled. Drawing mode remains active.')
        elif self.selection_mode.get() in ('pen', 'freehighlight', 'highlight', 'markup', 'addbox', 'edit'):
            self.stop_pen()
        return 'break'

    def cancel_stroke(self):
        self.ink_points = None
        self.canvas.delete('ink-preview')

    def begin_stroke(self, event):
        self.require()
        self.cancel_stroke()
        highlight = self.selection_mode.get() == 'freehighlight'
        self.stroke_width = self.highlight_width if highlight else self.pen_width_value()
        self.stroke_color = '#ffff00' if highlight else self.ink_color
        self.ink_page = self.index
        x = (self.canvas.canvasx(event.x) - 20) / self.zoom
        y = (self.canvas.canvasy(event.y) - 20) / self.zoom
        page = self.pdf.doc[self.index]
        if not page.rect.contains(fitz.Point(x, y)):
            return
        point = fitz.Point(x, y) * page.derotation_matrix
        self.ink_points = [tuple(point)]
        self.ink_preview = self.canvas.create_line(x * self.zoom + 20, y * self.zoom + 20,
                                                   x * self.zoom + 20.01, y * self.zoom + 20,
                                                   fill=self.stroke_color, width=self.stroke_width * self.zoom,
                                                   capstyle='round', joinstyle='round', tags='ink-preview')
        if highlight:
            self.canvas.itemconfigure(self.ink_preview, stipple='gray50')

    def extend_stroke(self, event):
        if not self.ink_points or not event or self.ink_page != self.index:
            return
        page = self.pdf.doc[self.index]
        x = max(0, min(page.rect.width, (self.canvas.canvasx(event.x) - 20) / self.zoom))
        y = max(0, min(page.rect.height, (self.canvas.canvasy(event.y) - 20) / self.zoom))
        point = fitz.Point(x, y) * page.derotation_matrix
        if point.distance_to(fitz.Point(self.ink_points[-1])) < .25:
            return
        self.ink_points.append(tuple(point))
        screen = [fitz.Point(p) * page.rotation_matrix for p in self.ink_points]
        self.canvas.coords(self.ink_preview, *[v * self.zoom + 20 for p in screen for v in p])

    def replace(self):
        self.require()
        window = tk.Toplevel(self)
        window.title('Find and replace one match')
        window.geometry('600x420')
        window.transient(self)
        owner = self.pdf
        query, replacement = tk.StringVar(), tk.StringVar()
        details = tk.StringVar(value='Search the whole document, then select a match.')
        top = ttk.Frame(window, padding=12)
        top.pack(fill='x')
        ttk.Label(top, text='Find').grid(row=0, column=0, sticky='w')
        entry = ttk.Entry(top, textvariable=query, width=36)
        entry.grid(row=0, column=1, padx=8)
        ttk.Label(top, text='Replace with').grid(row=1, column=0, sticky='w', pady=8)
        ttk.Entry(top, textvariable=replacement, width=36).grid(row=1, column=1, padx=8)
        listing = ttk.Frame(window, padding=(12, 0))
        listing.pack(fill='both', expand=True)
        matches_list = tk.Listbox(listing, exportselection=False)
        scroll = ttk.Scrollbar(listing, command=matches_list.yview)
        matches_list.configure(yscrollcommand=scroll.set)
        scroll.pack(side='right', fill='y')
        matches_list.pack(fill='both', expand=True)
        ttk.Label(window, textvariable=details, padding=12, wraplength=570).pack(fill='x')
        actions = ttk.Frame(window, padding=10)
        actions.pack(fill='x')
        state = {'matches': [], 'index': 0}
        def display(event=None):
            if not matches_list.curselection() or self.pdf is not owner:
                return
            n = matches_list.curselection()[0]
            state['index'] = n
            match = state['matches'][n]
            self.index = match['page']
            self.pages.select(self.index)
            self.render()
            r = fitz.Rect(match['rect']) * self.pdf.doc[self.index].rotation_matrix
            coords = [r.x0 * self.zoom + 20, r.y0 * self.zoom + 20,
                      r.x1 * self.zoom + 20, r.y1 * self.zoom + 20]
            self.canvas.create_rectangle(*coords, outline='#f97316', width=3, tags='selection')
            bounds = self.canvas.bbox('all')
            self.canvas.yview_moveto(max(0, (coords[1] - self.canvas.winfo_height() / 3) / max(1, bounds[3])))
            self.canvas.xview_moveto(max(0, (coords[0] - self.canvas.winfo_width() / 3) / max(1, bounds[2])))
            style = match['style']
            details.set(f'Match {n + 1}/{len(state["matches"])} · Page {match["page"] + 1}\n'
                        f'{style["font"]} · {style["size"]:g} pt · #{style["color"]:06X}\n'
                        'Original baseline, font, size and colour are reused. Background is preserved.')
        def search():
            if self.pdf is not owner:
                window.destroy()
                return
            state['matches'] = self.find_cached(query.get())
            matches_list.delete(0, 'end')
            for i, match in enumerate(state['matches']):
                matches_list.insert('end', f'{i + 1}. Page {match["page"] + 1} — {match["context"][:90]}')
            if state['matches']:
                n = min(state['index'], len(state['matches']) - 1)
                matches_list.selection_set(n)
                matches_list.see(n)
                display()
            else:
                details.set('No matches. Scanned pages may need OCR first.')
        def step(delta):
            if state['matches']:
                n = (state['index'] + delta) % len(state['matches'])
                matches_list.selection_clear(0, 'end')
                matches_list.selection_set(n)
                matches_list.see(n)
                display()
        def apply():
            if self.busy or self.pdf is not owner or not state['matches']:
                return
            selected = state['matches'][state['index']]
            # Another edit may have occurred while this nonmodal dialog was open.
            fresh = self.find_cached(selected['text'], [selected['page']])
            if not any(m['page'] == selected['page'] and m['rect'] == selected['rect'] and m['style'] == selected['style'] for m in fresh):
                search()
                raise ValueError('Document changed. Review the refreshed match before replacing.')
            self.change(lambda: replace_match(owner.doc, selected, replacement.get()), 'Replaced one selected match using its original styling.', dirty_pages={selected['page']})
            search()
        ttk.Button(top, text='Find matches', command=lambda: self.guard(search)).grid(row=0, column=2)
        ttk.Button(actions, text='Previous', command=lambda: step(-1)).pack(side='left')
        ttk.Button(actions, text='Next', command=lambda: step(1)).pack(side='left', padx=6)
        ttk.Button(actions, text='Replace selected', command=lambda: self.guard(apply)).pack(side='right')
        matches_list.bind('<<ListboxSelect>>', display)
        entry.bind('<Return>', lambda e: self.guard(search))
        entry.focus_set()

    def image(self):
        rect = self.rect()
        path = fd.askopenfilename(parent=self, filetypes=[('Images', '*.png *.jpg *.jpeg')])
        if path:
            self.change(lambda: self.pdf.add_image(self.index, rect, path))

    def signature(self):
        rect = self.rect()
        window = tk.Toplevel(self)
        window.title('Draw a signature — visual mark, not a certificate signature')
        canvas = tk.Canvas(window, width=600, height=200, bg='white')
        canvas.pack()
        from PIL import ImageDraw
        img = Image.new('RGBA', (600, 200), (255, 255, 255, 0))
        draw = ImageDraw.Draw(img)
        last = [None]
        def start(e):
            last[0] = (e.x, e.y)
        def move(e):
            if last[0]:
                points = [last[0], (e.x, e.y)]
                canvas.create_line(*last[0], e.x, e.y, width=3, fill='#14213d')
                draw.line(points, fill=(20, 33, 61, 255), width=3)
            last[0] = (e.x, e.y)
        def apply():
            buffer = io.BytesIO()
            img.save(buffer, format='PNG')
            self.guard(lambda: self.change(lambda: self.pdf.add_signature(self.index, rect, buffer.getvalue())))
            window.destroy()
        canvas.bind('<Button-1>', start)
        canvas.bind('<B1-Motion>', move)
        ttk.Button(window, text='Place signature', command=apply).pack(pady=8)
        window.grab_set()

    def highlight(self):
        self.require()
        if not self.text_quads:
            if self.highlight_menu:
                self.highlight_menu.destroy()
            menu = tk.Menu(self, tearoff=False)
            self.highlight_menu = menu
            menu.add_command(label='Highlight text', command=lambda: self.guard(lambda: self.highlight_mode(False)))
            menu.add_command(label='Freehand highlight', command=lambda: self.guard(lambda: self.highlight_mode(True)))
            menu.add_separator()
            menu.add_command(label='Highlighter thickness…', command=lambda: self.guard(self.highlighter_thickness))
            menu.add_command(label='Stop highlighting', command=lambda: self.guard(self.stop_pen))
            try:
                menu.tk_popup(self.winfo_pointerx(), self.winfo_pointery())
            finally:
                menu.grab_release()
            return
        quads = list(self.text_quads)
        self.change(lambda: self.pdf.doc[self.index].add_highlight_annot(quads), 'Highlighted only the selected text.', dirty_pages={self.index})

    def highlight_mode(self, freehand=False):
        self.require()
        self.clear_selection()
        self.selection_mode.set('freehighlight' if freehand else 'highlight')
        self.render()
        self.status.set('Freehand highlight: drag anywhere on the page. Escape exits; Undo removes a stroke.' if freehand else
                        'Highlight text: drag across characters to mark them. Escape exits; Undo removes a highlight.')


    def highlighter_thickness(self):
        width = sd.askfloat('Highlighter thickness', 'Thickness in points (0.5–20):',
                            initialvalue=self.highlight_width, minvalue=.5, maxvalue=20, parent=self)
        if width is not None:
            self.highlight_width = width


    def comment(self):
        rect = self.rect()
        text = sd.askstring('Comment', 'Comment:', parent=self)
        if text:
            self.change(lambda: self.pdf.doc[self.index].add_text_annot(rect.tl, text))

    def link(self):
        rect = self.rect()
        url = sd.askstring('Add link', 'https:// URL:', parent=self)
        if url:
            if not url.startswith(('https://', 'http://')):
                raise ValueError('Use an http:// or https:// URL.')
            self.change(lambda: self.pdf.doc[self.index].insert_link({'kind': fitz.LINK_URI, 'from': rect, 'uri': url}))

    def markup_mode(self, kind):
        self.require()
        self.markup_kind = kind
        if self.text_quads:  # apply straight away when text is already selected, like Highlight
            self.apply_markup()
            return
        self.clear_selection()
        self.selection_mode.set('markup')
        self.render()
        verbs = {'strikeout': 'strike through', 'underline': 'underline', 'squiggly': 'squiggly-underline'}
        self.status.set(f'Drag across text to {verbs[kind]} it. Escape exits; Undo removes a mark.')

    def apply_markup(self):
        quads = list(self.text_quads)
        kind = self.markup_kind
        self.change(lambda: self.pdf.markup(self.index, quads, kind, self.author),
                    f'{kind.capitalize()} applied to the selected text.', dirty_pages={self.index})

    def markup_selected(self, kind):
        self.require()
        if not self.text_quads:
            raise ValueError('Select text first (drag across words in Text mode), then mark it.')
        self.markup_kind = kind
        self.apply_markup()

    def annotate_shape(self, kind):
        rect = self.rect()
        self.change(lambda: self.pdf.shape(self.index, kind, rect, author=self.author),
                    f'{kind.capitalize()} added. Undo removes it.', dirty_pages={self.index})

    def callout(self):
        rect = self.rect()
        text = sd.askstring('Text box', 'Text to show on the page:', parent=self)
        if text:
            self.change(lambda: self.pdf.callout(self.index, rect, text, self.author),
                        'Text box added. Undo removes it.', dirty_pages={self.index})

    def stamp(self):
        rect = self.rect()
        choice = tk.StringVar(value=self.pdf.STAMPS[0])
        window = tk.Toplevel(self)
        window.title('Place stamp')
        window.transient(self)
        ttk.Label(window, text='Choose a stamp; it is placed in the selected area:').pack(padx=14, pady=(14, 6))
        ttk.Combobox(window, textvariable=choice, values=list(self.pdf.STAMPS), state='readonly', width=24).pack(padx=14, pady=6)
        def apply():
            label = choice.get()
            stamp_id = self.pdf.STAMPS.index(label)
            window.destroy()
            self.guard(lambda: self.change(lambda: self.pdf.stamp(self.index, rect, stamp_id, self.author),
                                           f'{label} stamp added. Undo removes it.', dirty_pages={self.index}))
        ttk.Button(window, text='Place stamp', command=apply).pack(pady=(6, 14))
        window.grab_set()

    def reveal_rect(self, page_index, rect):
        self.index = page_index
        self.pages.select(self.index)
        self.render()
        r = fitz.Rect(rect) * self.pdf.doc[self.index].rotation_matrix
        coords = [r.x0 * self.zoom + 20, r.y0 * self.zoom + 20, r.x1 * self.zoom + 20, r.y1 * self.zoom + 20]
        self.canvas.create_rectangle(*coords, outline='#f97316', width=3, tags='selection')
        bounds = self.canvas.bbox('all')
        self.canvas.yview_moveto(max(0, (coords[1] - self.canvas.winfo_height() / 3) / max(1, bounds[3])))
        self.canvas.xview_moveto(max(0, (coords[0] - self.canvas.winfo_width() / 3) / max(1, bounds[2])))

    def comment_list(self):
        self.require()
        window = tk.Toplevel(self)
        window.title('Comments & annotations')
        window.transient(self)
        window.geometry('580x380')
        tree = ttk.Treeview(window, columns=('page', 'kind', 'author', 'text'), show='headings', height=12)
        for col, head, width in [('page', 'Page', 48), ('kind', 'Type', 90), ('author', 'Author', 90), ('text', 'Text', 320)]:
            tree.heading(col, text=head)
            tree.column(col, width=width, anchor='w')
        tree.pack(side='top', fill='both', expand=True, padx=10, pady=10)
        rows = {}
        def reload():
            tree.delete(*tree.get_children())
            rows.clear()
            for item in self.pdf.annotations():
                text = item['text']
                row = tree.insert('', 'end', values=(item['page'] + 1, item['kind'], item['author'],
                                                      (text[:60] + '…') if len(text) > 60 else text))
                rows[row] = item
            empty.set('' if rows else 'No annotations yet. Add highlights, notes, shapes or stamps first.')
        def goto(event=None):
            item = rows.get(tree.focus())
            if item:
                self.clear_selection()
                self.reveal_rect(item['page'], item['rect'])
        def delete():
            item = rows.get(tree.focus())
            if item:
                touched = set()  # the comment's page now; pages may have moved since the list was read
                def remove():
                    page = self.pdf.delete_annotation(item)
                    if page is None:
                        raise ValueError('That comment is no longer in the document.')
                    touched.add(page)
                self.guard(lambda: self.change(remove, 'Annotation deleted.', dirty_pages=touched))
                reload()
        tree.bind('<Double-Button-1>', goto)
        empty = tk.StringVar()
        ttk.Label(window, textvariable=empty, style='Muted.TLabel').pack(side='top', anchor='w', padx=12)
        buttons = ttk.Frame(window)
        buttons.pack(side='bottom', fill='x', padx=10, pady=(0, 10))
        ttk.Button(buttons, text='Go to', command=goto).pack(side='left')
        ttk.Button(buttons, text='Delete', command=delete).pack(side='left', padx=6)
        ttk.Button(buttons, text='Close', command=window.destroy).pack(side='right')
        reload()

    def field(self, kind):
        rect = self.rect()
        name = sd.askstring('Form field', 'Unique field name:', parent=self)
        if not name:
            return
        choices = None
        if kind in ('dropdown', 'listbox'):
            raw = sd.askstring('Options', 'Options, comma-separated (e.g. Yes, No, Maybe):', parent=self)
            if raw is None:
                return
            choices = [c.strip() for c in raw.split(',') if c.strip()]
            if not choices:
                raise ValueError('Enter at least one option.')
        self.change(lambda: self.pdf.add_field(self.index, rect, name, kind, choices))

    def fill(self):
        self.require()
        fields = self.pdf.fields()
        if not fields:
            raise ValueError('No interactive fields. Add a field first.')
        values = []
        for index, name, value, kind, choices in fields:
            if kind == fitz.PDF_WIDGET_TYPE_SIGNATURE:
                continue  # signature fields are signed, not typed into
            prompt = f'Page {index + 1}: {name}'
            if kind == fitz.PDF_WIDGET_TYPE_CHECKBOX:
                prompt += ' (yes/no)'
            elif choices:
                prompt += ' (' + ', '.join(choices) + ')'
            new = sd.askstring('Fill form', prompt, initialvalue=str(value or ''), parent=self)
            if new is None:
                return
            values.append((index, name, new))
        self.change(lambda: [self.pdf.fill_field(*v) for v in values])

    def export_form(self):
        self.require()
        if not self.pdf.fields():
            raise ValueError('No interactive fields to export.')
        path = fd.asksaveasfilename(parent=self, defaultextension='.xfdf', filetypes=[('XFDF form data', '*.xfdf')])
        if path:
            count = self.pdf.export_form_data(path)
            self.status.set(f'Exported {count} field value(s) to XFDF.')

    def import_form(self):
        self.require()
        path = fd.askopenfilename(parent=self, filetypes=[('Form data', '*.xfdf *.xml')])
        if not path:
            return
        result, refused = {}, []
        self.change(lambda: result.update(count=self.pdf.import_form_data(path, refused)), 'Form data imported.')
        status = f'Imported {result["count"]} field value(s).'
        if refused:
            status += ' Not imported: ' + '; '.join(f'{name} ({reason})' for name, reason in refused) + '.'
        self.status.set(status)

    def redact(self):
        self.require()
        removed = []
        overlays = 'Form fields and comments (notes, highlights, stamps, drawings) that touch it are removed whole.'
        if self.text_quads:
            quads = list(self.text_quads)
            if mb.askyesno('Redact selected text', f'Permanently remove the selected characters in the exported PDF? {overlays}', parent=self):
                self.change(lambda: removed.append(self.pdf.redact_quads(self.index, quads)), 'Selected text redacted.', dirty_pages={self.index})
                self.status.set(f'Selected text redacted. {removed_summary(*removed[0])}Save as to export the cleaned PDF.')
            return
        rect = self.rect()
        if mb.askyesno('Redact', f'Remove text, image pixels, and intersecting graphics in this area? {overlays} Save as a new file afterward.', parent=self):
            self.change(lambda: removed.append(self.pdf.redact(self.index, rect)), 'Area redacted.')
            self.status.set(f'Area redacted. {removed_summary(*removed[0])}Save as to write a cleaned PDF. Other copies and metadata are separate.')

    def sanitize(self):
        self.require()
        removed = {}
        self.change(lambda: removed.update(self.pdf.sanitize()), 'Document metadata removed.')
        self.status.set(sanitize_status(removed))

    def encrypt(self):
        self.require()
        window = tk.Toplevel(self)
        window.title('Password & permissions export')
        window.transient(self)
        frame = ttk.Frame(window, padding=16)
        frame.pack(fill='both', expand=True)
        pw, confirm, owner = tk.StringVar(), tk.StringVar(), tk.StringVar()
        ttk.Label(frame, text='Open password (required to open the PDF):').pack(anchor='w')
        ttk.Entry(frame, textvariable=pw, show='*', width=36).pack(anchor='w', pady=(2, 8))
        ttk.Label(frame, text='Confirm open password:').pack(anchor='w')
        ttk.Entry(frame, textvariable=confirm, show='*', width=36).pack(anchor='w', pady=(2, 8))
        ttk.Separator(frame).pack(fill='x', pady=8)
        ttk.Label(frame, text='Allow for anyone who opens with that password:').pack(anchor='w', pady=(0, 4))
        allow = {}
        for key, label, _flags in self.pdf.PERMISSIONS:
            allow[key] = tk.BooleanVar(value=True)
            ttk.Checkbutton(frame, text=label, variable=allow[key]).pack(anchor='w')
        ttk.Separator(frame).pack(fill='x', pady=8)
        ttk.Label(frame, text='Permissions password (optional): lets you change these\n'
                             'restrictions later. Leave blank to lock them.',
                  style='Muted.TLabel', justify='left').pack(anchor='w')
        ttk.Entry(frame, textvariable=owner, show='*', width=36).pack(anchor='w', pady=(2, 8))
        def export():
            if not pw.get():
                raise ValueError('Enter an open password.')
            if pw.get() != confirm.get():
                raise ValueError('Passwords do not match.')
            allowed = [key for key, var in allow.items() if var.get()]
            restricted = len(allowed) < len(self.pdf.PERMISSIONS)
            owner_pw = owner.get()
            # Restrictions only bind when the owner password differs from the open
            # password; generate a random one when the user did not set their own.
            if restricted and not owner_pw:
                owner_pw = secrets.token_urlsafe(18)
            window.destroy()
            path = self.output('.pdf')
            if path:
                self.pdf.save(path, pw.get(), owner_password=owner_pw,
                              permissions=self.pdf.permission_mask(allowed))
                self.status.set('Saved AES-256 encrypted copy'
                                + (' with restricted permissions.' if restricted else '.'))
        buttons = ttk.Frame(frame)
        buttons.pack(anchor='e', pady=(8, 0))
        ttk.Button(buttons, text='Cancel', command=window.destroy).pack(side='right', padx=(6, 0))
        ttk.Button(buttons, text='Export', command=lambda: self.guard(export)).pack(side='right')
        window.grab_set()

    def metadata(self):
        self.require()
        data = dict(self.pdf.doc.metadata)
        for key in ('title', 'author', 'subject', 'keywords'):
            value = sd.askstring('Metadata', key.title(), initialvalue=data.get(key, ''), parent=self)
            if value is None:
                return
            data[key] = value
        self.change(lambda: self.pdf.doc.set_metadata(data))

    def create_digital_id(self):
        window = tk.Toplevel(self)
        window.title('Create digital ID')
        window.transient(self)
        window.resizable(False, False)
        frame = ttk.Frame(window, padding=16)
        frame.pack(fill='both', expand=True)
        name, org, password = tk.StringVar(), tk.StringVar(), tk.StringVar()
        ttk.Label(frame, text='A self-signed digital ID (.p12) for signing PDFs. Keep the file and\n'
                             'password safe; anyone with both can sign as you.',
                  style='Muted.TLabel', justify='left').grid(row=0, column=0, columnspan=2, sticky='w', pady=(0, 10))
        for r, (label, var, hide) in enumerate([('Name', name, False), ('Organisation (optional)', org, False),
                                                ('Password', password, True)], start=1):
            ttk.Label(frame, text=label).grid(row=r, column=0, sticky='w', padx=(0, 10), pady=4)
            ttk.Entry(frame, textvariable=var, width=30, show='*' if hide else '').grid(row=r, column=1, pady=4)
        def create():
            path = fd.asksaveasfilename(parent=self, defaultextension='.p12', filetypes=[('Digital ID', '*.p12')])
            if not path:
                return
            PDF.create_signing_id(path, name.get(), password.get(), org.get())
            window.destroy()
            self.status.set(f'Digital ID saved to {Path(path).name}. Use "Sign (certificate)" to sign with it.')
        actions = ttk.Frame(frame)
        actions.grid(row=4, column=0, columnspan=2, sticky='e', pady=(12, 0))
        ttk.Button(actions, text='Cancel', command=window.destroy).pack(side='left', padx=4)
        ttk.Button(actions, text='Create', command=lambda: self.guard(create)).pack(side='left')
        window.grab_set()

    def sign_document(self):
        self.require()
        pkcs12_path = fd.askopenfilename(parent=self, title='Choose your digital ID', filetypes=[('Digital ID', '*.p12 *.pfx')])
        if not pkcs12_path:
            return
        window = tk.Toplevel(self)
        window.title('Sign with certificate')
        window.transient(self)
        window.resizable(False, False)
        frame = ttk.Frame(window, padding=16)
        frame.pack(fill='both', expand=True)
        password, reason, location = tk.StringVar(), tk.StringVar(), tk.StringVar()
        for r, (label, var, hide) in enumerate([('ID password', password, True), ('Reason (optional)', reason, False),
                                                ('Location (optional)', location, False)]):
            ttk.Label(frame, text=label).grid(row=r, column=0, sticky='w', padx=(0, 10), pady=4)
            ttk.Entry(frame, textvariable=var, width=30, show='*' if hide else '').grid(row=r, column=1, pady=4)
        def sign():
            out = self.output('.pdf')
            if not out:
                return
            self.pdf.sign(out, pkcs12_path, password.get(), reason=reason.get(), location=location.get())
            window.destroy()
            self.status.set(f'Signed copy saved to {Path(out).name}. Open it and use "Verify signatures" to check.')
        actions = ttk.Frame(frame)
        actions.grid(row=3, column=0, columnspan=2, sticky='e', pady=(12, 0))
        ttk.Button(actions, text='Cancel', command=window.destroy).pack(side='left', padx=4)
        ttk.Button(actions, text='Sign', command=lambda: self.guard(sign)).pack(side='left')
        window.grab_set()

    def verify_document(self):
        self.require()
        if not self.path:
            raise ValueError('Open a signed PDF file first; verification reads the file on disk.')
        results = self.pdf.verify_signatures(Path(self.path).read_bytes())
        if not results:
            self.status.set('No digital signatures found in this file.')
            return
        window = tk.Toplevel(self)
        window.title('Signatures')
        window.transient(self)
        frame = ttk.Frame(window, padding=16)
        frame.pack(fill='both', expand=True)
        for result in results:
            unmodified = result['intact']
            verified = unmodified and result['valid']
            mark = '✓' if verified else '✗'
            line = (f"{mark}  {result['field']} — signed by {result['signer']}\n"
                    f"     {'Document unchanged since signing' if unmodified else 'Modified after signing'};"
                    f" signature {'cryptographically valid' if result['valid'] else 'invalid'}")
            ttk.Label(frame, text=line, justify='left',
                      foreground='#15803d' if verified else '#b91c1c').pack(anchor='w', pady=4)
        ttk.Label(frame, text='Self-signed IDs are valid but not chained to a trusted authority.',
                  style='Muted.TLabel').pack(anchor='w', pady=(8, 0))
        ttk.Button(frame, text='Close', command=window.destroy).pack(anchor='e', pady=(12, 0))
        window.grab_set()

    def background(self, work, done, message):
        self.busy = True
        self.status.set(message)
        def run():
            try:
                self.results.put((done, work(), None))
            except Exception as exc:
                self.results.put((done, None, exc))
        threading.Thread(target=run, daemon=True).start()

    def poll(self):
        try:
            done, value, error = self.results.get_nowait()
            self.busy = False
            if error:
                self.status.set(str(error))
                mb.showerror('Operation failed', str(error), parent=self)
            else:
                self.guard(lambda: done(value))
        except queue.Empty:
            pass
        self.after(100, self.poll)

    def ocr(self):
        self.require()
        spec = sd.askstring('OCR', 'Pages to OCR (selected pages become searchable raster pages; forms/links there are lost):',
                            initialvalue=str(self.index + 1), parent=self)
        if not spec:
            return
        indices = page_numbers(spec, len(self.pdf.doc))
        before = self.pdf.bytes()
        def work():
            worker = PDF()
            try:
                worker.restore(before)
                worker.ocr(indices)
                return worker.bytes()
            finally:
                worker.close()
        self.background(work, lambda data: self.change(lambda: self.pdf.restore(data), 'OCR complete. Save as to export.'), 'Running OCR…')

    def docx(self):
        self.require()
        path = self.output('.docx')
        if path:
            snapshot = self.pdf.bytes()
            def work():
                worker = PDF()
                try:
                    worker.restore(snapshot)
                    worker.export_docx(path)
                finally:
                    worker.close()
            self.background(work, lambda _: self.status.set('Editable Word document exported with reconstructed formatting, tables and images. Review complex layouts in Word.'),
                            'Reconstructing editable Word layout…')

    def txt(self):
        self.require()
        path = self.output('.txt')
        if path:
            self.pdf.export_text(path)
            self.status.set('Text exported.')

    def png(self):
        self.require()
        folder = fd.askdirectory(parent=self)
        if folder:
            if any(Path(folder).glob('page-*.png')):
                raise ValueError('Choose a folder without existing page-*.png files.')
            self.pdf.export_images(folder)
            self.status.set('Rendered pages exported as PNGs.')

    def compare(self):
        self.require()
        other = fd.askopenfilename(parent=self, filetypes=[('PDF', '*.pdf')])
        password = self.ask_password(other) if other else ''
        if password is None:
            return  # cancelled
        path = self.output('.html') if other else None
        if path:
            self.compare_in_background(other, path, password)

    def compare_in_background(self, other, output, password=''):
        # A long document takes seconds to compare: work on a copy, off the
        # window thread, so the window keeps responding.
        snapshot = self.pdf.bytes()
        def work():
            worker = PDF()
            try:
                worker.restore(snapshot)
                worker.compare(other, output, password)
            finally:
                worker.close()
        def done(_):
            webbrowser.open(Path(output).resolve().as_uri())
            self.status.set('Text comparison opened. Image/layout changes are not included; OCR scans first.')
        self.background(work, done, 'Comparing text…')

    def _restore_version(self, version_id):
        # Snapshot the current state first, and record an in-memory undo step, so
        # a restore can be reversed. The document is replaced last: a version that
        # cannot be unlocked, or a snapshot that cannot be written, changes nothing.
        # A current state equal to the newest version adds nothing; one an older
        # version holds adds an entry sharing that version's file.
        replacement = PDF.unlocked(read_version(self.path, version_id), self.password)
        try:
            undo_step = self.pdf.bytes()
            save_snapshot(self, 'Before restore')
        except BaseException:
            replacement.close()
            raise
        self.pdf.replace(replacement)
        self.history.append(undo_step)
        self.history = self.history[-8:]
        self.redo_history.clear()
        self.dirty = True
        self.refresh()
        self.status.set('Version restored. Undo to go back, or Save as to keep it.')

    @staticmethod
    def _size_text(size):
        if size >= 104858:
            return f'{size / 1048576:.1f} MB'
        return f'{max(1, round(size / 1024))} KB' if size > 0 else '0 KB'

    @staticmethod
    def _version_text(record):
        when = time.strftime('%Y-%m-%d %H:%M', time.localtime(record['created']))
        return f"\"{record['label'] or 'Untitled version'}\" ({when})"

    def version_history(self):
        self.require()
        if not self.path:
            raise ValueError('Save the document first (Save as) to keep a version history.')
        remember_path(self.path)
        window = tk.Toplevel(self)
        window.title('Version history')
        window.transient(self)
        window.geometry('700x480')
        frame = ttk.Frame(window, padding=12)
        frame.pack(fill='both', expand=True)
        ttk.Label(frame, text='Snapshots of this document stay on this computer'
                             + (", protected with the document's password" if self.password else '')
                             + '. Save a version, then restore or compare it later.', style='Muted.TLabel', wraplength=660).pack(anchor='w')
        ttk.Label(frame, text=f'At most {VERSION_LIMIT} versions are kept. When there are {VERSION_LIMIT}, saving another '
                             '(including the copy Restore saves first) deletes the oldest; you are asked first. '
                             'Saving with nothing changed since the newest version adds nothing; saving a state '
                             'an older version holds adds a new entry that shares its copy and deletes no saved state.',
                  style='Muted.TLabel', wraplength=660).pack(anchor='w', pady=(4, 0))
        saver = ttk.Frame(frame)
        saver.pack(fill='x', pady=8)
        label = tk.StringVar()
        ttk.Entry(saver, textvariable=label).pack(side='left', fill='x', expand=True)
        tree = ttk.Treeview(frame, columns=('when', 'label', 'pages', 'size'), show='headings', height=11)
        for col, head, width in [('when', 'Saved', 140), ('label', 'Label', 300), ('pages', 'Pages', 60), ('size', 'Size', 130)]:
            tree.heading(col, text=head)
            tree.column(col, width=width, anchor='w')
        total = tk.StringVar()
        rows = {}
        def reload():
            tree.delete(*tree.get_children())
            rows.clear()
            shared = shared_files(self.path)
            for record in list_versions(self.path):
                when = time.strftime('%Y-%m-%d %H:%M', time.localtime(record['created']))
                size = self._size_text(record.get('bytes', 0))
                if shared.get(version_file(self.path, record['id']).name, 0) > 1:
                    size += ' (shared)'
                row = tree.insert('', 'end', values=(when, record['label'] or 'Untitled version', record['pages'], size))
                rows[row] = record
            count, used = usage(self.path)
            total.set(f'{count} of {VERSION_LIMIT} versions, {self._size_text(used)} on disk.')
        def selected():
            item = rows.get(tree.focus())
            if not item:
                raise ValueError('Select a version in the list first.')
            return item
        def removal_note(gone=None):
            gone = next_removal(self.path) if gone is None else gone
            return (f'There are already {VERSION_LIMIT} versions, the most kept, so this deletes the oldest: '
                    + ', '.join(self._version_text(r) for r in gone) + '.') if gone else ''
        def save():
            # Asked only once the state is known to be new: an unchanged save deletes nothing.
            deleted = []
            def confirm(gone):
                deleted.extend(gone)
                return not gone or mb.askyesno('Save version', removal_note(gone) + ' Continue?', parent=window)
            record = save_snapshot(self, label.get(), confirm=confirm)
            if record is None:
                return
            if record.get('unchanged'):
                note = f'Nothing changed since {self._version_text(record)}; that version already holds this state, so nothing was added.'
                self.status.set(note)
                mb.showinfo('Save version', note, parent=window)
                return
            if record.get('same_as'):
                note = (f'Saved. This state is the same as {self._version_text(record["same_as"])}, '
                        'so the new version shares that copy on disk.'
                        + (f' That older entry was removed from the list (at most {VERSION_LIMIT} entries); '
                           'its state is kept under the new one.' if record.get('replaced') else ''))
                label.set('')
                reload()
                self.status.set(note)
                return
            label.set('')
            reload()
            self.status.set('Version saved.' + (' The oldest version was deleted.' if deleted else ''))
        def restore():
            item = selected()
            note = removal_note()
            if mb.askyesno('Restore version', 'Replace the current document with this version? Your current '
                                              'state is saved as a version first, and Undo brings it back.'
                                              + (f'\n\nIf the current state is not already a kept version: {note}' if note else ''),
                           parent=window):
                self._restore_version(item['id'])
                reload()
        def compare():
            item = selected()
            out = Path(tempfile.mkdtemp()) / 'version-diff.html'
            self.compare_in_background(str(version_file(self.path, item['id'])), str(out), self.password)
        def delete():
            item = selected()
            delete_version(self.path, item['id'])
            reload()
        def clear():
            count, used = usage(self.path)
            if mb.askyesno('Clear history', f'Delete all {count} saved versions of this document '
                                            f'({self._size_text(used)})? This cannot be undone.', parent=window):
                clear_history(self.path)
                reload()
                self.status.set('Version history cleared.')
        ttk.Button(saver, text='Save version', command=lambda: self.guard(save)).pack(side='left', padx=(8, 0))
        # Bottom rows are packed before the list so a small window shrinks the list, not the buttons.
        buttons = ttk.Frame(frame)
        buttons.pack(side='bottom', fill='x')
        ttk.Button(buttons, text='Compare with current', command=lambda: self.guard(compare)).pack(side='left')
        ttk.Button(buttons, text='Restore', command=lambda: self.guard(restore)).pack(side='left', padx=6)
        ttk.Button(buttons, text='Delete', command=lambda: self.guard(delete)).pack(side='left')
        ttk.Button(buttons, text='Close', command=window.destroy).pack(side='right')
        space = ttk.Frame(frame)
        space.pack(side='bottom', fill='x', pady=(4, 8))
        ttk.Label(space, textvariable=total, style='Muted.TLabel').pack(side='left')
        ttk.Button(space, text='Moved or deleted files…',
                   command=lambda: self.guard(lambda: self.orphaned_histories(window))).pack(side='right')
        ttk.Button(space, text='Clear history', command=lambda: self.guard(clear)).pack(side='right', padx=6)
        tree.pack(fill='both', expand=True, pady=(4, 0))
        reload()
        window.grab_set()

    def orphaned_histories(self, parent):
        # Histories of documents that were renamed, moved or deleted are listed
        # nowhere else; show them with their size so they can be cleared.
        window = tk.Toplevel(parent)
        window.title('Histories of moved or deleted files')
        window.transient(parent)
        window.geometry('640x340')
        frame = ttk.Frame(window, padding=12)
        frame.pack(fill='both', expand=True)
        ttk.Label(frame, text='Saved versions of documents that are no longer at the place they were saved from. '
                             '"Location not recorded" means it was saved by an older OpenPDF and its document may still exist; '
                             'opening Version history from that document removes it from this list.', style='Muted.TLabel', wraplength=600).pack(anchor='w')
        tree = ttk.Treeview(frame, columns=('doc', 'folder', 'versions', 'size'), show='headings', height=9)
        for col, head, width in [('doc', 'Document', 170), ('folder', 'Was in', 250), ('versions', 'Versions', 70), ('size', 'Size', 80)]:
            tree.heading(col, text=head)
            tree.column(col, width=width, anchor='w')
        rows = {}
        def reload():
            tree.delete(*tree.get_children())
            rows.clear()
            for item in orphans(exclude=self.path):
                where = Path(item['path']) if item['path'] else None
                values = ((where.name, str(where.parent)) if where else
                          (item['source'] or 'Unknown', 'Location not recorded'))
                rows[tree.insert('', 'end', values=values + (item['versions'], self._size_text(item['bytes'])))] = item
        def clear():
            item = rows.get(tree.focus())
            if not item:
                raise ValueError('Select a history in the list first.')
            if mb.askyesno('Clear history', f"Delete the {item['versions']} saved versions of "
                                            f"{item['path'] or item['source']} ({self._size_text(item['bytes'])})? "
                                            'This cannot be undone.', parent=window):
                clear_orphan(item['folder'])
                reload()
        buttons = ttk.Frame(frame)
        buttons.pack(side='bottom', fill='x')
        tree.pack(fill='both', expand=True, pady=8)
        def close():
            window.destroy()
            parent.grab_set()  # the history dialog stays modal
        ttk.Button(buttons, text='Clear', command=lambda: self.guard(clear)).pack(side='left')
        ttk.Button(buttons, text='Close', command=close).pack(side='right')
        window.protocol('WM_DELETE_WINDOW', close)
        reload()
        window.grab_set()

    def from_images(self):
        paths = fd.askopenfilenames(parent=self, filetypes=[('Images', '*.png *.jpg *.jpeg *.tif *.tiff')])
        path = self.output('.pdf') if paths else None
        if path:
            images_to_pdf(paths, path)
            self.status.set(f'Created {path}')

    def from_office(self):
        path = fd.askopenfilename(parent=self, filetypes=[('Office documents', '*.docx *.doc *.xlsx *.pptx *.odt')])
        folder = fd.askdirectory(parent=self) if path else None
        if folder:
            if (Path(folder) / (Path(path).stem + '.pdf')).exists():
                raise ValueError('Output already exists. Choose a different folder.')
            self.background(lambda: office_to_pdf(path, folder), lambda p: self.status.set(f'Created {p}'), 'Converting with LibreOffice…')

    def batch(self):
        paths = fd.askopenfilenames(parent=self, filetypes=[('PDF', '*.pdf')])
        folder = fd.askdirectory(parent=self) if paths else None
        if not folder:
            return
        targets = [Path(folder) / (Path(p).stem + '-compressed.pdf') for p in paths]
        if len(set(targets)) != len(targets) or any(p.exists() for p in targets):
            raise ValueError('Output names overlap or already exist. Choose unique filenames and a new folder.')
        passwords, refused = {}, []
        for path in paths:  # ask here: no dialog may open from the worker thread
            try:
                passwords[path] = self.ask_password(path)
            except Exception:  # refused, or not a PDF that can be opened at all
                passwords[path] = None
            if passwords[path] is None:  # skipped and named in the status; the rest go ahead
                refused.append(path)
        chosen = [(path, target) for path, target in zip(paths, targets) if path not in refused]
        def done(result):
            written, skipped = result
            names = ', '.join(Path(p).name for p in refused + skipped)
            self.status.set(f'Compressed {len(written)} PDFs. Already optimized files may not shrink.'
                            + (f' Skipped: {names}.' if names else ''))
        self.background(lambda: PDF.compress_files(*zip(*chosen), passwords) if chosen else ([], []),
                        done, 'Compressing PDFs…')

    def optimize(self):
        self.require()
        before = self.pdf.current_size()
        def human(n):
            return f'{n / 1048576:.1f} MB' if n >= 1048576 else f'{n / 1024:.0f} KB'
        def delta(size):
            pct = round(100 * (before - size) / before) if before else 0
            return f'{pct}% smaller' if pct > 0 else (f'{-pct}% larger' if pct < 0 else 'about the same size')
        window = tk.Toplevel(self)
        window.title('Optimize PDF')
        window.transient(self)
        frame = ttk.Frame(window, padding=16)
        frame.pack(fill='both', expand=True)
        ttk.Label(frame, text=f'Current size: {human(before)}').pack(anchor='w')
        dpi, quality = tk.IntVar(value=120), tk.IntVar(value=70)
        images, fonts, meta = tk.BooleanVar(value=True), tk.BooleanVar(value=True), tk.BooleanVar(value=False)
        row = ttk.Frame(frame)
        row.pack(anchor='w', pady=(10, 2), fill='x')
        ttk.Label(row, text='Image resolution (DPI):').pack(side='left')
        ttk.Spinbox(row, textvariable=dpi, from_=50, to=300, increment=10, width=6).pack(side='left', padx=6)
        row2 = ttk.Frame(frame)
        row2.pack(anchor='w', pady=2, fill='x')
        ttk.Label(row2, text='JPEG quality (lower = smaller):').pack(side='left')
        ttk.Spinbox(row2, textvariable=quality, from_=20, to=95, increment=5, width=6).pack(side='left', padx=6)
        ttk.Checkbutton(frame, text='Downsample and recompress images', variable=images).pack(anchor='w', pady=(8, 0))
        ttk.Checkbutton(frame, text='Subset embedded fonts', variable=fonts).pack(anchor='w')
        ttk.Checkbutton(frame, text='Strip metadata', variable=meta).pack(anchor='w')
        projected = tk.StringVar(value='')
        ttk.Label(frame, textvariable=projected, style='Muted.TLabel').pack(anchor='w', pady=(8, 0))
        def options():
            return dict(dpi=max(50, min(300, dpi.get())), quality=max(20, min(95, quality.get())),
                        downsample_images=images.get(), subset_fonts=fonts.get(), strip_metadata=meta.get())
        kept = {}     # the last estimate and its options, so Export does not repeat the work
        running = []  # the estimate's worker, stopped when the dialog closes
        def unreduced(chosen, images, reduced):
            return chosen['downsample_images'] and images and not reduced
        def estimate():
            chosen = options()
            kept.clear()
            job = OptimizeJob(self.pdf.doc.tobytes(), chosen)
            running.append(job)
            projected.set('Estimating…')
            def work():
                try:
                    return job.result()
                except Exception as exc:
                    return exc  # handed to done, so the dialog stops saying "Estimating…"
            def done(result):
                running.remove(job)
                if result is None or not window.winfo_exists():
                    self.status.set('Estimate cancelled.')
                    return
                if isinstance(result, Exception):
                    projected.set('The estimate failed. Try again.')
                    raise result
                kept.update(options=chosen, result=result)
                data, images, reduced = result
                note = (f'Images kept their resolution: they are only halved, and only\nwhile they stay at or above '
                        f'{chosen["dpi"]} DPI. Try a lower resolution.' if unreduced(chosen, images, reduced)
                        else 'Downsampling is lossy — review quality.')
                projected.set(f'Projected: {human(len(data))} ({delta(len(data))}). {note}')
                self.status.set(f'Projected: {human(len(data))} ({delta(len(data))}).')
            self.background(work, done, 'Estimating optimized size…')
        def closed(event):
            if event.widget is window:
                kept.clear()
                for job in running:
                    job.cancel()
        window.bind('<Destroy>', closed)
        def export():
            chosen = options()
            result = kept.get('result') if kept.get('options') == chosen else None
            window.destroy()
            path = self.output('.pdf')
            if not path:
                return
            job = None if result else OptimizeJob(self.pdf.doc.tobytes(), chosen)
            def work():
                data, images, reduced = result or job.result()
                PDF._atomic_write(path, data)
                return len(data), images, reduced
            def done(saved):
                size, images, reduced = saved
                note = ' Images kept their resolution.' if unreduced(chosen, images, reduced) else ''
                self.status.set(f'Optimized {human(before)} → {human(size)} ({delta(size)}). Saved a new file.{note}')
            self.background(work, done, 'Optimizing PDF…')
        buttons = ttk.Frame(frame)
        buttons.pack(anchor='e', pady=(10, 0))
        ttk.Button(buttons, text='Cancel', command=window.destroy).pack(side='right', padx=(6, 0))
        ttk.Button(buttons, text='Export', command=lambda: self.guard(export)).pack(side='right')
        ttk.Button(buttons, text='Estimate size', command=lambda: self.guard(estimate)).pack(side='right', padx=(0, 6))
        window.grab_set()

    def search(self):
        self.require()
        if self.search_window and self.search_window.winfo_exists():
            self.search_window.lift()
            self.find_entry.focus_set()
            return
        window = tk.Toplevel(self)
        self.search_window = window
        window.title('Find text · Ctrl+F')
        window.transient(self)
        window.resizable(False, False)
        frame = ttk.Frame(window, padding=12)
        frame.pack()
        query = tk.StringVar(value=self.search_query)
        hint = 'Type to highlight matching words on the page.'
        result = tk.StringVar(value=hint)
        self.find_entry = ttk.Entry(frame, textvariable=query, width=32)
        self.find_entry.grid(row=0, column=0, columnspan=3, sticky='ew', pady=5)
        pending = [None]
        def nothing():
            return 'No matches. Scanned pages may need OCR.' if self.search_query else hint
        def show(delta=0):
            if self.busy or self.inline or self.search_job.running:
                return
            if self.search_matches:
                self.search_position = (self.search_position + delta) % len(self.search_matches)
                match = self.search_matches[self.search_position]
                self.index = match['page']
                self.pages.select(self.index)
                self.render()
                r = fitz.Rect(match['rect']) * self.pdf.doc[self.index].rotation_matrix
                bounds = self.canvas.bbox('all')
                self.canvas.yview_moveto(max(0, (r.y0 * self.zoom + 20 - self.canvas.winfo_height() / 3) / max(1, bounds[3])))
                self.canvas.xview_moveto(max(0, (r.x0 * self.zoom + 20 - self.canvas.winfo_width() / 3) / max(1, bounds[2])))
                result.set(f'{self.search_position + 1} of {len(self.search_matches)} · Page {self.index + 1}')
            else:
                self.render()
                result.set(nothing())
        def perform():
            pending[0] = None
            if not self.pdf or self.busy:
                return
            self.search_query = query.get()
            self.search_document(jump=True)
            if self.search_job.running:
                result.set('Searching…')
        def report(done, jump):
            if not done:
                searched, total = self.search_job.progress
                result.set(f'Searching… {searched} of {total} pages · {len(self.search_matches)} found')
            elif jump and not (self.busy or self.inline):
                show()
            else:
                # A search repeated after undo or redo keeps the page in view.
                self.render()
                if self.search_matches:
                    match = self.search_matches[self.search_position]
                    result.set(f'{self.search_position + 1} of {len(self.search_matches)} · Page {match["page"] + 1}')
                else:
                    result.set(nothing())
        self.search_report = report
        def changed(*_):
            if pending[0]:
                self.after_cancel(pending[0])
            pending[0] = self.after(200, perform)
        def reset_query():
            # A queued debounce belongs to the old document, not the next file.
            query.set('')
            if pending[0]:
                self.after_cancel(pending[0])
                pending[0] = None
        self.reset_find_query = reset_query
        def close():
            if pending[0]:
                self.after_cancel(pending[0])
            self.search_job.cancel()
            self.search_query, self.search_matches, self.search_position = '', [], 0
            self.search_window = self.search_report = self.reset_find_query = None
            window.destroy()
            self.render()
        query.trace_add('write', changed)
        ttk.Button(frame, text='Previous', command=lambda: show(-1)).grid(row=1, column=0)
        ttk.Button(frame, text='Next', command=lambda: show(1)).grid(row=1, column=1)
        ttk.Button(frame, text='Close', command=close).grid(row=1, column=2)
        ttk.Label(frame, textvariable=result).grid(row=2, column=0, columnspan=3, pady=8)
        self.find_entry.bind('<Return>', lambda e: show(1))
        window.bind('<Escape>', lambda e: close())
        window.protocol('WM_DELETE_WINDOW', close)
        self.find_entry.focus_set()
        if self.search_query:
            perform()

    def watermark(self):
        self.require()
        window = tk.Toplevel(self)
        window.title('Watermark')
        window.transient(self)
        window.resizable(False, False)
        frame = ttk.Frame(window, padding=16)
        frame.pack(fill='both', expand=True)
        text = tk.StringVar()
        layout = tk.StringVar(value='Full page')
        angle = tk.StringVar(value='45')
        opacity = tk.StringVar(value='25')
        size = tk.StringVar(value='36')
        scope = tk.StringVar(value='All pages')
        colour = tk.StringVar(value='#a6a6a6')
        layouts = {'Top left': 'top-left', 'Centered': 'center', 'Full page': 'full-page', 'Repeated': 'tiled'}
        controls = [
            ('Text', ttk.Entry(frame, textvariable=text, width=36)),
            ('Layout', ttk.Combobox(frame, textvariable=layout, values=list(layouts), state='readonly')),
            ('Angle (degrees)', ttk.Spinbox(frame, textvariable=angle, from_=-180, to=180, increment=15)),
            ('Opacity (%)', ttk.Spinbox(frame, textvariable=opacity, from_=1, to=100)),
            ('Font size (pt; full page auto-fits)', ttk.Spinbox(frame, textvariable=size, from_=1, to=300)),
            ('Pages', ttk.Combobox(frame, textvariable=scope, values=['All pages', 'Current page'], state='readonly')),
        ]
        for row, (label, widget) in enumerate(controls):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky='w', padx=(0, 12), pady=5)
            widget.grid(row=row, column=1, sticky='ew', pady=5)
        def choose_colour():
            selected = colorchooser.askcolor(parent=window, color=colour.get(), title='Watermark colour')[1]
            if selected:
                colour.set(selected)
        ttk.Button(frame, text='Colour', command=choose_colour).grid(row=6, column=0, sticky='w', pady=5)
        ttk.Label(frame, textvariable=colour).grid(row=6, column=1, sticky='w')
        def apply():
            rgb = tuple(int(colour.get()[i:i + 2], 16) / 255 for i in (1, 3, 5))
            try:
                options = dict(layout=layouts[layout.get()], angle=float(angle.get()),
                               opacity=float(opacity.get()) / 100, fontsize=float(size.get()), color=rgb,
                               pages=[self.index] if scope.get() == 'Current page' else None)
            except ValueError:
                raise ValueError('Enter numeric angle, opacity and font size values.') from None
            self.change(lambda: self.pdf.watermark(text.get(), **options), 'Watermark added. Undo removes it.')
            window.destroy()
        actions = ttk.Frame(frame)
        actions.grid(row=7, column=0, columnspan=2, sticky='e', pady=(12, 0))
        ttk.Button(actions, text='Cancel', command=window.destroy).pack(side='left', padx=4)
        ttk.Button(actions, text='Apply', command=lambda: self.guard(apply)).pack(side='left')
        window.bind('<Escape>', lambda event: window.destroy())
        controls[0][1].focus_set()
        window.grab_set()

    def numbers(self):
        self.require()
        self.change(self.pdf.number_pages)

    def header_footer(self):
        self.require()
        window = tk.Toplevel(self)
        window.title('Header & footer')
        window.transient(self)
        window.resizable(False, False)
        frame = ttk.Frame(window, padding=16)
        frame.pack(fill='both', expand=True)
        ttk.Label(frame, text='Tokens you can use:  <page>   <pages>   <date>   <filename>',
                  style='Muted.TLabel').grid(row=0, column=0, columnspan=4, sticky='w', pady=(0, 10))
        for col, head in enumerate(['Left', 'Centre', 'Right']):
            ttk.Label(frame, text=head).grid(row=1, column=col + 1, pady=(0, 4))
        slots = {}
        for r, band in enumerate(['header', 'footer'], start=2):
            ttk.Label(frame, text=band.title()).grid(row=r, column=0, sticky='w', padx=(0, 10))
            for col, align in enumerate(['left', 'center', 'right']):
                slots[f'{band}-{align}'] = var = tk.StringVar()
                ttk.Entry(frame, textvariable=var, width=18).grid(row=r, column=col + 1, padx=3, pady=4)
        size, colour, scope = tk.StringVar(value='10'), tk.StringVar(value='#000000'), tk.StringVar(value='All pages')
        options = ttk.Frame(frame)
        options.grid(row=4, column=0, columnspan=4, sticky='w', pady=(10, 0))
        ttk.Label(options, text='Size').pack(side='left')
        ttk.Spinbox(options, textvariable=size, from_=6, to=48, width=4).pack(side='left', padx=(4, 12))
        def choose():
            picked = colorchooser.askcolor(parent=window, color=colour.get(), title='Text colour')[1]
            if picked:
                colour.set(picked)
        ttk.Button(options, text='Colour', command=choose).pack(side='left')
        ttk.Label(options, textvariable=colour).pack(side='left', padx=(4, 12))
        ttk.Combobox(options, textvariable=scope, values=['All pages', 'Current page'], state='readonly', width=12).pack(side='left')
        def apply():
            try:
                pts = float(size.get())
            except ValueError:
                raise ValueError('Enter a numeric size.') from None
            rgb = tuple(int(colour.get()[i:i + 2], 16) / 255 for i in (1, 3, 5))
            values = {key: var.get() for key, var in slots.items()}
            filename = Path(self.path).name if self.path else ''
            current = self.index if scope.get() == 'Current page' else None
            self.change(lambda: self.pdf.apply_header_footer(values, filename=filename, size=pts, color=rgb,
                                                             first=current, last=current),
                        'Header/footer added. Undo removes it.')
            window.destroy()
        actions = ttk.Frame(frame)
        actions.grid(row=5, column=0, columnspan=4, sticky='e', pady=(12, 0))
        ttk.Button(actions, text='Cancel', command=window.destroy).pack(side='left', padx=4)
        ttk.Button(actions, text='Apply', command=lambda: self.guard(apply)).pack(side='left')
        window.bind('<Escape>', lambda event: window.destroy())
        window.grab_set()

    def bates(self):
        self.require()
        window = tk.Toplevel(self)
        window.title('Bates numbering')
        window.transient(self)
        window.resizable(False, False)
        frame = ttk.Frame(window, padding=16)
        frame.pack(fill='both', expand=True)
        prefix, suffix = tk.StringVar(), tk.StringVar()
        start, digits = tk.StringVar(value='1'), tk.StringVar(value='6')
        position, size = tk.StringVar(value='bottom-right'), tk.StringVar(value='10')
        colour, scope = tk.StringVar(value='#000000'), tk.StringVar(value='All pages')
        rows = [
            ('Prefix', ttk.Entry(frame, textvariable=prefix, width=24)),
            ('Suffix', ttk.Entry(frame, textvariable=suffix, width=24)),
            ('Start number', ttk.Spinbox(frame, textvariable=start, from_=0, to=10000000, width=12)),
            ('Digits (zero-padded)', ttk.Spinbox(frame, textvariable=digits, from_=1, to=12, width=12)),
            ('Position', ttk.Combobox(frame, textvariable=position, values=self.pdf.BATES_POSITIONS, state='readonly')),
            ('Font size', ttk.Spinbox(frame, textvariable=size, from_=6, to=48, width=12)),
            ('Pages', ttk.Combobox(frame, textvariable=scope, values=['All pages', 'Current page'], state='readonly')),
        ]
        for r, (label, widget) in enumerate(rows):
            ttk.Label(frame, text=label).grid(row=r, column=0, sticky='w', padx=(0, 12), pady=4)
            widget.grid(row=r, column=1, sticky='ew', pady=4)
        def choose():
            picked = colorchooser.askcolor(parent=window, color=colour.get(), title='Text colour')[1]
            if picked:
                colour.set(picked)
        ttk.Button(frame, text='Colour', command=choose).grid(row=len(rows), column=0, sticky='w', pady=4)
        ttk.Label(frame, textvariable=colour).grid(row=len(rows), column=1, sticky='w')
        preview = tk.StringVar()
        def refresh(*_):
            try:
                preview.set('Example: ' + f'{prefix.get()}{int(start.get()):0{max(1, int(digits.get()))}d}{suffix.get()}')
            except ValueError:
                preview.set('')
        for var in (prefix, suffix, start, digits):
            var.trace_add('write', refresh)
        refresh()
        ttk.Label(frame, textvariable=preview, style='Muted.TLabel').grid(row=len(rows) + 1, column=0, columnspan=2, sticky='w', pady=(8, 0))
        def apply():
            try:
                start_value, digit_count, pts = int(start.get()), int(digits.get()), float(size.get())
            except ValueError:
                raise ValueError('Start, digits and size must be numbers.') from None
            rgb = tuple(int(colour.get()[i:i + 2], 16) / 255 for i in (1, 3, 5))
            current = self.index if scope.get() == 'Current page' else None
            self.change(lambda: self.pdf.bates_number(prefix=prefix.get(), suffix=suffix.get(), start=start_value,
                                                      digits=digit_count, position=position.get(), size=pts,
                                                      color=rgb, first=current, last=current),
                        'Bates numbering added. Undo removes it.')
            window.destroy()
        actions = ttk.Frame(frame)
        actions.grid(row=len(rows) + 2, column=0, columnspan=2, sticky='e', pady=(12, 0))
        ttk.Button(actions, text='Cancel', command=window.destroy).pack(side='left', padx=4)
        ttk.Button(actions, text='Apply', command=lambda: self.guard(apply)).pack(side='left')
        window.bind('<Escape>', lambda event: window.destroy())
        window.grab_set()

    def bookmark(self):
        self.require()
        name = sd.askstring('Bookmark', 'Title for this page:', parent=self)
        if name:
            self.change(lambda: append_bookmarks(self.pdf.doc, [[1, name, self.index + 1]]))

    def about(self):
        mb.showinfo('Feature status', 'OpenPDF · OpenSuite — AGPL-3.0-or-later\n\n'
                    'Local PDF tools, OCR, editable text/checkbox forms, annotations, visual signatures, '
                    'AES-256 export, redaction, text comparison, page management, and batch compression.\n\n'
                    'Word export reconstructs editable layout; complex designs may differ. Replacement reuses embedded fonts, size and colour. '
                    'OCR rasterizes selected pages. Compression may not reduce every file.\n\n'
                    'Not implemented: certificate signatures, remote signer identities/delivery/audit service, '
                    'real-time collaboration, guaranteed exact Word layout reconstruction, XFA forms, PDF/A validation, '
                    'accessibility remediation, AI chat.\n\n'
                    'Office import needs LibreOffice. Windows bundle includes English Tesseract OCR.', parent=self)

    def quit_app(self):
        if self.busy:
            mb.showinfo('Working', 'Wait for the current operation to finish.', parent=self)
        elif self.inline:
            self.guard(self.inline.commit)
            if not self.inline:
                self.quit_app()
        elif self.confirm_discard():
            if self.pdf:
                self.pdf.close()
            self.destroy()


if __name__ == '__main__':
    if '--self-test' in sys.argv:
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            pdf = PDF()
            pdf.doc.new_page().insert_text((72, 72), 'OpenPDF executable smoke test')
            path = str(Path(folder) / 'smoke.pdf')
            pdf.save(path)
            pdf.close()
            with fitz.open(path) as check:
                assert 'smoke test' in check[0].get_text()
        app = App()
        from gui_smoke import exercise_app
        exercise_app(app)
        if app.test_error:
            raise app.test_error
        app.update()
        app.destroy()
    else:
        App().mainloop()
