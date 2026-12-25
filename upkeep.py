"""Looks after the server's own data: a backup of the queue every day, putting one back, and deleting old results if you ask for it."""
import json, os, re, secrets, shutil, sqlite3, time, zipfile
from pathlib import Path

DAY = 86400
KEPT = 14                     # days of backups
CHOICES = (0, 7, 30, 90, 365)   # days to keep results. 0 keeps them until they are removed by hand
NAME = re.compile(r'gridopia-\d{4}-\d\d-\d\d\.zip')
DB = 'gridopia.db'
UNDONE = "('wait','run','pub','ask')"


def sound(path):
    """Is this a whole, undamaged queue?"""
    db = sqlite3.connect(path)
    try:
        return db.execute('pragma integrity_check').fetchone()[0] == 'ok' and bool(db.execute("select 1 from sqlite_master where name='jobs'").fetchone())
    except sqlite3.DatabaseError:
        return False
    finally:
        db.close()


class Upkeep:
    def __init__(self, f):
        self.f, self.dir = f, f.data / 'backups'
        self.dir.mkdir(mode=0o700, exist_ok=True)
        self.tried, self.told, self.cleaned, self.trouble = 0, 0, 0, ''
        self.look()

    def look(self):
        self.have = sorted((p for p in self.dir.iterdir() if NAME.fullmatch(p.name)), reverse=True)
        self.last = self.have[0].stat().st_mtime if self.have else 0

    def tick(self):
        """Now and then: a backup when the last one is a day old, then the clean-up."""
        now = time.time()
        if not 0 <= now - self.last < DAY and now - self.tried > 3600:
            self.backup()
        if now - self.cleaned > DAY / 4 and not self.trouble:   # never delete while backups are failing
            self.cleaned = now
            with self.f.lock:
                if self.days():
                    self.clean(self.days())

    # ---- backups
    def backup(self):
        """Copy the queue while it is in use, check the copy, and only then let it replace anything. True if it worked."""
        self.tried = time.time()
        tmp = self.f.data / 'tmp' / f'backup-{secrets.token_hex(6)}'
        pack = tmp.with_suffix('.zip')
        try:
            size = (self.f.data / DB).stat().st_size
            if shutil.disk_usage(self.f.data).free < 3 * size + (500 << 20):
                raise OSError('the disk is nearly full')
            a, b = sqlite3.connect(self.f.data / DB, timeout=30), sqlite3.connect(tmp)
            try:
                a.backup(b)
                b.execute('pragma journal_mode=delete')
            finally:
                a.close()
                b.close()
            if not sound(tmp):
                raise OSError('the queue looks damaged, so the older backups were kept')
            with zipfile.ZipFile(pack, 'w', zipfile.ZIP_DEFLATED) as z:
                z.write(tmp, DB)
            os.chmod(pack, 0o600)
            os.replace(pack, self.dir / time.strftime('gridopia-%Y-%m-%d.zip'))
            self.look()
            for p in self.have[KEPT:]:
                p.unlink()
            self.look()
            self.trouble = ''
        except (OSError, sqlite3.Error) as e:
            self.trouble = getattr(e, 'strerror', None) or str(e)
            with self.f.lock:
                self.f.say(f'The backup failed: {self.trouble}')
                if time.time() - self.told > DAY:
                    self.told = time.time()
                    self.f.alert('The backup failed', f'{self.trouble[:1].upper() + self.trouble[1:]}. It tries again every hour.', 'storage', 'backup')
        finally:
            for p in tmp.parent.glob(tmp.name + '*'):   # some versions of SQLite leave a helper file beside it
                p.unlink()
        if not self.trouble:
            with self.f.lock:
                self.share()
        return not self.trouble

    def share(self, now=False):
        """Once a week, also put a copy in the folder finished files go to, since a backup on the same disk goes when the disk does."""
        to = self.f.folder()
        s = self.f.one("select * from saves where what='backup'")
        if to and self.have and (now or not s or s['state'] != 'done' or s['machine'] != to['machine'] or time.time() - s['at'] > 6.5 * DAY):
            p = self.have[0]
            self.f.queue_save('backup', 'Gridopia backups', p.name, [{'job': 0, 'path': p.name, 'size': p.stat().st_size, 'sha': self.f.print_of(p)}], to['machine'], to['folder'])

    # ---- old results
    def days(self):
        r = self.f.one("select v from settings where k='keep'")
        return json.loads(r['v']) if r else 0

    def old(self, days):
        """What a clean-up would delete: jobs and whole renders that ended that long ago and that you are done with.
        Left alone: anything in Review, and anything not yet in your folder."""
        f, cut = self.f, time.time() - days * DAY
        waiting = {r['what'] for r in f.all("select what from saves where state!='done'")} if f.folder() else set()
        over = "(state in('done','failed') and reviewed=1 or state='cancelled') and finished<?"
        rs = [r for r in f.all(f'select id,sha from renders where {over}', cut) if f"r{r['id']}" not in waiting]
        js = [j for j in f.all(f"select id,files from jobs where scene=0 and {over}", cut) if f"j{j['id']}" not in waiting]
        for r in list(rs):
            mine = f.all('select id,files,state from jobs where scene=?', r['id'])
            if any(j['state'] in ('wait', 'run', 'pub', 'ask') for j in mine):
                rs.remove(r)
            else:
                r['jobs'] = mine
        return rs, js

    def preview(self, days):
        if days not in CHOICES:
            return None
        rs, js = self.old(days) if days else ([], [])
        ids = {j['id'] for j in js} | {j['id'] for r in rs for j in r['jobs']}
        return {'jobs': len(js), 'renders': len(rs), 'size': sum(o['size'] for o in self.f.all('select job,size from outputs') if o['job'] in ids)}

    def clean(self, days):
        rs, js = self.old(days)
        if not rs and not js:
            return
        size = self.preview(days)['size']
        every = js + [j for r in rs for j in r['jobs']]
        shas = {r['sha'] for r in rs} | {x['sha'] for j in every for x in json.loads(j['files'])}
        self.f.run('begin')
        for j in every:
            self.f.run('delete from outputs where job=?', j['id'])
            self.f.run('delete from jobs where id=?', j['id'])
            self.f.run('delete from saves where what=?', f"j{j['id']}")
        for r in rs:
            self.f.run('delete from renders where id=?', r['id'])
            self.f.run('delete from saves where what=?', f"r{r['id']}")
        self.f.run('commit')
        for j in every:
            shutil.rmtree(self.f.data / 'store' / str(j['id']), ignore_errors=True)
        self.f.drop(shas)
        for sha in shas:
            if not (self.f.data / 'inputs' / sha).exists():
                self.f.run('delete from uploads where sha=?', sha)   # so a project's AI sends it again
        what = [f"{n} old {w}{'' if n == 1 else 's'}" for n, w in ((len(js), 'job'), (len(rs), 'render')) if n]
        self.f.say(f"Cleaned up {' and '.join(what)}, {size / 1e6:.0f} MB")

    def state(self):
        return {'keep': self.days(), 'last': self.last, 'n': len(self.have), 'trouble': self.trouble}


# ---- one server at a time, and putting a backup back
def hold(data):
    """Claim this folder until the program ends. None if another server has it."""
    f = open(Path(data) / 'lock', 'a+')
    try:
        if os.name == 'nt':
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except OSError:
        f.close()
        return None


def restore(data, path):
    """Put a backup in place of the queue. The queue it replaces is set aside, not deleted. Returns what to tell the owner."""
    data, path = Path(data).resolve(), Path(path).expanduser()
    if not path.is_file():
        path = data / 'backups' / path.name
    data.mkdir(parents=True, exist_ok=True)
    held = hold(data)
    if not held:
        raise ValueError('Stop the server first')
    new = data / f'restore-{secrets.token_hex(6)}'
    try:
        try:
            with zipfile.ZipFile(path) as z, z.open(DB) as i, open(new, 'wb') as o:
                shutil.copyfileobj(i, o)
        except (OSError, KeyError, zipfile.BadZipFile) as e:
            raise ValueError(f'That is not a backup this can read: {path}') from e
        if not sound(new):
            raise ValueError('That backup is damaged, so nothing was changed')
        os.chmod(new, 0o600)
        # Numbers must never be used twice, or a new job would find an old one's files.
        top = {'jobs': max([int(p.name) for p in (data / 'store').glob('*') if p.name.isdigit()], default=0), 'renders': 0}
        if (data / DB).exists():
            try:
                now = sqlite3.connect(data / DB)
                for t, n in now.execute("select name,seq from sqlite_sequence where name in('jobs','renders')"):
                    top[t] = max(top[t], n)
                now.close()
            except sqlite3.DatabaseError:   # damaged, which may be why we are here
                top = {t: n + 1000 for t, n in top.items()}
        db = sqlite3.connect(new)
        for t, n in top.items():
            if db.execute(f'select 1 from {t} limit 1').fetchone() or n:
                was = db.execute('select seq from sqlite_sequence where name=?', (t,)).fetchone()
                db.execute('delete from sqlite_sequence where name=?', (t,))
                db.execute('insert into sqlite_sequence values(?,?)', (t, max(n, was[0] if was else 0)))
        gone = [(o[0], o[1]) for o in db.execute('select job,path from outputs') if not (data / 'store' / str(o[0]) / o[1]).exists()]
        db.executemany('delete from outputs where job=? and path=?', gone)
        db.execute("update jobs set state='wait',machine=null,p=null where state in('run','pub')")
        # Some of this work may have been done since the backup, so nothing starts until the owner looks.
        paused = [r[0] for r in db.execute(f'select distinct project from jobs where state in{UNDONE}')]
        db.executemany('update projects set paused=1 where id=?', [(p,) for p in paused])
        db.commit()
        db.close()
        aside = data / time.strftime('replaced-%Y-%m-%d-%H%M%S')
        aside.mkdir(mode=0o700)
        for s in ('', '-wal', '-shm'):
            if (data / (DB + s)).exists():
                os.replace(data / (DB + s), aside / (DB + s))
        os.replace(new, data / DB)
    finally:
        for p in data.glob(new.name + '*'):
            p.unlink()
        held.close()
    return (f'Restored {path.name}. The queue it replaced is in {aside}.'
            + (f" {len(gone)} result file{'' if len(gone) == 1 else 's'} from then {'is' if len(gone) == 1 else 'are'} no longer on the server." if gone else '')
            + (f" Paused, because they have unfinished jobs that may have been done since: {', '.join(paused)}. Resume each one on the first page." if paused else '') + ' Now start the server.')
