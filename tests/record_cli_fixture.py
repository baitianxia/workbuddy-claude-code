"""Record only the known, local smoke case. Never read a user's transcript or profile."""
import argparse
import json
import os
import sys
from unittest.mock import patch
from uuid import UUID

import windows_cli_smoke as smoke

sys.path.insert(0, str(smoke.APP))
import engine
sys.path.pop(0)

# Keep field names and native event order. All identities, tool inputs, paths,
# prompts, timestamps, provider settings and unknown fields are discarded.
WORDS = (smoke.ANSWER2, smoke.AFTER_DENIAL, 'A title')
TOKENS = {'', *WORDS, *(part for word in WORDS for part in (word[:4], word[4:]))}
ENUMS = frozenset('''assistant user result system init stream_event command_lifecycle
    queued started completed control_request can_use_tool Write message_start message_delta
    message_stop content_block_start content_block_delta content_block_stop text text_delta
    input_json_delta tool_use tool_result success default conversation_reset end_turn'''.split())
KEYS = frozenset('type subtype state name permissionMode stop_reason'.split())
IDENTITIES = frozenset('uuid session_id command_uuid user_message_uuid new_conversation_id id tool_use_id request_id'.split())


class Capture:
    def __init__(self, version):
        self.version = version
        self.frames = []
        self.ids = {}
        self.channel = None

    def alias(self, raw):
        if raw not in self.ids:
            self.ids[raw] = str(UUID(int=len(self.ids)+1))
        return self.ids[raw]

    def clean(self, obj):
        result = {}
        for key, value in obj.items():
            if key in KEYS and isinstance(value, str) and value in ENUMS:
                result[key] = value
            elif key in IDENTITIES and isinstance(value, str):
                result[key] = self.alias(value)
            elif key == 'user_message_uuids' and isinstance(value, list):
                result[key] = [self.alias(v) for v in value]
            elif key in ('event','request','message','content_block','delta') and isinstance(value, dict):
                result[key] = self.clean(value)
            elif key == 'content' and isinstance(value, list):
                result[key] = [self.clean(v) for v in value if type(v) is dict]
            elif key in ('text','result') and isinstance(value, str):
                if value not in TOKENS:
                    raise ValueError('Unexpected text in synthetic recording')
                result[key] = value
            elif key in ('is_error','isReplay','is_replay','index') and type(value) in (bool, int):
                result[key] = value
        if obj.get('subtype') == 'init':
            result.update(claude_code_version=self.version, tools=['Write'])
        if obj.get('subtype') == 'can_use_tool':
            if obj.get('tool_name') != 'Write':
                raise ValueError('Unexpected fixture tool')
            result.update(tool_name='Write', input={'file_path':'fixture.txt','content':'fixture data'})
        if obj.get('type') == 'tool_use':
            result['input'] = {}
        return result

    def run(self):
        send, classify = engine.Native.send, engine._CliChannel._classify
        def observe_send(job, obj, *args, **kwargs):
            if (job.folder.name == smoke.WRITE_DIRS[smoke.WRITE_CASE]
                    and not job.extra and obj.get('type') == 'user'):
                if self.channel is None:
                    self.channel = job.channel
                if job.channel is not self.channel:
                    raise RuntimeError('Lost the live fixture channel')
            return send(job, obj, *args, **kwargs)
        def observe_event(channel, event):
            if channel is self.channel and event.get('type') in ENUMS:
                if event['type'] != 'system' or event.get('subtype') == 'init':
                    self.frames.append(self.clean(event))
            return classify(channel, event)
        with patch.object(engine.Native, 'send', observe_send), \
             patch.object(engine._CliChannel, '_classify', observe_event), \
             patch.dict(os.environ, {'WB_EXPECTED_CLI':self.version}):
            smoke.main()
        if sum(e.get('type') == 'result' for e in self.frames) != 4:
            raise ValueError('Expected exactly four foreground turns')
        target = smoke.HERE/'fixtures'/('claude-'+self.version+'.ndjson')
        target.parent.mkdir(exist_ok=True)
        target.write_text(''.join(json.dumps(e, separators=(',',':'))+'\n' for e in self.frames),
                          encoding='utf-8', newline='\n')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('version', choices=('2.1.278',))
    Capture(parser.parse_args().version).run()
