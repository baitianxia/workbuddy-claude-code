"""Disposable, independent file checkpoint checks with a local Claude Code child."""
from pathlib import Path
from datetime import datetime,timezone
import hashlib,json,os,sys,unittest,types,time
D=Path(__file__).resolve().parent
sys.path.insert(0,str(D.parent/'native33'))
import history_test as hist
hist.D=D/'cli' if (D/'cli').is_dir() else D
m=hist.m

class Filepoint(unittest.TestCase):
    def setUp(self):
        self.fixture=hist.SessionTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.b=self.fixture.b
        self.s=self.fixture.s
        self.t=self.fixture.t
        self.folder=self.fixture.folder
        self.cards=[]
        self.t.approval=self.grant
        self.s.session=hist.sid()
        self.file=self.folder/'example.txt'
        self.file.write_text('v0\n')
        self.ud=hist.sid()
        self.b.claude=hist.CLAUDE
        self.root=self.s.base/'claude'
        self.snapdir=self.root/'file-history'/self.s.session
        self.snapdir.mkdir(mode=0o700,parents=True)
        self.history=self.fixture.make(self.s.session)
        self.history.write_text('')
        self.parent=None
        self.n=0
        self.updates=[]
    def grant(self,title,msg):
        self.cards.append(title)
        self.t.until=time.monotonic()+10
        return True
    def add(self,after='v1\n',name='Write',ack=True):
        self.n+=1
        uid=self.ud=hist.sid()
        tid='test_'+str(self.n)
        parent=self.parent
        self.parent=hist.sid()
        stamp=datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
        common=dict(cwd=str(self.folder),isSidechain=False,sessionId=self.s.session,
                    userType='external',entrypoint='sdk-cli',version='2.1.278',gitBranch='',timestamp=stamp)
        old=self.file.read_text() if self.file.exists() else None
        bname=None
        filename=self.file.name
        if self.file.exists():
            bname=hashlib.sha256(filename.encode()).hexdigest()[:16]+'@v'+str(self.n)
            (self.snapdir/bname).write_text(old)
        self.backup=self.snapdir/bname if bname else None
        ref=dict(backupFileName=bname,version=self.n,backupTime=stamp)
        snap=dict(messageId=uid,trackedFileBackups={filename:ref},timestamp=stamp)
        self.updates.extend([dict(type='file-history-snapshot',messageId=uid,snapshot=snap,isSnapshotUpdate=False),
            dict(**common,parentUuid=parent,promptId=hist.sid(),type='user',uuid=uid,message=dict(role='user',content='change '+str(self.n))),
            dict(**common,parentUuid=uid,type='assistant',uuid=self.parent,message=dict(type='message',id='msg_'+str(self.n),
            model='qwen2.5:14b',role='assistant',content=[dict(type='text',text='updated')],stop_reason='end_turn',stop_sequence=None,usage=dict(input_tokens=4,output_tokens=5)))])
        self.history.write_text(''.join(json.dumps(x)+'\n' for x in self.updates))
        job=types.SimpleNamespace(session=self.s.session,st=self.s,b=self.b,folder=self.folder,turn=self.t,
            prompt_uuid=uid,repair=None,extra=None,additions=types.SimpleNamespace(seq=0),_receipt_success=True,stopped=False,
            ev=types.SimpleNamespace(uses={tid:name},results={tid:ack}))
        params=dict(file_path=str(self.file),content=after) if name=='Write' else dict(file_path=str(self.file),old_string=old,new_string=after)
        m._fp_request(job,name,params,tid)
        self.file.write_text(after)
        m._fp_result(job)
        m._fp_finish(job)
        return job
    def action(self,msg='回退文件'):return m.filepoint_action(self.t,msg)
    def refused(self):
        with self.assertRaises(m.Blocked):self.action()
        self.assertEqual([],self.cards)
    def test_receipt(self):
        self.add()
        record=m._fp_read(self.s)
        self.assertEqual(record[0]['uid'],self.ud)
        self.assertEqual(record[0]['files'][self.file.name]['before'][0],m.digest('v0\n'))
        self.assertNotIn('v0',m._fp_slot(self.s).read_text())
    def in_real_dir(self):
        # Obtain the CLI's own project directory from a harmless query,
        # then install only this test's synthetic transcript + checkpoints.
        self.s.session=None
        self.fixture.msg('/context')
        self.history=next((self.root/'projects').glob('*/'+self.s.session+'.jsonl'))
        self.snapdir=self.root/'file-history'/self.s.session
        self.snapdir.mkdir(mode=0o700,parents=True,exist_ok=True)
    def delta(self,kind):
        self.in_real_dir()
        self.add(name='Edit')
        snapshot=self.updates[0]['snapshot']
        backup=snapshot['trackedFileBackups'].pop(self.file.name)
        backup['realParentDir']=str(self.folder) if kind!='wrong-parent' else str(self.folder.parent)
        item=dict(type='file-history-delta',messageId=self.parent,snapshotMessageId=self.ud,
            trackingPath=self.file.name,backup=backup,timestamp=snapshot['timestamp'])
        if kind=='wrong-user':item['snapshotMessageId']=hist.sid()
        if kind=='duplicate':self.updates.append(item)
        self.updates.append(item)
        self.history.write_text(''.join(json.dumps(o)+'\n' for o in self.updates))
    def test_actual_sdk_delta_format(self):
        self.delta('valid')
        self.assertIn('已核对并回退',self.action())
        self.assertEqual('v0\n',self.file.read_text())
        self.assertEqual(['文件回退'],self.cards)
    def test_delta_reject_wrong_parent(self):
        self.delta('wrong-parent')
        with self.assertRaises(m.Blocked):self.action()
        self.assertFalse(self.cards)
    def test_delta_reject_wrong_message(self):
        self.delta('wrong-user')
        with self.assertRaises(m.Blocked):self.action()
        self.assertFalse(self.cards)
    def test_delta_reject_duplicate(self):
        self.delta('duplicate')
        with self.assertRaises(m.Blocked):self.action()
        self.assertFalse(self.cards)
    def test_native_write(self):
        self.in_real_dir()
        self.add()
        self.assertIn('已核对并回退',self.action())
        self.assertEqual('v0\n',self.file.read_text())
        self.assertEqual(['文件回退'],self.cards)
        self.assertIn('-v1',''.join(self.fixture.output))
        self.assertIn('+v0',''.join(self.fixture.output))
        self.assertEqual([],m._fp_read(self.s))
        self.assertIn('未执行',self.action())
    def test_native_edit_chain(self):
        self.in_real_dir()
        self.add(name='Edit')
        self.add('v2\n','Edit')
        self.assertIn('已核对并回退',self.action('回退文件 2'))
        self.assertEqual('v0\n',self.file.read_text())
    def test_native_new(self):
        self.in_real_dir()
        self.file.unlink()
        self.add()
        self.assertIn('已核对并回退',self.action())
        self.assertFalse(self.file.exists())
    def test_native_deny(self):
        self.in_real_dir()
        self.add()
        self.t.approval=lambda *a:False
        self.assertIn('已取消',self.action())
        self.assertEqual('v1\n',self.file.read_text())
    def test_native_user_change_at_approval(self):
        self.in_real_dir()
        self.add()
        def change(*a):
            self.file.write_text('manual\n')
            return self.grant(*a)
        self.t.approval=change
        with self.assertRaises(m.Blocked):self.action()
        self.assertEqual('manual\n',self.file.read_text())
        self.assertEqual(['文件回退'],self.cards)
    def test_native_backup_changed_at_approval(self):
        self.in_real_dir()
        self.add()
        def change(*a):
            self.backup.write_text('manual\n')
            return self.grant(*a)
        self.t.approval=change
        with self.assertRaises(m.Blocked):self.action()
        self.assertEqual('v1\n',self.file.read_text())
        self.assertEqual(['文件回退'],self.cards)
    def test_post_changed(self):
        self.add()
        self.file.write_text('manual')
        self.refused()
        self.assertEqual('manual',self.file.read_text())
    def test_same_content_different_inode(self):
        self.add()
        self.file.rename(self.folder/'old')
        self.file.write_text('v1\n')
        self.refused()
    def test_hardlink(self):
        self.add()
        os.link(self.file,self.folder/'other')
        self.refused()
    def test_symlink(self):
        self.add()
        other=self.folder/'other'
        self.file.rename(other)
        self.file.symlink_to(other)
        self.refused()
    def test_snapshot_changed(self):
        self.add()
        self.backup.write_text('manual')
        self.refused()
    def test_missing_backup(self):
        self.add()
        self.backup.unlink()
        self.refused()
    def test_mixed_command(self):
        job=self.add()
        del job._fp_batch
        m._fp_request(job,'Bash',{'command':'echo hi'},'shell')
        self.assertEqual([],m._fp_read(self.s))
    def test_failure(self):
        self.add(ack=False)
        self.assertEqual([],m._fp_read(self.s))
    def test_mode(self):
        self.add()
        self.s.planning=True
        self.assertIn('跟随 Claude Code',self.action())
        self.s.planning=False
        self.s.mode='只读'
        self.assertIn('跟随 Claude Code',self.action())
        self.assertFalse(self.cards)
    def test_bounds(self):
        self.assertIsNone(self.action('回退文件是啥'))
        self.assertIn('N',self.action('回退文件 0'))
        self.assertIn('未执行',self.action('回退文件 2'))
if __name__=='__main__':unittest.main(verbosity=2)
