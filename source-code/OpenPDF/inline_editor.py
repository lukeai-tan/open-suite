from pdf_layout import ResponsiveToolbar, visible_toolbar_y
"""On-page text editor and compact contextual actions."""
import ctypes
import io
import sys
import tkinter as tk
from tkinter import ttk, font as tkfont
import fitz
from PIL import Image, ImageTk
from box_tools import compact_text, edit_section, remove_section, section_space_width, wrap_text
from text_tools import font_for
from render_tools import pixmap_image
from ui_tools import TextCaret, isolated_screen_font


class InlineEditor:
    def __init__(self, app, section, point=None):
        self.app, self.section = app, section
        self.index = app.index
        self.rect = fitz.Rect(section['rect'])
        self.font_handle = None
        self.closed = False
        self.widget = None
        self.after_id = None
        self.pending_position = None
        self.pending_fit = None
        self.minimum_height = self.rect.height
        self.last_size = None
        self.bounds = fitz.Rect(app.pdf.doc[self.index].rect)
        style = section['style']
        page = app.pdf.doc[self.index]
        if page.rotation:
            raise ValueError('Rotate the page upright before using inline text editing.')
        face, data, alias = font_for(app.pdf.doc, page, style, section['text'].replace('\n', ''),
                                    space_width=section_space_width(section))
        self.pdf_font = face
        family = style['font'].replace('-', ' ')
        if data and sys.platform == 'win32':
            family, screen_data = isolated_screen_font(data)
            self.font_buffer = ctypes.create_string_buffer(screen_data)
            count = ctypes.c_uint()
            add = ctypes.windll.gdi32.AddFontMemResourceEx
            add.restype = ctypes.c_void_p
            add.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint)]
            self.font_handle = add(self.font_buffer, len(screen_data), None, ctypes.byref(count))
        elif alias:
            family = 'Times New Roman' if alias.startswith('ti') else 'Courier New' if alias.startswith('co') else 'Arial'
        self.font = tkfont.Font(root=app, family=family, size=-max(5, round(style['size'] * app.zoom)),
                                weight='bold' if style.get('flags', 0) & 16 else 'normal',
                                slant='italic' if style.get('flags', 0) & 2 else 'roman')
        # Match the dominant local background while editing. Export retains the
        # actual original graphics/image background, including gradients.
        pix = page.get_pixmap(clip=self.rect, alpha=False)
        img = pixmap_image(pix)
        colors = img.getcolors(img.width * img.height)
        background = '#%02x%02x%02x' % max(colors, key=lambda x: x[0])[1] if colors else '#ffffff'
        # A temporary copy supplies a backdrop without this section, so moving
        # it does not leave a second copy visible at the old position.
        with fitz.open() as preview:
            preview.insert_pdf(app.pdf.doc, from_page=self.index, to_page=self.index)
            remove_section(preview[0], section)
            pix = preview[0].get_pixmap(matrix=fitz.Matrix(app.zoom, app.zoom), alpha=False)
        app.photo = ImageTk.PhotoImage(pixmap_image(pix))
        app.canvas.delete('all')
        app.canvas.create_image(20, 20, anchor='nw', image=app.photo)
        self.widget = tk.Text(app.canvas, font=self.font, foreground=f'#{style["color"]:06x}',
                              background=background, insertbackground=f'#{style["color"]:06x}',
                              selectbackground='#8061e5', selectforeground='white',
                              wrap='word', undo=True, borderwidth=0, highlightthickness=2,
                              highlightbackground='#8061e5', highlightcolor='#8061e5',
                              padx=2, pady=0, spacing1=0, spacing2=0, spacing3=0)
        self.widget.insert('1.0', section['text'])
        self.widget.edit_reset()
        self.window = app.canvas.create_window(self.rect.x0 * app.zoom + 18,
                                               self.rect.y0 * app.zoom + 18,
                                               window=self.widget, anchor='nw', tags='inline')
        self.toolbar = ttk.Frame(app.canvas, padding=3)
        ttk.Button(self.toolbar, text='Apply', style='Editor.TButton', width=0, command=lambda: app.guard(self.commit)).pack(side='left')
        ttk.Button(self.toolbar, text='Cancel', style='Editor.TButton', width=0, command=self.cancel).pack(side='left')
        ttk.Label(self.toolbar, text=f'{style["size"]:g} pt · drag border to move · corner to resize', wraplength=280).pack(side='left', padx=6)
        self.toolbar_id = app.canvas.create_window(self.rect.x0 * app.zoom + 18,
                                                   max(0, self.rect.y0 * app.zoom - 18),
                                                   window=self.toolbar, anchor='nw', tags='inline')
        self.edges = [app.canvas.create_rectangle(0, 0, 0, 0, fill='#8061e5', outline='', tags='inline') for _ in range(4)]
        self.drag = None
        self.handle = app.canvas.create_rectangle(0, 0, 0, 0, fill='#8061e5', outline='white', tags='inline')
        app.canvas.tag_bind(self.handle, '<B1-Motion>', self.resize)
        app.canvas.tag_bind(self.handle, '<ButtonPress-1>', lambda e: 'break')
        self.interactive_items = set(self.edges + [self.handle])
        for item in self.interactive_items:
            app.canvas.tag_bind(item, '<ButtonRelease-1>', self.flush_position)
        for edge in self.edges:
            app.canvas.tag_bind(edge, '<ButtonPress-1>', self.start_move)
            app.canvas.tag_bind(edge, '<B1-Motion>', self.move)
            app.canvas.tag_bind(edge, '<Enter>', lambda e: app.canvas.configure(cursor='fleur'))
            app.canvas.tag_bind(edge, '<Leave>', lambda e: app.canvas.configure(cursor=''))
        self.linespace = self.font.metrics('linespace')
        self.toolbar_layout = ResponsiveToolbar(self)
        self.toolbar.update_idletasks()  # once on creation, never during a drag
        self.toolbar_size = (self.toolbar.winfo_reqwidth(), self.toolbar.winfo_reqheight())
        self.position()
        self.widget.bind('<Control-Return>', lambda e: self.key_commit())
        self.widget.bind('<Escape>', lambda e: self.key_cancel())
        self.widget.bind('<Control-s>', lambda e: self.key_commit())
        self.widget.bind('<Control-z>', lambda e: self.local_undo())
        self.widget.bind('<Control-h>', lambda e: 'break')
        self.widget.bind('<Control-y>', lambda e: self.local_redo())
        self.widget.bind('<Control-a>', lambda e: self.select_all())
        self.widget.bind('<Control-f>', app.find_shortcut)
        self.widget.bind('<Control-MouseWheel>', app.wheel)
        self.widget.bind('<<Modified>>', self.modified)
        self.caret = TextCaret(self.widget, lambda: (self.font, f'#{style["color"]:06x}'))
        self.widget.edit_modified(False)
        self.widget.focus_set()
        # A new canvas window needs one layout pass before Tk can resolve @x,y.
        # Non-pointer callers (such as Edit section) keep the end-caret default.
        self.widget.update_idletasks()
        index = 'end-1c' if point is None else self.index_at(point)
        self.widget.mark_set('insert', index)
        self.widget.see('insert')
        self.caret.schedule()
        app.status.set('Editing directly: type or Backspace to reflow. Click outside / Ctrl+Enter to apply; Escape cancels.')
        self.schedule_fit()

    def index_at(self, point):
        # Place the insertion point using the glyphs the user actually clicked,
        # rather than a possibly different screen font or its wrapped rows.
        rows = []
        for char in sorted(self.section['chars'], key=lambda c: (round(c['origin'][1], 1), c['origin'][0])):
            if not rows or abs(rows[-1][0]['origin'][1] - char['origin'][1]) > .5:
                rows.append([])
            rows[-1].append(char)
        if '\n'.join(''.join(c['c'] for c in row) for row in rows) == self.section['text']:
            line = min(range(len(rows)), key=lambda n: abs(
                point.y - (rows[n][0]['bbox'][1] + rows[n][0]['bbox'][3]) / 2))
            column = 0
            for char in rows[line]:
                if point.x < (char['bbox'][0] + char['bbox'][2]) / 2:
                    break
                column += len(char['c'])
            return f'{line + 1}.{column}'
        # Retain a safe widget-coordinate fallback for unusual extraction order.
        return self.widget.index(
            f'@{round((point.x - self.rect.x0) * self.app.zoom + 2)},'
            f'{round((point.y - self.rect.y0) * self.app.zoom + 2)}')

    def position(self):
        z = self.app.zoom
        canvas = self.app.canvas
        width = max(35, self.rect.width * z + 8)
        height = max(self.linespace + 6, self.rect.height * z + 6)
        x0, y0 = self.rect.x0 * z + 18, self.rect.y0 * z + 18
        canvas.coords(self.window, x0, y0)
        if self.last_size != (width, height):
            canvas.itemconfigure(self.window, width=width, height=height)
            self.last_size = (width, height)
        for item, coords in zip(self.edges, [(x0-3, y0-3, x0+width+3, y0),
                                             (x0-3, y0+height, x0+width+3, y0+height+3),
                                             (x0-3, y0, x0, y0+height),
                                             (x0+width, y0, x0+width+3, y0+height)]):
            canvas.coords(item, *coords)
            canvas.tag_raise(item)
        x, y = x0 + width - 2, y0 + height
        self.app.canvas.coords(self.handle, x - 5, y - 5, x + 5, y + 5)
        self.app.canvas.tag_raise(self.handle)
        left, top = canvas.canvasx(0), canvas.canvasy(0)
        tw, th = self.toolbar_size
        tx = max(left, min(x0, left + canvas.winfo_width() - tw - 8))
        ty = y0 - th - 12
        if ty < top:
            ty = y0 + height + 14
        ty = visible_toolbar_y(canvas, ty, th)
        canvas.coords(self.toolbar_id, tx, ty)
        canvas.tag_raise(self.toolbar_id)

    def request_position(self):
        if self.pending_position is None:
            self.pending_position = self.app.after(16, self.flush_position)

    def flush_position(self, event=None):
        if self.pending_position is not None:
            self.app.after_cancel(self.pending_position)
            self.pending_position = None
        if not self.closed:
            self.position()
        return 'break'

    def start_move(self, event):
        self.drag = (self.app.canvas.canvasx(event.x), self.app.canvas.canvasy(event.y), fitz.Rect(self.rect))
        self.app.status.set('Moving existing PDF text. Click Apply to keep this position; Escape cancels.')
        return 'break'

    def move(self, event):
        if not self.drag:
            return 'break'
        x, y, original = self.drag
        bounds = self.bounds
        dx = max(-original.x0, min(bounds.width - original.x1, (self.app.canvas.canvasx(event.x) - x) / self.app.zoom))
        dy = max(-original.y0, min(bounds.height - original.y1, (self.app.canvas.canvasy(event.y) - y) / self.app.zoom))
        self.rect = original + (dx, dy, dx, dy)
        self.request_position()
        self.schedule_fit()
        return 'break'

    def resize(self, event):
        x = (self.app.canvas.canvasx(event.x) - 24) / self.app.zoom
        y = (self.app.canvas.canvasy(event.y) - 24) / self.app.zoom
        self.rect.x1 = max(self.rect.x0 + 20, min(self.bounds.width, x))
        self.rect.y1 = max(self.rect.y0 + 12, min(self.bounds.height, y))
        self.minimum_height = self.rect.height
        self.request_position()
        self.schedule_fit()
        return 'break'

    def modified(self, event=None):
        if self.closed or not self.widget.edit_modified():
            return
        self.widget.edit_modified(False)
        text = self.widget.get('1.0', 'end-1c')
        self.app.status.set(f'Editing {len(text)} characters · original {self.section["style"]["size"]:g} pt · Ctrl+Enter applies, Escape cancels.')
        self.schedule_fit()

    def schedule_fit(self):
        if self.pending_fit is not None:
            self.app.after_cancel(self.pending_fit)
        self.pending_fit = self.app.after(75, self.fit_live)

    def fit_live(self):
        if self.pending_fit is not None:
            self.app.after_cancel(self.pending_fit)
            self.pending_fit = None
        if self.closed:
            return
        text = self.widget.get('1.0', 'end-1c')
        try:
            # Use the export's wrapping and baseline spacing, plus Tk's actual
            # display rows: the screen font can be wider than the PDF font.
            rows = wrap_text(compact_text(text), self.pdf_font,
                             self.section['style']['size'], self.rect.width)
            section = self.section
            ascent = section.get('ascent', section['origin'][1] - section['rect'][1])
            descent = section.get('descent', self.minimum_height - ascent)
            pdf_height = ascent + max(0, len(rows) - 1) * section['line_height'] + descent
            display_rows = int(self.widget.tk.call(self.widget._w, 'count', '-update',
                                                   '-displaylines', '1.0', 'end'))
            screen_height = max(1, display_rows) * self.linespace / self.app.zoom
            available = self.bounds.y1 - self.rect.y0
            height = min(available, max(self.minimum_height, pdf_height, screen_height))
            if abs(self.rect.height - height) > .01:
                self.rect.y1 = self.rect.y0 + height
                self.request_position()
            if pdf_height > available + .5:
                self.app.status.set('Text needs more height than remains on this page. '
                                    'Widen the box, move it upward or shorten the text.')
            elif screen_height > available:
                self.app.status.set('Not all text fits in this editing frame. '
                                    'Widen the box, move it upward or shorten the text.')
            else:
                self.app.status.set(f'Editing {len(text)} characters · original '
                                    f'{section["style"]["size"]:g} pt · Ctrl+Enter applies, Escape cancels.')
            if screen_height <= available:
                self.widget.yview_moveto(0)
            else:
                self.widget.see('insert')
            self.caret.schedule()
        except ValueError as exc:
            self.app.status.set(str(exc))

    def commit(self):
        if self.closed:
            return
        text = self.widget.get('1.0', 'end-1c')
        app = self.app
        original = fitz.Rect(self.section['rect'])
        # Growing the preview for screen font metrics alone is not a PDF edit.
        same_geometry = (self.rect.x0, self.rect.y0, self.rect.x1, self.minimum_height) == (
            original.x0, original.y0, original.x1, original.height)
        if text == self.section['text'] and same_geometry:
            self.close()
            app.render()
            return
        before = app.pdf.snapshot()
        try:
            edit_section(app.pdf.doc, self.index, self.section, text, self.rect,
                         current_sections=app.native_sections())
        except Exception:
            app.pdf.restore(before)
            # Keep the live editor and typed text so the user can correct it.
            raise
        app.history.append(before)
        app.history = app.history[-8:]
        app.redo_history.clear()
        app.dirty = True
        self.close()
        app.refresh(dirty_pages={self.index})
        app.status.set('Text box updated with its original PDF font and background. Save as to export.')

    def cancel(self):
        self.close()
        self.app.render()
        self.app.status.set('Inline edit cancelled; PDF unchanged.')

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.caret.close()
        if self.pending_position is not None:
            self.app.after_cancel(self.pending_position)
            self.pending_position = None
        if self.pending_fit is not None:
            self.app.after_cancel(self.pending_fit)
            self.pending_fit = None
        self.app.canvas.delete('inline')
        self.app.canvas.configure(cursor='')
        self.widget.destroy()
        self.toolbar.destroy()
        if self.font_handle:
            remove = ctypes.windll.gdi32.RemoveFontMemResourceEx
            remove.argtypes = [ctypes.c_void_p]
            remove(self.font_handle)
        self.app.inline = None

    def key_commit(self):
        self.app.guard(self.commit)
        return 'break'

    def key_cancel(self):
        self.cancel()
        return 'break'

    def local_undo(self):
        try:
            self.widget.edit_undo()
        except tk.TclError:
            pass
        return 'break'

    def local_redo(self):
        try:
            self.widget.edit_redo()
        except tk.TclError:
            pass
        return 'break'

    def select_all(self):
        self.widget.tag_add('sel', '1.0', 'end-1c')
        self.widget.mark_set('insert', 'end-1c')
        self.widget.see('insert')
        self.caret.schedule()
        return 'break'
