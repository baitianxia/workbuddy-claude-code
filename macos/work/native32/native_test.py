"""Offline probes of the installed Claude Code, never a user's repository or server."""
from pathlib import Path
from engine_fixture import load_engine
from unittest.mock import Mock, patch
from copy import deepcopy
import ast, tempfile, sys, json, uuid, unittest, os, subprocess, threading
D=Path(__file__).resolve().parent
m=load_engine()
claude=Path.home()/'.local/bin/claude'

class Integration(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(dir=D)
        self.addCleanup(tmp.cleanup)
        root=Path(tmp.name).resolve()
        m.REAL_HOME=root/'test-home'
        self.folder=m.REAL_HOME/'projects'/'sample'
        self.folder.mkdir(mode=0o700,parents=True)
        (self.folder/'.git').mkdir()
        self.home=root/'bridge/work/live'
        self.home.mkdir(parents=True)
        base=self.home/'state'
        base.mkdir(mode=0o700)
        self.project=m._setup_live(self.home)
        self.b=m.One(base,str(claude),1,self.project)
        self.store=m.AcceptanceStore(base,self.project).__enter__()
        self.addCleanup(self.store.__exit__,None,None,None)
        self.addCleanup(self.b.close)
        self.b.store=self.store
        self.sid=str(uuid.uuid4())
        self.s=self.store.state(self.b,self.sid,str(self.folder))
        self.s.origin=self.folder
        self.s.pin=m._identity(self.folder)
    def start(self,prompt='/context',desktop=True):
        t=m.Turn(self.b,self.s,uuid.uuid4().hex,prompt,True)
        t.desktop_proof=desktop
        emitted=[]
        t.emit=emitted.append
        job=m.Native(t,m._scope(self.s,self.b))
        job.run(prompt)
        self.assertIn(self.b.model,''.join(emitted))
        self.assertEqual(self.s.session,job.session)
        self.assertIn('AskUserQuestion',job.active)
        self.assertIs(self.b.live_sessions[self.s],job.channel)
        self.assertIsNone(job.proc.poll())
        self.assertTrue(job.reader.is_alive())
        return job
    def test_project(self):
        before=list(self.folder.iterdir())
        job=self.start()
        self.assertTrue({'Bash','Write','Edit','Read','Task','Skill'}<=job.active)
        self.assertNotIn('--tools',job.proc.args)
        self.assertNotIn('--append-system-prompt',job.proc.args)
        self.assertEqual(before,list(self.folder.iterdir()))
        self.assertIn('general-purpose',self.s.inventory['agents'])
        self.assertIn('code-review',self.s.inventory['skills'])
        print('native tools',sorted(job.active),flush=True)
    def test_reader_start_failure_closes_cli_and_pipes(self):
        turn=m.Turn(self.b,self.s,'fixture','/context',True)
        turn.desktop_proof=True
        with patch.object(m.subprocess,'Popen') as spawn,patch.object(m.os,'set_blocking'), \
                patch.object(threading.Thread,'start',side_effect=RuntimeError('reader failed')), \
                self.assertRaisesRegex(RuntimeError,'reader failed'):
            m.Native(turn,self.folder)
        proc=spawn.return_value
        proc.wait.assert_called_once_with(timeout=1)
        proc.stdin.close.assert_called_once()
        proc.stdout.close.assert_called_once()
        self.assertEqual(self.s.receipt['status'],'start_failed')
    def test_project_commands_before_first_message(self):
        self.s.receipt=dict(ok=True,status='complete',**m._receipt_empty())
        previous=deepcopy((self.s.session,self.s.receipt))
        send,requests=m.Native.send,[]
        def control_only(job,packet,*args,**kwargs):
            self.assertIsNone(job.resume)
            requests.append(packet['request']['subtype'])
            return send(job,packet,*args,**kwargs)
        t=m.Turn(self.b,self.s,uuid.uuid4().hex,'同步斜杠命令',True)
        t.desktop_proof=True
        t.approval=lambda *a,**k:True
        with patch.object(m.Native,'send',control_only):
            self.assertIn('没有专属命令',t.execute())
        self.assertEqual(requests,['initialize'])
        self.assertEqual((self.s.session,self.s.receipt),previous)
        self.assertTrue({'/compact','/model','/rewind'}<=set(self.b.cc_rows))
        self.assertFalse((self.folder/'.codebuddy').exists())
    def test_catalog_retry_has_a_deadline_after_chat(self):
        turn=m.Turn(self.b,self.s,'retry','',False)
        with patch.object(m,'Native') as native:
            native.return_value.handshake.return_value=[]
            m._cc_global_catalog(turn)
            probe=native.call_args.args[0]
            with patch.object(m.time,'monotonic',return_value=probe.catalog_deadline+1):
                with self.assertRaisesRegex(m.Blocked,'读取命令清单超时'):
                    probe.check()
            native.return_value.close.assert_called_once()

    def test_startup_sync_without_project_or_user_message(self):
        self.s.inventory={'skills':['project-only']}
        self.s.session=str(uuid.uuid4())
        self.s.receipt=dict(ok=True,status='complete',**m._receipt_empty())
        profile=m.REAL_HOME/'.workbuddy'
        self.assertFalse(profile.exists())
        self.assertFalse(self.b.states)
        self.b.live=True
        def snapshot():
            return deepcopy((self.s.session,self.s.inventory,self.s.receipt))
        before=snapshot()
        send=m.Native.send
        requests=[]
        def control_only(job,packet,*args,**kwargs):
            self.assertEqual(packet['type'],'control_request')
            requests.append(packet['request']['subtype'])
            self.assertEqual(requests,['initialize'])
            self.assertIsNone(job.resume)
            self.assertFalse(job.tools)
            self.assertNotEqual(job.st.base,self.s.base)
            self.assertNotIn(self.folder,(job.folder,*job.folder.parents))
            return send(job,packet,*args,**kwargs)
        with patch.dict(os.environ,HOME=str(m.REAL_HOME),WORKBUDDY_CONFIG_DIR='',CODEBUDDY_CONFIG_DIR=''), \
                patch.object(m,'REAL_PROOF_ROOT',profile/'file-tree-manifests'), \
                patch.object(m.Native,'send',control_only):
            m._cc_startup(self.b)
            self.assertIsNotNone(self.b.cc_thread)
            self.b.cc_thread.join(25)
            self.assertFalse(self.b.cc_thread.is_alive())
        self.assertEqual(requests,['initialize'])
        commands=profile/'commands'
        self.assertTrue((commands/'cc-code-review.md').is_file())
        self.assertTrue((commands/'cc-rewind.md').is_file())
        self.assertFalse((commands/'cc-help.md').exists())
        self.assertFalse((commands/'cc-project-only.md').exists())
        self.assertFalse((self.folder/'.codebuddy').exists())
        self.assertFalse(self.b.states)
        self.assertEqual(snapshot(),before)
    def test_two_turns_share_a_process_and_reader(self):
        first=self.start()
        second=self.start()
        self.assertIs(second.proc,first.proc)
        self.assertIs(second.reader,first.reader)
        self.assertEqual(second.session,first.session)
        self.b.close()
        self.assertEqual(second.proc.wait(timeout=4),0)
        second.reader.join(2)
        self.assertFalse(second.reader.is_alive())
        self.assertFalse(self.b.live_sessions)
    def test_resume(self):
        j=self.start()
        m.close_live_sessions(self.b)
        self.assertEqual(j.proc.wait(timeout=4),0)
        j.reader.join(2)
        self.assertFalse(j.reader.is_alive())
        self.s=self.store.state(self.b,self.sid,str(self.folder))
        self.assertEqual(self.s.session,j.session)
        k=self.start()
        self.assertIsNot(k.proc,j.proc)
        self.assertIn('--resume',k.proc.args)
        self.assertEqual(j.session,k.session)
        self.assertEqual(k.resume,j.session)
    def test_unverified_client_only_gets_a_conversation(self):
        self.s.origin=self.s.pin=None
        job=self.start(desktop=False)
        self.assertEqual(job.active,{'AskUserQuestion'})
        self.assertEqual(job.folder,self.s.workspace)
    def test_bound(self):
        self.store.save(self.s)
        with self.assertRaises(m.Blocked):self.store.state(self.b,self.sid,str(self.folder.parent))
        self.folder.rename(self.folder.parent/'renamed')
        self.folder.mkdir()
        (self.folder/'.git').mkdir()
        with self.assertRaises(m.Blocked):m._scope(self.s,self.b)
    def test_side_question_needs_no_message(self):
        self.start()
        turn=m.Turn(self.b,self.s,'aside','',True)
        turn.desktop_proof=True
        receipt=self.s.receipt
        channel=self.b.live_sessions[self.s]
        with patch.object(m,'_side_question',return_value='A') as ask:
            self.assertEqual(m.btw_action(turn,'问题'),'A')
        self.assertIs(ask.call_args.args[0].channel,channel)
        self.assertIs(self.b.live_sessions[self.s],channel)
        self.assertIs(self.s.receipt,receipt)


class ProcessLifecycle(unittest.TestCase):
    def test_slow_exit_does_not_kill_the_trusted_process_group(self):
        # A pipe full of buffered data after a result must not hold up the
        # consumer or break the CLI's shutdown writes.
        script="""
from pathlib import Path
import sys,time
print('{"type":"result","subtype":"success","session_id":"00000000-0000-4000-8000-000000000001"}',flush=True)
assert sys.stdin.buffer.read()==b''
sys.stdout.buffer.write(b'x'*1048576)
sys.stdout.buffer.flush()
for _ in range(800):
    if Path('finish').exists():break
    time.sleep(.015)
"""
        with tempfile.TemporaryDirectory() as tmp:
            job=m.Native.__new__(m.Native)
            job.native_tools,job.stopped=True,False
            proc=subprocess.Popen([sys.executable,'-I','-S','-c',script],cwd=tmp,
                stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,start_new_session=True)
            job._bind(m._CliChannel(proc))
            job.channel.submitting('foreground',primary=True)
            job.reader.start()
            try:
                self.assertEqual(job.inbox.get(timeout=5),{'type':'result','subtype':'success','session_id':'00000000-0000-4000-8000-000000000001'})
                job.native_result_received=True
                job.close()
                self.assertIsNone(job.proc.poll())
            finally:
                (Path(tmp)/'finish').touch()
                if not job.channel.closing.is_set():job.close()
                job.proc.wait(timeout=4)
                job.reader.join(2)
            self.assertEqual(job.proc.returncode,0)
            self.assertFalse(job.reader.is_alive())

    def test_cancellation_startup_failure_and_scoped_launch_still_clean_up(self):
        for trusted,terminal,stopped in [(True,False,False),(True,True,True),(False,True,False)]:
            job=m.Native.__new__(m.Native)
            job.native_tools,job.native_result_received,job.stopped=trusted,terminal,stopped
            job._bind(m._CliChannel(Mock()))
            job.proc.wait.side_effect=[subprocess.TimeoutExpired('fixture',1),0]
            with patch.object(m.os,'killpg') as kill:
                job.close()
                kill.assert_called_once_with(job.proc.pid,m.signal.SIGTERM)

if __name__=='__main__':unittest.main(verbosity=2)
