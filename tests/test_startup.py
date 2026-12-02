"""Execute the Windows launcher with optional calendar and pip unavailable."""

import os
from pathlib import Path
import subprocess
import tempfile
from unittest import TestCase, skipUnless


class StartupTests(TestCase):
    @skipUnless(os.name == 'nt', 'Windows batch launcher')
    def test_missing_optional_calendar_starts_real_gui_without_install_or_network(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix='startup-test-', dir=root / '.codex-tmp') as temporary:
            folder = Path(temporary)
            (folder / 'start_app.bat').write_bytes((root / 'start_app.bat').read_bytes())
            (folder / 'requirements.txt').write_bytes((root / 'requirements.txt').read_bytes())
            (folder / 'sitecustomize.py').write_text('''
import importlib.abc
import sys
import socket
class NoOptionalOrPip(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in ('chinese_calendar', 'pip'):
            raise ModuleNotFoundError('Optional calendar/pip deliberately unavailable')
sys.meta_path.insert(0, NoOptionalOrPip())
def no_network(*args, **kwargs):
    raise AssertionError('Network forbidden in startup test')
socket.socket.connect = no_network
socket.socket.connect_ex = no_network
''', encoding='utf-8')
            (folder / 'app.py').write_text('''
import sys
from pathlib import Path
from datetime import datetime
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import app
import translation_estimate as cost
assert cost.calendar_workday is None
assert cost.billing_periods(datetime(2026, 11, 30, 10))[0] == ['idle', 'peak']
with patch.object(app, 'get_ui_settings', return_value={}), patch.object(app, 'set_ui_settings'), \\
     patch.object(app, 'scan_map', side_effect=AssertionError('No map scan')):
    window = app.TranslationTool()
    window.withdraw()
    window.update_idletasks()
    for callback in window.tk.splitlist(window.tk.call('after', 'info')):
        window.tk.call('after', 'cancel', callback)
    window.destroy()
print('GUI_STARTUP_WITHOUT_CALENDAR_OK')
''', encoding='utf-8')
            environment = dict(os.environ, PYTHONPATH=str(folder), PYTHONDONTWRITEBYTECODE='1',
                               LOCALAPPDATA=str(folder / 'local-data'))
            result = subprocess.run(['cmd.exe', '/d', '/c', 'start_app.bat'], cwd=folder,
                                    env=environment, capture_output=True, text=True, encoding='utf-8',
                                    errors='replace', input='', timeout=35)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('GUI_STARTUP_WITHOUT_CALENDAR_OK', result.stdout)
            self.assertNotIn('Installing project dependencies', result.stdout)
