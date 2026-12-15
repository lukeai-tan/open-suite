"""Desktop picker contracts, cancellation and real Tk modal event processing."""
import os
from pathlib import Path, PurePosixPath
import posixpath
import subprocess
import sys
import tempfile
import tkinter as tk
import unittest
from unittest.mock import patch

import file_dialogs as dialogs


class PickerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.folder = Path(self.directory.name)
        self.addCleanup(setattr, dialogs, '_last_directory', dialogs._last_directory)
        dialogs._last_directory = None
        self.backend = patch.object(dialogs, '_backend', return_value=('zenity', '/usr/bin/zenity'))
        self.backend.start()
        self.addCleanup(self.backend.stop)
        # No display, installed helper or host credentials are needed here.
        self.parent = patch.object(dialogs.tk, '_default_root', None)
        self.parent.start()
        self.addCleanup(self.parent.stop)

    def test_backend_uses_kde_preference_and_gtk_elsewhere(self):
        self.backend.stop()
        with patch.object(dialogs.sys, 'platform', 'linux'), \
                patch.object(dialogs.shutil, 'which', side_effect=lambda name: '/usr/bin/' + name), \
                patch.dict(os.environ, {'XDG_CURRENT_DESKTOP': 'KDE'}):
            self.assertEqual(dialogs._backend()[0], 'kdialog')
            with patch.dict(os.environ, {'XDG_CURRENT_DESKTOP': 'GNOME'}):
                self.assertEqual(dialogs._backend()[0], 'zenity')
            with patch.object(dialogs.shutil, 'which', return_value=None):
                self.assertIsNone(dialogs._backend())
        with patch.object(dialogs.sys, 'platform', 'win32'), \
                patch.object(dialogs.shutil, 'which') as search:
            self.assertIsNone(dialogs._backend())
            search.assert_not_called()

    def test_standard_dialogs_remain_the_fallback_for_all_operations(self):
        for method in ('askopenfilename', 'askopenfilenames', 'asksaveasfilename', 'askdirectory'):
            with self.subTest(method=method), patch.object(dialogs, '_backend', return_value=None), \
                    patch.object(dialogs._tk, method, return_value='selection') as fallback:
                self.assertEqual(getattr(dialogs, method)(title='Choose something'), 'selection')
                fallback.assert_called_once_with(title='Choose something')

    def test_gtk_keeps_filters_title_and_filename_as_literal_arguments(self):
        selected = str(self.folder / "a | $(touch nope) 'quoted' 中文.pdf ")
        with patch.object(dialogs, '_run', return_value=(0, selected + '\n')) as run:
            result = dialogs.askopenfilename(title='Pick PDF', initialdir=str(self.folder),
                                            filetypes=[('PDF', '*.pdf'), ('Images', ('*.png', '*.jpg'))])
        self.assertEqual(result, selected)
        command, parent, backend = run.call_args.args
        self.assertIn('--filename=' + str(self.folder) + os.sep, command)
        self.assertIn('--title=Pick PDF', command)
        self.assertIn('--file-filter=PDF | *.pdf', command)
        self.assertIn('--file-filter=Images | *.png *.jpg', command)
        self.assertIsNone(parent)
        self.assertEqual(backend, 'zenity')

    def test_multiple_paths_keep_newlines_pipes_and_selection_order(self):
        paths = (str(self.folder / 'one\nfile|.pdf'), str(self.folder / 'two spaces.pdf '))
        def select(command, parent, backend):
            separator = next(arg.split('=', 1)[1] for arg in command if arg.startswith('--separator='))
            return 0, separator.join(paths) + '\n'
        with patch.object(dialogs, '_run', side_effect=select):
            self.assertEqual(dialogs.askopenfilenames(), paths)

    def test_cancel_never_falls_back_or_changes_last_directory(self):
        for method in ('askopenfilename', 'askopenfilenames', 'asksaveasfilename', 'askdirectory'):
            with self.subTest(method=method), patch.object(dialogs, '_run', return_value=(1, '')), \
                    patch.object(dialogs._tk, method) as fallback:
                self.assertFalse(getattr(dialogs, method)())
                fallback.assert_not_called()
                self.assertIsNone(dialogs._last_directory)

    def test_helper_failure_falls_back_and_keeps_options(self):
        for outcome in (OSError('missing executable'), (2, ''), (0, 'invalid relative path\n')):
            arguments = {'side_effect': outcome} if isinstance(outcome, Exception) else {'return_value': outcome}
            with self.subTest(outcome=outcome), patch.object(dialogs, '_run', **arguments), \
                    patch.object(dialogs._tk, 'askopenfilename', return_value='fallback') as fallback:
                self.assertEqual(dialogs.askopenfilename(title='Open'), 'fallback')
                fallback.assert_called_once_with(title='Open')

    def test_folder_selection_and_next_picker_remember_the_selected_directory(self):
        with patch.object(dialogs, '_run', return_value=(0, str(self.folder) + '\n')) as run:
            self.assertEqual(dialogs.askdirectory(), str(self.folder))
            self.assertIn('--directory', run.call_args.args[0])
        selected = str(self.folder / 'chosen.pdf')
        with patch.object(dialogs, '_run', return_value=(0, selected + '\n')) as run:
            self.assertEqual(dialogs.askopenfilename(), selected)
            self.assertIn('--filename=' + str(self.folder) + os.sep, run.call_args.args[0])
        other = str(self.folder / 'different')
        with patch.object(dialogs, '_run', return_value=(0, selected + '\n')) as run:
            dialogs.askopenfilename(initialdir=other)
            self.assertIn('--filename=' + other + os.sep, run.call_args.args[0])

    def test_save_adds_extension_and_confirms_the_actual_extended_target(self):
        target = self.folder / 'report.pdf'
        target.write_text('keep me')
        with patch.object(dialogs, '_run', return_value=(0, str(self.folder / 'report') + '\n')) as run, \
                patch.object(dialogs.messagebox, 'askyesno', return_value=False) as confirm:
            self.assertEqual(dialogs.asksaveasfilename(defaultextension='.pdf'), '')
            command = run.call_args.args[0]
            self.assertIn('--save', command)
            self.assertIn('--confirm-overwrite', command)
            self.assertTrue(any(arg.endswith('Untitled.pdf') for arg in command))
            confirm.assert_called_once()
            self.assertEqual(confirm.call_args.kwargs['default'], 'no')
        self.assertEqual(target.read_text(), 'keep me')
        with patch.object(dialogs, '_run', return_value=(0, str(self.folder / 'report') + '\n')), \
                patch.object(dialogs.messagebox, 'askyesno', return_value=True):
            self.assertEqual(dialogs.asksaveasfilename(defaultextension='.pdf'), str(target))

    def test_save_does_not_change_explicit_extension_or_duplicate_overwrite_prompt(self):
        target = self.folder / 'chosen.txt'
        target.write_text('original')
        with patch.object(dialogs, '_run', return_value=(0, str(target) + '\n')), \
                patch.object(dialogs.messagebox, 'askyesno') as confirm:
            self.assertEqual(dialogs.asksaveasfilename(defaultextension='.pdf'), str(target))
            confirm.assert_not_called()

    def test_kde_operations_use_qt_filters_and_decode_local_multiple_urls(self):
        # This mocks a Linux helper, even when the tests run on Windows.
        folder = PurePosixPath('/tmp/openpdf-picker')
        options = {'initialdir': str(folder), 'filetypes': [('PDF', '*.pdf')]}
        paths = (folder / 'file with space.pdf', folder / 'line\nbreak #.pdf')
        output = '\n'.join(path.as_uri() for path in paths) + '\n'
        with patch.object(dialogs.os, 'path', posixpath):
            for kind, option in [('open', '--getopenfilename'), ('save', '--getsavefilename'),
                                 ('directory', '--getexistingdirectory'), ('multiple', '--getopenurl')]:
                with self.subTest(kind=kind):
                    command = dialogs._command('kdialog', '/usr/bin/kdialog', kind,
                                               options, None, 'unused')
                    self.assertIn(option, command)
                    if kind != 'directory':
                        self.assertIn('PDF (*.pdf)', command)
            with patch.object(dialogs, '_backend', return_value=('kdialog', '/usr/bin/kdialog')), \
                    patch.object(dialogs, '_run', return_value=(0, output)) as run:
                self.assertEqual(dialogs.askopenfilenames(**options), tuple(map(str, paths)))
                self.assertIn('--multiple', run.call_args.args[0])
                self.assertIn('--separate-output', run.call_args.args[0])
        for value in ('https://example.org/file.pdf\n', 'file://remotehost/file.pdf\n'):
            with self.assertRaisesRegex(ValueError, 'non-local'):
                dialogs._paths(value, 'kdialog', 'multiple', 'unused')

    def test_frozen_helpers_use_system_libraries_without_changing_parent_environment(self):
        with patch.object(dialogs.sys, 'frozen', True, create=True), \
                patch.dict(os.environ, {'LD_LIBRARY_PATH': '/bundle', 'LD_LIBRARY_PATH_ORIG': '/system'}):
            self.assertEqual(dialogs._environment('zenity')['LD_LIBRARY_PATH'], '/system')
            self.assertEqual(os.environ['LD_LIBRARY_PATH'], '/bundle')
        with patch.object(dialogs.sys, 'frozen', True, create=True), patch.dict(os.environ, {}, clear=True):
            os.environ['LD_LIBRARY_PATH'] = '/bundle'
            self.assertNotIn('LD_LIBRARY_PATH', dialogs._environment('kdialog'))


class ModalRunnerTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f'no Tk display: {error}')
        self.root.update()
        self.addCleanup(self.root.destroy)

    def test_wait_processes_timers_blocks_controls_and_releases_busy_overlay(self):
        observed = []
        self.root.after(1, lambda: observed.append(
            self.root.tk.getboolean(self.root.tk.call('tk', 'busy', 'status', self.root._w))))
        result = dialogs._run([sys.executable, '-c',
                              'import sys, time; time.sleep(.2); sys.stdout.buffer.write(b"selected\\n")'],
                              self.root, 'zenity')
        self.assertEqual(result, (0, 'selected\n'))
        self.assertEqual(observed, [True])
        self.assertFalse(self.root.tk.getboolean(self.root.tk.call('tk', 'busy', 'status', self.root._w)))

    def test_launch_failure_releases_overlay_and_preserves_existing_busy_state(self):
        with patch.object(dialogs.subprocess, 'Popen', side_effect=OSError('cannot launch')):
            with self.assertRaises(OSError):
                dialogs._run(['helper'], self.root, 'zenity')
        self.assertFalse(self.root.tk.getboolean(self.root.tk.call('tk', 'busy', 'status', self.root._w)))
        self.root.tk.call('tk', 'busy', 'hold', self.root._w)
        try:
            result = dialogs._run([sys.executable, '-c', 'pass'], self.root, 'zenity')
            self.assertEqual(result, (0, ''))
            self.assertTrue(self.root.tk.getboolean(self.root.tk.call('tk', 'busy', 'status', self.root._w)))
        finally:
            self.root.tk.call('tk', 'busy', 'forget', self.root._w)


class AppSelectionTests(unittest.TestCase):
    def test_open_cancel_and_discard_refusal_do_not_replace_document(self):
        from app import App
        from types import SimpleNamespace
        app = SimpleNamespace(confirm_discard=lambda: True, load=unittest.mock.Mock())
        with patch('app.fd.askopenfilename', return_value='') as chooser:
            App.open(app)
            self.assertIs(chooser.call_args.kwargs['parent'], app)
            app.load.assert_not_called()
        app.confirm_discard = lambda: False
        with patch('app.fd.askopenfilename') as chooser:
            App.open(app)
            chooser.assert_not_called()


if __name__ == '__main__':
    unittest.main()
