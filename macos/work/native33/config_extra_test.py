"""Regression checks for the native client's active settings. No real user settings."""
import unittest
from contextlib import ExitStack
import config_test as fixture

m=fixture.m

class ActiveSettings(unittest.TestCase):
    setUp=fixture.Test.setUp
    write=fixture.Test.write
    act=fixture.Test.act
    request=fixture.Test.request
    approve=fixture.Test.approve
    skill=fixture.Test.skill

    def test_cli_resume_switch_modes(self):
        self.write(self.u,language='简体中文',permissions={
            'deny':['Read','Bash','Edit'],'ask':['Grep(./docs/**)'],'allow':['Write']})
        self.act()
        sid=None
        for mode,plan in [('跟随 Claude Code',False),('跟随 Claude Code',True),('只读',False),('跟随 Claude Code',False)]:
            with self.subTest(mode=mode,plan=plan):
                self.st.mode=mode
                self.st.planning=plan
                job=m.Native(self.turn,self.repo,None)
                job.run('/context')
                self.assertTrue(job.session)
                self.assertEqual(job.resume,sid)
                if sid:self.assertEqual(job.session,sid)
                sid=job.session
                self.assertEqual(self.st.session,sid)
                self.assertFalse({'Read','Bash','Edit'} & job.active)
                self.assertIn('Grep',job.active)
                self.assertEqual('Write' in job.active,mode=='跟随 Claude Code' and not plan)
                if plan or mode=='只读':
                    self.assertLessEqual(job.active,{'Glob','Grep','AskUserQuestion'})
                self.assertEqual(job.settings['permissions']['ask'],['Grep(./docs/**)'])
                self.assertNotIn('allow',job.settings['permissions'])
                self.allowed=False
                self.assertIsNone(job._grant('Grep',dict(pattern='hello',path='.')))
                self.assertEqual(self.cards[-1],'读取审批')

    def test_skill_disabled_in_read_only_and_plan(self):
        self.act()
        self.skill()
        self.act('导入技能 badge','项目技能')
        self.assertIn('skill',self.st.config_ref)
        before=len(self.cards)
        with ExitStack() as stack:
            for mode,plan in [('只读',False),('跟随 Claude Code',True)]:
                self.st.mode=mode
                self.st.planning=plan
                self.assertIsNone(m.config_extra(self.turn,stack,None))
                self.assertIn('Read(.env)',m.config_apply(self.st)['permissions']['deny'])
        self.assertEqual(len(self.cards),before)

    def test_settings_changed_during_handshake(self):
        self.act()
        job=m.Native(self.turn,self.repo,None)
        rpc=job.rpc
        send=job.send
        events=[]
        def change(source,**kwargs):
            result=rpc(source,**kwargs)
            if source=='get_settings':
                self.write(self.u,permissions={'deny':['Bash']})
                events.append('changed')
            return result
        def record(packet,*args,**kwargs):
            if packet.get('type')=='user':events.append('sent')
            return send(packet,*args,**kwargs)
        job.rpc=change
        job.send=record
        with self.assertRaises(m.Blocked):job.run('/context')
        self.assertEqual(events,['changed'])
        self.assertFalse(job.session)

    def check_changed(self,name,args):
        self.act()
        # Use the same policy methods as a native control_request. No command is run.
        job=m.Native(self.turn,self.repo,None)
        job.run('/context')
        approvals=[]
        def replace(*args):
            approvals.append(name)
            self.write(self.u,permissions={'deny':[name]})
            return True
        self.turn.approval=replace
        with self.assertRaises(m.Blocked):job._grant(name,args)
        self.assertEqual(approvals,[name])

    def test_settings_changed_during_command_approval(self):
        self.check_changed('Bash',dict(command='pwd'))

    def test_settings_changed_during_write_approval(self):
        self.check_changed('Write',dict(file_path='example.txt',content='test'))
        self.assertFalse((self.repo/'example.txt').exists())

    def test_settings_changed_during_read_approval(self):
        self.check_changed('Read',dict(file_path='hello.txt'))

if __name__=='__main__':unittest.main()
