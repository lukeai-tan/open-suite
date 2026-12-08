"""Persistent local version history for PDF documents, keyed by file path.

Snapshots live under a per-user directory (never next to the document and never
uploaded). Each tracked document gets a folder named from a hash of its absolute
path, holding the snapshot PDFs plus an index.json of metadata.

index.json is replaced whole, never rewritten in place, so a full disk leaves the
previous index intact. An index with malformed contents (cut short by an older
build) is kept aside and the list is rebuilt from the snapshot files. Read errors
propagate without modifying the index.

Saving a version when nothing changed since the newest one adds nothing.
Saving a state that an older version holds adds a new entry, dated now, that
shares that version's file instead of writing another copy. Records carry a
content ``key`` and the ``file`` they point at (old records have neither and
point at their own id). Each document keeps at most LIMIT snapshot files, aged
by their newest entry; saving one more removes the oldest, and the dialog says
so first. Beyond LIMIT entries, the oldest entry whose file a newer entry
still points at goes first: that removes no saved state.
Records also hold the document's full ``path``, so the history of a file that
was moved or deleted can be found again (``orphans``) and cleared.
"""
from pathlib import Path
import hashlib
import hmac
import json
import os
import re
import tempfile
import time
import uuid

import fitz

LIMIT = 20  # versions kept per document; saving one more removes the oldest


def history_root():
    override = os.environ.get('OPENPDF_HISTORY_DIR')
    return Path(override) if override else Path.home() / '.openpdf' / 'history'


def _doc_dir(path):
    key = hashlib.sha256(str(Path(path).resolve()).encode('utf-8')).hexdigest()[:16]
    return history_root() / key


def _index_file(doc_dir):
    return doc_dir / 'index.json'


def _record_file(doc_dir, record):
    return doc_dir / f"{record.get('file') or record['id']}.pdf"


def _load_index(doc_dir):
    try:
        data = json.loads(_index_file(doc_dir).read_bytes().decode('utf-8'))
        if isinstance(data, list):
            return data
    except FileNotFoundError:
        if not any(doc_dir.glob('*.pdf')):
            return []
    except ValueError:
        pass
    return _rebuild_index(doc_dir)


def _salvage(file):
    """The whole records that a damaged index still holds, by id."""
    try:
        text = file.read_bytes().decode('utf-8', 'replace')
    except OSError:
        return {}
    decoder, found = json.JSONDecoder(), {}
    start = text.find('{')
    while start != -1:
        try:
            record, end = decoder.raw_decode(text, start)
        except ValueError:
            break  # the record that was cut short
        if isinstance(record, dict) and isinstance(record.get('id'), str):
            found[record['id']] = record
        start = text.find('{', end)
    return found


def _rebuild_index(doc_dir):
    """List the snapshot files when index.json is malformed or missing, with
    the details any damaged index still holds. The damaged file is renamed to
    index.json.unreadable-<time> and kept; only if it cannot be renamed does
    the next save replace it, with this full list."""
    file = _index_file(doc_dir)
    kept = sorted(doc_dir.glob('index.json.unreadable-*'))
    if file.exists():
        aside = doc_dir / f"index.json.unreadable-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        try:
            os.rename(file, aside)
            kept.append(aside)
        except OSError:
            kept.append(file)
    known = {}
    for damaged in kept:  # oldest first, so the newest copy of a record wins
        known.update(_salvage(damaged))
    index = []
    for pdf in doc_dir.glob('*.pdf'):
        shared = [r for r in known.values() if _record_file(doc_dir, r) == pdf]
        if shared:
            index.extend(shared)
            continue
        try:
            with fitz.open(pdf) as doc:
                pages = len(doc)
        except Exception:
            pages = 0
        stat = pdf.stat()
        record = {'id': pdf.stem, 'created': stat.st_mtime, 'label': '',
                  'source': '', 'pages': pages, 'bytes': stat.st_size}
        index.append(record)
    index.sort(key=lambda r: r.get('created', 0))
    if not file.exists():
        try:
            _save_index(doc_dir, index)
        except OSError:
            pass  # rebuilt again next time
    return index


def _write_atomic(target, data):
    # Write beside the target, then rename over it: a full disk or a crash
    # leaves the previous file whole instead of cut short.
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix='.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _save_index(doc_dir, index):
    _write_atomic(_index_file(doc_dir), json.dumps(index, indent=2).encode('utf-8'))


# The trailer's /ID: two strings, each written as <hex> or as a (literal) with escapes.
_PDF_STRING = rb'(?:<[0-9A-Fa-f\s]*>|\((?:\\.|[^\\()])*\))'
_TRAILER_ID = re.compile(rb'/ID\s*\[\s*' + _PDF_STRING + rb'\s*' + _PDF_STRING + rb'\s*\]', re.S)


def content_key(data, secret=''):
    """A fingerprint of a PDF that ignores the trailer /ID, which PyMuPDF
    renews on every save of an unchanged document. With ``secret`` (the
    document's password) it is an HMAC, so the index does not hold a plain
    fingerprint of a protected document."""
    start = data.rfind(b'trailer')
    head, tail = (memoryview(data)[:start], bytes(data[start:])) if start != -1 else (memoryview(data), b'')
    tail = _TRAILER_ID.sub(b'/ID[<><>]', tail, count=1)
    digest = hmac.new(secret.encode('utf-8'), digestmod=hashlib.sha256) if secret else hashlib.sha256()
    digest.update(head)
    digest.update(tail)
    return digest.hexdigest()


def _stored(doc_dir, index):
    """Records whose snapshot file exists, oldest first."""
    valid = [r for r in index if _record_file(doc_dir, r).exists()]
    return sorted(valid, key=lambda r: r.get('created', 0))


def _remove_unreferenced(doc_dir, kept, removed):
    used = {_record_file(doc_dir, r) for r in kept}
    for record in removed:
        file = _record_file(doc_dir, record)
        if file not in used:
            file.unlink(missing_ok=True)


def _over_limit(doc_dir, stored, room):
    """The records to remove so that at most ``room`` snapshot files remain.
    The limit counts files, the versions actually kept: records sharing a file
    (written by earlier builds) go together, aged by their newest record."""
    newest = {}
    for record in stored:  # oldest first, so the newest record sets each file's age
        newest[_record_file(doc_dir, record)] = record.get('created', 0)
    files = sorted(newest, key=newest.get)
    drop = set(files[:max(0, len(files) - max(0, room))])
    return [r for r in stored if _record_file(doc_dir, r) in drop]


def _extra_entries(doc_dir, records, limit):
    """Beyond ``limit`` entries (``records`` oldest first), the oldest whose file
    a newer entry still points at: dropping them removes no saved state."""
    extra = len(records) - max(1, limit)
    if extra <= 0:
        return []
    newest = {_record_file(doc_dir, r): r for r in records}
    return [r for r in records if newest[_record_file(doc_dir, r)] is not r][:extra]


def next_removal(path, limit=LIMIT):
    """The versions that saving one more distinct version of ``path`` would remove."""
    doc_dir = _doc_dir(path)
    stored = _stored(doc_dir, _load_index(doc_dir))
    return _over_limit(doc_dir, stored, max(1, limit) - 1)


def save_version(path, data, label='', key=None, limit=LIMIT, confirm=None):
    """Record a version of ``path``. When nothing changed since the newest
    version, nothing is recorded or removed, and a copy of that record is
    returned with ``unchanged`` set. When an older version holds this state, a
    new record dated now shares its file (``same_as`` names that version, and
    ``replaced`` is True when the limit on entries dropped its older entry);
    no file is written or removed. Otherwise, beyond ``limit`` files the oldest
    go; with ``confirm``, it is called first with the records that would go and
    nothing is saved (None is returned) unless it returns True. With a ``key``,
    ``data`` may be a function, called only when the content is new (an
    encrypted snapshot is slow to make)."""
    if callable(data) and key is None:
        data = data()
    if not callable(data) and not data:
        raise ValueError('Nothing to snapshot yet.')
    doc_dir = _doc_dir(path)
    doc_dir.mkdir(parents=True, exist_ok=True)
    index = _load_index(doc_dir)
    plain = key is None
    if plain:
        key = content_key(data)
    stored = _stored(doc_dir, index)
    match = None
    for record in reversed(stored):  # newest first
        known = record.get('key')
        if known is None and plain and record.get('bytes') == len(data):
            # Saved before keys existed: fingerprint it once, only when the size matches.
            try:
                known = record['key'] = content_key(_record_file(doc_dir, record).read_bytes())
            except OSError:
                continue
            if known == key:
                try:
                    _save_index(doc_dir, index)  # keep the fingerprint
                except OSError:
                    pass
        if known == key:
            match = record
            break
    if match is not None and match is stored[-1]:
        return dict(match, unchanged=True)
    version_id = time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:6]
    written = None
    if match is not None:
        # Back to a state an older version holds: a new entry, dated now, sharing
        # its file. That file's age is now this entry's, so it is not the next to go.
        removed = []
        record = {'id': version_id, 'created': time.time(), 'label': label.strip(),
                  'source': Path(path).name, 'path': str(Path(path).resolve()),
                  'pages': match.get('pages', 0), 'bytes': match.get('bytes', 0), 'key': key,
                  'file': match.get('file') or match['id']}
    else:
        removed = _over_limit(doc_dir, stored, max(1, limit) - 1)
        if confirm is not None and not confirm(removed):
            return None
        if callable(data):
            data = data()
            if not data:
                raise ValueError('Nothing to snapshot yet.')
        written = doc_dir / f'{version_id}.pdf'
        _write_atomic(written, data)
        try:
            with fitz.open(stream=data, filetype='pdf') as doc:
                pages = len(doc)
        except Exception:
            pages = 0
        record = {'id': version_id, 'created': time.time(), 'label': label.strip(),
                  'source': Path(path).name, 'path': str(Path(path).resolve()), 'pages': pages,
                  'bytes': len(data), 'key': key, 'file': version_id}
    left = [r for r in stored if not any(r is gone for gone in removed)] + [record]
    removed = removed + _extra_entries(doc_dir, left, limit)
    kept = [r for r in index if not any(r is gone for gone in removed)] + [record]
    try:
        _save_index(doc_dir, kept)
    except BaseException:
        if written is not None:
            written.unlink(missing_ok=True)
        raise
    _remove_unreferenced(doc_dir, kept, removed)
    if match is not None:
        return dict(record, same_as=dict(match), replaced=any(r is match for r in removed))
    return record


def remember_path(path):
    """Record ``path`` in a history saved before paths were recorded, so it is
    not later mistaken for the history of a moved or deleted file."""
    doc_dir = _doc_dir(path)
    index = _load_index(doc_dir)
    if index and any('path' not in r for r in index):
        for record in index:
            record.setdefault('path', str(Path(path).resolve()))
        _save_index(doc_dir, index)


def list_versions(path):
    doc_dir = _doc_dir(path)
    return list(reversed(_stored(doc_dir, _load_index(doc_dir))))


def shared_files(path):
    """How many listed versions point at each snapshot file."""
    doc_dir = _doc_dir(path)
    counts = {}
    for record in _stored(doc_dir, _load_index(doc_dir)):
        name = _record_file(doc_dir, record).name
        counts[name] = counts.get(name, 0) + 1
    return counts


def usage(path):
    """Versions listed for ``path`` and the bytes its history folder holds."""
    doc_dir = _doc_dir(path)
    return len(list_versions(path)), _folder_bytes(doc_dir)


def _folder_bytes(doc_dir):
    return sum(f.stat().st_size for f in doc_dir.glob('*.pdf')) if doc_dir.is_dir() else 0


def version_file(path, version_id):
    doc_dir = _doc_dir(path)
    for record in _load_index(doc_dir):
        if record.get('id') == version_id:
            return _record_file(doc_dir, record)
    return doc_dir / f'{version_id}.pdf'


def read_version(path, version_id):
    file = version_file(path, version_id)
    if not file.exists():
        raise ValueError('That version is no longer available.')
    return file.read_bytes()


def delete_version(path, version_id):
    doc_dir = _doc_dir(path)
    index = _load_index(doc_dir)
    removed = [r for r in index if r['id'] == version_id]
    kept = [r for r in index if r['id'] != version_id]
    _save_index(doc_dir, kept)
    _remove_unreferenced(doc_dir, kept, removed)


def _clear(doc_dir):
    # Snapshots first: if this stops part-way the index lists only what remains.
    for file in doc_dir.glob('*.pdf'):
        file.unlink(missing_ok=True)
    _index_file(doc_dir).unlink(missing_ok=True)
    try:
        doc_dir.rmdir()
    except OSError:
        pass


def clear_history(path):
    """Delete every saved version of ``path``."""
    _clear(_doc_dir(path))


def orphans(exclude=None):
    """Histories whose document is no longer at its recorded path, plus those
    saved before paths were recorded (``path`` is None for them)."""
    root = history_root()
    if not root.is_dir():
        return []
    skip = _doc_dir(exclude) if exclude else None
    found = []
    for doc_dir in sorted(root.iterdir()):
        if not doc_dir.is_dir() or doc_dir == skip:
            continue
        index = _load_index(doc_dir)
        paths = [r['path'] for r in index if r.get('path')]
        doc = paths[-1] if paths else None
        if doc and Path(doc).exists():
            continue
        size = _folder_bytes(doc_dir)
        if not index and not size:
            continue
        found.append({'folder': doc_dir.name, 'path': doc,
                      'source': index[-1].get('source', '') if index else '',
                      'versions': len(_stored(doc_dir, index)), 'bytes': size})
    return found


def clear_orphan(folder):
    """Delete the history folder ``folder`` named by ``orphans``."""
    doc_dir = history_root() / folder
    if Path(folder).name != folder or folder in ('', '.', '..') or not doc_dir.is_dir():
        raise ValueError('That history is no longer there.')
    _clear(doc_dir)
