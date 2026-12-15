"""Desktop file pickers for Linux/WSL, with Tk's standard dialogs as fallback."""
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import tkinter as tk
from tkinter import filedialog as _tk, messagebox
from urllib.parse import unquote_to_bytes, urlsplit


_last_directory = None


def _backend():
    if not sys.platform.startswith('linux'):
        return None
    desktop = os.environ.get('XDG_CURRENT_DESKTOP', '').lower()
    names = ('kdialog', 'zenity') if 'kde' in desktop else ('zenity', 'kdialog')
    for name in names:
        executable = shutil.which(name)
        if executable:
            return name, executable
    return None


def _environment(backend):
    env = os.environ.copy()
    # Frozen Python libraries must not replace the helper's system libraries.
    if getattr(sys, 'frozen', False):
        original = env.get('LD_LIBRARY_PATH_ORIG')
        if original is None:
            env.pop('LD_LIBRARY_PATH', None)
        else:
            env['LD_LIBRARY_PATH'] = original
    # Tk uses X11, including XWayland. Match its window system for attachment.
    env.setdefault('GDK_BACKEND' if backend == 'zenity' else 'QT_QPA_PLATFORM',
                   'x11' if backend == 'zenity' else 'xcb')
    return env


def _run(command, parent, backend):
    """Wait modally while processing Tk events; use files to avoid pipe deadlocks."""
    held = False
    process = None
    try:
        if parent is not None:
            if not parent.tk.getboolean(parent.tk.call('tk', 'busy', 'status', parent._w)):
                parent.tk.call('tk', 'busy', 'hold', parent._w)
                held = True
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            process = subprocess.Popen(command, stdout=output, stderr=errors,
                                       env=_environment(backend))
            while process.poll() is None:
                if parent is not None:
                    try:
                        if not parent.winfo_exists():
                            return 1, ''
                        parent.update()
                    except tk.TclError:
                        return 1, ''  # the application was closed, not a picker failure
                try:
                    process.wait(timeout=.05)
                except subprocess.TimeoutExpired:
                    pass
            output.seek(0)
            return process.returncode, os.fsdecode(output.read())
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        if held:
            try:
                parent.tk.call('tk', 'busy', 'forget', parent._w)
            except tk.TclError:
                pass


def _filters(filetypes):
    result = []
    for label, patterns, *_ in filetypes:
        if isinstance(patterns, str):
            patterns = patterns.split()
        result.append((label.replace('|', ' ').replace('\n', ' '), ' '.join(patterns)))
    return result


def _command(backend, executable, kind, options, parent, separator):
    directory = options.get('initialdir') or _last_directory or str(Path.home())
    directory = os.path.abspath(os.path.expanduser(os.fspath(directory)))
    filename = options.get('initialfile', '')
    if kind == 'save' and not filename:
        filename = 'Untitled' + options.get('defaultextension', '')
    start = os.path.join(directory, filename) if filename else directory + os.sep
    title = options.get('title') or {'open': 'Open file', 'multiple': 'Open files',
                                     'save': 'Save as', 'directory': 'Choose folder'}[kind]
    filters = _filters(options.get('filetypes', ()))
    if backend == 'zenity':
        command = [executable, '--file-selection', '--modal', '--title=' + title,
                   '--filename=' + start, '--width=900', '--height=650']
        if parent is not None:
            command.append('--attach=' + str(parent.winfo_id()))
        if kind == 'multiple':
            command += ['--multiple', '--separator=' + separator]
        elif kind == 'save':
            command += ['--save', '--confirm-overwrite']
        elif kind == 'directory':
            command.append('--directory')
        if kind != 'directory':
            command += ['--file-filter=' + label + ' | ' + patterns for label, patterns in filters]
        return command
    command = [executable, '--title', title]
    if parent is not None:
        command += ['--attach', str(parent.winfo_id())]
    operation = {'open': '--getopenfilename', 'multiple': '--getopenurl',
                 'save': '--getsavefilename', 'directory': '--getexistingdirectory'}[kind]
    command += [operation, start]
    if filters and kind != 'directory':
        command.append(' | '.join(label + ' (' + patterns + ')' for label, patterns in filters))
    if kind == 'multiple':
        # URL output percent-encodes control characters, so newline is unambiguous.
        command += ['--multiple', '--separate-output']
    return command


def _paths(output, backend, kind, separator):
    output = output.removesuffix('\n')  # preserve whitespace in actual filenames
    if not output:
        return ()
    if kind == 'multiple' and backend == 'kdialog':
        result = []
        for value in output.split('\n'):
            url = urlsplit(value)
            if url.scheme != 'file' or url.netloc not in ('', 'localhost'):
                raise ValueError('The file picker returned a non-local file')
            result.append(os.fsdecode(unquote_to_bytes(url.path)))
    else:
        result = output.split(separator) if kind == 'multiple' else [output]
    if any(not path or '\0' in path or not os.path.isabs(path) for path in result):
        raise ValueError('The file picker returned an invalid path')
    return tuple(result)


def _choose(kind, options):
    global _last_directory
    parent = options.get('parent') or getattr(tk, '_default_root', None)
    fallback = {'open': _tk.askopenfilename, 'multiple': _tk.askopenfilenames,
                'save': _tk.asksaveasfilename, 'directory': _tk.askdirectory}[kind]
    backend = _backend()
    if backend is None:
        return fallback(**options)
    name, executable = backend
    # Unlike a fixed pipe/newline separator, this also handles unusual filenames.
    separator = 'OpenPDF-' + secrets.token_hex(16)
    command = _command(name, executable, kind, options, parent, separator)
    try:
        code, output = _run(command, parent, name)
        if code == 1:
            return () if kind == 'multiple' else ''  # Cancel never opens another dialog.
        if code != 0:
            raise OSError('Desktop file picker could not run')
        paths = _paths(output, name, kind, separator)
    except (OSError, ValueError):
        return fallback(**options)
    if not paths:
        return () if kind == 'multiple' else ''
    if kind == 'save':
        path = paths[0]
        extension = options.get('defaultextension', '')
        if extension and not Path(path).suffix:
            path += extension if extension.startswith('.') else '.' + extension
            # The helper confirmed its original path, not this extended target.
            if os.path.exists(path) and not messagebox.askyesno(
                    'Replace file?', f'{Path(path).name} already exists. Replace it?',
                    parent=parent, default='no'):
                return ''
        paths = (path,)
    _last_directory = paths[0] if kind == 'directory' else os.path.dirname(paths[0])
    return paths if kind == 'multiple' else paths[0]


def askopenfilename(**options):
    return _choose('open', options)


def askopenfilenames(**options):
    return _choose('multiple', options)


def asksaveasfilename(**options):
    return _choose('save', options)


def askdirectory(**options):
    return _choose('directory', options)
