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

def receive():
    line=sys.stdin.readline()
    if not line:raise SystemExit(0)
    e=json.loads(line)
    if e.get('type')=='control_request' and e['request']['subtype']=='interrupt':
        record('interrupt')
        reply(e['request_id'],{})
        raise SystemExit(0)
    return e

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
    return answer.get('response')

def finish(text):
    key=sid if mode!='foreign-result' else str(uuid.uuid4())
    send('result',subtype='success',session_id=key,is_error=False,result=text)
    record('result')

def delta(text):
    send('stream_event',session_id=sid,parent_tool_use_id=None,
         event=dict(type='content_block_delta',index=0,delta=dict(type='text_delta',text=text)))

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
    if mode=='withdraw':
        send('control_request',request_id=rid,request=dict(subtype='can_use_tool',tool_name=name,tool_use_id=tid,input=params))
        import time
        time.sleep(.3)
        send('control_cancel_request',request_id=rid)
        receive()
        raise AssertionError('withdrawal ignored')
    a=request(rid,'can_use_tool',tool_use_id=tid,tool_name=name,input=params,parent_tool_use_id=parent)
    assert a['toolUseID']==tid
    if a['behavior']!='allow':
        assert a['behavior']=='deny' and a.get('interrupt') is True and 'updatedInput' not in a
        receive()
        raise AssertionError('unexpected follow-up after denial')
    expected=dict(params)
    if name=='AskUserQuestion':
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
    assert '--restricted' in sys.argv and '--strict-mcp-config' in sys.argv and '--include-partial-messages' in sys.argv
    assert option('--setting-sources')==''
    tools=option('--tools').split(',')
    selected=option('--permission-mode')
    perm=selected or 'default'
    assert perm in ('default','plan')
    assert '--dangerously-skip-permissions' not in sys.argv
    cfg=json.loads(option('--settings','{}'))
    assert ('--settings' in sys.argv)==bool(cfg)
    permissions=cfg.get('permissions',{})
    assert not permissions.get('allow')
    record('args',resume=option('--resume'),tools=tools,perm=selected,ask=permissions.get('ask',[]))
    key,init=handshake('initialize')
    assert not init.get('hooks')
    reply(key,dict(current_permission_mode='not-supported' if mode=='bad-mode' else perm))
    if cfg:
        key,_=handshake('get_settings')
        if mode=='missing-ask':cfg['permissions']['ask']=[]
        if mode=='missing-deny':cfg['permissions']['deny']=[]
        if mode=='extra-allow':cfg['permissions']['allow']=['Read']
        if mode=='disabled-hooks':cfg['disableAllHooks']=True
        reply(key,dict(effective=cfg))
    extra=mode in ('mcp','mcp-failed','bad-extension','mcp-denied')
    servers=[]
    if extra:
        key,_=handshake('mcp_status')
        servers=[dict(name='demo',status='failed' if mode=='mcp-failed' else 'connected')]
        reply(key,dict(mcpServers=servers))
        tools.append('mcp__demo__echo')
    packet=receive()
    assert packet['type']=='user' and packet['message']['role']=='user'
    record('user',prompt=packet['message']['content'])
    if mode=='pre-init':
        delta('bad')
        receive()
        return
    if mode=='bad-tools':tools.append('Unregistered')
    send('system',subtype='init',session_id=sid,tools=tools,
         cwd=str(repo.parent) if mode=='bad-folder' else str(repo),
         permissionMode='bypassPermissions' if mode=='wrong-mode' else perm,
         model='wrong-model' if mode=='bad-model' else option('--model'),
         mcp_servers=servers,agents=['reader'],skills=[] if mode=='bad-extension' else ['demo'],
         slash_commands=['context','compact'],claude_code_version='fixture')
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
    elif mode=='question':
        call('AskUserQuestion',dict(questions=[dict(header='语言',question='选择语言？',multiSelect=False,
             options=[dict(label='中文',description='第一项'),dict(label='英语',description='第二项')])]))
    elif mode in ('task','agent'):
        call(mode.title(),dict(prompt='outline',subagent_type='reader'))
    elif mode=='skill':
        call('Skill',dict(skill='demo'))
    elif extra:
        call('mcp__demo__echo',dict(message='ok'))
    elif mode in ('edit','stale'):
        call('Edit',dict(file_path='sample.txt',old_string='before',new_string='after'))
    elif mode in ('read','plan','outside'):
        call('Read',dict(file_path='sample.txt' if mode!='outside' else '../other'))
    elif mode=='unknown':
        call('Unregistered',{})
    elif mode in ('bash','cli-allowed','cli-denied','withdraw','duplicate-id','duplicate-tool','twice','nested','tool-error','background'):
        inp={'command':'pwd'}
        if mode=='background':inp['run_in_background']=True
        call('Bash',inp)
        if mode in ('twice','duplicate-id','duplicate-tool'):
            call('Bash',inp,2)
    delta('synthetic-')
    delta('done')
    send('assistant',parent_tool_use_id=None,session_id=sid,message=dict(content=[dict(type='text',text='synthetic-done')]))
    finish('synthetic-done')

sid=option('--resume') if mode!='bad-resume' and option('--resume') else str(uuid.uuid4())
try:main()
except Exception as err:
    record('error',error=type(err).__name__)
    raise

