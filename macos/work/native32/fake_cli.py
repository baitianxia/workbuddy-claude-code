#!/usr/bin/python3 -I
"""Closed synthetic stream-json peer. It never executes tools or starts a server."""
import json
import os
from pathlib import Path
import sys
import uuid

root=Path(__file__).resolve().parent
home=Path.home().resolve()
repo=root/'fake-home/project/repo'
if (root.name[:10]!='wb-native-' or Path.cwd().resolve()!=repo or
        home.parent!=root/'bridge/work/live/state' or not (repo/'.git').is_dir()):
    raise SystemExit('requires runtime_test private fixture')
mode=(root/'scenario').read_text().strip()
report=root/'observed.jsonl'
if not report.is_file() or report.is_symlink() or report.stat().st_nlink!=1:
    raise SystemExit('invalid fixture')

def record(kind,**data):
    with report.open('a') as f:
        print(json.dumps(dict(kind=kind,**data)),file=f)

def option(flag,default=None):
    return sys.argv[sys.argv.index(flag)+1] if flag in sys.argv else default

def send(ty,**fields):
    print(json.dumps(dict(type=ty,uuid=str(uuid.uuid4()),**fields)),flush=True)

def reply(key,data):
    send('control_response',response=dict(request_id=key,subtype='success',response=data))

inputs=[]  # user messages received and not yet covered by a result

def receive():
    line=sys.stdin.readline()
    if not line:raise SystemExit(0)
    e=json.loads(line)
    if e.get('type')=='control_request' and e['request']['subtype']=='interrupt':
        record('interrupt')
        reply(e['request_id'],{})
        raise SystemExit(0)
    if e.get('type')=='user':
        inputs.append(e['uuid'])
        for phase in ('queued','started'):
            send('command_lifecycle',state=phase,command_uuid=e['uuid'],session_id=sid)
    return e

def answered(every=False):
    # The CLI names the messages a foreground result covers.
    ids=inputs[:] if every else inputs[:1]
    del inputs[:len(ids)]
    return dict(user_message_uuids=ids) if ids else {}

def handshake(subtype):
    e=receive()
    assert e['type']=='control_request' and e['request']['subtype']==subtype
    record(subtype)
    return e['request_id'],e['request']

def request(rid,sub,**data):
    send('control_request',request_id=rid,request=dict(subtype=sub,**data))
    e=receive()
    assert e['type']=='control_response'
    answer=e['response']
    assert answer['request_id']==rid
    record('response',rid=rid,sub=sub,answer=answer)
    if answer['subtype']=='error':
        assert set(answer)=={'request_id','subtype','error'} and answer['error']
        return answer
    return answer.get('response')

def finish(text,every=False):
    key=sid if mode!='foreign-result' else str(uuid.uuid4())
    send('result',subtype='success',session_id=key,is_error=False,result=text,**answered(every))
    record('result')

def delta(text):
    send('stream_event',session_id=sid,parent_tool_use_id=None,
         event=dict(type='content_block_delta',index=0,delta=dict(type='text_delta',text=text)))

def form():
    questions=[dict(header='检查',question='需要检查哪些项目？',multiSelect=True,
                    options=[dict(label=lang,description='检查 '+lang) for lang in ('Python','Java','Go','Rust')])]
    if mode!='form-multi':
        questions.extend([
            dict(header='报告',question='_报告\n格式？',multiSelect=False,options=[
                dict(label='摘要',description='仅结论'),dict(label='详情',description='附说明',preview='详情预览')]),
            dict(header='补充',question='还要检查什么？',multiSelect=True,options=[
                dict(label='日志',description='检查日志'),dict(label='配置',description='检查配置')]),
            dict(header='文案',question='按钮显示什么？',multiSelect=False,options=[
                dict(label='拒绝',description='文案一'),dict(label='仅允许本次',description='文案二')])])
    count={'form-pair':2,'form-trio':3}.get(mode,len(questions))
    return dict(questions=questions[:count],metadata=dict(source='form-fixture'))

def call(name,params,n=1):
    key=str(n)
    tid='use-1' if mode=='duplicate-tool' else 'use-'+key
    parent='agent-1' if mode=='nested' else None
    send('assistant',parent_tool_use_id=parent,session_id=sid,
         message=dict(content=[dict(type='tool_use',id=tid,name=name,input=params)]))
    # A tool_use event is informational. Only can_use_tool requests user input.
    if mode in ('cli-allowed','cli-denied'):
        denied=mode=='cli-denied'
        record('native-decision',name=name,denied=denied)
        send('user',session_id=sid,parent_tool_use_id=parent,message=dict(content=[
            dict(type='tool_result',tool_use_id=tid,is_error=denied,
                 content='Permission denied' if denied else 'fixture-output')]))
        return
    rid='permit-1' if mode=='duplicate-id' else 'permit-'+key
    if mode in ('withdraw','withdraw-twice','form-withdraw','approval-result','approval-eof') and n==1:
        send('control_request',request_id=rid,request=dict(subtype='can_use_tool',tool_name=name,tool_use_id=tid,input=params))
        # The desktop test releases us only after receiving the card.
        import time
        deadline=time.monotonic()+5
        while not (root/'release-card').exists():
            assert time.monotonic()<deadline,'approval was not displayed'
            time.sleep(.01)
        if mode=='approval-eof':raise SystemExit(0)
        if mode=='approval-result':return
        send('control_cancel_request',request_id=rid)
        record('withdrawn',rid=rid)
        return
    if n==2 and mode=='duplicate-id':
        send('control_request',request_id=rid,request=dict(subtype='can_use_tool',tool_name=name,tool_use_id=tid,input=params))
        return
    a=request(rid,'can_use_tool',tool_use_id=tid,tool_name=name,input=params,parent_tool_use_id=parent)
    if a.get('subtype')=='error':
        send('user',session_id=sid,parent_tool_use_id=parent,message=dict(content=[
            dict(type='tool_result',tool_use_id=tid,is_error=True,content='Permission callback failed')]))
        return
    assert a['toolUseID']==tid
    if a['behavior']!='allow':
        assert a['behavior']=='deny' and 'updatedInput' not in a and 'updatedPermissions' not in a
        if a.get('interrupt') is True:
            receive()
            raise AssertionError('unexpected follow-up after stop')
        assert a.get('interrupt') is False and a['message']
        record('denied',reason=a['message'])
        send('user',session_id=sid,parent_tool_use_id=parent,message=dict(content=[
            dict(type='tool_result',tool_use_id=tid,is_error=True,content='Permission denied')]))
        return
    expected=dict(params)
    if name=='AskUserQuestion' and mode.startswith('form-'):
        answers={'需要检查哪些项目？':'Rust, Python, Go','_报告\n格式？':'详情',
                 '还要检查什么？':'日志, 补充 A → B, C','按钮显示什么？':'仅允许本次'}
        expected['answers']={q['question']:answers[q['question']] for q in params['questions']}
        if mode!='form-multi':
            expected['annotations']={'_报告\n格式？':{'preview':'详情预览'}}
    elif name=='AskUserQuestion':
        expected['answers']={'选择语言？':'中文'}
    assert a['updatedInput']==expected
    record('fixture-ok',name=name)
    body='fixture-output' if name=='Bash' else 'synthetic result'
    send('user',session_id=sid,parent_tool_use_id=parent,message=dict(content=[
        dict(type='tool_result',tool_use_id=tid,content=body,is_error=(mode=='tool-error'))]))

def main():
    assert sys.flags.isolated
    assert option('--input-format')==option('--output-format')=='stream-json'
    assert '--permission-prompts' not in sys.argv and option('--permission-prompt-tool')=='stdio'
    assert '--strict-mcp-config' in sys.argv and '--include-partial-messages' in sys.argv
    assert '--append-system-prompt' not in sys.argv
    assert 'MAX_THINKING_TOKENS' not in os.environ and 'CLAUDE_CODE_MAX_OUTPUT_TOKENS' not in os.environ
    assert option('--setting-sources')==''
    if '--tools' in sys.argv:
        assert '--restricted' in sys.argv
        tools=option('--tools').split(',') if option('--tools') else []
    else:
        assert '--restricted' not in sys.argv
        assert not os.environ.get('CLAUDE_CODE_DISABLE_AUTO_MEMORY')
        assert not os.environ.get('CLAUDE_CODE_DISABLE_BACKGROUND_TASKS')
        tools=['Read','Glob','Grep','AskUserQuestion','Bash','Edit','Write','Task','Skill','Workflow']
    selected=option('--permission-mode')
    perm=selected or 'default'
    assert perm in ('default','plan')
    assert '--dangerously-skip-permissions' not in sys.argv
    assert '--settings' not in sys.argv
    record('args',resume=option('--resume'),tools=tools,perm=selected)
    key,init=handshake('initialize')
    assert not init.get('hooks')
    identity=dict(pid=os.getpid()) if mode=='api-errors' else {}
    reply(key,dict(current_permission_mode='not-supported' if mode=='bad-mode' else perm,**identity))
    servers=[]
    if mode in ('mcp','mcp-denied'):
        servers=[dict(name='demo',status='connected')]
        tools.append('mcp__demo__echo')
    packet=receive()
    if packet['type']=='control_request':
        assert packet['request']['subtype']=='set_permission_mode'
        perm=packet['request']['mode']
        reply(packet['request_id'],dict(mode=perm))
        packet=receive()
    assert packet['type']=='user' and packet['message']['role']=='user'
    record('user',prompt=packet['message']['content'])
    if mode=='pre-init':
        delta('bad')
        receive()
        return
    if mode=='bad-tools':tools.append('Unregistered')
    def initialize(session_id):
        send('system',subtype='init',session_id=session_id,tools=tools,
             cwd=str(repo.parent) if mode=='bad-folder' else str(repo),
             permissionMode='bypassPermissions' if mode=='wrong-mode' else perm,
             model='wrong-model' if mode=='bad-model' else option('--model'),
             mcp_servers=servers,agents=['reader'],skills=['demo'],
             slash_commands=['context','compact'],claude_code_version='fixture')
    initialize(sid)
    if mode=='api-errors':
        while True:
            prompt=packet['message']['content']
            if prompt in ('legacy','modern','idle-error','/clear'):
                if prompt=='idle-error':
                    finish('foreground')
                    send('system',subtype='task_notification',task_id='background',session_id=sid)
                raw='API Error: 400 '+json.dumps(dict(error=dict(message='public failure'),
                                                       headers=dict(authorization='fixture-header')))
                cut=raw.index('authorization')+4
                legacy=prompt in ('legacy','idle-error')
                flags=dict(error='unknown') if legacy else dict(is_api_error_message=True)
                send('assistant',session_id=sid,**flags,message=dict(
                    model='<synthetic>' if legacy else 'fixture',
                    content=[dict(type='text',text=part) for part in (raw[:cut],raw[cut:])]))
                source=(dict(origin=dict(kind='task-notification')) if prompt=='idle-error' else answered())
                send('result',subtype='success',session_id=sid,is_error=True,result=raw,**source)
            else:
                send('assistant',session_id=sid,message=dict(content=[dict(type='text',text=prompt)]))
                finish(prompt)
            packet=receive()
            assert packet['type']=='user'
            record('user',prompt=packet['message']['content'])
    if mode=='cancel':
        delta('ready')
        receive()
        return
    if mode=='compact':
        send('system',subtype='compact_boundary',session_id=sid)
        finish('')
        return
    if mode=='unsupported':
        request('other','not_implemented')
    elif mode in ('question','failed-then-cards'):
        params=dict(questions=[dict(header='语言',question='选择语言？',multiSelect=False,
             options=[dict(label='中文',description='第一项'),dict(label='英语',description='第二项')])])
        if mode=='failed-then-cards':
            for tid in ('bad-a','bad-b'):
                send('assistant',session_id=sid,message=dict(content=[
                    dict(type='tool_use',id=tid,name='AskUserQuestion',input=dict(questions=[]))]))
                for _ in range(2):
                    send('user',session_id=sid,message=dict(content=[
                        dict(type='tool_result',tool_use_id=tid,is_error=True,content='InputValidationError')]))
            call('AskUserQuestion',params,1)
            call('AskUserQuestion',params,2)
        else:call('AskUserQuestion',params)
    elif mode in ('form-multi','form-pair','form-trio','form-group','form-approval','form-withdraw'):
        call('AskUserQuestion',form())
        if mode in ('form-approval','form-withdraw'):call('Bash',dict(command='pwd'),2)
    elif mode in ('task','agent'):
        call(mode.title(),dict(prompt='outline',subagent_type='reader'))
    elif mode=='skill':
        call('Skill',dict(skill='demo'))
    elif servers:
        call('mcp__demo__echo',dict(message='ok'))
    elif mode in ('edit','stale'):
        call('Edit',dict(file_path='sample.txt',old_string='before',new_string='after'))
    elif mode in ('read','plan'):
        call('Read',dict(file_path='sample.txt'))
    elif mode in ('outside','outside-grep','outside-glob'):
        if mode=='outside':call('Read',dict(file_path='../other'))
        elif mode=='outside-grep':call('Grep',dict(path='../other',pattern='before'))
        else:call('Glob',dict(path='../other',pattern='*.txt'))
        # Only the simulated CLI can choose and request a new target.
        call('Read',dict(file_path='sample.txt'),2)
    elif mode=='repeated-outside':
        for n in range(1,6):
            call('Grep',dict(path='../other',pattern='before'),n)
        call('Write',dict(file_path='../other',content='not allowed'),6)
        call('Read',dict(file_path='sample.txt'),7)
    elif mode=='unknown':
        call('Unregistered',{})
    elif mode in ('bash','cli-allowed','cli-denied','withdraw','withdraw-twice','approval-result','approval-eof','duplicate-id','duplicate-tool','twice','nested','tool-error','background'):
        inp={'command':'pwd'}
        if mode=='background':inp['run_in_background']=True
        call('Bash',inp)
        if mode in ('twice','withdraw-twice','duplicate-id','duplicate-tool'):
            call('Bash',inp,2)
    delta('synthetic-')
    delta('done')
    send('assistant',parent_tool_use_id=None,session_id=sid,message=dict(content=[dict(type='text',text='synthetic-done')]))
    finish('synthetic-done')
    if mode in ('withdraw','approval-result'):
        receive()
        raise AssertionError('reply to a retired request')

sid=option('--resume') if mode!='bad-resume' and option('--resume') else str(uuid.uuid4())
try:main()
except Exception as err:
    record('error',error=type(err).__name__)
    raise
