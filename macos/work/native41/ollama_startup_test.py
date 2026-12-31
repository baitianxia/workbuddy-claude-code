"""Cold-start probes with a controlled clock. No listeners, CLI or model."""
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'native32'))
from engine_fixture import load_engine

m = load_engine()

VERSION = {"version": "0.35.0"}
LOCAL = {"cloud": {"disabled": True}}
MODEL = "qwen2.5:14b"


class Startup(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.proc = Mock(returncode=None)
        self.proc.poll.side_effect = lambda: self.proc.returncode
        self.log = Mock()
        self.log.read_text.return_value = 'model service stopped'
        self.clock = Mock()
        self.clock.monotonic.side_effect = lambda: self.now
        self.clock.sleep.side_effect = self.advance
        patches = ExitStack()
        self.addCleanup(patches.close)
        patches.enter_context(patch.object(m, 'time', self.clock))
        self.api = patches.enter_context(patch.object(m, 'api'))

    def advance(self, delay):
        self.now += delay

    def start(self):
        return m._ollama_ready(self.proc, self.log, 30001, MODEL)

    @contextmanager
    def mock_server(self):
        with TemporaryDirectory() as home, patch.object(m, 'print', create=True), \
                patch.object(m.socket, 'socket') as sock, \
                patch.object(m.subprocess, 'Popen', return_value=self.proc) as launch:
            sock.return_value.__enter__.return_value.getsockname.return_value = (m.HOST, 30001)
            yield home, launch

    def test_template_is_scoped_to_the_14b_server_at_launch(self):
        key = 'OLLAMA_GO_TEMPLATE'
        with self.mock_server() as (home, launch):
            for model, parent in ((MODEL, {}), (MODEL, {key: '1'}),
                                  ('qwen2.5:7b', {key: '0'}), ('other:14b', {})):
                with self.subTest(model=model, parent=parent), patch.dict(os.environ, parent, clear=True):
                    self.api.side_effect = [VERSION, LOCAL, {}]
                    with m.server('ollama', home, model) as port:
                        env = launch.call_args.kwargs['env']
                        if model == MODEL:
                            self.assertEqual(env.get(key), '0')
                        else:
                            self.assertNotIn(key, env)
                        self.assertEqual(env['OLLAMA_NO_CLOUD'], '1')
                        self.assertNotIn(key, m.cli_env(home, port, model))
                        self.assertEqual(os.environ.get(key), parent.get(key))
                    self.assertEqual(os.environ.get(key), parent.get(key))

    def test_failed_template_server_is_cleaned_up_without_relaunch(self):
        self.api.side_effect = [VERSION, {}]
        with self.mock_server() as (home, launch), patch.dict(os.environ, clear=True):
            with self.assertRaisesRegex(RuntimeError, '云功能'):
                with m.server('ollama', home, MODEL):
                    self.fail('server started without cloud verification')
            launch.assert_called_once()
            self.proc.terminate.assert_called_once()
            self.proc.wait.assert_called_once()
            self.assertNotIn('OLLAMA_GO_TEMPLATE', os.environ)

    def test_ollama_window_is_not_a_cli_compaction_policy(self):
        for model in (MODEL, 'qwen2.5:7b'):
            self.api.side_effect = [VERSION, LOCAL, {}]
            with self.mock_server() as (home, launch), patch.dict(os.environ, clear=True):
                with m.server('ollama', home, model) as port:
                    self.assertEqual(launch.call_args.kwargs['env']['OLLAMA_CONTEXT_LENGTH'], '32768')
                    cli = m.cli_env(home, port, model)
                    for key in ('CLAUDE_CODE_MAX_CONTEXT_TOKENS', 'CLAUDE_CODE_MAX_OUTPUT_TOKENS',
                                'CLAUDE_AUTOCOMPACT_PCT_OVERRIDE', 'DISABLE_AUTO_COMPACT'):
                        self.assertNotIn(key, cli)

    def test_gpu_discovery_exceeds_one_read_timeout(self):
        answers = iter([ConnectionRefusedError(), TimeoutError(), VERSION, LOCAL, {}])
        def responsive(port, name, data=None, *, timeout):
            answer = next(answers)
            if isinstance(answer, TimeoutError):
                self.advance(timeout)
            if isinstance(answer, Exception):
                raise answer
            return answer
        self.api.side_effect = responsive
        self.assertEqual(self.start(), VERSION['version'])
        self.assertGreater(self.now, 5)
        self.assertEqual([call.args[1] for call in self.api.call_args_list],
                         ['/api/version'] * 3 + ['/api/status', '/api/show'])
        self.assertEqual(self.api.call_args.args[2], {'model': MODEL})

    def test_connection_and_read_failures_share_a_deadline(self):
        def unavailable(port, name, *, timeout):
            self.assertEqual(name, '/api/version')
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, min(5, 30 - self.now))
            self.advance(timeout)
            raise TimeoutError()
        self.api.side_effect = unavailable
        with self.assertRaisesRegex(RuntimeError, '启动超时'):
            self.start()
        self.assertAlmostEqual(self.now, 30)
        self.assertLess(self.api.call_args.kwargs['timeout'], 5)

    def test_exit_during_read_stops_retries(self):
        def quit_during_read(*args, **kwargs):
            self.proc.returncode = 17
            raise TimeoutError()
        self.api.side_effect = quit_during_read
        with self.assertRaisesRegex(RuntimeError, '退出码 17'):
            self.start()
        self.api.assert_called_once()
        self.clock.sleep.assert_not_called()

    def test_bad_version_is_not_retried(self):
        for bad in ({}, {'version': ''}, [], RuntimeError('HTTP 500'),
                    json.JSONDecodeError('bad', '!', 0)):
            with self.subTest(bad=bad):
                self.api.reset_mock()
                self.api.side_effect = [bad]
                with self.assertRaises((RuntimeError, json.JSONDecodeError)):
                    self.start()
                self.api.assert_called_once()

    def test_cloud_or_remote_model_still_blocked_and_no_probe_replayed(self):
        for replies in ([VERSION, {}], [VERSION, LOCAL, {'remote_model': 'cloud'}],
                        [VERSION, TimeoutError()], [VERSION, LOCAL, TimeoutError()]):
            with self.subTest(replies=replies):
                self.api.reset_mock()
                self.api.side_effect = replies
                with self.assertRaises((RuntimeError, TimeoutError)):
                    self.start()
                self.assertEqual(self.api.call_count, len(replies))


if __name__ == '__main__':
    unittest.main()
