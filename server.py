#!/usr/bin/env python3
"""Gridopia server: keeps the job queue, hands jobs to machines, stores results, serves the dashboard.

  python3 server.py              only this computer can reach it
  python3 server.py --tailscale  this computer and your Tailscale devices can reach it

Needs Python 3.9+ and nothing else.
"""
import argparse, collections, hashlib, hmac, json, mimetypes, os, re, secrets, shutil, sqlite3, subprocess, sys, threading, time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import ai, alerts, hours, rules, scenes, upkeep

HERE = Path(__file__).resolve().parent
OFFLINE = 15      # seconds without a report before a machine shows as offline
LITTLE = 5 << 30    # bytes of free disk space that are worth an alert
REQUEUE = 45      # seconds before its jobs go back in the queue
MOST = 200        # unfinished jobs one project's key may have
MAX_TRIES = 3     # a job that loses its machine this many times is marked failed
IDLE = 300        # seconds without a key or mouse before a computer counts as free, if you ask for that
HOLD = 600        # seconds a job may stay paused before another free machine takes it over
CODE = 900        # seconds a one-time code for a new machine works
KINDS = ('CPU', 'Metal', 'OptiX', 'HIP')   # Metal is Apple graphics, OptiX NVIDIA, HIP AMD
NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._ -]{0,39}')
SHA = re.compile(r'[0-9a-f]{64}')
MODEL = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}')   # a model's name in Ollama

SCHEMA = '''
create table if not exists machines(id text primary key, uid text, takes text, slots int, os text, util real, what text, disk text,
  scratch int default 0, seen real, reserved int default 0, off int default 0, clear int default 0, pos integer);
create table if not exists projects(id text primary key, paused int default 0, pos integer, used real);
create table if not exists jobs(id integer primary key autoincrement, project text, cmd text, need text, slots int, pin text,
  files text, state text, machine text, tries int default 0, p real, sent int default 0, size int default 0, tail text default '',
  why text default '', code int, created real, started real, finished real, reviewed int default 0, frames int default 0);
create table if not exists outputs(job int, path text, size int, sha text, primary key(job, path));
create table if not exists log(id integer primary key autoincrement, at real, t text);
create table if not exists speeds(project text, kind text, machine text, n int, secs real, per text default '', primary key(project, kind, machine));
create table if not exists allowed(id text primary key, project text, cmd text, at real);
create table if not exists devices(endpoint text primary key, p256dh text, auth text, name text, at real);
create table if not exists settings(k text primary key, v text);
create table if not exists requests(id integer primary key autoincrement, at real, text text, files text default '[]', tz int default 0, state text, reply text default '', finished real);
create table if not exists calls(id integer primary key autoincrement, at real, role text, model text, secs real, tokens int default 0, note text default '', ok int default 0);
create table if not exists doors(project text primary key, hash text, made real, used real default 0);
create table if not exists uploads(project text, sha text, primary key(project, sha));
create table if not exists renders(id integer primary key autoincrement, project text, label text, name text, sha text, lo int, hi int, video int, skip text default '[]',
  state text, why text default '', info text default '{}', created real, began real, finished real, reviewed int default 0);
create table if not exists saves(what text primary key, project text, top text, files text, machine text, folder text, state text, why text default '', place text default '', at real, finished real);
create table if not exists checked(id text primary key, at real);
create index if not exists jobs_state on jobs(state, reviewed);
'''
ADDED = (('projects', 'trust', 'int default 0'), ('machines', 'facts', "text default '{}'"), ('jobs', 'units', 'int default 0'), ('jobs', 'pick', "text default ''"),
         ('jobs', 'source', "text default 'you'"), ('jobs', 'lock', "text default ''"), ('jobs', 'ask', "text default ''"), ('jobs', 'known', 'int default 0'),
         ('jobs', 'req', 'int default 0'), ('jobs', 'avoid', "text default '[]'"), ('jobs', 'prefer', "text default ''"), ('jobs', 'start', 'real default 0'), ('jobs', 'fixes', 'int default 0'), ('jobs', 'note', "text default ''"),
         ('calls', 'via', "text default ''"), ('calls', 'cost', 'real default 0'),
         ('jobs', 'label', "text default ''"), ('jobs', 'door', 'int default 0'),
         ('machines', 'care', 'int default 0'), ('machines', 'want', 'int default 0'), ('jobs', 'held', 'real default 0'), ('jobs', 'froze', 'int default 0'),   # care: take work only after this many seconds of nobody using it. want: an update was asked for. held: paused since
         ('jobs', 'scene', 'int default 0'), ('jobs', 'part', "text default ''"), ('jobs', 'lo', 'int default 0'))   # door: sent with a project's own key. label: which part of the project it belongs to. These are columns newer than the first version


class Bad(Exception):
    def __init__(self, msg, code=400):
        super().__init__(msg)
        self.code = code


def need(ok, msg, code=400):
    if not ok:
        raise Bad(msg, code)


def called(j):
    """What to call the work a job belongs to: its project, and its label if it has one."""
    return j['project'] + (f", {j['label']}" if j['label'] else '')


def plural(n, word):
    return f'{n} {word}{"" if n == 1 else "s"}'


class Gridopia:
    def __init__(self, data):
        self.data = Path(data).resolve()
        for d in ('store', 'inputs', 'tmp'):
            (self.data / d).mkdir(parents=True, exist_ok=True)
        for f in (self.data / 'tmp').iterdir():
            f.unlink()
        sec = self.data / 'secrets.json'
        if not sec.exists():
            with os.fdopen(os.open(sec, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as f:
                json.dump({'password': secrets.token_urlsafe(18), 'machine_key': secrets.token_urlsafe(24)}, f, indent=1)
        s = json.loads(sec.read_text())
        self.password, self.key = s['password'], s['machine_key']
        self.session = hmac.new(self.password.encode(), b'gridopia-session', hashlib.sha256).hexdigest()
        self.lock = threading.RLock()
        self.db = sqlite3.connect(self.data / 'gridopia.db', check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute('pragma journal_mode=wal')
        self.db.executescript(SCHEMA)
        for t, c, kind in ADDED:
            if c not in [r['name'] for r in self.db.execute(f'pragma table_info({t})')]:
                self.db.execute(f'alter table {t} add column {c} {kind}')
        self.hist = collections.defaultdict(lambda: collections.deque([0] * 60, 60))
        self.last_start = None
        self.agents, self.dropped, self.told = {}, {}, {}   # AI agents by machine, machines that vanished while working, and what was already reported
        self.codes, self.wrong, self.trouble, self.newest = {}, 0, {}, (0, '')   # one-time codes for new machines, wrong guesses at them, updates that failed, and the reporter's current version
        self.batches = {}   # project: how its current run of jobs is going, for alerts
        self.alerts = alerts.Alerts(self.data, self.device_gone)
        self.team = ai.Team(self)
        self.scenes = scenes.Scenes(self)
        self.upkeep = upkeep.Upkeep(self)
        self.hours = hours.Hours(self)
        self.db.execute('create index if not exists jobs_scene on jobs(scene)')
        # Machines get a fresh grace period when the server restarts, so running jobs carry on.
        self.db.execute("update machines set seen=? where id in(select machine from jobs where state in('run','pub'))", (time.time(),))

    # ---- small helpers
    # These take the lock themselves. Two threads that use the database at the same moment can read each other's rows.
    def all(self, q, *a):
        with self.lock:
            return [dict(r) for r in self.db.execute(q, a)]

    def one(self, q, *a):
        with self.lock:
            r = self.db.execute(q, a).fetchone()
            return dict(r) if r else None

    def run(self, q, *a):
        with self.lock:
            return self.db.execute(q, a)

    def say(self, t):
        self.run('insert into log(at,t) values(?,?)', time.time(), t)
        self.run('delete from log where id<=(select max(id) from log)-500')

    def keep(self, data):
        """Store a file for jobs to use, and return its fingerprint."""
        sha = hashlib.sha256(data).hexdigest()
        if not (self.data / 'inputs' / sha).exists():
            tmp = self.data / 'tmp' / secrets.token_hex(12)
            tmp.write_bytes(data)
            os.replace(tmp, self.data / 'inputs' / sha)
        return sha

    @staticmethod
    def print_of(path):
        """A file's fingerprint."""
        h = hashlib.sha256()
        with open(path, 'rb') as f:
            while c := f.read(1 << 20):
                h.update(c)
        return h.hexdigest()

    def drop(self, shas):
        """Delete these files, except the ones a job or a render still uses."""
        kept = {f['sha'] for j in self.all("select files from jobs where files!='[]'") for f in json.loads(j['files'])} | {r['sha'] for r in self.all('select sha from renders')}
        for sha in shas - kept:
            (self.data / 'inputs' / sha).unlink(missing_ok=True)

    def machine(self, i):
        m = self.one('select * from machines where id=?', i)
        need(m, 'No such machine', 404)
        return m

    def job(self, i):
        j = self.one('select * from jobs where id=?', i)
        need(j, 'No such job', 404)
        return j

    def version(self):
        """Which reporter this server hands out."""
        f = HERE / 'agent.py'
        at = f.stat().st_mtime_ns
        if self.newest[0] != at:
            self.newest = at, hashlib.sha256(f.read_bytes()).hexdigest()
        return self.newest[1]

    # ---- new machines
    def code(self):
        """A code that lets one new machine in. It is short, so it works once and not for long."""
        now = time.time()
        self.codes = {c: t for c, t in self.codes.items() if t > now}
        c = ''.join(secrets.choice('abcdefghjkmnpqrstuvwxyz23456789') for _ in range(12))
        self.codes[c], self.wrong = now + CODE, 0
        return c

    def join(self, b):
        code, name, uid = str(b.get('code')).strip().lower(), b.get('name'), b.get('uid')
        if self.codes.get(code, 0) < time.time():
            self.wrong += 1
            if self.wrong >= 20:   # somebody is guessing
                self.codes.clear()
            raise Bad('That code does not work. Codes work once, for 15 minutes. Open Connect a machine in the dashboard for a new one', 401)
        need(isinstance(name, str) and NAME.fullmatch(name), 'Machine names use letters, numbers, spaces, dots and dashes, up to 40')
        m = self.one('select uid,seen from machines where id=?', name)
        need(not m or m['uid'] == uid or time.time() - m['seen'] > REQUEUE, f'Another machine is already connected as {name}. Add --name and a different one', 409)
        del self.codes[code]
        self.say(f'{name} joined with a one-time code')
        return {'key': self.key}

    # ---- sending finished files to a folder
    def folder(self):
        """Where finished files go: a machine, by the id its reporter keeps, and a folder on it. None if they stay here."""
        r = self.one("select v from settings where k='folder'")
        return json.loads(r['v']) if r else None

    def set_folder(self, name, path):
        self.run("delete from settings where k='folder'")
        self.run("delete from saves where what='folder'")
        if not name:
            self.run("delete from saves where state='wait'")
            return self.say('Finished files stay on the server')
        m, path = self.machine(name), str(path or '').strip()
        need(0 < len(path) <= 300 and not re.search(r'[\x00-\x1f]', path) and re.match(r'~[/\\]|/|[A-Za-z]:[/\\]', path), 'Write the whole folder, such as ~/Gridopia or D:\\Renders')
        self.run("insert into settings values('folder',?)", json.dumps({'machine': m['uid'], 'folder': path}))
        self.run("update saves set machine=?,folder=?,at=? where state='wait'", m['uid'], path, time.time())   # those still on their way go to the new folder
        self.queue_save('folder', '', '', [], m['uid'], path)   # tries the folder now, rather than when a render ends
        self.say(f'Finished files go to {path} on {name}')

    def queue_save(self, what, project, top, files, uid, folder):
        self.run("insert or replace into saves(what,project,top,files,machine,folder,state,at) values(?,?,?,?,?,?,'wait',?)", what, project, top, json.dumps(files), uid, folder, time.time())

    def send(self, what):
        """Send a finished job (j12) or render (r3) to the chosen folder: one file by itself, or several in a folder of their own."""
        to, i = self.folder(), int(what[1:])
        need(to, 'Choose a folder under Storage first')
        if what[0] == 'r':
            r = self.scenes.get(i)
            need(r and r['state'] == 'done', 'That render has not finished')
            files = self.all("select o.* from outputs o join jobs j on j.id=o.job where j.scene=? and j.part='join' and j.state='done' and o.path like '%.mp4' order by j.id desc limit 1", i) or self.scenes.frames(r)
            project, many = r['project'], re.sub(r'[^A-Za-z0-9_-]+', '-', r['name']).strip('-') + ' frames'
        else:
            j = self.job(i)
            need(j['state'] == 'done', 'That job has not finished')
            files, project, many = self.all('select * from outputs where job=? order by path', i), j['project'], f"{j['label']} job {i}".strip()
        need(files, 'It has no files to send')
        files = [{k: o[k] for k in ('job', 'path', 'size', 'sha')} for o in files]
        one = files[0]['path'].split('/')[-1]
        self.queue_save(what, project, many if len(files) > 1 else many.replace(' frames', '') + one[one.rfind('.'):] if what[0] == 'r' else one, files, to['machine'], to['folder'])

    def offer(self, what):
        """Something finished by itself: send it on if you asked for that."""
        try:
            if self.folder():
                self.send(what)
        except Bad:
            pass   # it made no files

    def saved(self, b):
        """A machine says how a delivery went."""
        m = self.machine(b['name'])
        s = self.one("select * from saves where what=? and machine=? and at=? and state='wait'", b['what'], m['uid'], b['at'])
        need(s, 'That delivery moved on', 409)
        ok, why = b.get('ok') is True, str(b.get('why') or '')[:300]
        self.run('update saves set state=?,why=?,place=?,finished=? where what=?', 'done' if ok else 'failed', why, str(b.get('place') or '')[:500], time.time(), s['what'])
        if s['what'] != 'folder':
            self.say(f"{s['project']}: {s['top']} " + (f"saved on {m['id']}" if ok else f"could not be saved on {m['id']}: {why}"))
            if not ok and time.time() - self.told.get('save', 0) > 1800:
                self.told['save'] = time.time()
                self.alert('A finished file could not be saved', f"{s['top']} on {m['id']}: {why}", 'storage', 'save')

    def about_save(self, what):
        s = self.one('select what,project,top,machine,folder,state,why,place,at,finished from saves where what=?', what)
        m = s and self.one('select id from machines where uid=?', s['machine'])
        return s and {**s, 'machine': m['id'] if m else 'a removed machine'}

    # ---- alerts
    def device_gone(self, endpoint):
        with self.lock:
            self.run('delete from devices where endpoint=?', endpoint)

    def alert(self, title, text, page='', tag=''):
        self.alerts.send(self.all('select * from devices'), title, text, page, tag)

    def count(self, j, state, quiet=False):
        """Note a finished job. The first failure alerts at once; the rest waits until the project goes quiet."""
        if j['scene']:   # a render speaks for its pieces
            return
        b = self.batches.setdefault((j['project'], j['label']), {'name': called(j), 'since': j['started'] or time.time(), 'done': 0, 'failed': 0})
        b[state] += 1
        b['at'] = time.time()
        if state == 'failed' and not quiet and not b.get('told'):
            b['told'] = True
            self.alert(f"{b['name']}: a job failed", f"Job {j['id']}: {self.job(j['id'])['why']}", 'review', f"{b['name']} failed")

    def wrap_up(self):
        now = time.time()
        for k, b in list(self.batches.items()):
            if now - b['at'] > 20 and not self.one("select 1 from jobs where project=? and label=? and state in('wait','run','pub')", *k):
                del self.batches[k]
                if b['at'] - b['since'] > 60:   # nobody needs an alert for a quick one
                    self.alert(f"{b['name']} is finished", f"{plural(b['done'], 'job')} done" + (f", {b['failed']} failed" if b['failed'] else '') + f" in {span(b['at'] - b['since'])}", 'review', f"{b['name']} finished")

    # ---- what a job may do without asking
    def judge(self, project, cmd, kind, pin, files, avoid=()):
        """For jobs you didn't write yourself: the command to run, its lock, whether its files are known, and reasons to ask you first."""
        if self.one('select 1 from allowed where id=?', rules.same(project, cmd, files)):
            return cmd, '', 1, []
        safe_cmd = rules.blender_render(cmd, [f['name'] for f in files])
        if safe_cmd:
            trusted = {f['sha'] for j in self.all("select files from jobs where lock='' and state!='ask'") for f in json.loads(j['files'])}
            known = int(all(f['sha'] in trusted for f in files))
            why = [] if known else self.unlockable(safe_cmd, kind, pin, avoid)
            if not known and (self.one('select trust from projects where id=?', project) or {}).get('trust') and (lone := rules.lone_render(cmd, [f['name'] for f in files])):
                return lone, 'render', 1, []
            return safe_cmd, 'render', known, why
        scripts = []
        for f in files:
            p = self.data / 'inputs' / f['sha']
            if p.stat().st_size < 400_000:
                b = p.read_bytes()
                if b'\0' not in b:
                    scripts.append((f['name'], b.decode(errors='replace')))
        return cmd, 'new', 0, rules.risks(cmd, scripts) or self.unlockable(cmd, kind, pin, avoid)

    def unlockable(self, cmd, kind, pin, avoid=()):
        """Why nobody could run this locked in, if so."""
        fit = [(m['id'], json.loads(m['facts'] or '{}')) for m in self.all('select * from machines') if (m['id'] == pin if pin else m['id'] not in avoid and (kind == 'any' or kind in json.loads(m['takes'])))]
        fit = [(i, f) for i, f in fit if pin or not any(f.get('tools', {}).get(t) is False for t in tools_in(cmd))]
        return [f"can only run on {' or '.join(i for i, _ in fit)}, which can't lock commands in"] if fit and not any(f.get('lock') for _, f in fit) else []

    # ---- scheduling
    def dispatch(self):
        """Pinned jobs go first, then the project with the fewest running jobs. Each goes to the machine that should finish it
        soonest, going by how long the same kind of job took before, or to the one with the most free power if nobody knows yet."""
        now = time.time()
        ms = self.all('select * from machines')
        paused = {p['id'] for p in self.all('select id from projects where paused=1')}
        wait = self.all("select * from jobs where state='wait' and start<=? order by id", now)
        self.run("update jobs set why='waiting for its start time' where state='wait' and start>? and why!='waiting for its start time'", now)
        active = self.all("select * from jobs where state='run'")
        speeds, runs = {}, {}
        for s in self.all('select * from speeds'):
            k = s['project'], s['kind'], s['machine']
            speeds[k], runs[k] = s['secs'], s['n']
        facts = {m['id']: json.loads(m['facts'] or '{}') for m in ms}
        used, load = collections.Counter(), collections.Counter()
        for j in active:
            used[j['machine']] += j['slots']
            load[j['project']] += 1

        def takes_time(j, m):
            """Seconds this job should need there, or None if that kind of job never ran there."""
            s = speeds.get((j['project'], work(j), m))
            return s and s * (j['units'] or 1)

        busy = {}   # seconds until each machine is through with what it runs; None if unknown
        for j in active:
            gone, t = now - j['started'], takes_time(j, j['machine'])
            left = None if j['held'] else gone * (1 - j['p']) / j['p'] if j['p'] and j['p'] > .05 else max(0, t - gone) if t else None
            was = busy.get(j['machine'], 0)
            busy[j['machine']] = None if left is None or was is None else max(was, left)

        def tight(m):
            """Nearly out of memory or disk, so only used when nothing else can take the job."""
            ram, disk = facts[m['id']].get('ram'), json.loads(m['disk'])
            return bool(ram and ram[0] < 1 << 30) or disk[1] - disk[0] < 2 << 30

        def power(j, m):
            """Free power, for comparing machines that never ran this kind of job."""
            f = facts[m['id']]
            card = ((f.get('gpu') or {}).get('mem') or 0) if j['need'] not in ('any', 'CPU') else 0
            return card, (f.get('cores') or 1) * (100 - (m['util'] or 0)), (f.get('ram') or [0])[0]

        def choose(j, ok):
            """The machine for a job and why, or (None, why) if it is worth waiting for a faster one that is busy."""
            if j['pin']:
                return ok[0], 'You chose it for this job'
            able = [m for m in ms if fits(j, m) and (m in ok or block(j, m) == 'is busy')]
            known = {m['id']: t for m in able if (t := takes_time(j, m['id']))}
            guess = min(known.values(), default=0) * .9   # a machine that never ran this gets one try, so its speed is known too
            # Leave machines alone that a waiting job needs for their graphics.
            wanted = lambda m: any(o['need'] in json.loads(m['takes']) for o in wait if o is not j and o['need'] not in ('any', 'CPU') and o['project'] not in paused)
            m = min(ok, key=lambda m: (tight(m), known.get(m['id'], guess), wanted(m) and j['need'] in ('any', 'CPU'), used[m['id']] / m['slots'], [-x for x in power(j, m)]))
            here = known.get(m['id'])
            tried = not j['scene'] or runs[j['project'], work(j), m['id']] > 1 if here else False   # one frame is not enough to call a machine slow
            if here and tried and now - j['created'] < here:   # never wait longer than doing it here would take
                for o in able:
                    if o not in ok and not tight(o) and o['id'] in known and busy.get(o['id']) is not None and busy[o['id']] + known[o['id']] < here * .8:
                        busy[o['id']] += known[o['id']]
                        return None, f"waiting for {o['id']}, which should still finish it sooner than {m['id']}"
            if j['prefer'] and not known and any(m['id'] == j['prefer'] for m in ok):
                return next(m for m in ok if m['id'] == j['prefer']), 'The AI picked it' + (f": {j['note']}" if j['note'] else '')
            if len(able) == 1:
                return m, 'The only machine that can take it right now'
            if here:
                return m, f"{'Fastest' if here == min(known.values()) else 'Fastest one free'} for this kind of job, about {span(here)}"
            return m, 'Trying it to learn how fast it is at this' if known else 'It had the most free power' if len(ok) > 1 else 'The only one free'

        def block(j, m):
            if not j['pin'] and (gone := [t for t in tools_in(j['cmd']) if facts[m['id']].get('tools', {}).get(t) is False]):
                return f'has no {gone[0]}'
            if j['lock'] and not j['known'] and not facts[m['id']].get('lock'):
                return "can't lock commands in"
            if now - m['seen'] > OFFLINE:
                return 'is offline'
            if m['off']:
                return 'is taken offline'
            if m['reserved']:
                return 'is reserved'
            if m['want']:
                return 'is updating'
            if in_use(m) and j['slots']:   # a job that only waits for others doesn't get in anybody's way
                return 'is being used'
            if m['slots'] < j['slots']:
                return 'has too few slots'
            if m['slots'] - used[m['id']] < j['slots']:
                return 'is busy'
            if not j['pin'] and any(o['pin'] == m['id'] and o['project'] not in paused for o in wait):
                return 'is held for a pinned job'
            return ''

        def fits(j, m):
            return j['pin'] == m['id'] if j['pin'] else m['id'] not in json.loads(j['avoid']) and (j['need'] == 'any' or j['need'] in json.loads(m['takes']))

        held = {}
        while True:
            hit = None
            for j in sorted((j for j in wait if j['project'] not in paused and j['id'] not in held), key=lambda j: (not j['pin'], load[j['project']], j['id'])):
                ok = [m for m in ms if fits(j, m) and not block(j, m)]
                if ok:
                    m, pick = choose(j, ok)
                    if m:
                        hit = j, m, pick
                        break
                    held[j['id']] = pick
            if not hit:
                break
            j, m, pick = hit
            wait.remove(j)
            used[m['id']] += j['slots']
            load[j['project']] += 1
            t, was = takes_time(j, m['id']), busy.get(m['id'], 0)
            busy[m['id']] = None if t is None or was is None else max(was, t)
            self.run("update jobs set state='run',machine=?,tries=tries+1,p=null,sent=0,size=0,tail='',why='',held=0,froze=0,pick=?,started=?,finished=null,code=null where id=?", m['id'], pick, now, j['id'])
            self.last_start = now
            if not j['scene']:
                self.say(f"{called(j)}, job {j['id']} started on {m['id']}")
        for j in wait:
            can = [m for m in ms if fits(j, m)]
            why = ('project is paused' if j['project'] in paused else held[j['id']] if j['id'] in held else
                   '; '.join(f"{m['id']} {block(j, m)}" for m in can[:3]) if can else
                   f"{j['pin']} is not connected" if j['pin'] else 'no machines connected' if not ms else 'the machines that could do it are being left free' if j['avoid'] != '[]' else f"no connected machine takes {j['need']}")
            if why != j['why']:
                self.run('update jobs set why=? where id=?', why, j['id'])
        # A job that has been paused for a while moves to a machine nothing else needs.
        for j in active:
            if j['held'] and now - j['held'] > HOLD and not j['pin']:
                to = [m['id'] for m in ms if m['id'] != j['machine'] and fits(j, m) and not block(j, m)]
                if to and self.run("update jobs set state='wait',machine=null,p=null,held=0,tries=? where id=? and state='run'", max(0, j['tries'] - 1), j['id']).rowcount:
                    self.say(f"{called(j)}, job {j['id']} moves on, because {j['machine']} is still being used")
                    return self.dispatch()

    def give_back(self, m, reason, count=True):
        """Return a machine's unfinished jobs to the queue."""
        js = self.all("select * from jobs where machine=? and state in('run','pub')", m)
        for j in js:
            if count and j['tries'] >= (scenes.DROPS if j['scene'] else MAX_TRIES):
                self.run("update jobs set state='failed',finished=?,why=? where id=?", time.time(), f'lost its machine {MAX_TRIES} times', j['id'])
                self.say(f"{called(j)}, job {j['id']} failed: it lost its machine {MAX_TRIES} times")
                self.count(j, 'failed')
            else:
                self.run("update jobs set state='wait',machine=null,p=null,tries=? where id=?", j['tries'] if count else max(0, j['tries'] - 1), j['id'])
        if js:
            self.say(f"{m} {reason}, {plural(len(js), 'job')} back in the queue")

    def watch(self):
        while True:
            time.sleep(3)
            with self.lock:
                for m in self.all("select id from machines where seen<? and id in(select machine from jobs where state in('run','pub'))", time.time() - REQUEUE):
                    self.give_back(m['id'], 'stopped responding')
                    if m['id'] not in self.dropped:
                        self.dropped[m['id']] = time.time()
                        self.alert(f"{m['id']} dropped out", 'It stopped responding while it was working. Its jobs went back in the queue.', 'machines', f"{m['id']} dropped")
                self.scenes.tick()
                self.dispatch()
                self.wrap_up()
            try:
                self.upkeep.tick()   # takes the lock only when it needs it, so nothing waits for a backup
            except Exception as e:   # the queue matters more than its upkeep
                print(f'upkeep: {e!r}', file=sys.stderr, flush=True)

    # ---- called by machines
    def poll(self, b):
        name, uid, takes, slots = b.get('name'), b.get('uid'), b.get('takes'), b.get('slots')
        need(isinstance(name, str) and NAME.fullmatch(name), 'Machine names use letters, numbers, spaces, dots and dashes, up to 40')
        need(isinstance(uid, str) and uid and isinstance(slots, int) and 1 <= slots <= 64, 'Bad report')
        need(isinstance(takes, list) and takes and all(k in KINDS for k in takes), 'Bad report')
        now = time.time()
        old = self.one('select * from machines where id=?', name)
        if old and old['uid'] != uid:
            need(now - old['seen'] > REQUEUE, f'Another machine is already connected as {name}. Start this one with --name', 409)
            self.give_back(name, 'was replaced')
            self.run('delete from speeds where machine=?', name)
        if not old:
            old = self.one('select * from machines where uid=?', uid)
            if old:   # same reporter, new name
                self.give_back(old['id'], 'was renamed', count=False)
                self.run('update machines set id=? where uid=?', name, uid)
                self.run('update jobs set machine=? where machine=?', name, old['id'])
                self.run('update jobs set pin=? where pin=?', name, old['id'])
                self.run('update or replace speeds set machine=? where machine=?', name, old['id'])
                self.team.renamed(old['id'], name)
                self.hist[name] = self.hist.pop(old['id'], self.hist[name])
                self.agents.pop(old['id'], None)
                self.dropped.pop(old['id'], None)
                self.say(f"{old['id']} is now called {name}")
        if not old:
            self.run('insert into machines(id,pos) values(?,(select coalesce(max(pos),0)+1 from machines))', name)
            self.say(f'{name} connected')
        elif now - old['seen'] > OFFLINE:
            self.say(f'{name} is back')
        util = min(100.0, max(0.0, float(b.get('util') or 0)))
        self.run('update machines set uid=?,takes=?,slots=?,os=?,util=?,what=?,disk=?,scratch=?,seen=? where id=?', uid, json.dumps(takes), slots,
                 str(b.get('os', ''))[:40], util, 'Graphics' if b.get('what') == 'Graphics' else 'Cores', json.dumps([float(x) for x in b['disk']][:2]), int(b.get('scratch') or 0), now, name)
        facts = clean(b.get('facts'))
        self.run('update machines set facts=? where id=?', json.dumps(facts), name)
        if b.get('trouble'):
            self.trouble[name] = str(b['trouble'])[:300]
            self.run('update machines set want=0 where id=?', name)
            self.say(f'{name}: {self.trouble[name]}')
        elif old and old['want'] and facts['version'] == self.version():
            self.trouble.pop(name, None)
            self.run('update machines set want=0 where id=?', name)
            self.say(f'{name} is up to date')
        self.hist[name].append(round(util))
        self.dropped.pop(name, None)
        self.watch_over(name, clean_agents(b.get('agents')), json.loads(old['disk']) if old else None, b['disk'])
        if b.get('bye'):
            self.give_back(name, 'signed off', count=False)
            self.run('update machines set seen=0 where id=?', name)
            self.dispatch()
            return {}
        have = {}
        for r in b.get('jobs', []):
            have[r['id']] = r['try']
            p = r.get('p')
            self.run("update jobs set p=?,sent=?,size=?,tail=? where id=? and machine=? and tries=? and state in('run','pub')",
                     None if p is None else min(1.0, max(0.0, float(p))), int(r.get('sent') or 0), int(r.get('size') or 0), str(r.get('tail', ''))[-20000:], r['id'], name, r['try'])
            if r.get('held'):
                self.run("update jobs set held=?,froze=1 where id=? and machine=? and tries=? and held=0 and state='run'", now, r['id'], name, r['try'])
            else:
                self.run('update jobs set held=0 where id=? and machine=? and held>0', r['id'], name)
            if self.one("select 1 from jobs where id=? and machine=? and tries=? and state='run'", r['id'], name, r['try']):
                self.hours.alive(r['id'], name, now)
        self.dispatch()
        mine = {j['id']: j for j in self.all("select * from jobs where machine=? and state in('run','pub')", name)}
        clear = bool(old and old['clear'])
        if clear:
            self.run('update machines set clear=0 where id=?', name)
        want = self.one('select want from machines where id=?', name)['want']
        now_saving, saves = b.get('saving'), []
        if isinstance(now_saving, list) and not now_saving:   # one at a time
            saves = self.all("select what,project,top,files,folder,at from saves where machine=? and state='wait' order by at limit 1", uid)
        return {'clear': clear, 'save': [{**s, 'project': s['project'].strip(' .') or 'project', 'files': [{'path': f['path'], 'size': f['size'], 'sha': f['sha']} for f in json.loads(s['files'])]} for s in saves], 'care': old['care'] if old else 0, 'update': self.version() if want and not mine else '', 'think': self.team.hand(name, b.get('thinking') or []),
                'stop': [i for i, t in have.items() if i not in mine or mine[i]['tries'] != t],
                'start': [{'id': j['id'], 'try': j['tries'], 'project': j['project'], 'cmd': (for_windows(j['cmd']) if b.get('os') == 'Windows' else j['cmd']) + (' cpu' if j['part'] == 'piece' and takes == ['CPU'] else ''), 'files': json.loads(j['files']), 'light': not j['slots'], 'lock': j['lock'] if (b.get('facts') or {}).get('lock') else ''}
                          for j in mine.values() if j['id'] not in have]}

    def watch_over(self, name, now, before, disk):
        """Speak up when an AI agent stops with an error or a disk fills up."""
        was = {a['id']: a['state'] for a in self.agents.get(name) or []}
        for a in now:
            if a['state'] == 'error' and name in self.agents and was.get(a['id']) != 'error' and time.time() - self.told.get(a['id'], 0) > 1800:
                self.told[a['id']] = time.time()
                what = a['title'] or a['folder'] or a['kind']
                self.say(f"AI agent stopped on {name}: {what}, {a['why']}")
                self.alert('An AI agent stopped', f"{what} on {name}: {a['why']}.", 'agents', f"agent {a['id']}")
        self.agents[name] = now
        if before and before[1] - before[0] >= LITTLE > disk[1] - disk[0]:
            self.say(f'{name} is almost out of disk space')
            self.alert(f'{name} is almost full', f'It has less than {LITTLE >> 30} GB of disk space left.', 'storage', f'{name} full')

    def claim(self, b):
        """The job this machine says it holds, or a 409 if it has been given to someone else since."""
        j = self.one('select * from jobs where id=?', int(b['job']))
        need(j and j['machine'] == b['name'] and j['tries'] == int(b['try']) and j['state'] in ('run', 'pub'), 'This job moved on', 409)
        return j

    def learn(self, j, secs):
        """Remember how long this kind of job takes on this machine. The latest few runs count most."""
        k = j['project'], work(j), j['machine']
        old = self.one('select * from speeds where project=? and kind=? and machine=?', *k) or {'n': 0, 'secs': 0}
        n, each, weight = old['n'] + 1, secs / (j['units'] or 1), min(old['n'] + 1, 5)
        if j['scene'] and (pace := scenes.reading(j['tail'])):   # starting Blender takes a while, which says little about the frames
            each = pace['secs'] + max(0, secs - pace['secs'] * j['units']) / max(10, j['units'])
            weight = 1 if n == 2 else weight   # the first try was a single frame, so a real piece replaces it
        self.run('insert or replace into speeds values(?,?,?,?,?,?)', *k, n, old['secs'] + (each - old['secs']) / weight, 'frame' if j['units'] else '')

    def finish(self, b):
        j = self.claim(b)
        now, what, who = time.time(), f"{called(j)}, job {j['id']}", j['machine']
        tail = str(b.get('tail', ''))[-20000:]
        if b['state'] == 'pub':
            if j['state'] == 'run':
                self.run('delete from outputs where job=?', j['id'])
                self.run("update jobs set state='pub',p=0,size=?,tail=? where id=?", int(b['size']), tail, j['id'])
                if not j['froze']:   # its clock ran on while it was paused
                    self.learn({**j, 'tail': tail}, now - j['started'])
                if not j['scene']:
                    self.say(f'{what} finished on {who}, publishing')
        elif j['scene']:
            self.scenes.ended(j, b['state'] == 'done', str(b.get('why') or 'failed')[:300], b.get('code'), tail)
        elif b['state'] == 'done':
            o = self.one('select count(*) n, coalesce(sum(size),0) s from outputs where job=?', j['id'])
            self.run("update jobs set state='done',p=1,code=0,finished=?,size=?,frames=? where id=?", now, o['s'], o['n'], j['id'])
            self.say(f"{what} published, {plural(o['n'], 'file')} verified")
            if not j['door']:   # those are collected by whoever sent them
                self.offer(f"j{j['id']}")
            self.count(j, 'done')
        else:
            why = str(b.get('why') or 'failed')[:300]
            self.run("update jobs set state='failed',finished=?,code=?,why=?,tail=? where id=?", now, b.get('code'), why, tail, j['id'])
            self.say(f'{what} failed on {who}: {why}')
            self.count(j, 'failed', quiet=self.team.failed(j) or j['door'])   # whoever sent it with a project key sees it there
        self.dispatch()
        return {}

    # ---- called by the dashboard and submit.py
    def check(self, b):
        """Raise Bad unless this could be a job."""
        project, cmd, kind, pin, slots, files = (b.get(k) for k in ('project', 'cmd', 'need', 'pin', 'slots', 'files'))
        need(isinstance(project, str) and NAME.fullmatch(project), 'Project names use letters, numbers, spaces, dots and dashes, up to 40')
        need(isinstance(cmd, str) and cmd.strip() and len(cmd) < 20000, 'Enter a command to run')
        need(kind in (*KINDS, 'any'), 'Pick what it runs on')
        slots, files = slots or 1, files or []
        need(isinstance(slots, int) and 1 <= slots <= 64, 'Slots must be 1 to 64')
        if pin:
            m = self.machine(pin)
            need(m['slots'] >= slots, f"{pin} only has {plural(m['slots'], 'slot')}")
        for f in files:
            need(safe(f['name']) and SHA.fullmatch(f['sha']) and (self.data / 'inputs' / f['sha']).exists(), 'Upload the files again')
        return project, cmd, kind, pin, slots, files

    def add(self, b, source='you'):
        project, cmd, kind, pin, slots, files = self.check(b)
        source, cmd, files = 'careful' if b.get('careful') else source, cmd.strip(), [{'name': f['name'], 'sha': f['sha']} for f in files]
        if source == 'ai':   # the AI team already judged it
            lock, known, ask = b['lock'], b['known'], b['ask']
        elif source == 'project':
            cmd, lock, known, ask = self.judge(project, cmd, kind, pin, files, b['avoid'])
        else:
            b = {k: v for k, v in b.items() if k in ('units', 'label')}
            cmd, lock, known, ask = (cmd, '', 1, []) if source == 'you' else self.judge(project, cmd, kind, pin, files)
        units = b.get('units') or frames_in(cmd)
        need(isinstance(units, int) and 0 <= units < 10**9, 'Units must be a whole number')
        label = b.get('label') or ''
        need(label == '' or isinstance(label, str) and NAME.fullmatch(label), 'Labels use letters, numbers, spaces, dots and dashes, up to 40')
        name = called({'project': project, 'label': label})
        now = time.time()
        self.run('insert or ignore into projects(id,pos) values(?,(select coalesce(max(pos),0)+1 from projects))', project)
        self.run('update projects set used=? where id=?', now, project)
        i = self.run("insert into jobs(project,cmd,need,slots,pin,files,units,state,created,source,lock,known,ask,req,avoid,prefer,start,fixes,note,label,door) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", project, cmd, kind, slots, pin or None,
                     json.dumps(files), units, 'ask' if ask else 'wait', now, source, lock, known, json.dumps(ask) if ask else '',
                     b.get('req') or 0, json.dumps(b.get('avoid') or []), b.get('prefer') or '', b.get('start') or 0, b.get('fixes') or 0, b.get('note') or '', label, int(bool(b.get('door')))).lastrowid
        self.say(f'{name}, job {i} ' + (f'needs your yes: it {ask[0]}' if ask else 'added'))
        if ask:
            self.alert('Gridopia needs your yes', f"{name}, job {i} {' and '.join(ask)}", 'approvals', f'ask {i}')
        self.dispatch()
        return {'id': i, 'ask': ask}

    # ---- the door for a project's own AI
    def open_door(self, project):
        """A new key for one project, shown once. Any key it had stops working."""
        need(isinstance(project, str) and NAME.fullmatch(project), 'Project names use letters, numbers, spaces, dots and dashes, up to 40')
        now, key = time.time(), 'dp_' + secrets.token_urlsafe(24)
        self.run('insert or ignore into projects(id,pos,used) values(?,(select coalesce(max(pos),0)+1 from projects),?)', project, now)
        self.run('insert or replace into doors(project,hash,made) values(?,?,?)', project, hashlib.sha256(key.encode()).hexdigest(), now)
        self.say(f'{project}: its AI can send jobs with a new key')
        return key

    def door(self, key):
        """The project a key belongs to, or None."""
        d = key.startswith(b'dp_') and self.one('select * from doors where hash=?', hashlib.sha256(key).hexdigest())
        if not d:
            return None
        if time.time() - d['used'] > 30:
            self.run('update doors set used=? where project=?', time.time(), d['project'])
        return d['project']

    def sent(self, project, i):
        """A job that came through this project's door. Others look like they don't exist."""
        j = self.one('select * from jobs where id=? and project=? and door=1', i, project)
        need(j, 'No such job from this project', 404)
        return j

    def outline(self, j):
        return {**{k: j[k] for k in ('id', 'label', 'state', 'machine', 'p', 'why', 'code', 'created', 'started', 'finished')}, 'ask': json.loads(j['ask'] or '[]')}

    def through(self, project, route, b, q):
        """Everything a project's key can do. It names the project, so nothing in the request can."""
        if route == 'GET /api/project':
            return {'project': project, 'machines': self.team.machines(), 'jobs': [self.outline(j) for j in self.all('select * from jobs where project=? and door=1 order by id desc limit 100', project)]}
        if route == 'GET /api/project/job':
            j = self.sent(project, int(q['id']))
            return {**self.outline(j), 'cmd': j['cmd'], 'tail': j['tail'], 'outputs': self.all('select path,size,sha from outputs where job=? order by path', j['id'])}
        if route == 'POST /api/project/jobs':
            n = self.one("select count(*) n from jobs where project=? and door=1 and state in('wait','run','pub','ask')", project)['n']
            need(n < MOST, f'This project already has {n} unfinished jobs, and {MOST} is the most it may have', 429)
            avoid = b.get('avoid') or []
            need(isinstance(avoid, list) and len(avoid) <= 20 and all(isinstance(x, str) and self.machine(x) for x in avoid), 'No such machine')
            files = b.get('files') or []
            need(isinstance(files, list) and len(files) <= 200 and len({f['name'].lower() for f in files}) == len(files), 'Attach up to 200 files, each with its own name')
            for f in files:   # knowing a file's fingerprint must not be a way to read another project's file
                need(self.one('select 1 from uploads where project=? and sha=?', project, f['sha']), 'Upload the files again')
            i = self.add({'project': project, 'cmd': b.get('cmd'), 'need': b.get('need') or 'any', 'pin': b.get('pin'), 'files': files, 'label': b.get('label'), 'avoid': avoid, 'door': 1}, 'project')['id']
            return self.outline(self.job(i))
        if route == 'POST /api/project/do':
            j = self.sent(project, int(b['id']))
            if b.get('do') == 'collected':
                need(j['state'] == 'done', 'That job has not finished')
                self.run('update jobs set reviewed=1 where id=?', j['id'])
                return {}
            need(b.get('do') == 'cancel', 'Unknown action')
            return self.act({'do': 'cancel', 'id': j['id']})
        raise Bad('Not found', 404)

    def act(self, b):
        do, i = b.get('do'), b.get('id')
        if str(do).startswith('render-'):
            self.scenes.act(do, i, need)
            self.dispatch()
            return {}
        if do == 'pause':
            p = self.one('select * from projects where id=?', i)
            need(p, 'No such project', 404)
            self.run('update projects set paused=? where id=?', 1 - p['paused'], i)
            self.say(f"{i} {'resumed' if p['paused'] else 'paused'}")
        elif do == 'remove':
            need(self.one('select 1 from projects where id=?', i), 'No such project', 404)
            n = self.one("select count(*) n from jobs where project=? and state in('run','pub')", i)['n']
            need(not n, f"{i} still has {plural(n, 'job')} running. Cancel or wait for {'it' if n == 1 else 'them'} first", 409)
            js = self.all('select id,files from jobs where project=?', i)
            self.run('begin')
            self.run('delete from outputs where job in(select id from jobs where project=?)', i)
            self.run('delete from jobs where project=?', i)
            shas = {r['sha'] for r in self.all('select sha from renders where project=?', i)}
            self.run('delete from renders where project=?', i)
            self.run('delete from projects where id=?', i)
            self.run('delete from speeds where project=?', i)
            self.run('delete from doors where project=?', i)   # or its AI would bring it straight back
            self.run('delete from uploads where project=?', i)
            self.run('delete from saves where project=?', i)
            self.hours.forget(i)
            self.run('commit')
            for j in js:
                shutil.rmtree(self.data / 'store' / str(j['id']), ignore_errors=True)
            self.drop(shas | {f['sha'] for j in js for f in json.loads(j['files'])})
            self.say(f"{i} removed, with {plural(len(js), 'job')} and their files")
        elif do in ('trust', 'distrust'):
            need(self.run('update projects set trust=? where id=?', int(do == 'trust'), i).rowcount, 'No such project', 404)
            self.say(f"{i}: its plain Blender renders {'no longer ask before running on Windows' if do == 'trust' else 'ask again before running on Windows'}")
        elif do == 'close-door':
            need(self.run('delete from doors where project=?', i).rowcount, 'That project has no key', 404)
            self.say(f'{i}: its AI can no longer send jobs')
        elif do == 'reserve':
            m = self.machine(i)
            self.run('update machines set reserved=? where id=?', 1 - m['reserved'], i)
            self.say(f"{i} {'released' if m['reserved'] else 'reserved'}")
        elif do == 'off':
            m = self.machine(i)
            self.run('update machines set off=?,reserved=0 where id=?', 1 - m['off'], i)
            self.say(f"{i} {'brought online' if m['off'] else 'taken offline'}")
            if not m['off']:
                self.give_back(i, 'stopped its work', count=False)
        elif do in ('care', 'free'):
            m = self.machine(i)
            need(do == 'free' or json.loads(m['facts'] or '{}').get('away') is not None, f"{i} can't tell whether somebody is using it. That works on Mac and Windows, with the newest reporter")
            self.run('update machines set care=? where id=?', IDLE if do == 'care' else 0, i)
            self.say(f"{i} takes work {'only while nobody is using it' if do == 'care' else 'at any time'}")
        elif do in ('update', 'update-all'):
            now = time.time()
            old = [m['id'] for m in self.all('select * from machines') if do == 'update-all' or m['id'] == i if now - m['seen'] <= OFFLINE and self.old(m) == 1]
            need(old, 'Nothing to update')
            for x in old:
                self.trouble.pop(x, None)
                self.run('update machines set want=1 where id=?', x)
            self.say(f"Updating {', '.join(old)}")
        elif do == 'forget':
            m = self.machine(i)
            need(time.time() - m['seen'] > OFFLINE, 'Stop the reporter on that machine first')
            self.give_back(i, 'was removed')
            if (self.folder() or {}).get('machine') == m['uid']:
                self.set_folder('', '')
            self.run('delete from machines where id=?', i)
            self.run('delete from speeds where machine=?', i)
            self.agents.pop(i, None)
            self.dropped.pop(i, None)
        elif do == 'folder':
            self.set_folder(i, b.get('folder'))
        elif do == 'send':
            need(re.fullmatch(r'[jr]\d{1,12}', str(i)) or i in ('folder', 'backup') and self.folder(), 'Bad request')
            if i == 'folder':
                to = self.folder()
                self.queue_save('folder', '', '', [], to['machine'], to['folder'])
            elif i == 'backup':
                self.upkeep.share(now=True)
            else:
                self.send(i)
        elif do == 'keep':
            need(isinstance(i, int) and i in upkeep.CHOICES, 'Bad request')
            self.run("insert or replace into settings values('keep',?)", json.dumps(i))
            self.say(f'Old results are deleted after {i} days' if i else 'Old results are kept until you remove them')
            if i:
                self.upkeep.clean(i)
        elif do == 'clear':
            self.machine(i)
            self.run('update machines set clear=1 where id=?', i)
            self.say(f'Clearing leftover job folders on {i}')
        elif do == 'stop-allowing':
            need(self.run('delete from allowed where id=?', i).rowcount, 'No such command', 404)
            self.say('A command you always allowed will need your yes again')
        elif do == 'forget-device':
            need(self.run('delete from devices where substr(endpoint,-24)=?', i).rowcount, 'No such device', 404)
        elif do == 'test-alert':
            need(self.one('select 1 from devices'), 'No device has alerts on yet')
            self.alert('Gridopia', 'Alerts work on this device.', 'approvals', 'test')
        elif do in ('allow', 'always', 'refuse'):
            j = self.job(i)
            need(j['state'] == 'ask', 'That job is not waiting for you', 409)
            if do == 'refuse':
                self.run("update jobs set state='cancelled',why='you said no',finished=? where id=?", time.time(), i)
            else:
                self.run("update jobs set state='wait',lock='',known=1,ask='' where id=?", i)
            if do == 'always':
                self.run('insert or replace into allowed values(?,?,?,?)', rules.same(j['project'], j['cmd'], json.loads(j['files'])), j['project'], j['cmd'], time.time())
            self.say(f"You said {'no' if do == 'refuse' else 'yes, always' if do == 'always' else 'yes'} to {j['project']} job {i}")
        elif do == 'explain':
            j = self.job(i)
            need(j['state'] == 'failed', 'Only a failed job can be explained')
            self.run("update jobs set note='The AI is looking into it' where id=?", i)
            self.team.q.put(('explain', i))
        elif do == 'start-now':
            need(self.run("update jobs set start=0 where id=? and state='wait'", i).rowcount, 'That job is not waiting', 409)
        elif do == 'unlock':
            j = self.job(i)
            need(j['state'] in ('failed', 'cancelled') and j['lock'], 'Only a locked job that ended can run without the lock')
            self.run("update jobs set state='wait',lock='',known=1,ask='',machine=null,tries=0,p=null,code=null,why='',reviewed=0 where id=?", i)
            self.say(f"You let {j['project']} job {i} run without the lock")
        elif do in ('cancel', 'retry', 'approve'):
            j = self.job(i)
            what = f"{called(j)}, job {i}"
            if do == 'cancel':
                need(j['state'] in ('wait', 'run', 'pub', 'ask'), 'That job already ended')
                self.run("update jobs set state='cancelled',finished=? where id=?", time.time(), i)
                self.say(f'{what} cancelled')
            elif do == 'retry':
                need(j['state'] in ('failed', 'cancelled'), 'Only failed or cancelled jobs can be retried')
                if j['pin'] and not self.one('select 1 from machines where id=?', j['pin']):
                    raise Bad(f"{j['pin']} is no longer connected")
                need(all((self.data / 'inputs' / f['sha']).exists() for f in json.loads(j['files'])), 'Its files were deleted once the finished video was saved')
                self.run("update jobs set state=?,machine=null,tries=0,p=null,code=null,why='' where id=?", 'ask' if j['ask'] else 'wait', i)
                self.say(f'{what} back in the queue')
            else:
                need(j['state'] in ('done', 'failed'), 'That job has not finished')
                self.run('update jobs set reviewed=1 where id=?', i)
                self.say(f"{'Approved' if j['state'] == 'done' else 'Dismissed'} {what}")
        elif do == 'approve-all':
            n = self.run("update jobs set reviewed=1 where state='done' and reviewed=0").rowcount
            n += self.run("update renders set reviewed=1 where state='done' and reviewed=0").rowcount
            self.say(f"Approved {plural(n, 'result')}")
        else:
            raise Bad('Unknown action')
        if do in ('cancel', 'retry') and j['scene']:
            self.scenes.settle(self.scenes.get(j['scene']))
        self.dispatch()
        return {}

    def old(self, m):
        """0: this machine has the newest reporter. 1: it can be updated from here. 2: it is too old for that."""
        v = json.loads(m['facts'] or '{}').get('version')
        return 2 if not v else int(v != self.version())

    def state(self):
        now = time.time()
        ms = [{'id': m['id'], 'takes': json.loads(m['takes']), 'slots': m['slots'], 'os': m['os'], 'util': m['util'], 'what': m['what'], 'disk': json.loads(m['disk']), 'scratch': m['scratch'],
               'lost': now - m['seen'] > OFFLINE, 'off': bool(m['off']), 'res': bool(m['reserved']), 'use': in_use(m), 'care': m['care'], 'old': self.old(m), 'want': bool(m['want']), 'trouble': self.trouble.get(m['id'], ''), 'hist': list(self.hist[m['id']]), 'pos': m['pos'], 'facts': json.loads(m['facts'] or '{}')}
              for m in self.all('select * from machines where uid is not null order by pos')]
        jobs = self.all("select id,project q,label,need,slots,pin,machine m,state,p,sent,size,why,started,lock,start,held,scene,part,lo,units from jobs where state in('wait','run','pub') order by id limit 2000")
        live = {j['q'] for j in jobs}
        doors = {d['project']: {'made': d['made'], 'used': d['used']} for d in self.all('select * from doors')}
        qs = [{'id': p['id'], 'paused': bool(p['paused']), 'trust': bool(p['trust']), 'pos': p['pos'], 'door': doors.get(p['id'])} for p in self.all('select * from projects order by pos')
              if p['id'] in live or p['paused'] or p['id'] in doors or now - (p['used'] or 0) < 86400]
        rev = self.all("select id,project q,label,machine m,state,why,frames,size,finished from jobs where state in('done','failed') and reviewed=0 order by finished desc limit 300")
        n = self.one("select count(*) n from jobs where state in('done','failed') and reviewed=0")['n']
        renders = self.scenes.recent()
        n += sum(r['state'] == 'done' and not r['reviewed'] for r in renders)
        size = {r['p']: r['s'] for r in self.all('select project p, sum(o.size) s from outputs o join jobs on jobs.id=o.job group by project')}
        ps = [{'id': p['id'], 'jobs': p['n'], 'size': size.get(p['id'], 0), 'used': p['used']}
              for p in self.all('select id,used,(select count(*) from jobs where project=projects.id) n from projects order by used')]
        due = collections.Counter(r['project'] for r in self.all("select project from saves where state='wait' and what!='folder'"))
        for p in ps:
            p['due'] = due[p['id']]
        to = self.folder()
        saves = [self.about_save(r['what']) for r in self.all("select what from saves where what!='folder' order by state='done',at desc limit 8")]
        asks = self.all("select id,project q,label,cmd,ask,created,source from jobs where state='ask' order by id")
        speeds = self.all('select project q,kind,machine m,n,secs,per from speeds order by project,kind,secs limit 300')
        for m in ms:
            m['agents'] = [] if m['lost'] else self.agents.get(m['id'], [])
        day = {r['machine']: r['n'] for r in self.all("select machine,count(*) n from jobs where state='done' and finished>? and machine is not null group by machine", now - 86400)}
        bad = [f"{n} dropped out while it was working" for n in self.dropped] + [f"{a['title'] or a['folder'] or a['kind']} stopped on {m['id']}: {a['why']}" for m in ms for a in m['agents'] if a['state'] == 'error']
        bad += [f"{m['id']} is almost out of disk space" for m in ms if not m['lost'] and m['disk'][1] - m['disk'][0] < LITTLE]
        return {'now': now, 'folder': {**to, **(self.about_save('folder') or {})} if to else None, 'saves': saves, 'upkeep': self.upkeep.state(), 'day': day, 'bad': bad, 'ms': ms, 'qs': qs, 'ps': ps, 'speeds': speeds, 'asks': asks, 'renders': renders, 'jobs': jobs, 'rev': rev, 'revn': n, 'log': self.all('select at,t from log order by id desc limit 120'),
                'free': shutil.disk_usage(self.data).free, 'ver': self.one('select count(*) n from outputs')['n'], 'last': self.last_start}


TOOLS = ('blender', 'ffmpeg', 'node', 'git', 'docker', 'ollama', 'claude', 'codex', 'agy')   # what reporters look for


def tools_in(cmd):
    """The known programs a command starts by name."""
    first = [re.sub(r'^\s*(?:\w+=\S*\s+)*', '', part).split(None, 1) for part in re.split(r'&&|\|\||[;|\n]', cmd)]
    names = {re.sub(r'\.exe$', '', w[0].strip('"').lower()) for w in first if w}
    return [t for t in TOOLS if t in names]


def frames_in(cmd):
    """How many frames a Blender command renders, or 0 if it doesn't say."""
    if 'blender' not in tools_in(cmd):
        return 0
    a, b = re.search(r'\s(?:-s|--frame-start)[ =]+(\d+)', cmd), re.search(r'\s(?:-e|--frame-end)[ =]+(\d+)', cmd)
    if a and b:
        return max(0, int(b[1]) - int(a[1]) + 1)
    return 1 if re.search(r'\s(?:-f|--render-frame)[ =]+\d+(?![\d.,])', cmd) else 0


def kind_of(cmd):
    """Commands that differ only in their numbers are the same kind of work."""
    return re.sub(r'\d+', '#', ' '.join(cmd.split()))[:500]


def work(j):
    """The kind of work a job is, for speeds. Each label has its own, since one part of a project can be slower than another."""
    return (f"{j['label']}: " if j['label'] else '') + kind_of(j['cmd'])


def span(s):
    return f'{s:.0f} s' if s < 90 else f'{s / 60:.0f} min' if s < 5400 else f'{s / 3600:.1f} h'


def in_use(m):
    """Is somebody at this computer who asked to be left alone?"""
    away = json.loads(m['facts'] or '{}').get('away')
    return bool(m['care'] and away is not None and away < m['care'])


def part(x):
    return min(100.0, max(0.0, float(x))) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


STOPPED = {'rate_limit': 'it hit its usage limit', 'server_error': 'the AI service had a problem', 'authentication_failed': 'it needs you to sign in', 'billing_error': 'there is a problem with its billing'}


DOING = ('command', 'edit', 'read', 'web', 'helpers', 'browser', 'app', 'think')


def clean_agents(l):
    out, text = [], lambda x, n: re.sub(r'[\x00-\x1f\x7f]+', ' ', str(x or ''))[:n].strip()
    for a in l[:40] if isinstance(l, list) else []:
        if isinstance(a, dict) and a.get('kind') in ('Claude', 'Codex', 'Antigravity') and a.get('state') in ('working', 'waiting', 'asking', 'error') and isinstance(a.get('at'), (int, float)) and re.fullmatch(r'[0-9a-f]{12}', str(a.get('id'))):
            out.append({'id': a['id'], 'kind': a['kind'], 'state': a['state'], 'at': a['at'], 'title': text(a.get('title'), 80), 'folder': text(a.get('folder'), 60), 'does': a['does'] if a.get('does') in DOING else '', 'since': a['since'] if isinstance(a.get('since'), (int, float)) else 0, 'why': STOPPED.get(a.get('why'), 'it ran into an error') if a['state'] == 'error' else ''})
    return out


def clean(f):
    """What a machine says about itself, keeping only what we know how to use."""
    f = f if isinstance(f, dict) else {}
    gpu, ram, tools = f.get('gpu'), f.get('ram'), f.get('tools')
    return {'cores': int(f.get('cores') or 0), 'lock': f.get('lock') is True, 'ram': [int(x) for x in ram[:2]] if isinstance(ram, list) and len(ram) == 2 else None,
            'gpu': {'name': str(gpu.get('name', ''))[:60], 'mem': int(gpu.get('mem') or 0)} if isinstance(gpu, dict) else None,
            'tools': {t: bool(tools[t]) for t in TOOLS if t in tools} if isinstance(tools, dict) else {},
            'cpu': part(f.get('cpu')), 'gpu_use': part(f.get('gpu_use')), 'temp': (t if isinstance(t := f.get('temp'), (int, float)) and 0 < t < 130 else None), 'chip': f['chip'] if f.get('chip') in ('CPU', 'GPU', 'Chip') else 'CPU',
            'away': round(a, 1) if isinstance(a := f.get('away'), (int, float)) and not isinstance(a, bool) and 0 <= a < 1e9 else None, 'version': v if isinstance(v := f.get('version'), str) and SHA.fullmatch(v) else '',
            'models': [{'name': m['name'], 'size': int(m.get('size') or 0)} for m in (f.get('models') if isinstance(f.get('models'), list) else [])[:40] if isinstance(m, dict) and isinstance(m.get('name'), str) and MODEL.fullmatch(m['name'])]}


def for_windows(cmd):
    """Blender on Windows takes '-o out/x' to mean C:\\out\\x, so spell out the job's own out folder."""
    if 'blender' not in cmd.lower():
        return cmd
    return re.sub(r'(\s(?:-o|--render-output)[ =]+)(?:"(?:\./)?out[/\\]([^"]*)"|(?:\./)?out[/\\]([^\s"]*))',
                  lambda m: m[1] + '"%GRIDOPIA_OUT%\\' + (m[2] or m[3] or '') + '"', cmd)


def safe(p):
    """True for a plain relative path that is legal on every system."""
    return (isinstance(p, str) and 0 < len(p) < 400 and not re.search(r'[\\:*?"<>|\x00-\x1f]', p)
            and all(s not in ('', '.', '..') and not s.endswith(('.', ' ')) for s in p.split('/')))


STATIC = {'GET /manifest.webmanifest': (alerts.MANIFEST, 200, 'application/manifest+json'), 'GET /sw.js': (alerts.WORKER, 200, 'text/javascript'), 'GET /icon.png': (alerts.icon(), 200, 'image/png')}


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version, sys_version = 'Gridopia', ''
    timeout = 120
    gridopia: Gridopia = None

    def log_message(self, *a):
        pass

    def reply(self, body, code=200, ctype='application/json', head=()):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        for k, v in (('Content-Type', ctype), ('Content-Length', len(data)), ('Cache-Control', 'no-store'), ('X-Content-Type-Options', 'nosniff'),
                     ('X-Frame-Options', 'DENY'), ('Referrer-Policy', 'no-referrer'), *head):
            self.send_header(k, str(v))
        if code >= 400:
            self.close_connection = True
            self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(data)

    def bearer(self):
        h = self.headers.get('Authorization', '')
        return h[7:].encode() if h.startswith('Bearer ') else b''

    def is_machine(self):
        return hmac.compare_digest(self.bearer(), self.gridopia.key.encode())

    def is_owner(self):
        c = SimpleCookie(self.headers.get('Cookie', '')).get('gridopia')
        return hmac.compare_digest((c.value if c else '').encode(), self.gridopia.session.encode()) or hmac.compare_digest(self.bearer(), self.gridopia.password.encode())

    def body(self):
        n = int(self.headers.get('Content-Length') or 0)
        need(0 < n <= 2_000_000, 'Bad request')
        # Browsers can't send this type across sites without asking first, so other pages can't post here.
        need(self.headers.get('Content-Type', '').startswith('application/json'), 'Bad request', 415)
        b = json.loads(self.rfile.read(n))
        need(isinstance(b, dict), 'Bad request')
        return b

    def receive(self, want=None):
        """Stream the request body to a temporary file and return (path, size, sha256)."""
        n = int(self.headers.get('Content-Length') or 0)
        need(shutil.disk_usage(self.gridopia.data).free - n > 1 << 30, 'The server disk is nearly full', 507)
        tmp, h, left = self.gridopia.data / 'tmp' / secrets.token_hex(12), hashlib.sha256(), n
        try:
            with open(tmp, 'wb') as f:
                while left:
                    c = self.rfile.read(min(1 << 20, left))
                    need(c, 'Upload was cut off')
                    f.write(c)
                    h.update(c)
                    left -= len(c)
            need(not want or h.hexdigest() == want, 'File was damaged on the way', 422)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        return tmp, n, h.hexdigest()

    def send_file(self, path, ctype, head=()):
        with open(path, 'rb') as f:
            size = os.fstat(f.fileno()).st_size
            part = re.fullmatch(r'bytes=(\d*)-(\d*)', self.headers.get('Range') or '')   # Safari only plays a video it can fetch in parts
            a, z = 0, size - 1
            if part and (part[1] or part[2]):
                a = int(part[1]) if part[1] else max(0, size - int(part[2]))
                z = min(z, int(part[2])) if part[1] and part[2] else z
                if a > z:
                    return self.reply({'error': 'No such part'}, 416, head=[('Content-Range', f'bytes */{size}')])
                head = (*head, ('Content-Range', f'bytes {a}-{z}/{size}'))
            else:
                part = None
            self.send_response(206 if part else 200)
            for k, v in (('Content-Type', ctype), ('Accept-Ranges', 'bytes'), ('Content-Length', z - a + 1), ('X-Content-Type-Options', 'nosniff'), ('Cache-Control', 'private, no-cache'), *head):
                self.send_header(k, str(v))
            self.end_headers()
            f.seek(a)
            left = z - a + 1
            while left and (c := f.read(min(left, 1 << 20))):
                self.wfile.write(c)
                left -= len(c)

    def handle_any(self):
        F, u = self.gridopia, urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        route = f'{self.command} {u.path}'
        if route == 'GET /':
            return self.reply((HERE / 'dashboard.html').read_bytes(), ctype='text/html; charset=utf-8')
        if route == 'GET /agent.py':
            return self.reply((HERE / 'agent.py').read_bytes(), ctype='text/plain; charset=utf-8')
        if route == 'GET /gridopia.py':
            return self.reply((HERE / 'gridopia.py').read_bytes(), ctype='text/plain; charset=utf-8')
        if route in STATIC:
            return self.reply(*STATIC[route])
        if route == 'POST /api/login':
            if not hmac.compare_digest(str(self.body().get('password', '')).encode(), F.password.encode()):
                time.sleep(1)
                raise Bad('That password is not right', 401)
            return self.reply({}, head=[('Set-Cookie', f'gridopia={F.session}; HttpOnly; SameSite=Strict; Path=/; Max-Age=31536000')])

        if route == 'POST /api/join':
            b = self.body()
            try:
                with F.lock:
                    r = F.join(b)
            except Bad as e:
                time.sleep(1 if e.code == 401 else 0)
                raise
            return self.reply(r)

        if u.path.startswith('/api/machine/'):
            need(self.is_machine(), 'The machine key is not right', 401)
            if route == 'POST /api/machine/poll':
                b = self.body()
                with F.lock:
                    r = F.poll(b)
                return self.reply(r)
            if route == 'POST /api/machine/thought':
                b = self.body()
                with F.lock:
                    F.team.heard(b)
                return self.reply({})
            if route == 'POST /api/machine/finish':
                b = self.body()
                with F.lock:
                    r = F.finish(b)
                return self.reply(r)
            if route == 'POST /api/machine/saved':
                b = self.body()
                with F.lock:
                    F.saved(b)
                return self.reply({})
            if route == 'GET /api/machine/save':
                with F.lock:
                    s = F.one("select s.files from saves s join machines m on m.uid=s.machine where s.what=? and m.id=? and s.at=? and s.state='wait'", q.get('what'), q.get('name'), float(q['at']))
                    need(s, 'That delivery moved on', 409)
                    n, files = int(q['n']), json.loads(s['files'])
                need(0 <= n < len(files), 'Bad request')
                p = F.upkeep.dir / files[n]['path'] if q.get('what') == 'backup' else F.data / 'store' / str(files[n]['job']) / files[n]['path']
                need(p.exists(), 'The file was removed from the server', 404)
                return self.send_file(p, 'application/octet-stream')
            if route == 'GET /api/machine/input':
                need(SHA.fullmatch(q.get('sha', '')), 'Bad request')
                p = F.data / 'inputs' / q['sha']
                need(p.exists(), 'No such file', 404)
                return self.send_file(p, 'application/octet-stream')
            if route == 'PUT /api/machine/output':
                need(safe(q.get('path')) and SHA.fullmatch(q.get('sha', '')), 'Bad file name')
                with F.lock:
                    F.claim(q)
                tmp, n, sha = self.receive(q['sha'])
                with F.lock:
                    try:
                        j = F.claim(q)
                        dest = F.data / 'store' / str(j['id']) / q['path']
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(tmp, dest)
                    finally:
                        tmp.unlink(missing_ok=True)
                    F.run('insert or replace into outputs values(?,?,?,?)', j['id'], q['path'], n, sha)
                return self.reply({})
            raise Bad('Not found', 404)

        if u.path == '/api/project' or u.path.startswith('/api/project/'):
            with F.lock:
                project = F.door(self.bearer())
            need(project, 'That project key does not work. The owner can make a new one in the dashboard', 401)
            if route == 'PUT /api/project/input':
                tmp, n, sha = self.receive()
                os.replace(tmp, F.data / 'inputs' / sha)
                with F.lock:
                    F.run('insert or ignore into uploads values(?,?)', project, sha)
                return self.reply({'sha': sha, 'size': n})
            if route == 'GET /api/project/output':
                with F.lock:
                    j = F.sent(project, int(q['job']))
                    need(F.one('select 1 from outputs where job=? and path=?', j['id'], q.get('path')), 'No such file', 404)
                return self.send_file(F.data / 'store' / str(j['id']) / q['path'], 'application/octet-stream')
            b = self.body() if self.command == 'POST' else {}
            with F.lock:
                r = F.through(project, route, b, q)
            return self.reply(r)

        need(self.is_owner(), 'Sign in first', 401)
        if route == 'POST /api/door':
            b = self.body()
            with F.lock:
                return self.reply({'key': F.open_door(b.get('project'))})
        if route == 'GET /api/state':
            with F.lock:
                s = F.state()
            return self.reply({**s, 'open': self.server.others, 'win': os.name == 'nt', 'server': self.server.label, 'https': self.server.https})
        if route == 'POST /api/code':
            self.body()
            with F.lock:
                return self.reply({'code': F.code(), 'key': F.key})
        if route == 'GET /api/key':
            return self.reply({'key': F.key})
        if route == 'GET /api/job':
            with F.lock:
                j = F.job(int(q['id']))
                j['outputs'] = F.all('select path,size from outputs where job=? order by path limit 500', j['id'])
            j['files'] = json.loads(j['files'])
            with F.lock:
                j['saved'] = F.about_save(f"j{j['id']}")
            return self.reply(j)
        if route == 'POST /api/render':
            b = self.body()
            with F.lock:
                return self.reply(F.scenes.start(b, need, NAME.fullmatch, SHA.fullmatch))
        if route in ('GET /api/render', 'GET /api/render/frames'):
            with F.lock:
                r = F.scenes.get(int(q['id']))
                need(r, 'No such render', 404)
                if route == 'GET /api/render':
                    return self.reply({**F.scenes.show(r), 'saved': F.about_save(f"r{r['id']}")})
                frames = F.scenes.frames(r)
            need(frames, 'No frames yet', 404)
            self.send_response(200)   # its size isn't known up front, so closing the connection marks the end
            for k, v in (('Content-Type', 'application/zip'), ('Content-Disposition', f"attachment; filename*=UTF-8''{quote(r['name'])}-frames.zip"), ('Cache-Control', 'private, no-store'), ('Connection', 'close')):
                self.send_header(k, v)
            self.end_headers()
            self.close_connection = True
            return scenes.zipped(frames, F.data / 'store', self.wfile)
        if route == 'GET /api/ai':
            with F.lock:
                return self.reply(F.team.show())
        if route == 'POST /api/ai':
            b = self.body()
            if 'key' in b:
                F.team.try_key(b, need)   # may take a while, so nothing waits for it
            with F.lock:
                F.team.change(b, need)
                return self.reply(F.team.show())
        if route == 'POST /api/ask':
            b = self.body()
            text, files, tz = b.get('text'), b.get('files') or [], b.get('tz') or 0
            need(isinstance(text, str) and text.strip() and len(text) <= 8000, 'Type what you want done, in up to 8000 characters')
            need(isinstance(tz, int) and abs(tz) <= 900 and len(files) <= 40, 'Bad request')
            for f in files:
                need(safe(f['name']) and SHA.fullmatch(f['sha']) and (F.data / 'inputs' / f['sha']).exists(), 'Upload the files again')
            with F.lock:
                need(F.one("select count(*) n from requests where state='thinking'")['n'] < 5, 'It is still working on your last requests', 429)
                return self.reply({'id': F.team.request(text.strip(), [{'name': f['name'], 'sha': f['sha']} for f in files], tz)})
        if route == 'GET /api/hours':
            days = int(q.get('days', 7))
            need(0 <= days <= 3660, 'Bad request')
            with F.lock:
                r = F.hours.tally(days)
            return self.reply(r)
        if route == 'GET /api/old':
            with F.lock:
                r = F.upkeep.preview(int(q.get('days', 0)))
            need(r is not None, 'Bad request')
            return self.reply(r)
        if route == 'POST /api/backup':
            self.body()
            need(F.upkeep.backup(), f'The backup failed: {F.upkeep.trouble}', 500)
            return self.reply({})
        if route == 'GET /api/backup':
            need(F.upkeep.have, 'There is no backup yet', 404)
            p = F.upkeep.have[0]
            return self.send_file(p, 'application/zip', [('Content-Disposition', f'attachment; filename="{p.name}"')])
        if route == 'GET /api/rules':
            with F.lock:
                return self.reply({'allowed': F.all('select id,project,cmd,at from allowed order by at desc'), 'ready': F.alerts.ready, 'key': F.alerts.public if F.alerts.ready else '', 'trouble': F.alerts.last,
                                   'devices': F.all('select substr(endpoint,-24) id,name,at from devices order by at')})
        if route == 'POST /api/device':
            b = self.body()
            k = b['keys']
            need(F.alerts.ready, 'The server needs the Python package "cryptography" for alerts')
            need(alerts.allowed(b['endpoint']) and len(alerts.unb64(k['p256dh'])) == 65 and len(alerts.unb64(k['auth'])) == 16, 'That browser uses a push service Gridopia does not know')
            with F.lock:
                F.run('insert or replace into devices values(?,?,?,?,?)', b['endpoint'], k['p256dh'], k['auth'], str(b.get('name') or 'A device')[:40], time.time())
                F.say(f"Alerts turned on for {str(b.get('name') or 'a device')[:40]}")
            return self.reply({'id': b['endpoint'][-24:]})
        if route == 'GET /api/input':
            need(SHA.fullmatch(q.get('sha', '')), 'Bad request')
            p = F.data / 'inputs' / q['sha']
            need(p.exists(), 'No such file', 404)
            text = p.stat().st_size < 400_000 and b'\0' not in p.read_bytes()
            return self.send_file(p, 'text/plain; charset=utf-8' if text else 'application/octet-stream', [('Content-Security-Policy', "default-src 'none'; sandbox"), ('Content-Disposition', 'inline' if text else 'attachment')])
        if route == 'POST /api/jobs':
            b = self.body()
            with F.lock:
                r = F.add(b)
            return self.reply(r)
        if route == 'POST /api/do':
            b = self.body()
            with F.lock:
                r = F.act(b)
            return self.reply(r)
        if route == 'PUT /api/input':
            tmp, n, sha = self.receive()
            os.replace(tmp, F.data / 'inputs' / sha)
            return self.reply({'sha': sha, 'size': n})
        if route == 'GET /api/output':
            with F.lock:
                o = F.one('select * from outputs where job=? and path=?', int(q['job']), q['path'])
            need(o, 'No such file', 404)
            kind = mimetypes.guess_type(o['path'])[0] or ''
            inline = kind in ('image/png', 'image/jpeg', 'image/webp', 'image/gif', 'video/mp4', 'video/webm')
            return self.send_file(F.data / 'store' / str(o['job']) / o['path'], kind if inline else 'application/octet-stream',
                                  [('Content-Security-Policy', "default-src 'none'; sandbox"),
                                   ('Content-Disposition', f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{quote(o['path'].split('/')[-1])}")])
        raise Bad('Not found', 404)

    def guard(self):
        try:
            self.handle_any()
        except Bad as e:
            self.reply({'error': str(e)}, e.code)
        except (KeyError, ValueError, TypeError):
            self.reply({'error': 'Bad request'}, 400)
        except (ConnectionError, TimeoutError):
            self.close_connection = True

    do_GET = do_POST = do_PUT = guard


class Server(ThreadingHTTPServer):
    daemon_threads = True
    others = False   # can other devices reach this server?
    label = https = ''

    def handle_error(self, request, addr):
        if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            super().handle_error(request, addr)


def tailscale_ip():
    for exe in ('tailscale', '/Applications/Tailscale.app/Contents/MacOS/Tailscale', r'C:\Program Files\Tailscale\tailscale.exe'):
        try:
            return subprocess.run([exe, 'ip', '-4'], capture_output=True, text=True, timeout=10, check=True).stdout.split()[0]
        except (OSError, subprocess.SubprocessError, IndexError):
            pass
    sys.exit('Could not get a Tailscale address. Is Tailscale running on this computer?')


def main():
    a = argparse.ArgumentParser(description='Gridopia job server')
    a.add_argument('--tailscale', action='store_true', help='also accept your Tailscale devices')
    a.add_argument('--https', default='', help='the secure address other devices use, if you set one up with "tailscale serve". Phone alerts need it')
    a.add_argument('--port', type=int, default=8420)
    a.add_argument('--data', default=str(HERE / 'data'), help='where the queue and finished files are kept')
    a.add_argument('--restore', metavar='BACKUP', help='put a backup from data/backups in place of the queue, then stop')
    a = a.parse_args()
    if a.restore:
        try:
            return print(upkeep.restore(a.data, a.restore))
        except ValueError as e:
            sys.exit(str(e))
    Path(a.data).mkdir(parents=True, exist_ok=True)
    held = upkeep.hold(a.data)   # keeps the folder ours while this runs
    if not held:
        sys.exit(f'Another Gridopia server is already using {a.data}')
    gridopia = Gridopia(a.data)
    Handler.gridopia = gridopia
    hosts = ['127.0.0.1'] + ([tailscale_ip()] if a.tailscale else [])
    servers = []
    for h in hosts:
        s = Server((h, a.port), Handler)
        s.others, s.label, s.https = a.tailscale, f'http://{hosts[-1]}:{a.port}', a.https.rstrip('/')
        servers.append(s)
    threading.Thread(target=gridopia.watch, daemon=True).start()
    for s in servers:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    print(f'Gridopia is running at {servers[0].label}\nThe dashboard password is in {gridopia.data / "secrets.json"}\nPress Ctrl-C to stop.', flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
