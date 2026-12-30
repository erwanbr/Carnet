"""Storage & Cloud in the real application: run by test_carnet.py, as its own
process (it opens windows), with a home of its own."""
from datetime import date
import sys, os, time, traceback, json, gc, weakref, tempfile
import gi
gi.require_version('Gtk','4.0'); gi.require_version('Adw','1')
from gi.repository import Gio, GLib, Gtk, Adw
from pathlib import Path
import carnet
Gio.resources_register(Gio.Resource.load(str(Path(carnet.__file__).parent.parent/'carnet.gresource')))
from carnet.application import CarnetApplication
from carnet import cloud as cl, copies, disks
from carnet.db import Project, Media
def spin(s):
    end=time.monotonic()+s
    while time.monotonic()<end:
        GLib.MainContext.default().iteration(False); time.sleep(0.002)
def until(seen, most=5):
    """An animation lasts longer on a busy computer."""
    begun=time.monotonic()
    while not seen() and time.monotonic()-begun<most: spin(.05)
    return time.monotonic()-begun
R=[]
def ok(c,m): R.append(bool(c)); print('PASS' if c else 'FAIL', m, flush=True)
class App(CarnetApplication):
    """The real application, on an empty private home."""
    def do_command_line(self,_l):
        try: self.check()
        except Exception: traceback.print_exc()
        self.quit(); return 0
    def check(self):
        db=self.db
        p=db.get_project(db.save_project(Project(None,'Agadez')).id);
        self.open_project(p); w=self.get_windows()[0]; spin(1); root=Path(db.media_root(p.uuid)); root.mkdir(parents=True,exist_ok=True)
        d=w.dashboard; row=d.exports.card_rows['copies']
        note=lambda:(row.get_subtitle(),row.has_css_class('action-error'),row.has_css_class('action-warning'),d.exports.working.get_visible())
        ok(row.get_sensitive() and note()==('',False,False,False),f'empty project: the row active, nothing said {note()}')
        ok(w.stack.get_child_by_name('cloud') is None,'no Cloud tab')
        d.open_storage(); spin(.4); g=d.copies_dialog
        say=lambda:(g.card.verdict.get_label(),g.card.detail.get_label())
        ok(say()==('No media in this project yet','') and g.add_server.get_visible() and not g.server_row.get_visible(),f'nothing set up {say()}')
        d.close_storage(); spin(.3)
        ok(d.copies_dialog is None and w.cloud.get_parent() is None and w.cloud._watchers=={'dashboard'},f'closed: page back {w.cloud._watchers}')
        m=[Media(None,p.id,'photo',f'P{i}.NEF',f'P{i}.NEF',5,f'k{i}','',f'2026-12-0{i+1}T10:00:00') for i in range(4)]
        for x in m: (root/x.rel_path).write_bytes(b'photo')
        db.save_media(m); w.media.refresh(); spin(1.5)
        ok(note()==('4 media in one place only',False,True,False),f'alone {note()}')
        d.open_storage(); spin(.4); g=d.copies_dialog
        ok(say()==('4 media in one place only','Add a server or a backup disk'),f'alone, nothing set up {say()}')
        # the report of a past day (the first of these media): its copies
        rep=d.report; d.calendar.selected=date(2026,12,1); rep.show_day('2026-12-01')
        def texts(top):
            kid=top.get_first_child()
            while kid is not None:
                if isinstance(kid,Gtk.Label): yield kid.get_label()
                yield from texts(kid); kid=kid.get_next_sibling()
        told=lambda: [t for t in texts(rep._copies) if t] if rep._copies.get_visible() else []
        ALONE='1 media of that day exists in one place only'
        ok(ALONE in told(),f'report: a media really in one place {told()}')
        # a server appears (Preferences closed)
        cl.save_destinations(db,[cl.Destination('nas','attic','sftp://nowhere.invalid/x',False)])
        calls=[]; real=self.cloud.run; 
        def asked(*a,**k):      # not the service itself, 20 s after the start
            if not sys._getframe(1).f_code.co_filename.endswith('cloud_service.py'): calls.append(a)
        self.cloud.run=asked; soon=self.cloud.soon; self.cloud.soon=lambda:calls.append('soon')
        d.servers_changed(); spin(.2)
        ok(g.server_row.get_visible() and g.server_row.get_title()=='Not copied to a server' and not g.add_server.get_visible(),'a server to choose')
        db.set_setting(f'cloud:{p.uuid}',json.dumps({'destination':'nas','auto':True})); d.servers_changed(); spin(.2)
        ok(g.server_row.get_title()=='attic' and g.server_held.get_label()=='0 of 4' and g.server_row.get_subtitle().startswith('5 files left'),f'to send {g.server_row.get_subtitle()!r}')
        g.server_row.emit('activated'); until(w.cloud.get_mapped); ok(g.nav.get_visible_page().get_title()=='attic' and w.cloud.get_mapped(),'the page of the server opens')
        g.nav.pop(); took=until(lambda:not w.cloud.get_mapped())
        ok(w.cloud.watched and not w.cloud.get_mapped(),f'back to the list, still followed ({took:.1f} s)')
        # a sending starts, moves, stops, seen in the list and on the row
        c=self.cloud; looks=[]; import carnet.copies_dialog as cd; lk=cd.look_at; cd.look_at=lambda *a,**k:(looks.append(1),lk(*a,**k))[1]
        def start():
            c.running=p.uuid; c._arrived_at='nas'; c.progress=(0,1000); c.emit('changed',p.uuid)
        start()
        ok(g.server_row.get_subtitle().startswith('Sending…') and g.server_bar.get_visible() and g.server_stop.get_visible() and note()==('4 media in one place only',False,True,True) and say()[1]=='On their way to attic',f'sending starts {note()} {say()}')
        spin(.3); ok(60<=g.server_bar.get_width()<=100 and g.server_bar.get_height()>=4,f'its bar is seen, short {g.server_bar.get_width()} x {g.server_bar.get_height()}')
        pulses=[]; bar=g.server_bar; bar.pulse=lambda: pulses.append(1); c.progress=(1500,30_000_000); c.emit('changed',p.uuid); c.progress=(1600,30_000_000); c.emit('changed',p.uuid); del bar.pulse
        ok(len(pulses)==2 and bar.get_visible(),f'small files first: the bar moves though nothing can be measured {pulses}')
        c.progress=(500,1000); c.emit('changed',p.uuid); ok(g.server_bar.get_fraction()==.5 and '500' in g.server_row.get_subtitle(),'it moves')
        c._arrived={m[0].uuid,m[1].uuid}; c._sending={x.uuid:'' for x in m}; c.emit('copies-changed',p.uuid)
        ok(g.server_held.get_label()=='2 of 4' and note()[0]=='2 media in one place only' and not looks,f'counted as they come, no disk read {g.server_held.get_label()} {looks}')
        files=[]; ri=c.items; c.items=lambda *a,**k:(files.append(1),ri(*a,**k))[1]
        c._arrived.discard(m[0].uuid); d._count_alone(); rep.show_day('2026-12-01'); files.clear(); before=told(); c._arrived.add(m[0].uuid); c._arrived.discard(m[1].uuid); c.emit('copies-changed',p.uuid); until(lambda: ALONE not in told()); del c.items
        ok(ALONE in before and ALONE not in told() and any('sent to attic' in t for t in told()) and not files,f'report: during a sending, what arrived is no longer alone, no file read {before} {told()} {files}')
        c._arrived.discard(m[0].uuid); c.emit('copies-changed',p.uuid); until(lambda: ALONE in told()); ok(ALONE in told(),f'report: still told while it is alone {told()}')
        c._arrived=set(); c.running=''; db.set_setting(f'cloud_state:{p.uuid}',json.dumps({'destination':'nas','sent':{},'failed':{m[0].uuid:'x',m[1].uuid:'y'}})); c.emit('changed',p.uuid); c.emit('copies-changed',p.uuid)
        ok(note()==('2 files could not be sent',True,False,False) and g.server_send.get_visible() and g.server_icon.get_icon_name()=='dialog-error-symbolic' and not g.server_bar.get_visible(),f'ends with failures {note()}')
        start(); ok(note()==('2 files could not be sent',True,False,True),f'a problem stays beside the wheel {note()}')
        c.running=''; db.set_setting(f'cloud_state:{p.uuid}',json.dumps({'destination':'nas','sent':{},'error':'gone','failed':{'a':'b'}})); c.emit('changed',p.uuid)
        ok(note()[0]=='The copy to attic is failing' and g.server_row.get_subtitle()=='The copy is failing',f'failing first {note()}')
        db.set_setting(f'cloud_state:{p.uuid}',json.dumps({'destination':'nas','sent':{},'verify_failed_at':'2026-12-01T10:00:00Z','verify_error':'No <b>'})); c.emit('changed',p.uuid)
        ok(note()[0]=='The check of attic failed' and g.server_alert.get_visible(),f'the check {note()}')
        full={i.key:i.signature for i in c.items(p,c.settings(p),None)}|{'project':db.get_project(p.id).updated_at}
        db.set_setting(f'cloud_state:{p.uuid}',json.dumps({'destination':'nas','sent':full})); c.emit('changed',p.uuid); c.emit('copies-changed',p.uuid)
        ok(note()==('',False,False,False) and say()==('Every media is in two places at least','') and g.server_row.get_subtitle()=='Everything is there',f'all well {note()} {say()} {g.server_row.get_subtitle()}')
        start(); ok(note()==('Sending to attic…',False,False,True),f'only sending {note()}'); c.running=''; c.emit('changed',p.uuid)
        # backup disk failures and copying
        b=self.backup; bd=Path(tempfile.mkdtemp()); disk=copies.new_disk(str(bd)); copies.save_disks(db,[disk])
        b._failed[(disk.id,p.uuid)]={m[0].uuid:'full'}; b.emit('changed',p.uuid); ok(note()[:2]==('1 media could not be copied',True),f'a backup disk failing {note()}'); b._failed.clear()
        from types import SimpleNamespace as NS
        job=NS(disk=disk,project=p,task=1,held=0,copied=1,total=4,fraction=.25,stop=None); b._jobs.append(job); b.emit('changed',p.uuid)
        ok(note()==(f'Copying to {disk.name}…',False,False,True) and disk.id in g._copying,f'copying {note()}'); b._jobs.remove(job); copies.save_disks(db,[]); b.emit('changed',p.uuid)
        ok(note()==('',False,False,False),f'copied {note()}')
        # server removed
        cl.save_destinations(db,[]); d.servers_changed(); spin(.2); ok(g.add_server.get_visible() and not g.server_row.get_visible(),'server removed')
        cl.save_destinations(db,[cl.Destination('nas','A & B <i>','sftp://nowhere.invalid/x',False)]); d.servers_changed(); ok(g.server_row.get_title()=='A & B <i>' and not g.server_row.get_use_markup(),'a name with & and <')
        d.close_storage(); spin(.3); g=None
        # open and close twenty times
        before=db.get_setting(f'cloud:{p.uuid}'),db.get_setting(f'cloud_state:{p.uuid}'); calls.clear(); refs=[]
        for n in range(20):
            d.open_storage(server=n%2==1); refs.append(weakref.ref(d.copies_dialog)); spin(.05); d.copies_dialog.close() if n%3 else d.close_storage(); spin(.2)
        gc.collect(); spin(.3); gc.collect()
        left=sum(r() is not None for r in refs)
        ok(left<=1 and w.cloud._watchers=={'dashboard'} and w.cloud._timer and w.cloud.get_parent() is None,f'20 times: {left} left, {w.cloud._watchers}')
        ok(before==(db.get_setting(f'cloud:{p.uuid}'),db.get_setting(f'cloud_state:{p.uuid}')) and not calls,f'opening changes and sends nothing {calls}')
        # closed during a sending, then hidden dashboard
        d.open_storage(); start(); d.close_storage(); ok(c.running==p.uuid and d.exports.working.get_visible(),'closed during a sending: it goes on'); 
        w.stack.set_visible_child_name('notes'); until(lambda:not w.cloud.watched); ok(not w.cloud.watched and not w.cloud._timer,f'Dashboard hidden: nothing read {w.cloud._watchers} {d.get_mapped()}')
        w.stack.set_visible_child_name('dashboard'); until(lambda:w.cloud.watched); ok(w.cloud.watched and d.exports.working.get_visible(),'shown again')
        d.open_storage(); spin(.2); w.set_visible(False); until(lambda:not w.cloud.watched); ok(not w.cloud.watched,'locked: nothing read'); w.present(); until(lambda:'storage' in w.cloud._watchers); ok('storage' in w.cloud._watchers,'unlocked: followed again')
        d.close_storage(); spin(.2); c.running=''; cl.save_destinations(db,[]); db.set_setting(f'cloud:{p.uuid}','{}')
        # a mirror: this computer receives the project from another one
        from carnet.cloud_service import own_mirror
        f=own_mirror(db)/p.uuid; (f/'media').mkdir(parents=True); (f/'manifest').write_text(json.dumps({'files':{x.uuid:{'size':5,'path':'media/'+x.rel_path} for x in m[:2]}}))
        for x in m[2:]: (root/x.rel_path).unlink()
        part=f/'media'/'.P2.NEF.part'; part.write_bytes(b'x'); w.cloud._sender=lambda:'laptop'; w.media.refresh(); spin(1.5); w.cloud.refresh(); spin(.5)
        ok(note()==('Receiving from laptop…',False,False,True),f'mirror receiving {note()}')
        rep.show_day('2026-12-01'); ok(d.alone&{x.uuid for x in m[:2]}==set() and told()==[],f'report on a mirror: what the other computer sent is there too {told()}')
        rep.show_day('2026-12-03'); ok('1 media not received yet' in told() and not any('one place' in t for t in told()),f'report on a mirror: what has not come yet {told()}')
        from carnet.end_of_day_window import check as evening
        ok(evening(w,'2026-12-01').alone==0 and evening(w,'2026-12-03').alone==1,'end of the day on a mirror: the same count')
        whole=(f/'manifest').read_text(); gone=json.loads(whole); gone['files'][m[0].uuid][cl.GONE]=True; (f/'manifest').write_text(json.dumps(gone)); w.cloud.refresh(); rep.show_day('2026-12-01')
        ok(ALONE in told() and evening(w,'2026-12-01').alone==1,f'report on a mirror: the other computer no longer has it, alone here {told()}'); (f/'manifest').write_text(whole); w.cloud.refresh()
        d.open_storage(); spin(.4); g=d.copies_dialog
        ok(say()==('Receiving from laptop…','2 media to come') and g.server_row.get_title()=='laptop' and g.server_row.get_subtitle()=='Sends its media here' and g._server_page.get_title()=='laptop' and g.server_held.get_label()=='2 of 4',f'mirror, the window {say()} {g.server_held.get_label()}')
        w.cloud._sender=lambda:''; w.cloud.refresh(); spin(.3); ok(g.server_row.get_title()=='Another computer' and g._server_page.get_title()=='Cloud','mirror of an unknown computer'); w.cloud._sender=lambda:'laptop'; w.cloud.refresh()
        (root/m[2].rel_path).write_bytes(b'photo'); w.media.refresh(); spin(1.5); w.cloud.refresh(); spin(.5); g.show()
        until(lambda:(g.show(),'3 of 4' in list(texts(g._disks)))[1],10); here=list(texts(g._disks))
        ok(g.server_held.get_label()=='2 of 4' and 'This computer' in here and '3 of 4' in here,f'mirror: what came, and what is here {g.server_held.get_label()} {here}')
        (root/m[2].rel_path).unlink(); w.media.refresh(); spin(1.5); w.cloud.refresh(); spin(.3)
        part.unlink(); os.utime(f/'manifest',(time.time()-900,)*2); until(lambda:note()[0]=='2 media not received yet',15)
        ok(note()==('2 media not received yet',False,True,False) and say()[0]=='2 media not received yet',f'mirror: the end seen by itself {note()} {say()}'); g=None
        d.close_storage(); spin(.2); start(); d.open_storage(); spin(.2)
        page=w.cloud; self.show_manager(); spin(.5)
        ok(w.get_application() is None and not page.watched and not page._timer,'project closed with the dialog open, during a sending')
        c.emit('changed',p.uuid); b.emit('progress',p.uuid); c.emit('copies-changed',p.uuid); c.running=''; spin(.2)
        print('DONE',sum(R),'of',len(R))
app=App(); app.set_flags(Gio.ApplicationFlags.NON_UNIQUE|Gio.ApplicationFlags.HANDLES_COMMAND_LINE); app.run(['carnet'])
