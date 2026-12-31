"""Only the user's current input can reach a new conversation."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
import test_windows_live_session as fixture

engine = fixture.engine


class ForwardBoundary(unittest.TestCase):
    def test_transport_has_one_user_frame_shape_for_primary_and_extra_input(self):
        import ast
        from pathlib import Path
        writers = []
        for source in (Path(__file__).resolve().parents[1] / 'shared').glob('*.py'):
            tree = ast.parse(source.read_text(encoding='utf-8'))
            for node in ast.walk(tree):
                if not isinstance(node,ast.Call):
                    continue
                if isinstance(node.func,ast.Attribute) and node.func.attr=='run' and node.args:
                    self.assertNotIsInstance(node.args[0],ast.Constant,source.name)
                if any(k.arg=='type' and isinstance(k.value,ast.Constant) and k.value.value=='user'
                       for k in node.keywords):
                    writers.append(source.name)
        self.assertEqual(writers,['channel.py'])
        body = [dict(type='text',text='  /cc-clear\r\n  ')]
        job = SimpleNamespace(session='s',send=Mock())
        for content in ('  /cc-clear\r\n  ',body):
            engine._write_user(job,'u',content)
            job.send.assert_called_once_with(dict(type='user',uuid='u',session_id='s',
                 parent_tool_use_id=None,message=dict(role='user',content=content)))
            job.send.reset_mock()
