"""Resolve Windows tools from fixtures without running any of their contents."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "windows/app"))
import winproc
sys.path.pop(0)

PE = b'MZ' + bytes(58) + (64).to_bytes(4, 'little') + b'PE\0\0'
NPM = "@anthropic-ai/claude-code"


class Discovery(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / '测试 账号'
        self.cwd = self.home / 'WBClaude'
        self.cwd.mkdir(parents=True)
        self.env = dict(LOCALAPPDATA=str(self.home / 'Local'), APPDATA=str(self.home / 'Roaming'),
                        ProgramFiles=str(self.home / 'Program Files'))
        self.prefix = self.home / 'Roaming/npm'
        self.package = self.prefix / 'node_modules' / NPM

    def put(self, path, content=PE):
        path = self.home / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return str(path)

    def manifest(self, entry, name=NPM, **kw):
        self.put(self.package / 'package.json',
                 json.dumps(dict(name=name, bin={'claude': entry}, **kw)).encode())

    def find(self, name='claude'):
        with patch.object(winproc.subprocess, 'Popen', side_effect=AssertionError("Unexpected process")):
            return winproc._find(name, self.env, self.home, self.cwd)

    def test_fresh_install_locations(self):
        path = self.put('Local/Microsoft/WinGet/Packages/Anthropic.ClaudeCode_Microsoft.Winget.Source_8wekyb3d8bbwe/claude.exe')
        self.assertEqual(self.find(), path)
        link = self.put('Local/Microsoft/WinGet/Links/claude.exe')
        self.assertEqual(self.find(), link)
        official = self.put('.local/bin/claude.exe')
        self.assertEqual(self.find(), official)
        ollama = self.put('Local/Programs/Ollama/ollama.exe')
        self.assertEqual(self.find('ollama'), ollama)

    def test_custom_ollama_directory_from_updated_user_path(self):
        ollama = self.put('Custom Ollama/ollama.exe')
        self.env['PATH'] = ''
        with patch.object(winproc, 'WINDOWS', True), patch.object(winproc.os, 'environ', self.env), \
                patch.object(winproc, '_installed_path', return_value=str(Path(ollama).parent)), \
                patch.object(Path, 'home', return_value=self.home):
            self.assertEqual(winproc.binary('ollama'), ollama)
            self.assertEqual(self.env['PATH'], '')

    def test_global_npm_native_without_node_or_path(self):
        self.manifest('bin/claude.exe')
        exe = self.put(self.package / 'bin/claude.exe')
        self.assertEqual(self.find(), exe)
        self.assertEqual(winproc.claude_command(exe), [exe])

    def test_global_npm_legacy_requires_node(self):
        self.manifest('./cli.js')
        js = self.put(self.package / 'cli.js', b'// fixture')
        self.put(self.prefix / 'claude.cmd', b'@echo off')
        with self.assertRaises(RuntimeError):
            self.find()
        node = self.put('Program Files/nodejs/node.exe')
        self.assertEqual(self.find(), js)
        self.assertEqual(self.find('node'), node)
        with patch.object(winproc, 'binary', side_effect=self.find):
            self.assertEqual(winproc.claude_command(Path(js)), [node, js])

    def test_custom_npm_prefix(self):
        prefix = self.home / 'Other npm'
        self.package = prefix / 'node_modules' / NPM
        self.manifest('bin/claude.exe')
        exe = self.put(self.package / 'bin/claude.exe')
        self.env['NPM_CONFIG_PREFIX'] = str(prefix)
        self.assertEqual(self.find(), exe)
        del self.env['NPM_CONFIG_PREFIX']
        self.env['PATH'] = str(prefix)
        self.put(prefix / 'claude.cmd', b'irrelevant')
        self.assertEqual(self.find(), exe)

    def test_only_exact_matching_platform_package_replaces_text_stub(self):
        platform = NPM + '-win32-x64'
        self.manifest('bin/claude.exe', optionalDependencies={platform:'2.1.234'})
        self.put(self.package / 'bin/claude.exe', b'#!/usr/bin/env node')
        folder = self.package / 'node_modules' / platform
        exe = self.put(folder / 'claude.exe')
        self.put(folder / 'package.json', json.dumps(dict(name=platform, version='2.1.1')).encode())
        with self.assertRaises(RuntimeError):
            self.find()
        self.put(folder / 'package.json', json.dumps(dict(name=platform, version='2.1.234')).encode())
        self.assertEqual(self.find(), exe)

    def test_npm_rejects_wrong_name_and_retargeted_entry(self):
        self.put('Program Files/nodejs/node.exe')
        self.put(self.package / 'cli.js', b'// fixture')
        for name, entry in (('claude-code','cli.js'), (NPM, '../cli.js'), (NPM, 'cli.cmd')):
            with self.subTest(name=name,entry=entry), self.assertRaises(RuntimeError):
                self.manifest(entry, name)
                self.find()

    def test_no_shell_stubs_desktop_or_cwd(self):
        self.env['PATH'] = ';'.join(str(self.home / x) for x in ('WindowsApps','bin','WBClaude'))
        self.put('WindowsApps/claude.exe')
        self.put('WBClaude/claude.exe')
        for name in ('claude.cmd','claude.ps1','claude.bat','cli.js'):
            self.put('bin/' + name, b'// fixture')
        with self.assertRaises(RuntimeError):
            self.find()

    def test_explicit_native_override_has_priority_and_fails_closed(self):
        self.put('.local/bin/claude.exe')
        override = self.put('Custom Dir/claude.exe')
        self.env['WB_CLAUDE_EXE'] = '"' + override + '"'
        self.assertEqual(self.find(), override)
        for value in ('claude.exe', self.put('WBClaude/claude.exe'), self.put('bin/claude.cmd'),
                      self.put('bin/claude.exe', b'not a PE file'), self.put('bin/other.exe')):
            with self.subTest(value=value), self.assertRaisesRegex(RuntimeError, 'WB_CLAUDE_EXE'):
                self.env['WB_CLAUDE_EXE'] = value
                self.find()
