"""Local PDF operations. Coordinates are PDF points in unrotated page space."""
from pathlib import Path
import datetime
import difflib
import html
import io
import multiprocessing
import multiprocessing.connection
import os
import pickle
import secrets
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zlib

import fitz
from PIL import Image
from text_tools import find_matches, replace_match, select_text
from rich_boxes import apply_redactions, purge_overlays
from outline_tools import append_bookmarks, copied_bookmarks


def removed_summary(fields, comments):
    """Status text for what a redaction deleted besides page content; '' when nothing."""
    parts = [f'{n} {noun}{"" if n == 1 else "s"}' for n, noun in ((fields, 'form field'), (comments, 'comment')) if n]
    if not parts:
        return ''
    return f'{" and ".join(parts)} under it {"was" if fields + comments == 1 else "were"} removed. '


_PAGE_PART = re.compile(r'(\d+)(?:\s*-\s*(\d+))?')


def page_numbers(spec, count):
    """0-based pages for a list such as ``3,1-2,5-4``, in the order given.

    Every page-range dialog reads its input here, so all of them reject a
    mistyped list with the same message: what was wrong, then what works.
    En and em dashes count as hyphens, since pasted ranges often have them.
    """
    def error(problem):
        return ValueError(f'{problem} Enter pages between 1 and {count}, e.g. 1,3-5.')

    result = []
    for part in spec.replace('\u2013', '-').replace('\u2014', '-').split(','):
        part = part.strip()
        if not part:
            continue
        match = _PAGE_PART.fullmatch(part)
        if not match:
            shown = part if len(part) <= 20 else part[:19] + '\u2026'
            raise error(f'"{shown}" is not a page number or a range.')
        a = int(match.group(1))
        b = int(match.group(2) or a)
        for page in (a, b):
            if not 1 <= page <= count:
                raise error(f'Page {page} is not in this document.')
        result.extend(range(a - 1, b) if a <= b else range(a - 1, b - 2, -1))
    if not result:
        raise error('No pages entered.')
    return result


def layout_text(page, tolerance=3):
    """The page's text line by line as it is laid out: what
    page.get_text(sort=True) returns, worked out on plain numbers. PyMuPDF
    builds a Rect object for every word to do it, which made comparing a long
    document take many times longer than reading its text."""
    words = page.get_text('words')
    if not words:
        return ''

    def rows(items):
        # Consecutive words whose top or bottom is within `tolerance` of the
        # row so far share a row.
        row, top, bottom = [], 0, 0
        for word in items:
            if row and (abs(word[1] - top) <= tolerance or abs(word[3] - bottom) <= tolerance):
                top, bottom = min(top, word[1]), max(bottom, word[3])
            else:
                if row:
                    yield top, bottom, row
                row, top, bottom = [], word[1], word[3]
            row.append(word)
        yield top, bottom, row

    # Reading order first (top to bottom, left to right within a row), then
    # rows again over that order: the same two passes PyMuPDF makes.
    words.sort(key=lambda w: (w[3], w[0]))
    ordered = [w for _, _, row in rows(words) for w in sorted(row, key=lambda w: w[0])]
    margin = min(w[0] for w in words)
    lines = []
    for top, bottom, row in rows(ordered):
        text, end = '', margin
        for x0, _, x1, _, word, *_ in sorted(row, key=lambda w: w[0]):
            # A horizontal gap becomes as many spaces as fit at this word's width.
            gap = int(round((x0 - end) / (x1 - x0) * len(word))) if x1 > x0 else 0
            text += ' ' * max(gap, 0 if (end == margin or x0 <= end) else 1) + word
            end = x1
        lines.append((top, bottom, text))
    lines.sort(key=lambda line: line[1])
    out, last = [lines[0][2]], lines[0][1]
    for top, bottom, text in lines[1:]:
        # A vertical gap becomes up to five blank lines.
        gap = min(int(round((top - last) / (bottom - top))), 5) if bottom > top else 0
        out.append('\n' * (gap + 1) + text)
        last = bottom
    return ''.join(out)


def _optimize_worker(conn, data, options):
    try:
        conn.send((True, PDF.optimize_data(data, **options)))
    except Exception as exc:
        conn.send((False, str(exc)))


class OptimizeJob:
    """PDF.optimize_data in a process of its own. MuPDF keeps the interpreter
    lock while it rewrites images, so a thread would still freeze the window."""

    def __init__(self, data, options):
        context = multiprocessing.get_context('spawn')  # fork is unsafe beside Tk and threads
        self.conn, self.child = context.Pipe(duplex=False)
        self.process = context.Process(target=_optimize_worker, args=(self.child, data, options), daemon=True)
        self.started = self.cancelled = False

    def result(self, timeout=None):
        """Wait for (bytes, images, reduced), or None once cancelled. Blocks: call it off the window thread."""
        try:
            if self.cancelled:
                return None
            # The document travels with the start-up data, which a worker that dies early
            # refuses. Nothing is written to the result pipe from this side: on Windows the
            # worker's end stays open here until the worker takes it, so a write to a worker
            # stopped before that would wait for ever.
            self.process.start()
            self.started = True
            # The worker has its own copy of its end. With this one closed, a worker that
            # dies part-way through sending its result ends the read below instead of
            # leaving it waiting for the rest.
            self.child.close()
            if self.cancelled:  # cancel() came while the worker was starting
                self.process.terminate()
            # On Windows a worker that dies before taking its end leaves the pipe open: watch the process too.
            ready = multiprocessing.connection.wait([self.conn, self.process.sentinel], timeout)
            if not ready:
                self.process.terminate()
                raise RuntimeError(f'The optimizer did not finish within {timeout:g} seconds.')
            if self.conn not in ready and not self.conn.poll(0):
                raise EOFError
            ok, value = self.conn.recv()
            if self.cancelled:  # cancel() came as the result arrived
                return None
        except (EOFError, OSError, pickle.UnpicklingError):  # no result, or only part of one
            if self.cancelled:
                return None
            raise RuntimeError('The optimizer stopped unexpectedly.') from None
        finally:
            self.conn.close()
            self.child.close()
            if self.started:
                self.process.join(5)
                if self.process.is_alive():
                    self.process.kill()
                    self.process.join(5)
        if not ok:
            raise RuntimeError(value)
        return value

    def cancel(self):
        self.cancelled = True
        if self.started:
            self.process.terminate()


def _page_to_pdf(page):
    """Matrix from the page as shown (rotated, cropped, top-left origin) to PDF
    space. It is MuPDF's own page transform, the one rendering uses;
    ``page.transformation_matrix`` drops the crop box offset on rotated pages.
    Same as ``outline_tools._page_to_pdf`` (#113).
    """
    ctm = fitz.mupdf.FzMatrix()
    fitz.mupdf.pdf_page_transform(fitz.mupdf.pdf_page_from_fz_page(page.this), fitz.mupdf.FzRect(), ctm)
    return ~fitz.Matrix(ctm.a, ctm.b, ctm.c, ctm.d, ctm.e, ctm.f)


def _insert_upright_image(page, rect, **image):
    """Draw an image upright in ``rect`` (unrotated page space, as ``app.rect()``
    gives it) on a page of any /Rotate. ``insert_image`` reads its rect through
    ``page.transformation_matrix``, so the target is built from the page as shown
    with MuPDF's own transform instead of ``derotation_matrix``.
    """
    shown = fitz.Rect(rect) * page.rotation_matrix
    target = shown * _page_to_pdf(page) * page.transformation_matrix
    page.insert_image(target, keep_proportion=True, rotate=page.rotation, **image)


def _ref(doc, xref, key):
    kind, value = doc.xref_get_key(xref, key)
    return int(value.split()[0]) if kind == 'xref' else 0


def _bookmarks_to(doc, page_xrefs):
    """Xrefs of the bookmarks that open one of these pages, parents before
    children. Read with MuPDF's object calls: ``get_toc`` costs about as much
    as removing a page from a long document."""
    mu = fitz.mupdf
    pdf = fitz._as_pdf_document(doc)

    def page_of(item):
        dest = mu.pdf_dict_gets(item, 'Dest')
        if not dest.m_internal:
            action = mu.pdf_dict_gets(item, 'A')
            if mu.pdf_to_name(mu.pdf_dict_gets(action, 'S')) != 'GoTo':
                return 0
            dest = mu.pdf_dict_gets(action, 'D')
        if mu.pdf_is_name(dest) or mu.pdf_is_string(dest):
            dest = mu.pdf_lookup_dest(pdf, dest)
        if mu.pdf_is_dict(dest):
            dest = mu.pdf_dict_gets(dest, 'D')
        page = mu.pdf_array_get(dest, 0) if mu.pdf_is_array(dest) else None
        return mu.pdf_to_num(page) if page is not None and mu.pdf_is_indirect(page) else 0

    found, seen = [], set()
    stack = [mu.pdf_dict_gets(mu.pdf_dict_getp(mu.pdf_trailer(pdf), 'Root/Outlines'), 'First')]
    while stack:
        item = stack.pop()
        while mu.pdf_is_dict(item) and mu.pdf_to_num(item) not in seen:
            seen.add(mu.pdf_to_num(item))
            if page_of(item) in page_xrefs:
                found.append(mu.pdf_to_num(item))
            stack.append(mu.pdf_dict_gets(item, 'Next'))
            item = mu.pdf_dict_gets(item, 'First')
    return found


def _unlink_bookmark(doc, xref):
    """Take an outline item out of its list; its children, if any, take its place."""
    parent, prev, following = (_ref(doc, xref, key) for key in ('Parent', 'Prev', 'Next'))
    first, last = _ref(doc, xref, 'First'), _ref(doc, xref, 'Last')
    if first and last:
        child = first
        while child:
            doc.xref_set_key(child, 'Parent', f'{parent} 0 R')
            child = _ref(doc, child, 'Next') if child != last else 0
        start, end = first, last
    else:
        start, end = following, prev
    for owner, key, value in ((start, 'Prev', prev), (end, 'Next', following)):
        if owner:
            doc.xref_set_key(owner, key, f'{value} 0 R' if value else 'null')
    for neighbour, key, value in ((prev, 'Next', start), (following, 'Prev', end)):
        if neighbour:
            doc.xref_set_key(neighbour, key, f'{value} 0 R' if value else 'null')
    if parent:
        if not prev:
            doc.xref_set_key(parent, 'First', f'{start} 0 R' if start else 'null')
        if not following:
            doc.xref_set_key(parent, 'Last', f'{end} 0 R' if end else 'null')
    for key in ('Parent', 'Prev', 'Next', 'First', 'Last'):
        doc.xref_set_key(xref, key, 'null')


def _recount(doc, xref):
    """Rewrite each /Count below outline root ``xref`` that no longer matches its items."""
    mu = fitz.mupdf
    pdf = fitz._as_pdf_document(doc)
    seen = set()

    def visit(item, number, is_root):
        # Returns how many items show below ``item`` when it is open.
        shown, child = 0, mu.pdf_dict_gets(item, 'First')
        while mu.pdf_is_dict(child) and mu.pdf_to_num(child) not in seen:
            seen.add(mu.pdf_to_num(child))
            below = visit(child, mu.pdf_to_num(child), False)
            shown += 1 + (below if mu.pdf_to_int(mu.pdf_dict_gets(child, 'Count')) >= 0 else 0)
            child = mu.pdf_dict_gets(child, 'Next')
        count = mu.pdf_dict_gets(item, 'Count')
        old = mu.pdf_to_int(count) if mu.pdf_is_int(count) else None
        new = shown if is_root or not (old or 0) < 0 else -shown
        if not shown and not is_root:
            new = None
        if new != old:
            doc.xref_set_key(number, 'Count', 'null' if new is None else str(new))
        return shown

    if xref:
        visit(mu.pdf_load_object(pdf, xref), xref, True)


class PDF:
    def __init__(self, path=None, password=''):
        self.doc = fitz.open(path) if path else fitz.open()
        if self.doc.needs_pass and not self.doc.authenticate(password):
            self.doc.close()
            raise ValueError('Incorrect password.')
        source_pdf = bool(path and self.doc.is_pdf)
        source_data = None
        if source_pdf and sys.platform == 'win32':
            # MuPDF's file handle prevents os.replace on Windows. Keep the original
            # bytes as the undo base, while the working document owns no file lock.
            try:
                data = Path(path).read_bytes()
                replacement = self.unlocked(data, password)
                source_data = data
            except BaseException:
                self.doc.close()
                raise
            self.doc.close()
            self.doc = replacement
        if path and not self.doc.is_pdf:
            data = self.doc.convert_to_pdf()
            self.doc.close()
            self.doc = fitz.open(stream=data, filetype='pdf')
        # Undo bookkeeping, see snapshot(). A plain PDF file is its own base,
        # read on the first edit; anything else gets one when it is first copied.
        self._base, self._tail, self._xrefs, self._changed, self._file = None, b'', 0, False, None
        if source_data is not None:
            self._base, self._xrefs = source_data, self.doc.xref_length()
        elif source_pdf:
            self._file = (path, self._signature(path))

    @staticmethod
    def _signature(path):
        stat = os.stat(path)
        return stat.st_ino, stat.st_size, stat.st_mtime_ns

    @staticmethod
    def locked(path, password=''):
        # True when the file needs a password and the given one does not open it.
        with fitz.open(path) as probe:
            return bool(probe.needs_pass and not probe.authenticate(password))

    def close(self):
        self.doc.close()

    def bytes(self):
        # Undo/preview snapshots are transient. Expensive garbage collection and
        # compression belong to Save as, not every mouse gesture or edit.
        return self.doc.tobytes(garbage=0, deflate=False)

    @staticmethod
    def unlocked(data, password=''):
        # Open and unlock a snapshot without touching any open document, so one
        # that cannot be read leaves the current document as it is.
        doc = fitz.open(stream=data, filetype='pdf')
        if doc.needs_pass and not doc.authenticate(password):
            doc.close()
            raise ValueError('Incorrect password.')
        return doc

    def restore(self, data, password=''):
        # data is what bytes() or snapshot() returned.
        base, tail = self._parts(data)
        self.replace(self.unlocked(base + tail if tail else base, password), base, tail)

    def replace(self, doc, base=None, tail=b''):
        # base + tail are the bytes doc was opened from, the undo base; without
        # them the next snapshot() takes one full copy.
        self.doc.close()
        self.doc = doc
        self._base, self._tail, self._xrefs, self._changed, self._file = base, tail, self.doc.xref_length(), False, None

    def snapshot(self):
        """The document as it is now, for restore(): an undo step.

        A full copy costs time and memory in proportion to the file, so a step
        is stored as (base, tail): base is one full copy shared by every step,
        tail holds only the objects changed since, written as a PDF incremental
        update. base + tail is a complete PDF.
        """
        if self._file:
            path, signature = self._file
            self._file = None
            try:
                data = Path(path).read_bytes()
                if self._signature(path) == signature and len(data) == signature[1]:
                    self._base = data
            except OSError:
                pass
        tail = self._changes()
        if tail is None:
            # No usable base (new, encrypted or repaired file): take one full
            # copy and continue from it.
            data = self.bytes()
            self.restore(data)
            return data
        return (self._base, self._tail + tail)

    def _changes(self):
        """Objects changed since the document was opened, as an incremental update; None if unknown."""
        try:
            tail = self._incremental_update()
        except Exception:
            tail = None
        if tail is None:
            self._base = None
        return tail

    def _incremental_update(self):
        mu, pdf = fitz.mupdf, fitz._as_pdf_document(self.doc)
        state = pdf.m_internal
        count, changed = mu.pdf_xref_len(pdf), bool(state.num_incremental_sections)
        # MuPDF records every changed object in an incremental section, the way
        # it does for its own incremental save. That record is unusable once
        # objects were renumbered, or when the file needed repair or decryption
        # or does not start at its header.
        if (self._base is None or count < self._xrefs or self._changed > changed
                or state.repair_attempted or state.crypt or state.bias):
            return None
        self._xrefs, self._changed = count, changed
        if not changed:
            return b''

        def source(obj):
            buffer = mu.fz_new_buffer(512)
            out = mu.FzOutput(buffer)
            mu.pdf_print_obj(out, obj, 1, 1)
            out.fz_close_output()
            return mu.fz_buffer_extract_copy(buffer)

        out, offsets = [b'\n'], {}
        position = len(self._base) + len(self._tail) + 1
        for xref in range(1, count):
            if not mu.pdf_xref_is_incremental(pdf, xref):
                continue
            obj = mu.pdf_load_object(pdf, xref)
            parts = [b'%d 0 obj\n' % xref, source(obj)]
            if mu.pdf_obj_num_is_stream(pdf, xref):
                raw = mu.fz_buffer_extract_copy(mu.pdf_load_raw_stream_number(pdf, xref))
                if mu.pdf_to_int(mu.pdf_dict_gets(obj, 'Length')) != len(raw):
                    return None
                parts += [b'\nstream\n', raw, b'\nendstream']
            parts.append(b'\nendobj\n')
            offsets[xref] = position
            position += sum(map(len, parts))
            out += parts
        out.append(b'xref\n')
        numbers = sorted(offsets)
        start = 0
        while start < len(numbers):
            end = start
            while end + 1 < len(numbers) and numbers[end + 1] == numbers[end] + 1:
                end += 1
            out.append(b'%d %d\n' % (numbers[start], end - start + 1))
            out += [b'%010d 00000 n \n' % offsets[n] for n in numbers[start:end + 1]]
            start = end + 1
        out.append(b'trailer\n<</Size %d/Prev %d' % (count, state.startxref))
        trailer = mu.pdf_trailer(pdf)
        for key in ('Root', 'Info', 'ID'):
            value = mu.pdf_dict_gets(trailer, key)
            if value.m_internal and not mu.pdf_is_null(value):
                out.append(b'/%s %s' % (key.encode(), source(value)))
        out.append(b'>>\nstartxref\n%d\n%%%%EOF\n' % position)
        return b''.join(out)

    # User-facing permission groups; each maps to the low-level PDF_PERM_* flags
    # that a password-protected export grants to whoever opens with the password.
    PERMISSIONS = [
        ('print', 'Allow printing', fitz.PDF_PERM_PRINT | fitz.PDF_PERM_PRINT_HQ),
        ('copy', 'Allow copying text and images', fitz.PDF_PERM_COPY | fitz.PDF_PERM_ACCESSIBILITY),
        ('modify', 'Allow editing the content', fitz.PDF_PERM_MODIFY | fitz.PDF_PERM_ASSEMBLE),
        ('annotate', 'Allow comments and markup', fitz.PDF_PERM_ANNOTATE),
        ('forms', 'Allow filling form fields', fitz.PDF_PERM_FORM),
    ]

    @staticmethod
    def permission_mask(allowed_keys):
        allowed = set(allowed_keys)
        mask = 0
        for key, _label, flags in PDF.PERMISSIONS:
            if key in allowed:
                mask |= flags
        return mask

    def _collected_bytes(self, **options):
        """A compacted copy (garbage=4, deflate) of the document as it is now.

        Garbage collection renumbers the document it runs on, which would make
        MuPDF's change record and the undo base unusable (#133, #138), so it runs
        on a throwaway copy opened from snapshot(): the open document, its undo
        base and its thumbnails stay as they are.
        """
        base, tail = self._parts(self.snapshot())
        work = fitz.open(stream=base + tail if tail else base, filetype='pdf')
        try:
            chosen = dict(garbage=4, deflate=True)
            chosen.update(options)
            return work.tobytes(**chosen)
        finally:
            work.close()

    @staticmethod
    def _parts(step):
        return step if isinstance(step, tuple) else (step, b'')

    def snapshot_bytes(self, password=''):
        # A compacted copy, encrypted when the open document is protected.
        return self._collected_bytes(**self._save_options(password))

    def snapshot_key(self, password=''):
        # Two encrypted copies of the same content differ throughout, so version
        # history recognises one already stored by the unencrypted content, keyed
        # with the password. Without a password the snapshot's own bytes serve.
        if not password:
            return None
        from versions import content_key
        plain = self._collected_bytes(no_new_id=True, encryption=fitz.PDF_ENCRYPT_NONE)
        return content_key(plain, password)

    def save(self, path, password='', owner_password='', permissions=None):
        data = self._collected_bytes(**self._save_options(password, owner_password, permissions))
        self._atomic_write(path, data)

    def _save_options(self, password='', owner_password='', permissions=None):
        options = dict(garbage=4, deflate=True)
        if password:
            if permissions is None:  # no restrictions chosen: grant everything
                permissions = self.permission_mask(key for key, _label, _flags in self.PERMISSIONS)
            options.update(encryption=fitz.PDF_ENCRYPT_AES_256,
                           user_pw=password, owner_pw=owner_password or password,
                           permissions=permissions)
        return options

    @staticmethod
    def _atomic_write(path, data):
        # Atomic replacement avoids truncating a source PDF that is still open.
        # Create the temp file like a plain open() would (0666 minus the umask),
        # not mkstemp's 0600, and keep the old file's mode when overwriting.
        target = Path(path)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0)
        while True:
            tmp = str(target.parent / f'.{target.name}.{secrets.token_hex(6)}.tmp')
            try:
                fd = os.open(tmp, flags, 0o666)
                break
            except FileExistsError:
                continue
        try:
            if os.name != 'nt':  # Windows has no POSIX modes; leave it as before
                try:
                    os.fchmod(fd, stat.S_IMODE(os.stat(target).st_mode))
                except OSError:
                    pass  # new file, or a mode we may not set: keep the umask default
            with os.fdopen(fd, 'wb') as handle:
                handle.write(data)
            os.replace(tmp, target)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def current_size(self):
        return len(self._collected_bytes(no_new_id=True))

    @staticmethod
    def optimize_data(data, dpi=120, quality=70, downsample_images=True,
                      subset_fonts=True, strip_metadata=False):
        """Optimize PDF bytes. Returns (bytes, images, reduced): how many page
        images there are and how many of them came out with fewer pixels."""
        work = fitz.open('pdf', data)
        try:
            if strip_metadata:
                work.set_metadata({})
                work.del_xml_metadata()
            images = reduced = 0
            if downsample_images:
                def sizes():
                    return [image[2:4] for page in work for image in page.get_images()]
                before = sizes()
                # Downsample images meaningfully above the target DPI (Acrobat uses
                # a ~1.5x threshold) down to it, re-encoding at the chosen quality.
                # MuPDF only halves an image, and only while half stays at or above
                # the target: a 200 DPI scan is left alone at 120 DPI.
                work.rewrite_images(dpi_threshold=max(dpi + 1, round(dpi * 1.5)), dpi_target=dpi,
                                    quality=quality, lossy=True, lossless=True)
                images = len(before)
                reduced = sum(a != b for a, b in zip(before, sizes()))
            if subset_fonts:
                try:
                    work.subset_fonts()
                except Exception:
                    pass  # subsetting can fail on unusual fonts; skip rather than abort
            return work.tobytes(garbage=4, deflate=True, clean=True), images, reduced
        finally:
            work.close()

    def optimized_bytes(self, **options):
        # Work on a copy so the open document is never mutated by optimization.
        return self.optimize_data(self.doc.tobytes(no_new_id=True), **options)[0]

    def optimize(self, path, **options):
        data = self.optimized_bytes(**options)
        self._atomic_write(path, data)
        return len(data)

    def merge(self, paths, passwords=None):
        # Open every source before adding a page, so one that cannot be opened
        # leaves this document as it was.
        passwords = passwords or {}
        sources = []
        try:
            for path in paths:
                sources.append(PDF(path, passwords.get(path, '')))
            for source in sources:
                first_page = len(self.doc)
                self.doc.insert_pdf(source.doc)
                append_bookmarks(self.doc, copied_bookmarks(source.doc, first_page))
        finally:
            for source in sources:
                source.close()

    @staticmethod
    def compress_files(paths, targets, passwords=None):
        # Batch compress. A file's encryption is written back as it is, so the
        # copy opens with exactly the passwords that open the source (open
        # password, permissions password, or none) and keeps its restrictions.
        # A file that cannot be compressed is skipped and the rest still run.
        passwords = passwords or {}
        written, skipped = [], []
        for path, target in zip(paths, targets):
            try:
                pdf = PDF(path, passwords.get(path, ''))
                try:
                    # Nothing may read doc.needs_pass between opening and this
                    # write: it retries the empty password, which replaces the
                    # key, and the copy's pages would be written unreadable.
                    PDF._atomic_write(target, pdf.doc.tobytes(garbage=4, deflate=True,
                                                              encryption=fitz.PDF_ENCRYPT_KEEP))
                finally:
                    pdf.close()
                written.append(target)
            except Exception:
                skipped.append(path)
        return written, skipped

    def select(self, spec):
        pages = page_numbers(spec, len(self.doc))
        self._drop_bookmarks_to(set(range(len(self.doc))) - set(pages))
        self.doc.select(pages)

    def delete_page(self, index):
        # doc.delete_page, not doc.select: select also drops the catalog's
        # /AcroForm, /Names /EmbeddedFiles and /JavaScript, /Dests, /PageLabels,
        # /OpenAction, /MarkInfo, /Lang, /ViewerPreferences and XMP metadata.
        self._drop_bookmarks_to({index})
        self.doc.delete_page(index)

    def _drop_bookmarks_to(self, indexes):
        """Take out each bookmark that opens one of these 0-based pages.

        Its children take its place, so none is left opening nothing and none
        to a kept page is lost. ``doc.delete_page`` keeps them all, opening
        nothing; ``doc.select`` keeps a parent with surviving children, opening
        nothing, and loses grandchildren.
        """
        dead = _bookmarks_to(self.doc, {self.doc.page_xref(i) for i in indexes})
        for xref in dead:
            _unlink_bookmark(self.doc, xref)
        if dead:
            _recount(self.doc, _ref(self.doc, self.doc.pdf_catalog(), 'Outlines'))

    def split(self, folder):
        # Copying a page into a new file can empty the source's form field table
        # (PyMuPDF insert_pdf, when the table is an indirect object, as it is after
        # Merge). Later pages then lose their fields and the open document stops
        # being a form, so each page is copied from its own throwaway source.
        data = self.bytes()
        for index in range(len(self.doc)):
            with fitz.open(stream=data, filetype='pdf') as source, fitz.open() as out:
                out.insert_pdf(source, from_page=index, to_page=index)
                out.save(str(Path(folder) / f'page-{index + 1:04d}.pdf'))

    def insert_text(self, index, rect, text, size=12):
        page = self.doc[index]
        # Shape commits only if all text fits, preventing partial silent exports.
        shape = page.new_shape()
        remaining = shape.insert_textbox(rect, text, fontsize=size, fontname='helv')
        if remaining < 0:
            raise ValueError('Text does not fit. Select a larger area or reduce font size.')
        shape.commit()

    def replace_text(self, index, old, new, size=12):
        page = self.doc[index]
        boxes = page.search_for(old)
        if not boxes:
            raise ValueError('Text not found on this page.')
        # Preflight every replacement before deleting any original text.
        for rect in boxes:
            trial = page.new_shape()
            if trial.insert_textbox(rect, new, fontsize=size, fontname='helv') < 0:
                raise ValueError('Replacement does not fit the original area. Use a smaller font.')
        for rect in boxes:
            page.add_redact_annot(rect, fill=(1, 1, 1))
        apply_redactions(page, images=0, graphics=0)
        for rect in boxes:
            self.insert_text(index, rect, new, size)
        return len(boxes)

    def redact(self, index, rect):
        page = self.doc[index]
        page.add_redact_annot(rect, fill=(0, 0, 0))
        removed = purge_overlays(page)
        apply_redactions(page, images=2, graphics=2, text=0)
        return removed  # (form fields, comments) deleted with the area

    def redact_quads(self, index, quads):
        # Selected-text redaction: glyphs only, images and graphics stay.
        page = self.doc[index]
        for quad in quads:
            page.add_redact_annot(quad.rect + (0.05, 0.05, -0.05, -0.05), fill=(0, 0, 0))
        removed = purge_overlays(page)
        apply_redactions(page, images=0, graphics=0, text=0)
        return removed

    def sanitize(self):
        self.doc.set_metadata({})
        self.doc.del_xml_metadata()
        names = self.doc.embfile_names()
        for name in names:
            self.doc.embfile_del(name)
        # Files can also be pinned to a page as an annotation (the paperclip icon).
        on_pages = 0
        for page in self.doc:
            for annot in list(page.annots(types=[fitz.PDF_ANNOT_FILE_ATTACHMENT])):
                page.delete_annot(annot)
                on_pages += 1
        return {'document': len(names), 'pages': on_pages}

    @staticmethod
    def create_signing_id(path, common_name, password, organization='', days=3650):
        # Generate a self-signed digital ID (key + certificate) as a PKCS#12 file.
        from cryptography import x509
        from cryptography.x509.oid import NameOID
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.hazmat.primitives.serialization import pkcs12
        if not common_name.strip():
            raise ValueError('Enter a name for the digital ID.')
        if not password:
            raise ValueError('Set a password to protect the digital ID.')
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        attributes = [x509.NameAttribute(NameOID.COMMON_NAME, common_name.strip())]
        if organization.strip():
            attributes.append(x509.NameAttribute(NameOID.ORGANIZATION_NAME, organization.strip()))
        name = x509.Name(attributes)
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now).not_valid_after(now + datetime.timedelta(days=days))
                .sign(key, hashes.SHA256()))
        data = pkcs12.serialize_key_and_certificates(
            common_name.strip().encode()[:30] or b'OpenPDF ID', key, cert, None,
            serialization.BestAvailableEncryption(password.encode()))
        Path(path).write_bytes(data)

    def is_signed(self):
        # True if the document carries an applied certificate signature. Editing
        # and re-saving in OpenPDF rewrites the file and would remove it.
        for page in self.doc:
            for widget in (page.widgets() or []):
                if widget.field_type == fitz.PDF_WIDGET_TYPE_SIGNATURE and getattr(widget, 'is_signed', False):
                    return True
        return False

    def sign(self, output_path, pkcs12_path, password, field_name='Signature1', reason='', location=''):
        from pyhanko.sign import signers
        from pyhanko.sign.signers import SimpleSigner
        from pyhanko.sign.fields import SigFieldSpec
        from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
        try:
            signer = SimpleSigner.load_pkcs12(pkcs12_path, passphrase=password.encode())
        except Exception:
            raise ValueError('Could not open the digital ID. Check the file and password.') from None
        if signer is None:
            raise ValueError('Could not open the digital ID. Check the file and password.')
        meta = signers.PdfSignatureMetadata(field_name=field_name or 'Signature1',
                                            reason=reason or None, location=location or None)
        if not len(self.doc):
            raise ValueError('Add a page before signing the document.')
        # Collect on a copy: signing must not mutate the working document or its undo base.
        writer = IncrementalPdfFileWriter(io.BytesIO(self._collected_bytes()))
        page = self.doc[0]
        width, height = page.rect.width, page.rect.height
        margin_x, margin_y = min(36, width / 10), min(36, height / 10)
        shown = fitz.Rect(margin_x, height - margin_y - min(72, height * .8),
                          margin_x + min(264, width * .8), height - margin_y)
        box = tuple(shown * _page_to_pdf(page))
        pdf_signer = signers.PdfSigner(meta, signer=signer,
            new_field_spec=SigFieldSpec(meta.field_name, on_page=0, box=box))
        signed = pdf_signer.sign_pdf(writer, existing_fields_only=False)
        self._atomic_write(output_path, signed.getvalue())

    @staticmethod
    def verify_signatures(data):
        # Verify the raw signed bytes directly: re-serializing through the editor
        # would change the file and break every signature's byte range. Reports
        # integrity and signer; trust (chain to a CA) is not asserted, so
        # self-signed IDs read as valid-but-untrusted.
        import logging
        from pyhanko.pdf_utils.reader import PdfFileReader
        from pyhanko.sign.validation import validate_pdf_signature
        from pyhanko.sign.validation.status import SignatureCoverageLevel
        from pyhanko_certvalidator import ValidationContext
        # Self-signed IDs can't chain to a CA; that's expected here, so keep the
        # library's trust-path failures out of the console.
        for logger in ('pyhanko', 'pyhanko_certvalidator'):
            logging.getLogger(logger).setLevel(logging.CRITICAL)
        context = ValidationContext(trust_roots=[], allow_fetching=False)
        results = []
        reader = PdfFileReader(io.BytesIO(data))
        for sig in reader.embedded_signatures:
            try:
                status = validate_pdf_signature(sig, context)
                signer = status.signing_cert.subject.native.get('common_name', 'Unknown')
                # "Unmodified" means the signed bytes are intact AND nothing was
                # appended after signing (an incremental edit lowers the coverage).
                unmodified = bool(status.intact) and status.coverage == SignatureCoverageLevel.ENTIRE_FILE
                results.append({'field': sig.field_name, 'signer': signer,
                                'intact': unmodified, 'valid': bool(status.valid)})
            except Exception as error:
                results.append({'field': getattr(sig, 'field_name', '?'), 'signer': 'Unknown',
                                'intact': False, 'valid': False, 'error': str(error)})
        return results

    def add_image(self, index, rect, path):
        _insert_upright_image(self.doc[index], rect, filename=str(path))

    def add_signature(self, index, rect, png):
        _insert_upright_image(self.doc[index], rect, stream=png)

    def highlight(self, index, text):
        page = self.doc[index]
        boxes = page.search_for(text, quads=True)
        if not boxes:
            raise ValueError('No matching text on this page.')
        page.add_highlight_annot(boxes)
        return len(boxes)

    # Text-markup annotations draw over selected character quads.
    MARKUP = {'highlight': 'add_highlight_annot', 'strikeout': 'add_strikeout_annot',
              'underline': 'add_underline_annot', 'squiggly': 'add_squiggly_annot'}

    def markup(self, index, quads, kind, author='OpenPDF'):
        method = self.MARKUP.get(kind)
        if not method:
            raise ValueError('Unknown markup type.')
        if not quads:
            raise ValueError('Select text first, then choose a markup.')
        page = self.doc[index]  # keep the page alive so annot.update() can reach it
        annot = getattr(page, method)(quads)
        annot.set_info(title=author)
        annot.update()
        return annot

    def note(self, index, point, text, author='OpenPDF'):
        if not text.strip():
            raise ValueError('Enter note text.')
        page = self.doc[index]
        annot = page.add_text_annot(point, text)
        annot.set_info(title=author)
        annot.update()
        return annot

    def callout(self, index, rect, text, author='OpenPDF', size=11):
        if not text.strip():
            raise ValueError('Enter callout text.')
        page = self.doc[index]
        annot = page.add_freetext_annot(rect, text, fontsize=size, rotate=page.rotation)
        annot.set_info(title=author)
        annot.update()
        return annot

    def shape(self, index, kind, rect, color=(0.16, 0.16, 0.55), width=1.5, author='OpenPDF'):
        page = self.doc[index]
        if kind in ('line', 'arrow'):
            # Run from the top left to the bottom right of the area as shown.
            shown = fitz.Rect(rect) * page.rotation_matrix
            annot = page.add_line_annot(shown.tl * page.derotation_matrix, shown.br * page.derotation_matrix)
            if kind == 'arrow':
                annot.set_line_ends(fitz.PDF_ANNOT_LE_NONE, fitz.PDF_ANNOT_LE_OPEN_ARROW)
        elif kind == 'rectangle':
            annot = page.add_rect_annot(rect)
        elif kind == 'oval':
            annot = page.add_circle_annot(rect)
        else:
            raise ValueError('Unknown shape type.')
        annot.set_colors(stroke=color)
        annot.set_border(width=width)
        annot.set_info(title=author)
        annot.update()
        return annot

    # Adobe-style rubber stamps; id maps to fitz.STAMP_* (0 = Approved).
    STAMPS = ['Approved', 'AsIs', 'Confidential', 'Departmental', 'Experimental',
              'Expired', 'Final', 'ForComment', 'ForPublicRelease', 'NotApproved',
              'NotForPublicRelease', 'Sold', 'TopSecret', 'Draft']

    def stamp(self, index, rect, stamp_id, author='OpenPDF'):
        if not 0 <= stamp_id < len(self.STAMPS):
            raise ValueError('Unknown stamp.')
        page = self.doc[index]
        rect = fitz.Rect(rect)
        if page.rotation:
            # MuPDF fits the stamp to the rect's unrotated width and height, then
            # turns it with /Rotate: give it the area's size as shown, same centre.
            shown = rect * page.rotation_matrix
            centre = (rect.tl + rect.br) / 2
            rect = fitz.Rect(centre, centre) + (-shown.width / 2, -shown.height / 2, shown.width / 2, shown.height / 2)
        annot = page.add_stamp_annot(rect, stamp=stamp_id)
        if page.rotation:
            annot.set_rotation(page.rotation)
        annot.set_info(title=author)
        annot.update()
        if page.rotation:
            # MuPDF leaves a rotated stamp flagged for a new appearance, and
            # redrawing it from the rotated Rect shrinks it, which the next
            # annotation added to the page would trigger. This one is final.
            fitz.mupdf.pdf_set_annot_resynthesised(annot.this)
        return annot

    def annotations(self):
        # Every markup/shape/note/stamp/ink annotation across the document.
        items = []
        listed = self._listed_comments()
        for index in range(len(self.doc)):
            page = self.doc[index]  # hold the page; annots die with their parent
            for place, annot in enumerate(page.annots()):
                kind, text, author, _, _ = listed[index][1][place]
                items.append({'page': index, 'kind': kind, 'text': text, 'author': author,
                              'rect': tuple(annot.rect), 'xref': annot.xref, 'index': place, 'listed': listed})
        return items

    def _listed_comments(self):
        # Per page: a checksum of the page's content, and for each comment what
        # identifies it across a save (type, text, author, position, name).
        # Object numbers are left out; a save with garbage collection changes
        # them. Pages without comments need no checksum.
        def position(annot):
            # The stored /Rect: unlike annot.rect it does not move when the page is rotated.
            try:
                stored = tuple(float(v) for v in self.doc.xref_get_key(annot.xref, 'Rect')[1].strip('[]').split())
            except ValueError:
                stored = ()
            return stored if len(stored) == 4 else tuple(annot.rect)

        pages = []
        for index in range(len(self.doc)):
            page = self.doc[index]
            keys = tuple((annot.type[1], annot.info.get('content', '') or '',
                          annot.info.get('title', '') or '', position(annot),
                          annot.info.get('id', '') or '') for annot in page.annots())
            pages.append((zlib.crc32(page.read_contents()) if keys else 0, keys))
        return tuple(pages)

    @staticmethod
    def _same_comment(a, b):
        return (a[:3] == b[:3] and a[4] == b[4]
                and all(abs(x - y) < 0.01 for x, y in zip(a[3], b[3])))

    def delete_annotation(self, row):
        """Delete the comment a row from annotations() stands for.

        The row may have been held while the document was saved (which changes
        object numbers) or edited. Returns the page the comment was deleted
        from, or None when it is no longer in the document. Raises ValueError,
        deleting nothing, when the row cannot be tied to exactly one comment.
        """
        same = self._same_comment
        then, now = row['listed'], self._listed_comments()
        if len(then) == len(now) and all(a[0] == b[0] and len(a[1]) == len(b[1]) and all(map(same, a[1], b[1]))
                                         for a, b in zip(then, now)):
            # No comment changed and no page with comments moved or changed
            # since the row was read, so its place is exact, also among
            # identical comments.
            index, place = row['page'], row['index']
        else:
            key = then[row['page']][1][row['index']]
            found = [(index, place) for index, (_, keys) in enumerate(now)
                     for place, other in enumerate(keys) if same(key, other)]
            if not found:
                return None
            if len(found) != 1 or sum(same(key, other) for _, keys in then for other in keys) != 1:
                raise ValueError('The document changed and this row now fits more than one comment. '
                                 'Nothing was deleted.')
            index, place = found[0]
        page = self.doc[index]
        page.delete_annot(list(page.annots())[place])
        return index

    # Supported interactive field types. Radio groups need a parent-field
    # structure PyMuPDF's add_widget does not build, so they are not offered yet.
    FIELD_TYPES = {
        'text': fitz.PDF_WIDGET_TYPE_TEXT,
        'checkbox': fitz.PDF_WIDGET_TYPE_CHECKBOX,
        'dropdown': fitz.PDF_WIDGET_TYPE_COMBOBOX,
        'listbox': fitz.PDF_WIDGET_TYPE_LISTBOX,
        'signature': fitz.PDF_WIDGET_TYPE_SIGNATURE,
    }

    def add_field(self, index, rect, name, kind='text', choices=None):
        if not name.strip():
            raise ValueError('A field name is required.')
        widget_type = self.FIELD_TYPES.get(kind)
        if widget_type is None:
            raise ValueError('Unsupported field type.')
        if any(w.field_name == name for p in self.doc for w in (p.widgets() or [])):
            raise ValueError('Field names must be unique.')
        widget = fitz.Widget()
        widget.field_name = name
        widget.field_type = widget_type
        widget.rect = rect
        widget.border_width = 1
        widget.border_color = (0.3, 0.5, 0.7)
        widget.text_fontsize = 12
        if kind == 'checkbox':
            widget.field_value = 'Off'
        elif kind in ('dropdown', 'listbox'):
            options = [c for c in (choices or []) if c]
            if not options:
                raise ValueError('Provide at least one option for a dropdown or list box.')
            widget.choice_values = options
            widget.field_value = options[0]
        elif kind == 'text':
            widget.field_value = ''
        self.doc[index].add_widget(widget)

    def fields(self):
        return [(i, w.field_name, w.field_value, w.field_type, list(w.choice_values or []))
                for i, p in enumerate(self.doc) for w in (p.widgets() or [])]

    _FILLABLE = (fitz.PDF_WIDGET_TYPE_TEXT, fitz.PDF_WIDGET_TYPE_CHECKBOX,
                 fitz.PDF_WIDGET_TYPE_COMBOBOX, fitz.PDF_WIDGET_TYPE_LISTBOX)

    def _field_answer(self, widget, value, own_on_state=False):
        # The value a field takes for an answer; one rule for Fill fields and Import data.
        if widget.field_type == fitz.PDF_WIDGET_TYPE_CHECKBOX:
            answer, on = str(value).lower(), widget.on_state()
            # Exported data names a ticked box by its own on-state, which need not be a yes word.
            ticked = answer in ('yes', 'true', '1', 'on') or (own_on_state and answer == str(on).lower())
            return on if ticked else 'Off'
        if widget.field_type in (fitz.PDF_WIDGET_TYPE_COMBOBOX, fitz.PDF_WIDGET_TYPE_LISTBOX):
            # An option is a name or, in forms from other tools, an (export, display) pair.
            options = [(o, o) if isinstance(o, str) else tuple(o) for o in (widget.choice_values or [])]
            # An editable dropdown also holds text typed outside its options.
            typed = (widget.field_type == fitz.PDF_WIDGET_TYPE_COMBOBOX
                     and (widget.field_flags or 0) & fitz.PDF_CH_FIELD_IS_EDIT)
            if value and options and not typed and not any(value in option for option in options):
                raise ValueError(f'{value!r} is not one of: {", ".join(str(o[-1]) for o in options)}')
        return value

    def fill_field(self, index, name, value):
        for w in self.doc[index].widgets() or []:
            if w.field_name == name:
                if w.field_type not in self._FILLABLE:
                    raise ValueError('This field type cannot be filled here.')
                w.field_value = self._field_answer(w, value)
                w.update()
                return
        raise ValueError('Field not found.')

    _XFDF_NS = 'http://ns.adobe.com/xfdf/'

    def export_form_data(self, path):
        # Write field values as XFDF so a filled form's answers can be reused.
        import xml.etree.ElementTree as ET
        ns = self._XFDF_NS
        ET.register_namespace('', ns)
        root = ET.Element(f'{{{ns}}}xfdf')
        container = ET.SubElement(root, f'{{{ns}}}fields')
        count = 0
        groups = {}  # the <field> element of each group of fields, by the names leading to it
        for page in self.doc:
            for w in (page.widgets() or []):
                if w.field_type == fitz.PDF_WIDGET_TYPE_SIGNATURE:
                    continue
                # XFDF nests grouped fields: applicant.name is a "name" field inside an "applicant" field.
                parts = tuple(w.field_name.split('.'))
                if not all(parts):  # a name with an empty part cannot be split into nested names
                    parts = (w.field_name,)
                parent = container
                for depth in range(1, len(parts)):
                    if parts[:depth] not in groups:
                        groups[parts[:depth]] = ET.SubElement(parent, f'{{{ns}}}field')
                        groups[parts[:depth]].set('name', parts[depth - 1])
                    parent = groups[parts[:depth]]
                field = ET.SubElement(parent, f'{{{ns}}}field')
                field.set('name', parts[-1])
                value = ET.SubElement(field, f'{{{ns}}}value')
                value.text = '' if w.field_value is None else str(w.field_value)
                count += 1
        ET.ElementTree(root).write(str(path), encoding='utf-8', xml_declaration=True)
        return count

    def import_form_data(self, path, refused=None):
        # Accept XFDF from OpenPDF or Acrobat (namespaced or not) and apply by name.
        # A value its field cannot hold is skipped and added to `refused` as (name, reason);
        # the other values still apply. Returns the number of fields set.
        import xml.etree.ElementTree as ET
        local = lambda tag: tag.rsplit('}', 1)[-1]
        try:
            tree = ET.parse(str(path))  # local, user-selected file
        except (ET.ParseError, ValueError, LookupError):  # not XML, cut off, or wrongly encoded
            raise ValueError('This is not an XFDF file.') from None
        # The root element decides: other XML can hold <field> elements too (a database dump, a web form),
        # and an XFDF with no fields (an empty form's export) is still XFDF.
        if local(tree.getroot().tag) != 'xfdf':
            raise ValueError('This is not an XFDF file.')
        # XFDF writes a grouped field (applicant.name) as nested <field> elements, each holding its
        # partial name, so a field's full name is its ancestors' names and its own joined with dots.
        # A <field> with no <value> (a group) sets nothing.
        values = {}
        pending = [(tree.getroot(), '')]
        while pending:  # document order, so a later entry for the same name wins
            element, prefix = pending.pop()
            if local(element.tag) == 'field' and element.get('name'):
                prefix = f'{prefix}.{element.get("name")}' if prefix else element.get('name')
                value_el = next((c for c in element if local(c.tag) == 'value'), None)
                if value_el is not None:
                    values[prefix] = value_el.text or ''
            pending.extend((child, prefix) for child in reversed(element))
        applied = 0
        for page in self.doc:
            for w in (page.widgets() or []):
                if w.field_type == fitz.PDF_WIDGET_TYPE_SIGNATURE or w.field_name not in values:
                    continue
                try:
                    w.field_value = self._field_answer(w, values[w.field_name], own_on_state=True)
                except ValueError as error:
                    if refused is not None:
                        refused.append((w.field_name, str(error)))
                    continue
                w.update()
                applied += 1
        return applied

    def watermark(self, text, **options):
        from watermark_tools import add_watermarks
        add_watermarks(self.doc, text, **options)

    @staticmethod
    def _stamp_text(page, point, text, **options):
        # point is in displayed (rotated) page coordinates; insert_text works in unrotated space.
        page.insert_text(fitz.Point(point) * page.derotation_matrix, text,
                         rotate=page.rotation, **options)

    def number_pages(self):
        for i, page in enumerate(self.doc):
            self._stamp_text(page, (page.rect.width / 2, page.rect.height - 20),
                             f'{i + 1} / {len(self.doc)}', fontsize=10)

    # Header/footer slots; templates may contain <page> <pages> <date> <filename>.
    HEADER_FOOTER_SLOTS = ['header-left', 'header-center', 'header-right',
                           'footer-left', 'footer-center', 'footer-right']

    def _range(self, first, last):
        total = len(self.doc)
        first = 0 if first is None else max(0, first)
        last = total - 1 if last is None else min(total - 1, last)
        return first, last

    def _place(self, page, text, band, align, size, color, font, margin):
        width = fitz.get_text_length(text, fontname=font, fontsize=size)
        if align == 'left':
            x = margin
        elif align == 'right':
            x = page.rect.width - margin - width
        else:
            x = (page.rect.width - width) / 2
        y = margin if band in ('header', 'top') else page.rect.height - margin
        self._stamp_text(page, (x, y), text, fontsize=size, fontname=font, color=color)

    @staticmethod
    def _require_stampable(text):
        # The built-in fonts stamp only printable Latin-1; anything else lands on
        # the page as a dot or another glyph, so refuse it before any page changes.
        if any(ord(c) < 32 or 0x7f <= ord(c) <= 0x9f or ord(c) > 255 for c in text):
            raise ValueError('Header, footer and Bates text currently supports Latin-1 characters only.')

    def apply_header_footer(self, slots, filename='', size=10, color=(0, 0, 0),
                            font='helv', margin=36, first=None, last=None):
        if not any((slots.get(k) or '').strip() for k in self.HEADER_FOOTER_SLOTS):
            raise ValueError('Enter text for at least one header or footer position.')
        first, last = self._range(first, last)
        total = len(self.doc)
        today = datetime.date.today().isoformat()
        def expand(template, index):
            return (template.replace('<page>', str(index + 1)).replace('<pages>', str(total))
                            .replace('<date>', today).replace('<filename>', filename))
        for template in (slots.get(k) or '' for k in self.HEADER_FOOTER_SLOTS):
            self._require_stampable(expand(template.strip(), first))
        for index in range(first, last + 1):
            page = self.doc[index]
            for slot in self.HEADER_FOOTER_SLOTS:
                template = (slots.get(slot) or '').strip()
                if not template:
                    continue
                band, align = slot.split('-')
                self._place(page, expand(template, index), band, align, size, color, font, margin)
        return last - first + 1

    BATES_POSITIONS = ['bottom-right', 'bottom-center', 'bottom-left',
                       'top-right', 'top-center', 'top-left']

    def bates_number(self, prefix='', suffix='', start=1, digits=6, position='bottom-right',
                     size=10, color=(0, 0, 0), font='helv', margin=36, first=None, last=None):
        if digits < 1:
            raise ValueError('Use at least one digit.')
        if position not in self.BATES_POSITIONS:
            raise ValueError('Unknown Bates position.')
        self._require_stampable(f'{prefix}{suffix}')
        first, last = self._range(first, last)
        band, align = position.split('-')
        counter = start
        for index in range(first, last + 1):
            label = f'{prefix}{counter:0{digits}d}{suffix}'
            counter += 1
            self._place(self.doc[index], label, band, align, size, color, font, margin)
        return counter  # next number, for continuing the sequence across documents

    def export_images(self, folder, dpi=144):
        for i, page in enumerate(self.doc):
            page.get_pixmap(dpi=dpi).save(str(Path(folder) / f'page-{i + 1:04d}.png'))

    def export_text(self, path):
        Path(path).write_text('\n\f\n'.join(p.get_text() for p in self.doc), encoding='utf-8')

    def export_docx(self, path):
        """Reconstruct editable paragraphs, runs, tables, images and page layout."""
        from pdf2docx import Converter
        if not any(p.get_text().strip() for p in self.doc):
            raise ValueError('This PDF has no text layer. Run OCR first for editable Word text.')
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'source.pdf'
            self.save(source)
            converter = Converter(str(source))
            try:
                converter.convert(str(path), multi_processing=False)
            finally:
                converter.close()

    def export_docx_text(self, path):
        from docx import Document
        out = Document()
        for i, page in enumerate(self.doc):
            if i:
                out.add_page_break()
            for block in page.get_text('blocks', sort=True):
                if block[6] == 0:
                    out.add_paragraph(block[4])
        out.save(path)

    def compare(self, other_path, output, password=''):
        other = PDF(other_path, password)
        try:
            left = '\n'.join(layout_text(p) for p in self.doc).splitlines()
            right = '\n'.join(layout_text(p) for p in other.doc).splitlines()
            result = difflib.HtmlDiff(wrapcolumn=80).make_file(
                left, right, fromdesc='Current document', todesc=html.escape(Path(other_path).name))
            Path(output).write_text(result, encoding='utf-8')
        finally:
            other.close()

    def ocr(self, indices, language='eng'):
        bundle = Path(getattr(sys, '_MEIPASS', Path(__file__).parent)) / 'tesseract'
        executable = bundle / 'tesseract.exe'
        environment = os.environ.copy()
        if executable.exists():
            environment['TESSDATA_PREFIX'] = str(bundle / 'tessdata')
        else:
            executable = shutil.which('tesseract')
            if not executable:
                hint = ('Use the bundled Windows release or install Tesseract.' if os.name == 'nt'
                        else 'Install it with your package manager, e.g. sudo apt install tesseract-ocr.')
                raise ValueError('Tesseract is missing. ' + hint)
        # A complete temporary result prevents partial changes if OCR fails.
        out = fitz.open()
        try:
            for i in range(len(self.doc)):
                if i not in indices:
                    out.insert_pdf(self.doc, from_page=i, to_page=i)
                    continue
                pix = self.doc[i].get_pixmap(dpi=200, alpha=False)
                with tempfile.TemporaryDirectory() as folder:
                    source = Path(folder) / 'scan.png'
                    target = Path(folder) / 'result'
                    pix.save(str(source))
                    result = subprocess.run([str(executable), str(source), str(target), '-l', language, 'pdf'],
                                            capture_output=True, timeout=120, env=environment,
                                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
                    if result.returncode:
                        raise ValueError(result.stderr.decode(errors='replace') or 'OCR failed.')
                    data = target.with_suffix('.pdf').read_bytes()
                with fitz.open(stream=data, filetype='pdf') as scanned:
                    out.insert_pdf(scanned)
            self.restore(out.tobytes())
        finally:
            out.close()


def sanitize_status(removed):
    """Status line for PDF.sanitize(): it names only what was removed."""
    total = removed['document'] + removed['pages']
    if not total:
        return 'Document metadata removed. No attached files found.'
    pinned = f" ({removed['pages']} pinned to pages)" if removed['pages'] else ''
    return f'Document metadata and {total} attached file(s) removed{pinned}.'


def images_to_pdf(paths, output):
    doc = fitz.open()
    try:
        for path in paths:
            with Image.open(path) as image:
                image = image.convert('RGB')
                data = io.BytesIO()
                image.save(data, format='PNG')
                w, h = image.size
            scale = min(595 / w, 842 / h)
            page = doc.new_page(width=w * scale, height=h * scale)
            page.insert_image(page.rect, stream=data.getvalue())
        if not len(doc):
            raise ValueError('Select at least one image.')
        doc.save(output)
    finally:
        doc.close()


def office_to_pdf(path, folder):
    executable = shutil.which('soffice')
    if not executable:
        candidate = Path(os.environ.get('PROGRAMFILES', 'C:/Program Files')) / 'LibreOffice/program/soffice.exe'
        executable = str(candidate) if candidate.exists() else None
    if not executable:
        raise ValueError('Office conversion requires LibreOffice installed separately.')
    with tempfile.TemporaryDirectory() as profile:
        result = subprocess.run([executable, '-env:UserInstallation=' + Path(profile).as_uri(),
                                 '--headless', '--convert-to', 'pdf', '--outdir', str(folder), str(path)],
                                capture_output=True, text=True, timeout=120)
    output = Path(folder) / (Path(path).stem + '.pdf')
    if result.returncode or not output.exists():
        raise ValueError(result.stderr or result.stdout or 'Conversion failed.')
    return output

