"""CLI exit and descendant ownership. Use only isolated synthetic processes."""
import ctypes
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'windows/app'))
import engine, winproc
sys.path.pop(0)


class Lifecycle(unittest.TestCase):
    def test_reader_start_failure_closes_job_and_pipes(self):
        root = Path(__file__).resolve().parent
        state = SimpleNamespace(base=root, origin=root, session=None, pending_fork=None)
        turn = SimpleNamespace(st=state, rid='fixture', check=lambda: None, desktop_proof=True,
                               bridge=SimpleNamespace(claude='claude.exe', model=engine.CLI, port=None))
        with patch.object(winproc, 'cli_version', return_value='2.1.278'), \
                patch.object(engine, 'cli_env', return_value={}), \
                patch.object(engine, '_scope', return_value=root), \
                patch.object(winproc, 'spawn') as spawn, \
                patch.object(threading.Thread, 'start', side_effect=RuntimeError('reader failed')), \
                self.assertRaisesRegex(RuntimeError, 'reader failed'):
            engine.Native(turn,root)
        proc = spawn.return_value
        proc._wb_job.close.assert_called_once()
        proc._wb_job.release.assert_not_called()
        proc.stdin.close.assert_called_once()
        proc.stdout.close.assert_called_once()
        self.assertEqual(state.receipt['status'],'start_failed')

    def test_stop_during_a_write_only_ends_a_process_with_half_a_message(self):
        echo = 'import sys; print(sys.stdin.readline(), end="", flush=True); sys.stdin.read()'
        for script, size, survives in ((echo, 10, True), ('import time; time.sleep(60)', 4 * 1024 * 1024, False)):
            with self.subTest(survives=survives):
                proc = subprocess.Popen([sys.executable, '-I', '-c', script], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
                self.addCleanup(proc.stdout.close)
                self.addCleanup(proc.wait, 5)
                self.addCleanup(proc.kill)
                checks = Mock(side_effect=[None, engine.Cancelled()])  # Stopped once the write has begun.
                write = os.write
                def slow(fd, data):
                    time.sleep(.05)  # Let the caller look before the writer is done.
                    return write(fd, data)
                with patch.object(winproc.os, 'write', slow), self.assertRaises(engine.Cancelled):
                    winproc.write(proc, b'x' * size + b'\n', time.monotonic() + 5, checks)
                if survives:
                    self.assertEqual(proc.stdout.readline().strip(), b'x' * size)
                    self.assertIsNone(proc.poll())
                else:
                    self.assertIsNotNone(proc.wait(5))

    def test_job_kills_on_close_until_released(self):
        # Exercise the native structure passed to SetInformationJobObject even
        # on Unix. The process test below goes through the real API on Windows.
        api = Mock()
        api.CreateJobObjectW.return_value = 19
        events = []
        def update(handle, kind, value, size):
            self.assertEqual((handle, kind, size), (19, 9, ctypes.sizeof(value._obj)))
            events.append(value._obj.basic.flags)
            return True
        api.SetInformationJobObject.side_effect = update
        api.CloseHandle.side_effect = lambda handle: events.append('closed')
        with patch.object(ctypes, 'WinDLL', return_value=api, create=True):
            job = winproc._Job(Mock(_handle=23))
            job.release()
            job.close()
            self.assertEqual(events, [0x2000, 0, 'closed'])
            events.clear()
            job = winproc._Job(Mock(_handle=23))
            job.close()
            self.assertEqual(events, [0x2000, 'closed'])

    def test_no_release_on_cancellation_startup_failure_or_scoped_launch(self):
        for trusted, terminal, stopped in [(True, False, False), (True, True, True), (False, True, False)]:
            with self.subTest(trusted=trusted, terminal=terminal, stopped=stopped):
                job = engine.Native.__new__(engine.Native)
                job.native_tools, job.native_result_received, job.stopped = trusted, terminal, stopped
                channel = engine._CliChannel(Mock())
                channel.reader = Mock()
                job._bind(channel)
                job.close()
                job.proc._wb_job.close.assert_called_once()
                job.proc._wb_job.release.assert_not_called()

    def test_slow_cli_can_flush_and_descendant_outlives_result(self):
        # The child may exit only after this test sees the CLI's normal exit.
        # The safety deadlines are exclusive to these disposable fixtures.
        child = """
from pathlib import Path
import os,time
root = Path.cwd()
os.chdir(root.parent)  # Do not pin the disposable directory on Windows.
for _ in range(1000):
    if (root/'finish-child').exists():
        (root/'child-done').touch()
        break
    time.sleep(.015)
"""
        cli = """
import sys, subprocess, time
from pathlib import Path
subprocess.Popen([sys.executable, '-I', '-S', '-c', sys.argv[1]],
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
print('{"type":"result","subtype":"success","session_id":"00000000-0000-4000-8000-000000000001"}', flush=True)
assert sys.stdin.buffer.read() == b''
sys.stdout.buffer.write(b'x'*1048576)
sys.stdout.buffer.flush()
for _ in range(1000):
    if Path('finish-cli').exists(): break
    time.sleep(.015)
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job = engine.Native.__new__(engine.Native)
            job.native_tools, job.stopped = True, False
            proc = winproc.spawn([sys.executable, '-I', '-S', '-c', cli, child], cwd=root,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            job._bind(engine._CliChannel(proc))
            job.channel.submitting('foreground',primary=True)
            job.reader.start()
            try:
                self.assertEqual(job.inbox.get(timeout=6), {'type':'result','subtype':'success','session_id':'00000000-0000-4000-8000-000000000001'})
                job.native_result_received = True
                job.close()
                self.assertIsNone(job.proc.poll(), 'bridge killed the CLI or blocked on its exit')
                (root/'finish-cli').touch()
                self.assertEqual(job.proc.wait(timeout=5), 0)
                job.reader.join(2)
                self.assertFalse(job.reader.is_alive())
                (root/'finish-child').touch()
                until = time.monotonic() + 5
                while not (root/'child-done').exists() and time.monotonic() < until:
                    time.sleep(.015)
                self.assertTrue((root/'child-done').exists())
            finally:
                for marker in ('finish-child', 'finish-cli'):
                    (root/marker).touch()
                if job.proc.poll() is None:
                    winproc.close(job.proc)
                job.reader.join(2)
