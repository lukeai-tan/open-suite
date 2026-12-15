"""Native text editing through actual Tk widgets and exported PDFs."""
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import fitz


class InlineEditorTests(unittest.TestCase):
    def setUp(self):
        from app import App
        try:
            self.app = App()
        except tk.TclError as error:
            self.skipTest(f'no display for Tk: {error}')
        self.errors = []
        self.app.report_callback_exception = lambda *error: self.errors.append(error)
        self.app.geometry('1200x850')
        self.app.update()
        self.app.new()
        page = self.app.pdf.doc[0]
        page.draw_rect(page.rect, color=None, fill=(.1, .15, .2))
        page.insert_text((70, 100), 'Editable paragraph with several words',
                         fontsize=18, fontname='hebo', color=(.8, .9, .7))
        page.insert_text((70, 240), 'Keep this separate', fontsize=12)
        self.app.zoom = 1
        self.app.refresh()
        self.app.update()
        self.app.edit_mode()
        self.section = next(s for s in self.app.native_sections() if 'Editable' in s['text'])
        self.original = self.app.pdf.doc[0].get_text()

    def tearDown(self):
        if self.app.inline:
            self.app.inline.cancel()
        self.app.dirty = False
        self.app.pdf.close()
        for timer in self.app.tk.splitlist(self.app.tk.call('after', 'info')):
            # Timers can belong to child widgets (e.g. the thumbnail list).
            # Let each owner delete its callback when that widget is destroyed.
            self.app.tk.call('after', 'cancel', timer)
        self.app.destroy()
        self.assertEqual(self.errors, [])

    def settle(self):
        # Process the editor's coalesced fit/position timers through the Tk loop.
        end = time.perf_counter() + 2
        while time.perf_counter() < end:
            self.app.update()
            editor = self.app.inline
            if not editor or (getattr(editor, 'pending_fit', None) is None
                              and editor.pending_position is None):
                return
            time.sleep(.002)
        self.fail('Editor layout timers did not settle')

    def open_editor(self):
        self.app.begin_inline(self.section)
        self.settle()
        return self.app.inline

    def focus_editor(self, editor):
        # Synthetic key events require actual keyboard focus. Window-manager
        # focus delivery can lag behind a widget's focus_set()/focus_force().
        editor.widget.focus_force()
        end = time.perf_counter() + 2
        while time.perf_counter() < end:
            self.app.update()
            if editor.widget.focus_get() is editor.widget:
                return
            time.sleep(.002)
        self.fail('Editor did not receive keyboard focus')

    def test_click_places_caret_near_character_at_zoom_and_scroll(self):
        for zoom in (1, 2):
            with self.subTest(zoom=zoom):
                self.app.zoom = zoom
                self.app.refresh()
                self.app.update()
                self.app.canvas.xview_moveto(.05 if zoom == 2 else 0)
                self.app.canvas.yview_moveto(.08 if zoom == 2 else 0)
                self.app.update()
                glyph = fitz.Rect(self.section['chars'][8]['bbox'])
                canvas = self.app.canvas
                x = round(glyph.x0 * zoom + 20 - canvas.canvasx(0))
                y = round((glyph.y0 + glyph.y1) / 2 * zoom + 20 - canvas.canvasy(0))
                self.assertGreaterEqual(x, 0)
                self.assertGreaterEqual(y, 0)
                canvas.event_generate('<ButtonPress-1>', x=x, y=y)
                self.settle()
                editor = self.app.inline
                self.assertIsNotNone(editor)
                try:
                    row, column = map(int, editor.widget.index('insert').split('.'))
                    self.assertEqual(row, 1)
                    self.assertLessEqual(abs(column - 8), 1)
                    editor.widget.insert('insert', 'X')
                    self.assertEqual(editor.widget.get('1.0', 'end-1c').index('X'), column)
                finally:
                    editor.cancel()

    def test_typing_and_resizing_keep_wrapped_lines_visible(self):
        editor = self.open_editor()
        original_height = editor.widget.winfo_height()
        editor.widget.insert('end-1c', ' plus enough extra words to wrap this paragraph into several additional lines.')
        self.settle()
        self.assertGreater(editor.widget.winfo_height(), original_height)
        self.assertIsNotNone(editor.widget.bbox('end-2c'))
        height = editor.widget.winfo_height()
        canvas = self.app.canvas
        x = (editor.rect.x0 + 140) * self.app.zoom + 24 - canvas.canvasx(0)
        y = editor.rect.y0 * self.app.zoom + 36 - canvas.canvasy(0)
        editor.resize(SimpleNamespace(x=x, y=y))
        self.settle()
        self.assertAlmostEqual(editor.rect.width, 140)
        self.assertGreater(editor.widget.winfo_height(), height)
        self.assertIsNotNone(editor.widget.bbox('end-2c'))
        editor.widget.delete('1.0', 'end')
        editor.widget.insert('1.0', 'Short')
        self.settle()
        self.assertLess(editor.widget.winfo_height(), height)
        self.assertEqual(self.app.pdf.doc[0].get_text(), self.original)

    def test_select_all_and_local_undo_redo_leave_document_history_alone(self):
        editor = self.open_editor()
        self.focus_editor(editor)
        editor.widget.event_generate('<Control-a>')
        self.app.update()
        self.assertEqual(editor.widget.get('sel.first', 'sel.last'), self.section['text'])
        editor.widget.event_generate('<KeyPress>', keysym='x')
        self.settle()
        self.assertEqual(editor.widget.get('1.0', 'end-1c'), 'x')
        editor.widget.event_generate('<Control-z>')
        self.settle()
        self.assertEqual(editor.widget.get('1.0', 'end-1c'), self.section['text'])
        editor.widget.event_generate('<Control-y>')
        self.settle()
        self.assertEqual(editor.widget.get('1.0', 'end-1c'), 'x')
        self.assertEqual(self.app.history, [])
        self.assertEqual(self.app.pdf.doc[0].get_text(), self.original)
        editor.widget.event_generate('<Escape>')
        self.settle()
        self.assertIsNone(self.app.inline)
        self.assertEqual(self.app.pdf.doc[0].get_text(), self.original)

    def test_overflow_keeps_live_text_and_pdf_then_can_be_corrected(self):
        editor = self.open_editor()
        text = 'Too much text for the remaining page. ' * 160
        editor.widget.delete('1.0', 'end')
        editor.widget.insert('1.0', text)
        self.settle()
        self.assertIn('height', self.app.status.get())
        self.assertLessEqual(editor.rect.y1, editor.bounds.y1)
        with self.assertRaisesRegex(ValueError, 'height'):
            editor.commit()
        self.assertIs(self.app.inline, editor)
        self.assertEqual(editor.widget.get('1.0', 'end-1c'), text)
        self.assertEqual(self.app.pdf.doc[0].get_text(), self.original)
        self.assertEqual(self.app.history, [])
        editor.widget.delete('1.0', 'end')
        editor.widget.insert('1.0', 'Corrected')
        self.settle()
        editor.commit()
        self.assertIsNone(self.app.inline)
        self.assertIn('Corrected', self.app.pdf.doc[0].get_text())

    def test_apply_undo_redo_save_and_reopen_preserve_other_content(self):
        editor = self.open_editor()
        text = 'A revised paragraph with enough words to wrap naturally while retaining its original formatting.'
        editor.widget.delete('1.0', 'end')
        editor.widget.insert('1.0', text)
        self.settle()
        self.focus_editor(editor)
        editor.widget.event_generate('<Control-Return>')
        self.app.update()
        self.assertIsNone(self.app.inline)
        self.assertEqual(len(self.app.history), 1)
        self.assertIn(text, self.app.pdf.doc[0].get_text().replace('\n', ' '))
        self.app.undo()
        self.assertEqual(self.app.pdf.doc[0].get_text(), self.original)
        self.app.redo()
        with tempfile.TemporaryDirectory() as folder:
            output = str(Path(folder) / 'edited.pdf')
            with patch.object(self.app, 'output', return_value=output):
                self.app.save()
            with fitz.open(output) as pdf:
                self.assertIn(text, pdf[0].get_text().replace('\n', ' '))
                self.assertIn('Keep this separate', pdf[0].get_text())
                self.assertEqual(pdf[0].get_pixmap().pixel(500, 100), (25, 38, 51))
            self.app.load(output)
            revised = next(s for s in self.app.native_sections() if 'A revised' in s['text'])
            for key in ('font', 'size', 'color'):
                self.assertEqual(revised['style'][key], self.section['style'][key])
            self.app.begin_inline(revised)
            self.settle()
            self.assertIn('A revised', self.app.inline.widget.get('1.0', 'end-1c'))

    def test_open_and_apply_without_changes_does_not_create_undo_step(self):
        editor = self.open_editor()
        editor.commit()
        self.assertIsNone(self.app.inline)
        self.assertEqual(self.app.history, [])
        self.assertEqual(self.app.pdf.doc[0].get_text(), self.original)

    def test_visible_caret_matches_text_boundary_with_padding_and_after_blink(self):
        for zoom in (1, 2):
            with self.subTest(zoom=zoom):
                self.app.zoom = zoom
                self.app.refresh()
                self.app.update()
                editor = self.open_editor()
                try:
                    editor.widget.configure(padx=7, pady=4, borderwidth=3, highlightthickness=4)
                    self.focus_editor(editor)
                    for index in ('1.0', '1.1', '1.8', 'end-1c'):
                        editor.widget.mark_set('insert', index)
                        editor.widget.see('insert')
                        self.app.update()
                        editor.caret.refresh()
                        self.app.update_idletasks()
                        box = editor.widget.bbox('insert')
                        self.assertIsNotNone(box)
                        self.assertEqual(editor.caret.marker.winfo_x(), box[0])
                        self.assertEqual(editor.caret.marker.winfo_y(), editor.caret.geometry['y'])
                        for _ in range(2):
                            editor.widget.after_cancel(editor.caret.timer)
                            editor.caret.blink()
                        self.app.update_idletasks()
                        self.assertEqual(editor.caret.marker.winfo_x(), box[0])
                        self.assertEqual(editor.caret.marker.winfo_y(), editor.caret.geometry['y'])
                finally:
                    editor.cancel()

    def test_font_without_cmap_opens_edits_and_saves_with_original_font(self):
        from tests.test_text_tools_edges import embedded_pdf, no_cmap_font, FONT_NAME
        pdf = embedded_pdf('Café menu', no_cmap_font())
        try:
            self.app.pdf.restore(pdf.bytes())
        finally:
            pdf.close()
        self.app.refresh()
        self.app.update()
        self.section = self.app.native_sections()[0]
        original = self.app.pdf.doc[0].get_text()
        editor = self.open_editor()
        self.assertEqual(editor.widget.get('1.0', 'end-1c'), 'Café menu')
        self.assertEqual(self.app.pdf.doc[0].get_text(), original)
        self.assertEqual(self.app.history, [])
        editor.widget.delete('1.0', 'end')
        editor.widget.insert('1.0', 'Café Café')
        self.settle()
        editor.commit()
        self.assertIsNone(self.app.inline)
        self.assertEqual(len(self.app.history), 1)
        with tempfile.TemporaryDirectory() as folder:
            output = str(Path(folder) / 'edited.pdf')
            with patch.object(self.app, 'output', return_value=output):
                self.app.save()
            with fitz.open(output) as saved:
                self.assertEqual(saved[0].get_text().strip(), 'Café Café')
                spans = [s for b in saved[0].get_text('dict')['blocks']
                         for line in b.get('lines', []) for s in line['spans']]
                self.assertEqual({s['font'] for s in spans}, {FONT_NAME})
        self.app.undo()
        self.assertEqual(self.app.pdf.doc[0].get_text(), original)
        self.app.redo()
        self.assertEqual(self.app.pdf.doc[0].get_text().strip(), 'Café Café')

    def test_zero_width_spaces_remain_visible_when_opening_typing_and_applying(self):
        from tests.test_text_tools_edges import embedded_pdf, zero_space_font
        pdf = embedded_pdf('Hello embedded world', zero_space_font())
        try:
            self.app.pdf.restore(pdf.bytes())
        finally:
            pdf.close()
        self.app.refresh()
        self.app.update()
        self.section = self.app.native_sections()[0]
        editor = self.open_editor()
        self.assertEqual(editor.widget.get('1.0', 'end-1c'), 'Hello embedded world')
        self.assertGreater(editor.font.measure(' '), 0)
        self.assertGreater(editor.pdf_font.text_length(' '), 0)
        editor.widget.delete('1.0', 'end')
        editor.widget.insert('1.0', 'Hello world')
        self.settle()
        self.assertEqual(editor.widget.get('1.0', 'end-1c'), 'Hello world')
        editor.commit()
        self.app.pdf.restore(self.app.pdf.bytes())
        revised = self.app.native_sections()[0]
        self.assertEqual(revised['text'], 'Hello world')
        (space,) = [c for c in revised['chars'] if c['c'] == ' ']
        self.assertGreater(space['bbox'][2] - space['bbox'][0], 0)

    def test_positioned_subset_spaces_survive_typing_apply_save_and_repeat_edit(self):
        from tests.test_text_tools_edges import positioned_spaces_pdf
        pdf = positioned_spaces_pdf()
        try:
            self.app.pdf.restore(pdf.bytes())
        finally:
            pdf.close()
        self.app.refresh()
        self.app.update()
        self.section = self.app.native_sections()[0]
        original_style = dict(self.section['style'])
        with tempfile.TemporaryDirectory() as folder:
            for number, text in enumerate(('Hello other world', 'Hello new world')):
                editor = self.open_editor()
                self.assertAlmostEqual(editor.pdf_font.text_length(' ', fontsize=original_style['size']),
                                       3.64, places=2)
                self.assertGreater(editor.font.measure(' '), 0)
                before = self.app.pdf.doc[0].get_text()
                editor.widget.delete('1.0', 'end')
                editor.widget.insert('1.0', 'Hello 中文 world')
                self.settle()
                with self.assertRaisesRegex(ValueError, 'lacks these replacement characters'):
                    editor.commit()
                self.assertIs(self.app.inline, editor)
                self.assertEqual(editor.widget.get('1.0', 'end-1c'), 'Hello 中文 world')
                self.assertEqual(self.app.pdf.doc[0].get_text(), before)
                editor.widget.delete('1.0', 'end')
                editor.widget.insert('1.0', text)
                self.settle()
                editor.commit()
                self.assertIsNone(self.app.inline)
                output = str(Path(folder) / f'edited-{number}.pdf')
                with patch.object(self.app, 'output', return_value=output):
                    self.app.save()
                self.app.load(output)
                self.assertEqual(self.app.pdf.doc[0].get_text(), text + '\n')
                self.section = self.app.native_sections()[0]
                for key in ('font', 'size', 'color'):
                    self.assertEqual(self.section['style'][key], original_style[key])
                chars = self.section['chars']
                gaps = [chars[i + 1]['origin'][0] - c['origin'][0]
                        for i, c in enumerate(chars[:-1]) if c['c'] == ' ']
                self.assertEqual(len(gaps), 2)
                for gap in gaps:
                    self.assertAlmostEqual(gap, 3.64, places=2)

    def test_click_second_line_uses_pdf_glyphs_and_logical_text_row(self):
        self.app.pdf.doc[0].insert_text((70, 350), 'First line words\nSecond line words',
                                       fontsize=18, fontname='hebo')
        self.app.zoom = 1.5
        self.app.refresh()
        self.app.update()
        section = next(s for s in self.app.native_sections() if 'First line' in s['text'])
        self.assertEqual(section['text'], 'First line words\nSecond line words')
        glyph = fitz.Rect(section['chars'][len('First line words') + 2]['bbox'])
        canvas = self.app.canvas
        x = round(glyph.x0 * self.app.zoom + 20 - canvas.canvasx(0))
        y = round((glyph.y0 + glyph.y1) / 2 * self.app.zoom + 20 - canvas.canvasy(0))
        canvas.event_generate('<ButtonPress-1>', x=x, y=y)
        self.settle()
        self.assertEqual(self.app.inline.widget.index('insert'), '2.2')

    def test_cancel_removes_pending_layout_before_opening_another_editor(self):
        editor = self.open_editor()
        editor.widget.insert('end-1c', ' pending text')
        self.app.update()
        fit_timer = editor.pending_fit
        self.assertIsNotNone(fit_timer)
        editor.request_position()
        position_timer = editor.pending_position
        editor.cancel()
        timers = self.app.tk.splitlist(self.app.tk.call('after', 'info'))
        self.assertNotIn(fit_timer, timers)
        self.assertNotIn(position_timer, timers)
        replacement = self.open_editor()
        self.assertEqual(replacement.widget.get('1.0', 'end-1c'), self.section['text'])
        self.assertEqual(self.app.pdf.doc[0].get_text(), self.original)

    def test_drag_and_live_fitting_do_not_render_or_mutate_the_pdf(self):
        editor = self.open_editor()
        canvas = self.app.canvas
        x = editor.rect.x0 + 60 - canvas.canvasx(0)
        y = editor.rect.y0 + 18 - canvas.canvasy(0)
        photo = self.app.photo
        with patch.object(self.app.pdf, 'snapshot', side_effect=AssertionError('snapshot during drag')), \
                patch.object(fitz.Page, 'get_text', side_effect=AssertionError('extraction during drag')), \
                patch.object(fitz.Page, 'get_pixmap', side_effect=AssertionError('raster during drag')):
            editor.start_move(SimpleNamespace(x=x, y=y))
            editor.move(SimpleNamespace(x=x + 35, y=y + 45))
            self.settle()
            editor.resize(SimpleNamespace(x=editor.rect.x0 + 140 + 24 - canvas.canvasx(0),
                                          y=editor.rect.y0 + 36 - canvas.canvasy(0)))
            self.settle()
        self.assertIs(self.app.photo, photo)
        self.assertAlmostEqual(editor.rect.x0, self.section['rect'][0] + 35)
        self.assertAlmostEqual(editor.rect.width, 140)
        self.assertEqual(self.app.pdf.doc[0].get_text(), self.original)

    def test_typing_keeps_keyboard_focus_through_live_reflow(self):
        editor = self.open_editor()
        self.focus_editor(editor)
        self.assertIs(editor.widget.focus_get(), editor.widget)
        editor.widget.mark_set('insert', 'end-1c')
        editor.widget.insert('insert', ' with enough additional words to wrap into several visible lines.')
        text = editor.widget.get('1.0', 'end-1c')
        self.settle()
        self.assertIs(editor.widget.focus_get(), editor.widget)
        editor.widget.event_generate('<BackSpace>')
        self.settle()
        self.assertEqual(editor.widget.get('1.0', 'end-1c'), text[:-1])


if __name__ == '__main__':
    unittest.main()
