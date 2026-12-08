from unittest import mock
import os
import stat
import itertools
import tempfile
import shutil
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import fitz
from PIL import Image
from core import PDF, page_numbers, images_to_pdf, sanitize_status, layout_text


class PDFTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.pdf = PDF()
        self.pdf.doc.new_page().insert_text((72, 72), 'Secret 123456 and public text')

    def tearDown(self):
        self.pdf.close()
        self.tmp.cleanup()

    def test_page_ranges(self):
        self.assertEqual(page_numbers('3,1-2,3-2', 3), [2, 0, 1, 2, 1])
        for spec in ('', '0', '4', '-1'):
            with self.assertRaises(ValueError):
                page_numbers(spec, 3)

    def test_page_ranges_accept_spaces_dashes_and_reversed(self):
        for spec, pages in [('1,3-5', [0, 2, 3, 4]), ('5-2', [4, 3, 2, 1]), (' 2 , 4 ', [1, 3]),
                            ('1 - 3', [0, 1, 2]), ('1\u20133', [0, 1, 2]), ('1\u20143', [0, 1, 2])]:
            self.assertEqual(page_numbers(spec, 5), pages, spec)

    def test_mistyped_page_ranges_say_what_was_wrong(self):
        accepted = 'Enter pages between 1 and 5, e.g. 1,3-5.'
        for spec, problem in [('1-2-3', '"1-2-3" is not a page number or a range.'),
                              ('1-', '"1-" is not a page number or a range.'),
                              ('a', '"a" is not a page number or a range.'),
                              ('2..3', '"2..3" is not a page number or a range.'),
                              ('2,x', '"x" is not a page number or a range.'),
                              ('', 'No pages entered.'), ('  ', 'No pages entered.'),
                              ('9', 'Page 9 is not in this document.'),
                              ('3-9', 'Page 9 is not in this document.'),
                              ('1-99999999999', 'Page 99999999999 is not in this document.')]:
            with self.assertRaises(ValueError, msg=spec) as caught:
                page_numbers(spec, 5)
            self.assertEqual(str(caught.exception), f'{problem} {accepted}')
        with self.assertRaises(ValueError) as caught:
            page_numbers('x' * 500, 5)
        self.assertLess(len(str(caught.exception)), 100)

    def test_merge_select_split(self):
        source = self.root / 'source.pdf'
        self.pdf.save(source)
        self.pdf.merge([source])
        self.pdf.select('2,1,1')
        self.assertEqual(len(self.pdf.doc), 3)
        self.pdf.split(self.root)
        self.assertEqual(len(list(self.root.glob('page-*.pdf'))), 3)

    def test_split_keeps_form_fields_of_merged_pages(self):
        form = PDF()
        form.doc.new_page().insert_text((72, 60), 'Application')
        form.add_field(0, fitz.Rect(72, 80, 300, 100), 'name')
        form.add_field(0, fitz.Rect(72, 120, 92, 140), 'agree', 'checkbox')
        form.add_field(0, fitz.Rect(72, 160, 300, 180), 'colour', 'dropdown', ['Red', 'Blue'])
        form.fill_field(0, 'name', 'Typed answer')
        form.fill_field(0, 'agree', 'yes')
        form.fill_field(0, 'colour', 'Blue')
        form.note(0, (320, 80), 'Sticky')
        form.save(self.root / 'form.pdf')
        form.close()
        cover = self.root / 'cover.pdf'
        self.pdf.save(cover)
        expected = [('name', 'Typed answer'), ('agree', 'Yes'), ('colour', 'Blue')]

        def split_pages(pdf, name):
            folder = self.root / name
            folder.mkdir()
            pdf.split(folder)
            pages = []
            for path in sorted(folder.glob('page-*.pdf')):
                with fitz.open(path) as doc:
                    page = doc[0]
                    pages.append(([(w.field_name, w.field_value) for w in page.widgets()],
                                  page.get_text(),
                                  [a.info['content'] for a in page.annots()]))
            return pages

        def check(pages, form_index):
            self.assertEqual(len(pages), 2)
            for index, (fields, text, notes) in enumerate(pages):
                if index == form_index:
                    self.assertEqual(fields, expected)
                    self.assertIn('Application', text)
                    self.assertIn('Typed answer', text)
                    self.assertEqual(notes, ['Sticky'])
                else:
                    self.assertEqual(fields, [])
                    self.assertIn('public text', text)

        merged = PDF(cover)
        merged.merge([self.root / 'form.pdf'])
        merged.save(self.root / 'merged.pdf')
        check(split_pages(merged, 'after-merge'), 1)
        # Split must leave the open document as it was: still a form, same answers.
        self.assertTrue(merged.doc.is_form_pdf)
        self.assertEqual([(name, value) for _i, name, value, _t, _c in merged.fields()], expected)
        check(split_pages(merged, 'second-split'), 1)
        merged.save(self.root / 'after-split.pdf')
        merged.close()
        with fitz.open(self.root / 'after-split.pdf') as saved:
            self.assertTrue(saved.is_form_pdf)

        reopened = PDF(self.root / 'merged.pdf')
        check(split_pages(reopened, 'reopened'), 1)
        reopened.close()

        form_first = PDF(self.root / 'form.pdf')
        form_first.merge([cover])
        check(split_pages(form_first, 'form-first'), 0)
        form_first.close()

        alone = PDF(self.root / 'form.pdf')
        pages = split_pages(alone, 'alone')
        alone.close()
        self.assertEqual([fields for fields, _text, _notes in pages], [expected])

    def test_redaction_removes_saved_text(self):
        rect = self.pdf.doc[0].search_for('123456')[0]
        self.pdf.redact(0, rect)
        output = self.root / 'redacted.pdf'
        self.pdf.save(output)
        with fitz.open(output) as reopened:
            self.assertNotIn('123456', reopened[0].get_text())
            self.assertIn('public', reopened[0].get_text())
            for xref in range(1, reopened.xref_length()):
                stream = reopened.xref_stream(xref)
                if stream:
                    self.assertNotIn(b'123456', stream)

    def test_password(self):
        output = self.root / 'encrypted.pdf'
        self.pdf.save(output, 'test-password')
        with self.assertRaises(ValueError):
            PDF(output, 'wrong')
        unlocked = PDF(output, 'test-password')
        self.assertIn('public text', unlocked.doc[0].get_text())
        unlocked.close()

    def test_forms_persist(self):
        self.pdf.add_field(0, fitz.Rect(50, 100, 250, 130), 'Name')
        self.pdf.add_field(0, fitz.Rect(50, 150, 70, 170), 'Consent', 'checkbox')
        self.pdf.fill_field(0, 'Name', 'Rishabh')
        self.pdf.fill_field(0, 'Consent', 'yes')
        output = self.root / 'form.pdf'
        self.pdf.save(output)
        other = PDF(output)
        fields = {name: value for _, name, value, *_ in other.fields()}
        self.assertEqual(fields['Name'], 'Rishabh')
        self.assertNotEqual(fields['Consent'], 'Off')
        other.close()

    def test_text_overflow_is_atomic(self):
        before = self.pdf.doc[0].get_text()
        with self.assertRaises(ValueError):
            self.pdf.insert_text(0, fitz.Rect(1, 1, 2, 2), 'too long', 20)
        self.assertEqual(self.pdf.doc[0].get_text(), before)

    def test_text_replace(self):
        self.pdf.replace_text(0, '123456', 'OK', 8)
        self.assertNotIn('123456', self.pdf.doc[0].get_text())
        self.assertIn('OK', self.pdf.doc[0].get_text())

    def test_exports_and_annotations(self):
        self.pdf.highlight(0, 'public')
        self.pdf.watermark('DRAFT')
        self.pdf.number_pages()
        self.pdf.export_docx_text(self.root / 'export.docx')
        self.pdf.export_text(self.root / 'export.txt')
        self.pdf.export_images(self.root)
        self.assertIn('public', (self.root / 'export.txt').read_text())
        self.assertTrue((self.root / 'export.docx').exists())
        self.assertTrue((self.root / 'page-0001.png').exists())
        self.assertIsNotNone(self.pdf.doc[0].first_annot)

    def test_page_numbers_stay_bottom_centre_on_rotated_pages(self):
        # Issue #35: the number was drawn sideways in the body of a rotated page.
        from PIL import ImageChops

        def ink(page):  # (offset from the page centre, distance to the bottom, width, height)
            pix = page.get_pixmap(dpi=72, alpha=False)
            image = Image.frombytes('RGB', (pix.width, pix.height), pix.samples)
            box = ImageChops.difference(image, Image.new('RGB', image.size, (255, 255, 255))).getbbox()
            self.assertIsNotNone(box, f'no page number on a page rotated {page.rotation}')
            return ((box[0] + box[2]) / 2 - pix.width / 2, pix.height - box[3],
                    box[2] - box[0], box[3] - box[1])

        pdf = PDF()
        try:
            for rotation in (0, 90, 180, 270):
                pdf.doc.new_page().set_rotation(rotation)
            pdf.number_pages()
            pdf.restore(pdf.bytes())
            # "1 / 4" .. "4 / 4" differ in their first digit, so compare each page with
            # the same label on an unrotated page.
            for index, rotation in enumerate((0, 90, 180, 270)):
                plain = PDF()
                try:
                    for _ in range(4):
                        plain.doc.new_page()
                    plain.number_pages()
                    want = ink(plain.doc[index])
                finally:
                    plain.close()
                got = ink(pdf.doc[index])
                self.assertAlmostEqual(got[0], want[0], delta=2, msg=f'{rotation}: not centred')
                self.assertAlmostEqual(got[1], 19, delta=2, msg=f'{rotation}: bottom')
                self.assertAlmostEqual(got[2], want[2], delta=1, msg=f'{rotation}: width')
                self.assertAlmostEqual(got[3], want[3], delta=1, msg=f'{rotation}: height')
        finally:
            pdf.close()

    def test_image_pdf_and_comparison(self):
        image = self.root / 'image.png'
        Image.new('RGB', (200, 100), 'red').save(image)
        images_to_pdf([image], self.root / 'image.pdf')
        self.pdf.compare(self.root / 'image.pdf', self.root / 'compare.html')
        self.assertIn('public', (self.root / 'compare.html').read_text())
        with fitz.open(self.root / 'image.pdf') as doc:
            self.assertEqual(len(doc[0].get_images()), 1)

    def test_sanitize(self):
        self.pdf.doc.set_metadata({'author': 'Private'})
        self.pdf.doc.embfile_add('secret.txt', b'secret')
        self.assertEqual(self.pdf.sanitize(), {'document': 1, 'pages': 0})
        self.assertFalse(self.pdf.doc.metadata['author'])
        self.assertEqual(self.pdf.doc.embfile_count(), 0)

    def test_sanitize_removes_files_attached_to_pages(self):
        payload = b'PAGE-ATTACHMENT payroll'
        second = self.pdf.doc.new_page()
        first = self.pdf.doc[0]
        first.add_file_annot(fitz.Point(100, 100), payload, 'payroll.csv')
        first.add_file_annot(fitz.Point(140, 100), payload, 'payroll.csv')  # same file twice
        second.add_file_annot(fitz.Point(100, 100), payload, 'payroll.csv')
        first.add_text_annot(fitz.Point(200, 200), 'Keep this note')
        first.add_highlight_annot(first.search_for('public')[0])
        self.pdf.doc.set_metadata({'author': 'Private'})
        self.pdf.doc.embfile_add('budget.xlsx', b'DOCUMENT-LEVEL-ATTACHMENT')

        self.assertEqual(self.pdf.sanitize(), {'document': 1, 'pages': 3})
        output = self.root / 'clean.pdf'
        self.pdf.save(output)
        with fitz.open(output) as clean:
            kinds = sorted(annot.type[1] for page in clean for annot in page.annots())
            self.assertEqual(kinds, ['Highlight', 'Text'])
            self.assertEqual(clean.embfile_count(), 0)
            self.assertFalse(clean.metadata['author'])
            streams = [clean.xref_stream(x) for x in range(1, clean.xref_length()) if clean.xref_is_stream(x)]
            self.assertFalse(any(payload in stream for stream in streams))
            self.assertFalse(any(b'DOCUMENT-LEVEL-ATTACHMENT' in stream for stream in streams))

    def test_sanitize_status_names_only_what_was_removed(self):
        self.assertEqual(sanitize_status({'document': 0, 'pages': 0}),
                         'Document metadata removed. No attached files found.')
        self.assertEqual(sanitize_status({'document': 1, 'pages': 0}),
                         'Document metadata and 1 attached file(s) removed.')
        self.assertEqual(sanitize_status({'document': 1, 'pages': 2}),
                         'Document metadata and 3 attached file(s) removed (2 pinned to pages).')

    @unittest.skipUnless(shutil.which('tesseract'), 'Tesseract not on PATH')
    def test_ocr_searchable_output(self):
        self.pdf.doc[0].insert_text((72, 150), 'SEARCHABLE DOCUMENT', fontsize=28)
        self.pdf.ocr([0])
        self.assertIn('SEARCHABLE', self.pdf.doc[0].get_text())
        output = self.root / 'ocr.pdf'
        self.pdf.save(output)
        with fitz.open(output) as reopened:
            self.assertTrue(reopened[0].search_for('SEARCHABLE'))

    def test_rotated_selection_coordinates(self):
        page = self.pdf.doc[0]
        target = page.search_for('123456')[0]
        page.set_rotation(90)
        displayed = target * page.rotation_matrix
        actual = displayed * page.derotation_matrix
        self.pdf.redact(0, actual)
        self.assertNotIn('123456', self.pdf.doc[0].get_text())


class CompareTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def document(self, name, pages):
        doc = fitz.open()
        for lines in pages:
            doc.new_page().insert_textbox((50, 50, 545, 790), '\n'.join(lines), fontsize=10)
        doc.save(self.root / name)
        doc.close()
        return str(self.root / name)

    def changed(self, report):
        # What difflib marks as added, removed or changed, e.g. 'add">new text'.
        html = Path(report).read_text(encoding='utf-8').replace('&nbsp;', ' ')
        return sorted(part.split('</span>')[0] for part in html.split('<span class="diff_')[1:])

    def test_layout_text_reads_columns_tables_and_gaps_as_sorted_text_does(self):
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((50, 60), 'Heading across the page', fontsize=14)
        page.insert_textbox((50, 80, 290, 300), '\n'.join(f'left line {i} of the column' for i in range(6)), fontsize=10)
        page.insert_textbox((310, 83, 545, 300), '\n'.join(f'right line {i}' for i in range(8)), fontsize=9)
        for y, row in ((400, ('Name', 'Qty', 'Price')), (421.5, ('Widget', '3', '9.50'))):
            for x, cell in zip((50, 200, 350), row):
                page.insert_text((x, y + x / 200), cell, fontsize=11)
        page.insert_text((300, 600), 'sideways note', rotate=90)
        doc.new_page()  # no text
        doc.new_page().insert_text((72, 700), 'last page')
        for page in doc:
            self.assertEqual(layout_text(page), page.get_text(sort=True))
        rows = [line.split() for line in layout_text(doc[0]).splitlines()]
        self.assertIn(['Widget', '3', '9.50'], rows)  # a table row stays one line
        self.assertIn('left line 0 of the column right line 0'.split(), rows)
        doc.close()

    def test_compare_reports_the_edited_lines_and_only_those(self):
        pages = [[f'page {p} line {n} stays the same' for n in range(30)] for p in range(3)]
        original = self.document('original.pdf', pages)
        pages[0][3] = 'page 0 line 3 was REWRITTEN'
        pages[1].insert(10, 'an ADDED line')
        del pages[2][20]
        edited = self.document('edited.pdf', pages)
        pdf = PDF(original)
        try:
            pdf.compare(edited, self.root / 'diff.html')
            pdf.compare(original, self.root / 'same.html')
        finally:
            pdf.close()
        marked = ' | '.join(self.changed(self.root / 'diff.html'))
        for text in ('stays the same', 'was REWRITTEN', 'an ADDED line', 'page 2 line 20 stays the same'):
            self.assertIn(text, marked)
        self.assertEqual(len(self.changed(self.root / 'diff.html')), 4, marked)
        self.assertEqual(self.changed(self.root / 'same.html'), [])

    def test_compare_costs_less_than_one_sorted_read_of_each_document(self):
        # Compare text read both documents with get_text(sort=True), 16 times the
        # cost of reading the text. Measured against that read in the same
        # process, so the check does not depend on the machine.
        path = self.document('long.pdf', [[f'line {n} ' + 'word ' * 12 for n in range(46)]] * 8)
        pdf = PDF(path)
        try:
            start = time.process_time()
            for page in pdf.doc:
                page.get_text(sort=True)
            sorted_read = time.process_time() - start
            start = time.process_time()
            pdf.compare(path, self.root / 'diff.html')
            compare = time.process_time() - start
        finally:
            pdf.close()
        self.assertLess(compare, sorted_read, f'compare {compare:.2f} s, one sorted read {sorted_read:.2f} s')

    def test_app_compare_runs_on_a_worker_copy_and_opens_the_report_when_done(self):
        from app import App
        pages = [['first line', 'second line']]
        current = PDF(self.document('current.pdf', pages))
        other = self.document('other.pdf', [['first line', 'CHANGED line']])
        output = self.root / 'diff.html'
        started, status = [], []
        app = SimpleNamespace(pdf=current, status=SimpleNamespace(set=status.append),
                              background=lambda work, done, message: started.append((work, done, message)))
        try:
            with patch('app.webbrowser.open') as browser:
                App.compare_in_background(app, other, str(output))
                (work, done, message), = started
                self.assertEqual(message, 'Comparing text…')
                self.assertFalse(output.exists())  # nothing compared on the calling (window) thread
                current.doc[0].insert_text((72, 300), 'typed after the compare started')
                done(work())
                browser.assert_called_once_with(output.resolve().as_uri())
        finally:
            current.close()
        self.assertEqual(self.changed(output), ['add">CHANGED line', 'sub">second line'])
        self.assertNotIn('typed&nbsp;after', output.read_text(encoding='utf-8'))
        self.assertIn('Text comparison opened', status[-1])


class ProtectedFileToolTests(unittest.TestCase):
    # Compare text, Merge and Batch compress given a password-protected file.
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.paths = [self.make('appendix.pdf', 'Appendix'),
                      self.make('contract.pdf', 'Signed contract', user_pw='hunter2', owner_pw='boss',
                                encryption=fitz.PDF_ENCRYPT_AES_256, permissions=fitz.PDF_PERM_PRINT),
                      self.make('report.pdf', 'Quarterly report')]
        self.contract = self.paths[1]
        self.out = self.root / 'out'
        self.out.mkdir()
        self.targets = [self.out / (Path(p).stem + '-compressed.pdf') for p in self.paths]
        self.pdf = PDF(self.paths[2])
        self.status = []

    def tearDown(self):
        self.pdf.close()
        self.tmp.cleanup()

    def make(self, name, text, **encryption):
        doc = fitz.open()
        doc.new_page().insert_text((72, 72), text)
        doc.save(self.root / name, **encryption)
        doc.close()
        return str(self.root / name)

    def app(self, typed, **parts):
        # The window's methods on a stand-in, with `typed` as what the user
        # enters in the password dialog (None: Cancel).
        from app import App
        app = SimpleNamespace(pdf=self.pdf, require=lambda: None, status=SimpleNamespace(set=self.status.append), **parts)
        app.ask_password = lambda path: App.ask_password(app, path)
        return App, app, patch('app.sd.askstring', return_value=typed)

    def test_merge_with_the_password_adds_the_pages_and_without_it_adds_none(self):
        for passwords in (None, {self.contract: 'wrong'}):
            with self.assertRaises(ValueError):
                self.pdf.merge(self.paths[:2], passwords)
            self.assertEqual(len(self.pdf.doc), 1)  # appendix.pdf was not added either
        self.pdf.merge(self.paths[:2], {self.contract: 'hunter2'})
        self.assertEqual([page.get_text().strip() for page in self.pdf.doc],
                         ['Quarterly report', 'Appendix', 'Signed contract'])

    def test_compare_with_the_password_writes_the_report_and_without_it_writes_nothing(self):
        report = self.root / 'diff.html'
        for password in ('', 'wrong'):
            with self.assertRaises(ValueError):
                self.pdf.compare(self.contract, report, password)
            self.assertFalse(report.exists())
        self.pdf.compare(self.contract, report, 'hunter2')
        self.assertIn('Signed', report.read_text(encoding='utf-8'))

    def test_batch_compress_keeps_the_password_and_restrictions_of_a_protected_file(self):
        written, skipped = PDF.compress_files(self.paths, self.targets, {self.contract: 'hunter2'})
        self.assertEqual((written, skipped), (self.targets, []))
        for target in (self.targets[0], self.targets[2]):
            with fitz.open(target) as copy:
                self.assertFalse(copy.needs_pass)
        with fitz.open(self.targets[1]) as copy:
            self.assertTrue(copy.needs_pass)
            self.assertFalse(copy.authenticate(''))
            self.assertEqual(copy.authenticate('boss'), 4)  # the permissions password still works
            self.assertEqual(copy.authenticate('hunter2'), 2)  # opens, without owner rights
            self.assertEqual(copy[0].get_text().strip(), 'Signed contract')
            everything = PDF.permission_mask(key for key, _label, _flags in PDF.PERMISSIONS)
            self.assertEqual(copy.permissions & everything, fitz.PDF_PERM_PRINT)

    def test_batch_compress_copy_opens_with_exactly_what_opened_the_source(self):
        everything = PDF.permission_mask(key for key, _label, _flags in PDF.PERMISSIONS)

        def opening(path):
            # What each password does to the file: (rights it gives, text it shows).
            result = {}
            for password in ('', 'hunter2', 'boss', 'wrong'):
                with fitz.open(path) as doc:
                    asked = doc.needs_pass
                    rights = doc.authenticate(password)
                    shown = doc[0].get_text().strip() if rights or not asked else None
                    result[password] = (asked, rights, shown, doc.permissions & everything, (doc.metadata or {}).get('encryption'))
            return result

        sources = {'open password only': dict(user_pw='hunter2'),
                   'permissions password only': dict(owner_pw='boss'),
                   'both': dict(user_pw='hunter2', owner_pw='boss')}
        methods = {'aes256': fitz.PDF_ENCRYPT_AES_256, 'aes128': fitz.PDF_ENCRYPT_AES_128, 'rc4': fitz.PDF_ENCRYPT_RC4_128}
        for (kind, passwords), (method, encryption) in itertools.product(sources.items(), methods.items()):
            source = self.make(f'{method} {kind}.pdf', 'Signed contract', encryption=encryption,
                               permissions=fitz.PDF_PERM_PRINT, **passwords)
            before = opening(source)
            self.assertEqual(before['hunter2' if 'user_pw' in passwords else ''][2], 'Signed contract')
            # Every password the prompt accepts; a file that opens without one is not asked about.
            for typed in [p for p in ('hunter2', 'boss') if before[p][1]] if before[''][0] else ['']:
                with self.subTest(source=kind, method=method, typed=typed):
                    target = self.out / f'{method} {kind} {typed}.pdf'
                    self.assertEqual(PDF.compress_files([source], [target], {source: typed}), ([target], []))
                    self.assertEqual(opening(target), before)

    def test_batch_compress_skips_a_file_it_cannot_open_and_compresses_the_rest(self):
        written, skipped = PDF.compress_files(self.paths, self.targets, {self.contract: 'wrong'})
        self.assertEqual((written, skipped), ([self.targets[0], self.targets[2]], [self.contract]))
        # Nothing is left behind for contract.pdf, so a rerun on it alone is not refused.
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), ['appendix-compressed.pdf', 'report-compressed.pdf'])

    def test_only_a_protected_file_is_asked_about_and_the_prompt_and_refusal_name_it(self):
        App, app, dialog = self.app('hunter2')
        with dialog as ask:
            self.assertEqual(App.ask_password(app, self.paths[0]), '')
            ask.assert_not_called()
            self.assertEqual(App.ask_password(app, self.contract), 'hunter2')
            self.assertEqual(ask.call_args.args[1], 'Password for contract.pdf:')
        for typed in ('wrong', ''):
            App, app, dialog = self.app(typed)
            with dialog, self.assertRaisesRegex(ValueError, 'contract.pdf'):
                App.ask_password(app, self.contract)
        App, app, dialog = self.app(None)
        with dialog:
            self.assertIsNone(App.ask_password(app, self.contract))  # Cancel

    def test_cancel_on_the_password_dialog_stops_merge_and_compare_without_an_error(self):
        # Like Cancel on Open's password dialog: no error box, nothing changed.
        from app import App
        for action in ('merge', 'compare'):
            calls = []
            _, app, dialog = self.app(None, busy=False, inline=None,
                                      change=lambda *args: calls.append(args),
                                      output=lambda ext: calls.append(ext),
                                      compare_in_background=lambda *args: calls.append(args))
            with dialog as ask, patch('app.mb.showerror') as error, \
                    patch('app.fd.askopenfilenames', return_value=tuple(self.paths)), \
                    patch('app.fd.askopenfilename', return_value=self.contract):
                App.guard(app, lambda: getattr(App, action)(app))
                ask.assert_called_once()  # report.pdf after contract.pdf is not asked about either
            error.assert_not_called()
            self.assertEqual((calls, self.status), ([], []), action)
        self.assertEqual(len(self.pdf.doc), 1)

    def test_app_merge_asks_first_and_a_refusal_leaves_no_undo_step(self):
        changes = []
        for typed, steps in ((None, 0), ('wrong', 0), ('hunter2', 1)):
            App, app, dialog = self.app(typed, change=lambda operation: (changes.append(1), operation()))
            with dialog, patch('app.fd.askopenfilenames', return_value=tuple(self.paths[:2])):
                try:
                    App.merge(app)
                except ValueError as refusal:
                    self.assertEqual(typed, 'wrong')
                    self.assertIn('contract.pdf', str(refusal))
            self.assertEqual(len(changes), steps, typed)
        self.assertEqual(len(self.pdf.doc), 3)

    def test_app_compare_asks_before_the_report_is_named_and_passes_the_password_on(self):
        started, named = [], []
        for typed in (None, 'wrong', 'hunter2'):
            App, app, dialog = self.app(typed, output=lambda ext: named.append(ext) or str(self.root / 'diff.html'),
                                        compare_in_background=lambda *args: started.append(args))
            with dialog, patch('app.fd.askopenfilename', return_value=self.contract):
                try:
                    App.compare(app)
                except ValueError as refusal:
                    self.assertEqual(typed, 'wrong')
                    self.assertIn('contract.pdf', str(refusal))
                if typed != 'hunter2':
                    self.assertEqual((named, started), ([], []))
        self.assertEqual(started, [(self.contract, str(self.root / 'diff.html'), 'hunter2')])

    def test_app_batch_asks_before_the_worker_starts_and_names_the_file_it_skipped(self):
        for typed, count, note in ((None, 2, ' Skipped: contract.pdf.'), ('hunter2', 3, '')):
            started = []
            App, app, dialog = self.app(typed, background=lambda work, done, message: started.append((work, done)))
            folder = self.root / f'batch-{count}'
            folder.mkdir()
            with dialog as ask, patch('app.fd.askopenfilenames', return_value=tuple(self.paths)), \
                    patch('app.fd.askdirectory', return_value=str(folder)):
                App.batch(app)
                (work, done), = started
                ask.assert_called_once()  # before the worker; unprotected files are not asked about
                done(work())
                ask.assert_called_once()
            self.assertEqual(len(list(folder.iterdir())), count)
            self.assertEqual(self.status[-1], f'Compressed {count} PDFs. Already optimized files may not shrink.{note}')
        with fitz.open(folder / 'contract-compressed.pdf') as copy:
            self.assertTrue(copy.needs_pass)

    def test_app_batch_skips_a_broken_pdf_and_still_compresses_the_rest(self):
        broken = self.root / 'broken.pdf'
        broken.write_bytes(b'this is not a PDF')
        started = []
        App, app, dialog = self.app('hunter2', background=lambda work, done, message: started.append((work, done)))
        with dialog as ask, patch('app.fd.askopenfilenames', return_value=(self.paths[2], str(broken), self.contract)), \
                patch('app.fd.askdirectory', return_value=str(self.out)):
            App.batch(app)
            (work, done), = started
            done(work())
            ask.assert_called_once()  # contract.pdf, after the broken file
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), ['contract-compressed.pdf', 'report-compressed.pdf'])
        self.assertEqual(self.status[-1], 'Compressed 2 PDFs. Already optimized files may not shrink. Skipped: broken.pdf.')


if __name__ == '__main__':
    unittest.main()



class SavedFileModeTests(unittest.TestCase):
    """Writes to a user-chosen path keep the old file's mode, or use the umask (#107)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.pdf = PDF()
        self.pdf.doc.new_page().insert_text((72, 72), 'Shared report text')

    def tearDown(self):
        self.pdf.close()
        self.tmp.cleanup()

    def writers(self):
        return {'save': self.pdf.save,
                'password export': lambda path: self.pdf.save(path, 'secret'),
                'optimize': self.pdf.optimize}

    def test_writes_round_trip_and_leave_no_temp_files(self):
        for name, write in self.writers().items():
            with self.subTest(name):
                path = self.root / f'{name}.pdf'
                write(path)
                write(path)  # overwrite an existing file too
                with fitz.open(path) as check:
                    if check.needs_pass:
                        check.authenticate('secret')
                    self.assertIn('Shared report text', check[0].get_text())
        self.assertEqual(sorted(p.name for p in self.root.iterdir()),
                         ['optimize.pdf', 'password export.pdf', 'save.pdf'])

    def mode(self, path):
        return stat.S_IMODE(os.stat(path).st_mode)

    def with_umask(self, value):
        old = os.umask(value)
        self.addCleanup(os.umask, old)

    @unittest.skipIf(os.name == 'nt', 'POSIX file modes')
    def test_overwrite_keeps_existing_mode(self):
        self.with_umask(0o022)
        for name, write in self.writers().items():
            for mode in (0o644, 0o664, 0o600):
                with self.subTest(name, mode=oct(mode)):
                    path = self.root / f'{name}-{mode:o}.pdf'
                    self.pdf.save(path)
                    os.chmod(path, mode)
                    write(path)
                    self.assertEqual(self.mode(path), mode)

    @unittest.skipIf(os.name == 'nt', 'POSIX file modes')
    def test_new_file_uses_umask_default(self):
        for umask, expected in ((0o022, 0o644), (0o077, 0o600)):
            self.with_umask(umask)
            for name, write in self.writers().items():
                with self.subTest(name, umask=oct(umask)):
                    path = self.root / f'{name}-new-{umask:o}.pdf'
                    write(path)
                    self.assertEqual(self.mode(path), expected)
            folder = self.root / f'split-{umask:o}'
            folder.mkdir()
            self.pdf.split(folder)
            self.assertEqual({self.mode(p) for p in folder.iterdir()}, {expected})

    @unittest.skipIf(os.name == 'nt', 'POSIX file modes')
    def test_save_still_works_when_mode_cannot_be_copied(self):
        self.with_umask(0o022)
        path = self.root / 'theirs.pdf'
        self.pdf.save(path)
        os.chmod(path, 0o664)
        with mock.patch('core.os.fchmod', side_effect=PermissionError):
            self.pdf.save(path)
        self.assertEqual(self.mode(path), 0o644)
        with fitz.open(path) as check:
            self.assertIn('Shared report text', check[0].get_text())

    @unittest.skipIf(os.name == 'nt', 'POSIX file modes')
    def test_save_over_the_open_source_file(self):
        path = self.root / 'source.pdf'
        self.pdf.save(path)
        os.chmod(path, 0o644)
        reopened = PDF(path)
        try:
            reopened.doc.new_page()
            reopened.save(path)
        finally:
            reopened.close()
        self.assertEqual(self.mode(path), 0o644)
        with fitz.open(path) as check:
            self.assertEqual(len(check), 2)


class DeletePageBookmarkTests(unittest.TestCase):
    """Delete page and Extract / reorder keep only bookmarks that still open something."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        doc = fitz.open()
        for number in range(1, 5):
            doc.new_page().insert_text((72, 72), f'Chapter {number}', fontsize=20)
        doc.set_toc([
            [1, 'Contents', -1],
            [1, 'Intro', 1, {'kind': fitz.LINK_GOTO, 'page': 0, 'to': fitz.Point(72, 500), 'zoom': 2.0}],
            [2, 'Intro detail', 2],
            [1, 'Method', 2],
            [2, 'Method detail', 2],
            [2, 'Method results', 3],
            [1, 'Results', 3, {'kind': fitz.LINK_GOTO, 'page': 2, 'to': fitz.Point(72, 400), 'zoom': 3.0,
                               'color': (1, 0, 0), 'bold': True}],
            [1, 'Site', -1, {'kind': fitz.LINK_URI, 'uri': 'https://example.com'}],
            [1, 'End', 4],
        ])
        self.path = self.root / 'four.pdf'
        doc.save(self.path)
        doc.close()
        self.pdf = PDF(str(self.path))

    def tearDown(self):
        self.pdf.close()
        self.tmp.cleanup()

    @staticmethod
    def outline(doc):
        """(level, title, page, what it opens and how it looks) per bookmark."""
        keep = ('kind', 'to', 'zoom', 'uri', 'color', 'bold')
        return [(level, title, page, {k: v for k, v in info.items() if k in keep})
                for level, title, page, info in doc.get_toc(simple=False)]

    def reopened(self):
        out = self.root / 'out.pdf'
        self.pdf.save(out)
        with fitz.open(out) as doc:
            return self.outline(doc), self.links_are_consistent(doc)

    @staticmethod
    def links_are_consistent(doc):
        """Every /First, /Last, /Prev, /Next, /Parent and /Count agrees with the others."""
        def ref(xref, key):
            kind, value = doc.xref_get_key(xref, key)
            return int(value.split()[0]) if kind == 'xref' else 0

        def walk(parent):
            children, child = [], ref(parent, 'First')
            while child:
                children.append(child)
                child = ref(child, 'Next')
            if not children:
                return (ref(parent, 'Last') == 0, 0)
            ok = (ref(parent, 'Last') == children[-1] and ref(children[0], 'Prev') == 0
                  and all(ref(c, 'Parent') == parent for c in children)
                  and all(ref(b, 'Prev') == a for a, b in zip(children, children[1:])))
            shown = 0
            for c in children:
                c_ok, below = walk(c)
                kind, value = doc.xref_get_key(c, 'Count')
                count = int(value) if kind == 'int' else 0
                ok = ok and c_ok and abs(count) == below
                shown += 1 + (below if count > 0 else 0)
            return ok, shown

        root = ref(doc.pdf_catalog(), 'Outlines')
        if not root:
            return True
        ok, shown = walk(root)
        return ok and doc.xref_get_key(root, 'Count')[1] == str(shown)

    def titles(self, outline):
        return [(level, title, page) for level, title, page, _ in outline]

    def test_issue_file_loses_the_deleted_pages_bookmark(self):
        doc = fitz.open()
        for number in range(3):
            doc.new_page()
        doc.set_toc([[1, 'Intro', 1], [1, 'Method', 2], [1, 'Results', 3]])
        doc.save(self.root / 'three.pdf')
        doc.close()
        self.pdf.close()
        self.pdf = PDF(str(self.root / 'three.pdf'))
        self.pdf.delete_page(1)
        self.assertEqual(self.pdf.doc.get_toc(), [[1, 'Intro', 1], [1, 'Results', 2]])
        outline, consistent = self.reopened()
        self.assertEqual(self.titles(outline), [(1, 'Intro', 1), (1, 'Results', 2)])
        self.assertTrue(consistent)

    def test_delete_keeps_other_bookmarks_and_their_children(self):
        before = self.outline(self.pdf.doc)
        self.pdf.delete_page(1)
        outline, consistent = self.reopened()
        self.assertTrue(consistent)
        # Method goes; its child on a kept page takes its place, a child on the
        # deleted page goes with it, a child of Intro on the deleted page goes.
        self.assertEqual(self.titles(outline), [
            (1, 'Contents', -1), (1, 'Intro', 1), (1, 'Method results', 2),
            (1, 'Results', 2), (1, 'Site', -1), (1, 'End', 3)])
        by_title = {entry[1]: entry[3] for entry in before}
        for level, title, page, info in outline:
            self.assertEqual(info, by_title[title], title)  # position, zoom, colour, bold, web link

    def test_delete_several_pages_in_a_row(self):
        for index in (1, 0, 1):
            self.pdf.delete_page(index)
        self.assertEqual(len(self.pdf.doc), 1)
        outline, consistent = self.reopened()
        self.assertTrue(consistent)
        self.assertEqual(self.titles(outline), [
            (1, 'Contents', -1), (1, 'Method results', 1), (1, 'Results', 1), (1, 'Site', -1)])

    def test_deleting_the_only_bookmarked_page_empties_the_outline(self):
        doc = fitz.open()
        doc.new_page()
        doc.new_page()
        doc.set_toc([[1, 'Only', 2]])
        doc.save(self.root / 'two.pdf')
        doc.close()
        self.pdf.close()
        self.pdf = PDF(str(self.root / 'two.pdf'))
        self.pdf.delete_page(1)
        outline, consistent = self.reopened()
        self.assertEqual(outline, [])
        self.assertTrue(consistent)

    def test_grandchild_on_a_kept_page_survives(self):
        doc = fitz.open()
        for number in range(3):
            doc.new_page()
        doc.set_toc([[1, 'A', 2], [2, 'B', 2], [3, 'C', 3], [3, 'C2', 2], [1, 'Z', 1]])
        doc.save(self.root / 'nested.pdf')
        doc.close()
        self.pdf.close()
        self.pdf = PDF(str(self.root / 'nested.pdf'))
        self.pdf.delete_page(1)
        outline, consistent = self.reopened()
        self.assertEqual(self.titles(outline), [(1, 'C', 2), (1, 'Z', 1)])
        self.assertTrue(consistent)

    def test_named_destination_to_the_deleted_page(self):
        doc = self.pdf.doc
        doc.set_toc([[1, 'Intro', 1]])
        names = doc.get_new_xref()
        doc.update_object(names, f'<</Names[(method) [{doc.page_xref(1)} 0 R /XYZ 0 0 0]]>>')
        doc.xref_set_key(doc.pdf_catalog(), 'Names', f'<</Dests {names} 0 R>>')
        intro = doc.get_toc(simple=False)[0][3]['xref']
        named = doc.get_new_xref()
        root = int(doc.xref_get_key(doc.pdf_catalog(), 'Outlines')[1].split()[0])
        doc.update_object(named, f'<</Title(Method)/Parent {root} 0 R/Prev {intro} 0 R/Dest(method)>>')
        doc.xref_set_key(intro, 'Next', f'{named} 0 R')
        doc.xref_set_key(root, 'Last', f'{named} 0 R')
        doc.xref_set_key(root, 'Count', '2')
        self.assertEqual(doc.get_toc(), [[1, 'Intro', 1], [1, 'Method', 2]])
        self.pdf.delete_page(1)
        outline, consistent = self.reopened()
        self.assertEqual(self.titles(outline), [(1, 'Intro', 1)])
        self.assertTrue(consistent)

    def test_undo_and_redo_of_a_delete(self):
        before = self.outline(self.pdf.doc)
        step = self.pdf.snapshot()
        self.pdf.delete_page(1)
        after = self.outline(self.pdf.doc)
        redo = self.pdf.snapshot()
        self.pdf.restore(step)
        self.assertEqual(len(self.pdf.doc), 4)
        self.assertEqual(self.outline(self.pdf.doc), before)
        self.pdf.restore(redo)
        self.assertEqual(self.outline(self.pdf.doc), after)
        self.pdf.delete_page(0)  # an edit after redo starts from the redone outline
        self.assertNotIn('Intro', [entry[1] for entry in self.outline(self.pdf.doc)])

    def test_extract_and_reorder(self):
        self.pdf.select('4,3,1')
        outline, consistent = self.reopened()
        self.assertTrue(consistent)
        self.assertEqual(self.titles(outline), [
            (1, 'Contents', -1), (1, 'Intro', 3), (1, 'Method results', 2),
            (1, 'Results', 2), (1, 'Site', -1), (1, 'End', 1)])
        self.pdf.close()
        self.pdf = PDF(str(self.path))
        self.pdf.select('4,3,2,1')  # reorder only: every bookmark stays where it was
        self.assertEqual(self.titles(self.outline(self.pdf.doc)), [
            (1, 'Contents', -1), (1, 'Intro', 4), (2, 'Intro detail', 3), (1, 'Method', 3),
            (2, 'Method detail', 3), (2, 'Method results', 2), (1, 'Results', 2), (1, 'Site', -1), (1, 'End', 1)])

    def test_split_after_delete(self):
        self.pdf.delete_page(1)
        folder = self.root / 'split'
        folder.mkdir()
        self.pdf.split(folder)
        files = sorted(folder.glob('page-*.pdf'))
        self.assertEqual(len(files), 3)
        with fitz.open(files[1]) as doc:
            self.assertIn('Chapter 3', doc[0].get_text())

class PageRemovalKeepsDocumentPartsTests(unittest.TestCase):
    """Delete page, Extract and reorder keep every part of the file that master keeps.

    Master's Delete page (``doc.delete_page``) keeps all of these. Master's
    Extract / reorder (``doc.select``) keeps only those in KEPT_BY_SELECT and
    drops the rest of the catalog; that is left as it was.
    """

    KEPT_BY_SELECT = ('field values', 'named destinations', 'structure tree',
                      'optional content', 'links', 'file attachment', 'document info')
    OPERATIONS = {
        'delete page 2': lambda pdf: pdf.delete_page(1),
        'extract 3,1,4': lambda pdf: pdf.select('3,1,4'),
        'reorder 4-1': lambda pdf: pdf.select('4-1'),
    }

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.path = cls.root / 'parts.pdf'
        doc = fitz.open()
        for number in range(1, 5):
            doc.new_page().insert_text((72, 72), f'Chapter {number}', fontsize=20)
        page = [doc.page_xref(i) for i in range(4)]
        for index, (name, value) in enumerate([('name', 'Ann'), ('city', 'Oslo'), ('zip', '0150')]):
            widget = fitz.Widget()
            widget.field_name, widget.field_type, widget.field_value = name, fitz.PDF_WIDGET_TYPE_TEXT, value
            widget.rect = fitz.Rect(72, 100, 272, 130)
            doc[index].add_widget(widget)
        layer = doc.add_ocg('Layer A')
        doc[2].insert_text((72, 300), 'In layer', oc=layer)
        doc.embfile_add('notes.txt', b'hello')
        doc[2].add_file_annot(fitz.Point(300, 300), b'attached', 'page3.txt')
        catalog = doc.pdf_catalog()
        doc.xref_set_key(catalog, 'Names/Dests', f'<</Names[(d1)[{page[0]} 0 R/Fit](d3)[{page[2]} 0 R/Fit]]>>')
        doc.xref_set_key(catalog, 'Dests', f'<</old3[{page[2]} 0 R/Fit]>>')
        doc.xref_set_key(catalog, 'Names/JavaScript', '<</Names[(init)<</S/JavaScript/JS(app.alert\\(1\\))>>]>>')
        doc.xref_set_key(catalog, 'OpenAction', '<</S/JavaScript/JS(app.alert\\(2\\))>>')
        doc.set_page_labels([{'startpage': 0, 'prefix': 'A-', 'style': 'D', 'firstpagenum': 1}])
        root = doc.get_new_xref()
        elements = []
        for xref in page:
            element = doc.get_new_xref()
            doc.update_object(element, f'<</Type/StructElem/S/P/P {root} 0 R/Pg {xref} 0 R/K 0>>')
            elements.append(f'{element} 0 R')
        doc.update_object(root, f'<</Type/StructTreeRoot/K[{" ".join(elements)}]>>')
        doc.xref_set_key(catalog, 'StructTreeRoot', f'{root} 0 R')
        doc.xref_set_key(catalog, 'MarkInfo', '<</Marked true>>')
        doc.xref_set_key(catalog, 'Lang', '(en-GB)')
        doc.xref_set_key(catalog, 'ViewerPreferences', '<</DisplayDocTitle true>>')
        doc.xref_set_key(catalog, 'PageLayout', '/TwoColumnLeft')
        doc.set_metadata({'title': 'Parts'})
        doc.set_xml_metadata('<x:xmpmeta xmlns:x="adobe:ns:meta/"/>')
        first = doc[0]
        first.insert_link({'kind': fitz.LINK_GOTO, 'from': fitz.Rect(72, 200, 172, 220), 'page': 2, 'to': fitz.Point(0, 0)})
        first.insert_link({'kind': fitz.LINK_NAMED, 'from': fitz.Rect(72, 230, 172, 250), 'nameddest': 'd3'})
        first.insert_link({'kind': fitz.LINK_URI, 'from': fitz.Rect(72, 260, 172, 280), 'uri': 'https://example.com'})
        doc.set_toc([[1, 'Intro', 1], [1, 'Method', 2], [1, 'Results', 3]])
        doc.save(cls.path)
        doc.close()
        cls.saved = {}
        for label, operation in cls.OPERATIONS.items():
            pdf = PDF(str(cls.path))
            operation(pdf)
            out = cls.root / f'{label}.pdf'
            pdf.save(out)
            pdf.close()
            cls.saved[label] = out

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def check(self, item, test):
        """Run test(doc, page index of 'Chapter n') on each saved result that should keep item."""
        for label, path in self.saved.items():
            if label.startswith('delete') or item in self.KEPT_BY_SELECT:
                with self.subTest(label), fitz.open(path) as doc:
                    where = {doc[i].get_text().split('\n')[0]: i for i in range(len(doc))}
                    test(doc, where)

    @staticmethod
    def catalog(doc, key):
        return doc.xref_get_key(doc.pdf_catalog(), key)[1]

    def test_form_definition(self):
        def test(doc, where):
            self.assertTrue(doc.is_form_pdf)
            self.assertNotEqual(self.catalog(doc, 'AcroForm/Fields'), 'null')
        self.check('form definition', test)

    def test_field_values(self):
        def test(doc, where):
            values = {w.field_name: w.field_value for p in doc for w in p.widgets()}
            self.assertEqual(values['name'], 'Ann')
            self.assertEqual(values['zip'], '0150')
        self.check('field values', test)

    def test_named_destinations(self):
        def test(doc, where):
            self.assertEqual(doc.resolve_names()['d3']['page'], where['Chapter 3'])
        self.check('named destinations', test)

    def test_old_style_named_destinations(self):
        self.check('/Dests', lambda doc, where: self.assertIn('/old3', self.catalog(doc, 'Dests')))

    def test_structure_tree(self):
        def test(doc, where):
            self.assertNotEqual(self.catalog(doc, 'StructTreeRoot'), 'null')
            self.assertIn('0 R', self.catalog(doc, 'StructTreeRoot/K'))
        self.check('structure tree', test)

    def test_mark_info(self):
        self.check('/MarkInfo', lambda doc, where: self.assertIn('/Marked true', self.catalog(doc, 'MarkInfo')))

    def test_page_labels(self):
        self.check('page labels', lambda doc, where: self.assertEqual(doc[where['Chapter 1']].get_label(), 'A-1'))

    def test_attachments(self):
        self.check('attachments', lambda doc, where: self.assertEqual(doc.embfile_names(), ['notes.txt']))

    def test_file_attachment_annotation(self):
        def test(doc, where):
            annots = doc[where['Chapter 3']].annots(types=[fitz.PDF_ANNOT_FILE_ATTACHMENT])
            self.assertEqual([a.file_info['filename'] for a in annots], ['page3.txt'])
        self.check('file attachment', test)

    def test_optional_content(self):
        self.check('optional content',
                   lambda doc, where: self.assertEqual([v['name'] for v in doc.get_ocgs().values()], ['Layer A']))

    def test_javascript(self):
        def test(doc, where):
            self.assertIn('app.alert', self.catalog(doc, 'Names/JavaScript/Names'))
            self.assertIn('/JavaScript', self.catalog(doc, 'OpenAction'))
        self.check('javascript', test)

    def test_links_to_other_pages(self):
        def test(doc, where):
            links = doc[where['Chapter 1']].get_links()
            self.assertEqual(sorted(l.get('page', -1) for l in links if l['kind'] in (fitz.LINK_GOTO, fitz.LINK_NAMED)),
                             [where['Chapter 3']] * 2)
            self.assertIn('https://example.com', [l.get('uri') for l in links])
        self.check('links', test)

    def test_document_settings(self):
        def test(doc, where):
            self.assertEqual(self.catalog(doc, 'Lang'), 'en-GB')
            self.assertIn('DisplayDocTitle', self.catalog(doc, 'ViewerPreferences'))
            self.assertEqual(self.catalog(doc, 'PageLayout'), '/TwoColumnLeft')
        self.check('document settings', test)

    def test_metadata(self):
        self.check('XMP metadata', lambda doc, where: self.assertIn('xmpmeta', doc.get_xml_metadata()))
        self.check('document info', lambda doc, where: self.assertEqual(doc.metadata['title'], 'Parts'))
