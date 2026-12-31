"""Native bridge regression using the real watcher, API and durable store.

All HTTP bytes stay in memory. The Claude peer and desktop identity verdict
are doubles. This suite never contacts a desktop, launches a child or runs
a proposed command.
"""
from pathlib import Path
from types import SimpleNamespace
from contextlib import contextmanager
import copy
import hashlib
import io
import json
import os
import runpy
import sys
import tempfile
import threading
import time
import unittest
import uuid
from engine_fixture import ENGINE

HERE=Path(__file__).resolve().parent
WATCH=HERE.parents[1]/'outputs/workbuddy-18468.command'
PEER=('127.0.0.1',46174)
FORBIDDEN=[]


def no_external(event,args):
    if event.startswith('socket.') or event in ('subprocess.Popen','os.system','os.posix_spawn'):
        FORBIDDEN.append(event)
        raise AssertionError('Unexpected external operation '+event)


def rid():
    return uuid.uuid4().hex


def task_id():
    return str(uuid.uuid4())


@contextmanager
def private_home():
    with tempfile.TemporaryDirectory(dir=HERE) as folder:
        root=Path(folder).resolve()
        fake=root/'private-home'
        tmp=root/'temporary'
        fake.mkdir(mode=0o700)
        tmp.mkdir(mode=0o700)
        previous={k:os.environ.get(k) for k in ('HOME','TMPDIR')}
        old_tmp,old_mask=tempfile.tempdir,os.umask(0o077)
        try:
            os.environ.update(HOME=str(fake),TMPDIR=str(tmp))
            tempfile.tempdir=str(tmp)
            yield root,fake
        finally:
            tempfile.tempdir=old_tmp
            os.umask(old_mask)
            for k,v in previous.items():
                if v is None:os.environ.pop(k,None)
                else:os.environ[k]=v


class MemoryRequest:
    """The real Output.check polls a non-readable descriptor during each turn."""
    def __init__(self,wire):
        self.wire=wire
        self.sent=bytearray()
        self.reader,self.writer=os.pipe()
    def makefile(self,mode,*args):
        if mode!='rb':raise AssertionError(mode)
        return io.BytesIO(self.wire)
    def getpeername(self):return PEER
    def sendall(self,data):self.sent.extend(data)
    def fileno(self):return self.reader
    def close(self):
        os.close(self.reader)
        os.close(self.writer)


def decode(wire,stream,expected):
    header,body=wire.split(b'\r\n\r\n',1)
    if int(header.split()[1])!=expected:raise AssertionError(header.splitlines()[0])
    if expected!=200:
        if b'AskUserQuestion' in body:raise AssertionError('card on refused connection')
        return '',None
    if stream:
        lines=[line[6:] for line in body.splitlines() if line.startswith(b'data: ')]
        if b'text/event-stream' not in header or not lines or lines[-1]!=b'[DONE]':
            raise AssertionError('SSE did not complete')
        rows=[json.loads(line)['choices'][0] for line in lines[:-1]]
        messages=[row['delta'] for row in rows]
        finish=rows[-1]['finish_reason']
    else:
        row=json.loads(body)['choices'][0]
        messages=[row['message']]
        finish=row['finish_reason']
    calls=[c for msg in messages for c in msg.get('tool_calls',[])]
    if len(calls)>1 or finish!=('tool_calls' if calls else 'stop'):
        raise AssertionError('Invalid tool call count or completion reason')
    text=''.join(msg.get('content') or '' for msg in messages)
    return text,calls[0] if calls else None


def question(card):
    if not card or card['function']['name']!='AskUserQuestion':raise AssertionError(card)
    q,=json.loads(card['function']['arguments'])['questions']
    if q['multiSelect'] is not False:raise AssertionError(q)
    return q


class Desktop:
    def __init__(self,root,fake,engine):
        self.root,self.fake=root,fake
        self.launcher=root/'watcher'
        self.launcher.mkdir(mode=0o700)
        self.path=self.launcher/'workbuddy-live.command'
        self.path.write_bytes(engine.read_bytes())
        self.path.chmod(0o600)
        self.home=self.launcher/'work/live'
        self.home.mkdir(parents=True,mode=0o700)
        self.watch=runpy.run_path(str(WATCH))
        self.proof=fake/'.workbuddy/file-tree-manifests'
        (self.proof/'trees').mkdir(parents=True,mode=0o700)
        self.repo=fake/'project/repo-a'
        self.other=fake/'project/repo-b'
        for directory in (self.repo,self.other):
            directory.mkdir(parents=True,mode=0o700)
            (directory/'.git').mkdir(mode=0o700)
            (directory/'code.py').write_text('value = '+repr(directory.name)+'\n')
        self.history=[]
        self.grants=[]
        self.origins=[]
        self.entered=threading.Event()
        self.start()

    def start(self):
        initial=self.watch['engine'](self.path,*self.watch['source'](self.path))
        anchor=initial._setup_live(self.home)
        self.m=self.watch['Manager'](self.path,self.home,anchor,'/never-launch-this-cli',0,'qwen2.5:14b')
        self.bind()

    def bind(self):
        m=self.mod=self.m.current
        desktop=self
        if m.REAL_HOME!=self.fake or m.REAL_PROOF_ROOT!=self.proof:
            raise AssertionError('Engine did not use the private test HOME')
        def peer(handler):
            if handler.client_address!=PEER or not isinstance(handler,m.API):
                raise AssertionError('Expected actual HTTP handler')
            desktop.origins.append(desktop.peer)
            return desktop.peer
        m._wb_peer_install=peer

        class Mock:
            def __init__(self,turn,folder):
                self.turn=turn
                self.folder=Path(folder)
                self.resume=turn.st.session
                self.session=self.resume or task_id()
            def run(self,prompt):
                turn=self.turn
                turn.check()
                if desktop.root not in self.folder.parents:
                    raise AssertionError('Unexpected directory')
                desktop.history.append((prompt,self.folder,self.resume))
                if prompt=='demo-wait':
                    desktop.entered.set()
                    turn.cancel.wait(4)
                    turn.check()
                    raise AssertionError('stop request was not delivered')
                if prompt=='demo-command':
                    if not turn.approval('命令审批','合成审批卡，确认仅用于测试回调吗？'):
                        return ''
                    turn.check()
                    desktop.grants.append(turn.rid)
                if prompt=='demo-choice':
                    data={'questions':[dict(question='请选择颜色',header='颜色',multiSelect=False,
                         options=[dict(label='蓝色',description='测试 1'),dict(label='白色',description='测试 2')])]}
                    response=m.native_question(turn,data)
                    if not response:return ''
                    prompt=response['answers']['请选择颜色']
                turn.st.session=self.session
                turn.emit('synthetic-output '+prompt)
                return ''
            def stop(self):pass
            def close(self):pass
        m.Native=Mock

    def task(self,sid):
        path=self.fake/'.workbuddy/workspace/test-account'/sid
        path.mkdir(parents=True,mode=0o700,exist_ok=True)
        return path

    def proof_for(self,sid,request,project,name='code.py'):
        tree=json.dumps([dict(name=name,path=str(project/name))]).encode()
        stamp=hashlib.sha256(tree).hexdigest()
        (self.proof/'trees'/(stamp+'.json')).write_bytes(tree)
        proof=dict(version=1,requests={request:dict(tree=stamp,createdAt=int(time.time()*1000))})
        (self.proof/(sid+'.json')).write_text(json.dumps(proof))

    def exchange(self,sid,request,*,text='hello',project=None,card=None,choice=None,
                 stream=True,client='workbuddy',tools=True,token='wb-local',expected=200,
                 origin=False,structured=False,form_result=None):
        self.peer=client
        path=self.repo if project is None else project
        raw=('<system-reminder data-role="user-context">\n<user_info>\nWorkspace Folder: '+str(path)
             +'\n</user_info>\n</system-reminder>\n<context>desktop</context>\n<user_query>'+text+'</user_query>')
        messages=[dict(role='system',content='desktop'),dict(role='user',content=raw)]
        if card:
            call=copy.deepcopy(card)
            if form_result is None:
                label=choice if choice is not None else self.mod.YES
                title=question(card)['question']
                if structured:
                    args=json.loads(call['function']['arguments'])
                    args['answers']={title:label}
                    call['function']['arguments']=args
                content=' · '+title+' → '+label
            else:
                assert choice is None and not structured
                content=form_result
            messages.extend([dict(role='assistant',tool_calls=[call]),
                             dict(role='tool',tool_call_id=card['id'],content=content)])
        body=json.dumps(dict(model=self.mod.LABEL,stream=stream,messages=messages,
                             tools=[dict(type='function',function=dict(name='AskUserQuestion'))] if tools else []),
                        ensure_ascii=False).encode()
        headers=['POST /v1/chat/completions HTTP/1.1','Host: 127.0.0.1:18468','Authorization: Bearer '+token,
                 'X-Agent-Type: main','X-Conversation-ID: '+sid,'X-Conversation-Request-ID: '+request,
                 'Content-Type: application/json','Content-Length: '+str(len(body)),'Connection: close']
        if origin:headers.append('Origin: https://invalid.test')
        request=MemoryRequest(('\r\n'.join(headers)+'\r\n\r\n').encode('ascii')+body)
        try:
            self.watch['Listener'].finish_request(SimpleNamespace(manager=self.m,key='wb-local'),request,PEER)
        finally:request.close()
        self.last_wire=bytes(request.sent)
        return decode(self.last_wire,stream,expected)

    def control(self,sid,request,action='stop',client='workbuddy'):
        self.peer=client
        body=json.dumps(dict(action=action)).encode('ascii')
        headers=['POST /v1/chat/completions/control HTTP/1.1','Host: 127.0.0.1:18468',
                 'Authorization: Bearer wb-local','X-Agent-Type: main','X-Conversation-ID: '+sid,
                 'X-Conversation-Request-ID: '+request,'Content-Type: application/json',
                 'Content-Length: '+str(len(body)),'Connection: close']
        http=MemoryRequest(('\r\n'.join(headers)+'\r\n\r\n').encode('ascii')+body)
        try:
            self.watch['Listener'].finish_request(SimpleNamespace(manager=self.m,key='wb-local'),http,PEER)
        finally:http.close()
        first,payload=bytes(http.sent).split(b'\r\n\r\n',1)
        if int(first.split()[1])!=200:raise AssertionError(first)
        return json.loads(payload)['interrupted']

    def idle(self):
        deadline=time.monotonic()+6
        while self.m.busy() and time.monotonic()<deadline:time.sleep(.015)
        if self.m.busy():raise AssertionError('turn remained active')

    def advance(self,seconds):
        # Only the isolated engine sees the delay. Test deadlines, queue
        # polling and the simulated CLI remain on their real clocks.
        prior=self.mod.time
        self.mod.time=SimpleNamespace(**vars(time))
        self.mod.time.monotonic=lambda:prior.monotonic()+seconds
        self.mod.time.time=lambda:prior.time()+seconds

    def stage(self,engine):
        tmp=self.launcher/'staged.py'
        tmp.write_bytes(engine.read_bytes()+b'\n# test revision\n')
        tmp.chmod(0o600)
        os.replace(tmp,self.path)
        if self.m.scan():raise AssertionError('reloaded before quiet period')
        time.sleep(self.watch['QUIET']+.08)

    def reload(self):
        manager=self.m
        module,store,generation=manager.current,manager.store,manager.generation
        self.idle()
        if not manager.scan() or manager.generation!=generation+1 or manager.current is module or manager.store is not store:
            raise AssertionError('hot reload did not reuse the existing store')
        self.bind()

    def restart(self):
        self.idle()
        prior=self.m
        prior.close()
        self.start()
        if prior is self.m or prior.store is self.m.store or self.m.one.states:
            raise AssertionError('cold restart retained resident state')


class Messages(unittest.TestCase):
    def setUp(self):
        ctx=private_home()
        root,fake=ctx.__enter__()
        self.addCleanup(ctx.__exit__,None,None,None)
        self.f=Desktop(root,fake,ENGINE)
        self.addCleanup(self.close)
        self.sid=task_id()
        self.f.task(self.sid)
    def close(self):
        self.f.m.close()
        self.assertFalse(FORBIDDEN)
        for d in (self.f.repo,self.f.other):
            self.assertEqual((d/'code.py').read_text(),'value = '+repr(d.name)+'\n')
    def msg(self,text,**opts):
        self.r=rid()
        return self.f.exchange(self.sid,self.r,text=text,**opts)
    def answer(self,card,choice=None,**opts):
        return self.f.exchange(self.sid,self.r,card=card,choice=choice,**opts)
    def expect(self,response,kind):
        msg,q=response
        self.assertIsNotNone(q,msg)
        self.assertEqual(question(q)['header'],kind,msg)
        return q
    def final(self,response,contains=''):
        msg,q=response
        self.assertIsNone(q,(msg,q))
        self.assertIn(contains,msg)
        return msg
    def state(self):return self.f.m.one.states[self.sid]
    def connect(self):
        """A task which already works in its folder."""
        self.final(self.msg('/wb 桥接状态'),str(self.f.repo))
        s=self.state()
        self.assertIsNone(s.origin)
        s.origin,s.pin=self.f.repo,self.f.mod._identity(self.f.repo)
        self.f.m.store.save(s)
    def offer(self):
        n=len(self.f.grants)
        q=self.expect(self.msg('demo-command'),'命令审批')
        self.assertEqual(len(self.f.grants),n)
        self.assertEqual([v['label'] for v in question(q)['options']],[self.f.mod.NO,self.f.mod.YES])
        return q

    def test_folder_of_the_task_and_status(self):
        self.final(self.msg('/wb 桥接状态'),str(self.f.repo))
        self.assertIsNone(self.state().origin)
        for text in ('first','second'):self.final(self.msg(text),'synthetic-output '+text)
        self.assertEqual([row[:2] for row in self.f.history],[('first',self.f.repo),('second',self.f.repo)])
        self.assertIn(str(self.f.repo),self.final(self.msg('/wb 桥接状态',stream=False),self.f.mod.VERSION))
        self.assertGreaterEqual(len(self.f.origins),3)

    def test_document_only_folder(self):
        folder=self.f.fake/'Documents/资料'
        folder.mkdir(parents=True,mode=0o700)
        (folder/'说明.txt').write_text('fixture')
        self.f.proof_for(self.sid,rid(),folder,'说明.txt')
        self.final(self.msg('hello',project=folder),'synthetic-output hello')
        self.assertEqual(self.state().origin,folder)
        self.assertEqual(self.f.history,[('hello',folder,None)])
        self.f.proof_for(self.sid,rid(),self.f.other)
        self.final(self.msg('second',project=folder))
        self.assertEqual(len(self.f.history),1)

    def check_unsupported_ledger(self,reason,**changes):
        self.connect()
        ledger=self.state().base/'ledger.json'
        obj=json.loads(ledger.read_bytes())
        obj.update(cli=task_id(),**changes)
        original=json.dumps(obj).encode()
        ledger.write_bytes(original)
        self.f.restart()
        self.final(self.msg('/wb 桥接状态'),reason)
        self.assertNotIn(self.sid,self.f.m.one.states)
        self.assertEqual(ledger.read_bytes(),original)
        self.assertFalse(self.f.history)

    def test_damaged_ledger_cannot_resume(self):
        self.check_unsupported_ledger('会话记录不完整，无法安全恢复。请新建任务。',pending_fork=['x',None])

    def test_v1_ledger_cannot_resume(self):
        self.check_unsupported_ledger('会话记录版本不受支持，请新建任务。',v=1)

    def test_unverified_client_never_gets_the_folder(self):
        self.final(self.msg('hello',client='unknown'),'synthetic-output')
        self.assertEqual(self.f.history,[('hello',self.state().workspace,None)])
        self.assertIsNone(self.state().origin)

    def test_missing_task(self):
        self.sid=task_id()
        self.final(self.msg('hello'),'synthetic-output')
        self.assertEqual(self.f.history[0][1],self.state().workspace)

    def test_bad_key_and_browser_origin(self):
        self.final(self.msg('hello',token='wrong',expected=403))
        self.final(self.msg('hello',origin=True,expected=403))
        self.assertFalse(self.f.history or self.f.origins or self.f.m.one.states)

    def test_mismatch_manifest(self):
        self.f.proof_for(self.sid,rid(),self.f.other)
        self.final(self.msg('hello'),'synthetic-output')
        self.assertEqual(self.f.history[0][1],self.state().workspace)

    def empty_tree(self,request):
        stamp=hashlib.sha256(b'[]').hexdigest()
        (self.f.proof/'trees'/(stamp+'.json')).write_bytes(b'[]')
        manifest=dict(version=1,requests={request:dict(tree=stamp,createdAt=1)})
        (self.f.proof/(self.sid+'.json')).write_text(json.dumps(manifest))
        group=self.f.proof.parent/'projects'/'desktop'
        group.mkdir(parents=True,mode=0o700,exist_ok=True)
        return group/(self.sid+'.jsonl')

    def request_line(self,request,**changes):
        row=dict(type='message',role='user',sessionId=self.sid,cwd=str(self.f.repo),
                 providerData=dict(startsNewUserRequest=True,conversationRequestId=request))
        row.update(changes)
        return json.dumps(row).encode()+b'\n'

    def test_empty_tree_clear_needs_current_request(self):
        # WorkBuddy may still be publishing the new tree when the request arrives.
        record=self.empty_tree(rid())
        request=rid()
        record.write_bytes(self.request_line(request))
        self.final(self.f.exchange(self.sid,request,text='/cc-clear'),'synthetic-output /clear')
        self.assertEqual(self.f.history,[('/clear',self.f.repo,None)])
        self.final(self.msg('/cc-clear'),'未核实本次 WorkBuddy 请求来源')
        self.assertEqual(len(self.f.history),1)

    def test_empty_tree_does_not_infer_authority_from_text_or_another_task(self):
        for change in (dict(cwd=str(self.f.other)),dict(sessionId=task_id()),dict(role='assistant'),
                       dict(providerData={}),dict(type='summary')):
            request=rid()
            record=self.empty_tree(request)
            record.write_bytes(self.request_line(request,content=request,**change))
            self.final(self.f.exchange(self.sid,request,text='/cc-clear'),'无法核实')
        self.assertFalse(self.f.history)

    def test_empty_tree_large_record(self):
        request=rid()
        record=self.empty_tree(request)
        record.write_bytes(b'x'*(4*1024*1024)+b'\n'+self.request_line(request))
        self.final(self.f.exchange(self.sid,request),'synthetic-output')
        self.assertEqual(self.state().origin,self.f.repo)

    def test_empty_tree_rejects_ambiguous_incomplete_and_untrusted_records(self):
        for case in ('missing','partial','duplicate','link','wrong-hash','wrong-tree','conflict','permissions'):
            with self.subTest(case=case):
                request=rid()
                record=self.empty_tree(request)
                line=self.request_line(request)
                other=record.parent.parent/'other'/record.name
                other.parent.mkdir(mode=0o700,exist_ok=True)
                for p in (record,other):p.unlink(missing_ok=True)
                if case!='missing':record.write_bytes(line)
                if case=='partial':record.write_bytes(line[:-1])
                if case=='duplicate':other.write_bytes(line)
                if case=='link':
                    record.rename(other)
                    record.symlink_to(other)
                if case=='wrong-hash':
                    (self.f.proof/'trees'/(hashlib.sha256(b'[]').hexdigest()+'.json')).write_bytes(b'[ ]')
                if case=='wrong-tree':self.f.proof_for(self.sid,request,self.f.other)
                if case=='conflict':record.write_bytes(line+self.request_line(request,cwd=str(self.f.other)))
                if case=='permissions':record.chmod(0o666)
                self.final(self.f.exchange(self.sid,request,text='/cc-clear'),'无法核实')
        self.assertFalse(self.f.history)

    def test_manifest_appears(self):
        self.connect()
        self.f.proof_for(self.sid,rid(),self.f.repo)
        self.final(self.msg('first'),'synthetic-output first')
        self.f.proof_for(self.sid,rid(),self.f.other)
        self.final(self.msg('second'))
        self.assertEqual(len(self.f.history),1)

    def test_cross_directory(self):
        self.connect()
        self.final(self.msg('hello',project=self.f.other))
        self.assertFalse(self.f.history)
        self.assertEqual(self.state().origin,self.f.repo)

    def test_replaced_project(self):
        self.connect()
        backup=self.f.repo.with_name('old-a')
        self.f.repo.rename(backup)
        self.f.repo.mkdir()
        (self.f.repo/'.git').mkdir()
        try:
            self.final(self.msg('hello'))
            self.assertFalse(self.f.history)
        finally:
            (self.f.repo/'.git').rmdir()
            self.f.repo.rmdir()
            backup.rename(self.f.repo)

    def test_confirmation_once(self):
        self.connect()
        q=self.offer()
        self.final(self.answer(q),'synthetic-output')
        self.final(self.answer(q))
        self.assertEqual(self.f.grants,[self.r])
        self.assertEqual(len(self.f.history),1)
        self.final(self.answer(q,self.f.mod.NO))
        self.assertEqual(self.f.grants,[self.r])

    def test_wrong_label(self):
        self.connect()
        self.final(self.answer(self.offer(),'permit-all'))
        self.assertFalse(self.f.grants)

    def test_structured_choice(self):
        self.connect()
        q=self.expect(self.msg('demo-choice'),'Claude 提问')
        label=question(q)['options'][1]['label']
        self.final(self.answer(q,label,structured=True),'synthetic-output 白色')
        self.assertFalse(self.f.grants)

    def test_refuse_command(self):
        self.connect()
        q=self.offer()
        self.final(self.answer(q,self.f.mod.NO),'拒绝')
        self.final(self.answer(q))
        self.assertFalse(self.f.grants)

    def test_lost_signature_at_callback(self):
        self.connect()
        q=self.offer()
        self.final(self.answer(q,client='not-workbuddy'))
        self.final(self.answer(q))
        self.assertFalse(self.f.grants)
        turn=self.state().current
        self.assertTrue(turn.detached)
        self.assertFalse(turn.cancel.is_set())
        fresh=self.expect(self.msg('/wb 接回任务'),'命令审批')
        self.assertNotEqual(q['id'],fresh['id'])
        self.final(self.answer(q))
        self.assertFalse(self.f.grants)
        self.final(self.answer(fresh),'synthetic-output')
        self.assertEqual(self.f.grants,[self.r])
        self.assertEqual(len(self.f.history),1)

    def test_cancel_current_and_replay(self):
        self.connect()
        q=self.offer()
        old=self.r
        self.final(self.msg('/wb 取消当前审批'),'取消')
        self.f.idle()
        self.final(self.f.exchange(self.sid,old,card=q))
        self.assertFalse(self.f.grants)
        fresh=self.offer()
        self.assertNotEqual(q['id'],fresh['id'])
        self.final(self.answer(q))
        self.assertFalse(self.f.grants)
        self.final(self.answer(fresh),'synthetic-output')
        self.assertEqual(self.f.grants,[self.r])

    def test_invalid_request_and_sibling(self):
        self.connect()
        q=self.offer()
        self.final(self.f.exchange(self.sid,rid(),card=q))
        sid=task_id()
        self.f.task(sid)
        self.final(self.f.exchange(sid,self.r,card=q))
        self.assertFalse(self.f.grants)
        self.final(self.answer(q))
        self.assertEqual(self.f.grants,[self.r])

    def test_scope_change_on_card(self):
        self.connect()
        q=self.offer()
        self.final(self.answer(q,project=self.f.other))
        self.assertFalse(self.f.grants)
        self.final(self.msg('/wb 取消当前审批'))

    def test_reload_and_restart(self):
        self.connect()
        self.final(self.msg('first'),'synthetic-output')
        session=self.state().session
        self.assertTrue(session)
        q=self.offer()
        previous=self.r
        self.f.stage(ENGINE)
        self.assertFalse(self.f.m.scan(),'in-flight card must hold the reload')
        self.final(self.answer(q,self.f.mod.NO))
        self.f.reload()
        self.final(self.msg('/wb 桥接状态'),self.f.mod.VERSION)
        self.assertIsNone(self.state().current)
        self.assertEqual(self.state().session,session)
        self.final(self.f.exchange(self.sid,previous,card=q))
        self.assertFalse(self.f.grants)
        self.f.restart()
        self.final(self.msg('second'),'synthetic-output')
        self.assertEqual(self.f.history[-1],('second',self.f.repo,session))
        self.final(self.f.exchange(self.sid,previous,card=q))
        self.assertFalse(self.f.grants)
        fresh=self.offer()
        self.assertNotEqual(q['id'],fresh['id'])
        self.final(self.answer(fresh),'synthetic-output')
        self.assertEqual(self.f.grants,[self.r])

    def test_session_isolation(self):
        self.connect()
        self.final(self.msg('first'),'synthetic-output')
        session=self.state().session
        sid=self.sid
        self.sid=task_id()
        self.f.task(self.sid)
        self.connect()
        self.final(self.msg('second'),'synthetic-output')
        self.assertIsNone(self.f.history[-1][-1])
        self.assertNotEqual(self.state().session,session)
        self.sid=sid
        self.assertEqual(self.state().session,session)

    def test_retired_commands_are_transparent(self):
        self.connect()
        old=['单元测试 tests/test_x.py','分析失败','修复进度','继续复测','仅测试','终端 ls','自动修复']
        for text in old:self.final(self.msg(text),'synthetic-output '+text)
        self.assertEqual([h[0] for h in self.f.history],old)
        self.assertFalse(self.f.grants)


    def test_context_compact_forward(self):
        self.connect()
        self.final(self.msg('/cc-context'),'synthetic-output')
        session=self.state().session
        self.final(self.msg('/compact 保留接口'),'synthetic-output')
        self.assertEqual(self.f.history,[('/context',self.f.repo,None),('/compact 保留接口',self.f.repo,session)])

    def test_stale_after_restart(self):
        self.connect()
        self.final(self.msg('first'),'synthetic-output')
        previous=self.state().session
        q=self.offer()
        self.f.m.close()
        self.f.start()
        self.final(self.answer(q))
        self.final(self.msg('/wb 桥接状态'))
        self.assertEqual(self.state().session,previous)
        self.final(self.answer(q))
        self.assertFalse(self.f.grants)

    def test_no_prompt_in_ledger(self):
        self.connect()
        first='synthetic-first-'+rid()
        self.final(self.msg(first),'synthetic-output')
        q=self.offer()
        self.final(self.answer(q))
        data=(self.state().base/'ledger.json').read_text()
        self.assertEqual(json.loads(data)['v'],2)
        for piece in (first,'demo-command','synthetic-output',q['id'],self.r,str(self.f.repo)):
            self.assertNotIn(piece,data)

    def test_suspicious_slash_commands(self):
        self.connect()
        self.final(self.msg('/wb 启用扩展'),'未识别')
        self.assertFalse(self.f.history)
        for text in ('/custom-skill','! echo synthetic'):self.final(self.msg(text),'synthetic-output '+text)
        self.assertEqual([row[0] for row in self.f.history],['/custom-skill','! echo synthetic'])

    def test_interrupt_pending(self):
        self.connect()
        q=self.offer()
        old=self.r
        self.final(self.msg('/wb 停止任务'),'中断')
        self.f.idle()
        self.final(self.f.exchange(self.sid,old,card=q))
        self.assertFalse(self.f.grants)
        self.final(self.msg('/wb 停止任务'),'没有')

    def test_control_approval(self):
        self.connect()
        q=self.offer()
        self.assertFalse(self.f.control(self.sid,rid()))
        self.assertFalse(self.f.control(self.sid,self.r,'invalid'))
        self.assertFalse(self.f.control(self.sid,self.r,client='other'))
        self.assertTrue(self.state().current.waiting())
        self.assertTrue(self.f.control(self.sid,self.r))
        self.f.idle()
        self.assertFalse(self.f.control(self.sid,self.r))
        self.final(self.answer(q))
        self.assertFalse(self.f.grants)

    def active(self):
        self.connect()
        request=rid()
        out=[]
        def send():
            out.append(self.f.exchange(self.sid,request,text='demo-wait'))
        worker=threading.Thread(target=send,daemon=True)
        worker.start()
        self.assertTrue(self.f.entered.wait(2))
        self.assertTrue(self.state().lock.locked())
        self.assertTrue(self.f.m.busy())
        return worker,request,out

    def check_interrupted(self,worker,out):
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(out),1)
        self.final(out[0],'停止')
        self.f.idle()
        self.assertFalse(self.f.grants)
        self.final(self.msg('new-turn'),'synthetic-output new-turn')

    def test_interrupt_active(self):
        worker,request,out=self.active()
        self.final(self.msg('/wb 停止任务'),'中断')
        self.check_interrupted(worker,out)

    def test_http_control_active(self):
        worker,request,out=self.active()
        self.assertFalse(self.f.control(task_id(),request))
        self.assertFalse(self.f.control(self.sid,request,client='unknown'))
        self.assertFalse(self.f.control(self.sid,rid()))
        self.assertTrue(self.f.control(self.sid,request,'interrupt'))
        self.check_interrupted(worker,out)

    def replay_stop(self,stopped,text='/wb 停止任务',exact=True):
        fresh=self.offer()
        previous=self.state().current
        response=self.f.exchange(self.sid,stopped,text=text)
        self.final(response,'停止请求已处理' if exact else '')
        self.assertIs(self.state().current,previous)
        self.assertTrue(previous.waiting(),response)
        self.assertFalse(previous.cancel.is_set())
        self.assertFalse(self.f.grants)
        self.final(self.answer(fresh),'synthetic-output')
        self.assertEqual(self.f.grants,[self.r])

    def test_stop_idle_replay(self):
        self.connect()
        self.final(self.msg('/wb 停止任务'),'没有')
        self.replay_stop(self.r)

    def test_stop_during_card_replay(self):
        self.connect()
        self.offer()
        self.final(self.msg('/wb 停止任务'),'中断')
        self.f.idle()
        self.replay_stop(self.r,'/wb 停止任务')

    def test_stop_active_replay(self):
        worker,request,out=self.active()
        self.final(self.msg('/wb 停止任务'),'中断')
        stopped=self.r
        self.check_interrupted(worker,out)
        self.replay_stop(stopped)

    def test_stop_idle_cold_replay(self):
        self.connect()
        self.final(self.msg('/wb 停止任务'),'没有')
        stopped=self.r
        self.f.restart()
        self.final(self.msg('/wb 桥接状态'),str(self.f.repo))
        self.replay_stop(stopped)

    def test_stop_active_cold_replay(self):
        worker,request,out=self.active()
        self.final(self.msg('/wb 停止任务'),'中断')
        stopped=self.r
        self.check_interrupted(worker,out)
        self.f.restart()
        self.final(self.msg('/wb 桥接状态'),str(self.f.repo))
        self.replay_stop(stopped)

    def test_stop_hot_replay(self):
        self.connect()
        self.final(self.msg('/wb 停止任务'),'没有')
        stopped=self.r
        self.f.stage(ENGINE)
        self.f.reload()
        self.final(self.msg('/wb 桥接状态'),str(self.f.repo))
        self.replay_stop(stopped)

    def test_existing_request_cannot_become_stop(self):
        self.connect()
        self.final(self.msg('previous'),'synthetic-output previous')
        self.replay_stop(self.r,exact=False)

    def test_existing_request_cannot_become_stop_after_restart(self):
        self.connect()
        self.final(self.msg('previous'),'synthetic-output previous')
        old=self.r
        self.f.restart()
        self.final(self.msg('/wb 桥接状态'),str(self.f.repo))
        self.replay_stop(old,exact=False)

    def test_cancelled_approval_and_late_control(self):
        self.connect()
        old=self.offer()
        request=self.r
        self.f.advance(3600)
        self.assertTrue(self.f.control(self.sid,request))
        self.f.idle()
        fresh=self.offer()
        self.final(self.f.exchange(self.sid,request,card=old))
        self.assertFalse(self.f.control(self.sid,request))
        self.assertTrue(self.state().current.waiting())
        self.assertFalse(self.f.grants)
        self.final(self.answer(fresh),'synthetic-output')
        self.assertEqual(self.f.grants,[self.r])

if __name__=='__main__':
    sys.addaudithook(no_external)
    unittest.main()
