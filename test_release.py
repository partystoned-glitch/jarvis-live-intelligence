"""Local structure, protocol and privacy-boundary checks, not a live HA test."""
import ast
import json
from pathlib import Path
import unittest
import prepare_repository

ROOT = Path(__file__).parent
COMP = ROOT / 'custom_components' / 'jarvis_live'

class ReleaseTests(unittest.TestCase):
    def test_metadata(self):
        manifest = json.loads((COMP/'manifest.json').read_text())
        self.assertEqual(manifest['domain'], 'jarvis_live')
        self.assertEqual(manifest['version'], '0.1.11')
        self.assertEqual(json.loads((ROOT/'hacs.json').read_text())['homeassistant'], '2026.11.0')
        self.assertTrue(manifest['config_flow'])
        self.assertIn('BACKEND_VERSION = "0.1.11"', (COMP/'const.py').read_text())

    def test_repository_preparation(self):
        manifest = prepare_repository.prepare('example-owner/jarvis-live')
        self.assertEqual(manifest['issue_tracker'], 'https://github.com/example-owner/jarvis-live/issues')
        self.assertEqual(manifest['codeowners'], ['@example-owner'])
        for invalid in ('https://github.com/a/b', '../b', 'a/..', 'a/b/c', 'a/b.git', 'a-/b'):
            with self.assertRaises(ValueError):
                prepare_repository.prepare(invalid)

    def test_compile(self):
        for p in COMP.rglob('*.py'):
            compile(p.read_text(), str(p), 'exec')
        for p in COMP.rglob('*.json'):
            json.loads(p.read_text())

    def test_protocol_surface(self):
        tree = ast.Module(body=ast.parse((COMP/'__init__.py').read_text()).body + ast.parse((COMP/'mail_runtime.py').read_text()).body, type_ignores=[])
        commands = []
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == 'websocket_command':
                for arg in n.args:
                    if isinstance(arg, ast.Dict):
                        commands.extend(v.value for v in arg.values if isinstance(v, ast.Constant) and isinstance(v.value,str))
        self.assertEqual(set(commands), {'jarvis_live/status', 'jarvis_live/research', 'jarvis_live/memory_status', 'jarvis_live/memory_search', 'jarvis_live/memory_clear', 'jarvis_live/contacts_status', 'jarvis_live/contacts_search', 'jarvis_live/contacts_refresh', 'jarvis_live/mail_list', 'jarvis_live/mail_read', 'jarvis_live/mail_attachment', 'jarvis_live/mail_reply', 'jarvis_live/mail_action'})

    def test_readonly_scopes(self):
        tree = ast.parse((COMP/'const.py').read_text())
        scopes = next(ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign) and any(isinstance(t,ast.Name) and t.id=='SCOPES' for t in n.targets))
        self.assertEqual(scopes, {f'https://www.googleapis.com/auth/{s}.readonly' for s in ('gmail','calendar','drive')})

    def test_no_execution_or_updater_endpoint(self):
        banned = {'subprocess','os','exec','eval','compile','__import__','importlib','pickle','marshal'}
        for p in COMP.rglob('*.py'):
            tree = ast.parse(p.read_text())
            for n in ast.walk(tree):
                if isinstance(n, ast.Import):
                    self.assertFalse(any(a.name.split('.')[0] in banned for a in n.names))
                if isinstance(n, ast.ImportFrom):
                    self.assertNotIn((n.module or '').split('.')[0], banned)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name):
                    self.assertNotIn(n.func.id, banned)

if __name__ == '__main__': unittest.main()
