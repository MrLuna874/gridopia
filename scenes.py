"""Render a scene: one .blend file, split over the machines, put back together as a video.

A render is a row in the renders table plus ordinary jobs, so it shares the queue, the slots and the measured speeds:

  check   one job looks at the file: its frames, and anything that would go wrong on another computer
  piece   first one frame per free slot, to learn the pace, then the rest in pieces of about 90 seconds
  join    one job makes the video out of the frames

settle() works out where a render stands from its jobs alone, so it can be called at any time, also after a restart.
"""
import json, os, re, shutil, time, zipfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / 'in_blender.py'
RUN = 'blender -Y --factory-startup -b {}--python-exit-code 9 -P in_blender.py'   # -Y: scripts inside the scene stay off
AIM = 90          # seconds one piece should take
TRIES = 3         # times a piece may fail before you are asked to look
DROPS = 8         # times it may lose its machine
MOST = 20000      # frames in one render
GOING = ('wait', 'run', 'pub', 'ask')
PACE = re.compile(r'^PIECE (\{.*\})\s*$', re.M)


class Scenes:
    def __init__(self, gridopia):
        self.f = gridopia

    # ---- starting one
    def start(self, b, need, name_ok, sha_ok):
        project, file, sha, lo, hi, skip = (b.get(k) for k in ('project', 'file', 'sha', 'lo', 'hi', 'skip'))
        need(isinstance(project, str) and name_ok(project), 'Project names use letters, numbers, spaces, dots and dashes, up to 40')
        need(isinstance(file, str) and file.lower().endswith('.blend'), 'Choose a Blender file, ending in .blend')
        p = self.f.data / 'inputs' / str(sha)
        need(isinstance(sha, str) and sha_ok(sha) and p.exists(), 'Upload the file again')
        with open(p, 'rb') as f:
            head = f.read(7)
        need(head == b'BLENDER' or head[:4] == b'\x28\xb5\x2f\xfd' or head[:2] == b'\x1f\x8b', 'That is not a Blender file')
        need((lo is None) == (hi is None), 'Give both the first and the last frame')
        if lo is not None:
            need(type(lo) is int and type(hi) is int and 0 <= lo <= hi < 10**6, 'The first frame must come before the last')
            need(hi - lo < MOST, f'One render can have up to {MOST} frames')
        need(isinstance(skip or [], list) and all(isinstance(m, str) and self.f.machine(m) for m in skip or []), 'No such machine')
        need(not self.f.all('select id from machines') or self.usable(skip or [], also_away=True), 'None of the machines you picked has Blender')
        name = re.sub(r'[^A-Za-z0-9._ -]+', ' ', file[:-6]).strip(' ._-')[:40].strip(' ._-') or 'scene'
        label = '' if name.lower() == project.lower() else name
        now = time.time()
        self.f.run('insert or ignore into projects(id,pos) values(?,(select coalesce(max(pos),0)+1 from projects))', project)
        self.f.run('update projects set used=? where id=?', now, project)
        i = self.f.run('insert into renders(project,label,name,sha,lo,hi,video,skip,state,created) values(?,?,?,?,?,?,?,?,?,?)', project, label, name, sha, lo, hi, int(b.get('video') is not False),
                       json.dumps(skip or []), 'check', now).lastrowid
        r = self.get(i)
        self.f.say(f"{self.called(r)}: checking the scene")
        self.put(r, 'check', RUN.format('scene.blend ') + ' -- check')
        self.f.dispatch()
        return {'id': i}

    def get(self, i):
        r = self.f.one('select * from renders where id=?', i)
        if r:
            for k in ('skip', 'info'):
                r[k] = json.loads(r[k])
        return r

    def save(self, r, **k):
        r.update(k)
        self.f.run(f"update renders set {','.join(f'{x}=?' for x in k)} where id=?", *[json.dumps(v) if isinstance(v, (dict, list)) else v for v in k.values()], r['id'])

    @staticmethod
    def called(r):
        return r['project'] + (f", {r['label']}" if r['label'] else '')

    def put(self, r, part, cmd, lo=0, units=0, files=None):
        """Add one job of a render to the queue."""
        sha = self.f.keep(SCRIPT.read_bytes())
        files = [{'name': 'in_blender.py', 'sha': sha}] + ([{'name': 'scene.blend', 'sha': r['sha']}] if files is None else files)
        self.f.run("insert into jobs(project,label,cmd,need,slots,files,units,state,created,source,known,avoid,scene,part,lo,reviewed) values(?,?,?,'any',1,?,?,'wait',?,'scene',1,?,?,?,?,1)",
                   r['project'], r['label'], cmd, json.dumps(files), units, time.time(), json.dumps(r['skip'] + r['info'].get('out', [])), r['id'], part, lo)

    def jobs(self, r, part=None):
        js = self.f.all('select id,state,machine,part,lo,units,p,tail,fixes,why,started,finished from jobs where scene=? order by lo,id', r['id'])
        return [j for j in js if part in (None, j['part'])]

    def usable(self, avoid, also_away=False):
        """Machines that could render right now, leaving out these."""
        out = []
        for m in self.f.all('select * from machines where uid is not null'):
            away = m['off'] or m['reserved'] or (m['care'] and (json.loads(m['facts'] or '{}').get('away') or 0) < m['care']) or time.time() - m['seen'] > 15
            if m['id'] not in avoid and json.loads(m['facts'] or '{}').get('tools', {}).get('blender') is not False and (also_away or not away):
                out.append(m)
        return out

    # ---- moving on
    def tick(self):
        for x in self.f.all("select id from renders where state in('check','draw')"):
            r = self.get(x['id'])
            self.settle(r)
            # A piece that failed somewhere is kept away from there, unless nowhere else is left.
            for j in self.f.all("select id,avoid from jobs where scene=? and state='wait'", r['id']):
                if len(json.loads(j['avoid'])) > len(r['skip']) and not self.usable(json.loads(j['avoid'])):
                    self.f.run('update jobs set avoid=? where id=?', json.dumps(r['skip']), j['id'])

    def ended(self, j, ok, why, code, tail):
        """A machine says one of our jobs is over. Believe a success only if the files are really there."""
        r, now = self.get(j['scene']), time.time()
        got = {o['path']: o['size'] for o in self.f.all('select path,size from outputs where job=?', j['id'])} if ok else {}
        if ok and j['part'] == 'check' and not got.get('scene.json'):
            ok, why = False, 'Blender did not get to look at the scene'
        if ok and j['part'] == 'join' and not any(p.endswith('.mp4') and n for p, n in got.items()):
            ok, why = False, 'no video came back'
        if ok and j['part'] == 'piece':
            n = sum(bool(got.get(frame(k))) for k in range(j['lo'], j['lo'] + j['units']))
            if n < j['units']:
                ok, why = False, f"only {n} of {j['units']} frames came back" if n else 'no frames came back'
        info, m = r['info'], j['machine']
        if not ok or j['part'] == 'piece':   # looking at the scene proves nothing about rendering it
            tally = info.setdefault('good' if ok else 'bad', {})
            tally[m] = tally.get(m, 0) + 1
        if ok:
            self.f.run("update jobs set state='done',p=1,code=0,finished=?,size=?,frames=?,tail=? where id=?", now, sum(got.values()), len(got), tail, j['id'])
            if pace := reading(tail):
                info.setdefault('blender', {})[m] = str(pace.get('blender'))[:40]
                info.setdefault('on', {})[m] = str(pace.get('on'))[:60]
            self.save(r, info=info)
        else:
            why = reason(tail, why)
            self.failed(r, j, why, code, tail)
        self.settle(r)

    def failed(self, r, j, why, code, tail):
        info, m, n = r['info'], j['machine'], j['fixes'] + 1
        what = {'check': 'the check', 'join': 'joining the video'}.get(j['part']) or f"frame {j['lo']}" + (f" to {j['lo'] + j['units'] - 1}" if j['units'] > 1 else '')
        info['last'] = f'{what} failed on {m}: {why}'
        out = info.setdefault('out', [])
        if info['bad'].get(m, 0) >= 2 and not info.get('good', {}).get(m) and m not in out and self.usable(r['skip'] + out + [m]):
            out.append(m)   # it can't do this scene, so stop asking it
            self.f.say(f'{self.called(r)}: {m} is left out, since it failed twice')
            for w in self.f.all("select id,avoid from jobs where scene=? and state='wait'", r['id']):
                self.f.run('update jobs set avoid=? where id=?', json.dumps(sorted({*json.loads(w['avoid']), m})), w['id'])
        self.save(r, info=info)
        avoid = sorted({*json.loads(j['avoid']), *out, m})
        if not self.usable(avoid):
            avoid = r['skip']
        again = n < TRIES
        self.f.run('update jobs set state=?,fixes=?,avoid=?,finished=?,code=?,why=?,tail=? where id=?', 'wait' if again else 'failed', n, json.dumps(avoid), time.time(), code, '' if again else why, tail, j['id'])
        self.f.say(f"{self.called(r)}: {info['last']}" + (', trying again' if again else ''))

    def settle(self, r):
        if r['state'] == 'check':
            j = self.jobs(r, 'check')[-1:]
            if j and j[0]['state'] == 'done':
                self.read(r, j[0])
            elif j and j[0]['state'] in ('failed', 'cancelled'):
                self.stop(r, 'failed' if j[0]['state'] == 'failed' else 'cancelled', j[0]['why'])
            return
        if r['state'] not in ('draw', 'stuck'):
            return
        js = self.jobs(r)
        pieces, joins = [j for j in js if j['part'] == 'piece'], [j for j in js if j['part'] == 'join']
        if not r['info'].get('planned') and any(j['state'] == 'done' for j in pieces):
            self.plan_rest(r, pieces)
            return
        if any(j['state'] in GOING for j in pieces + joins):
            if r['state'] == 'stuck':
                self.save(r, state='draw', why='')
            return
        lost = [j for j in pieces + joins if j['state'] != 'done']
        if lost:
            if r['state'] != 'stuck':
                f = sum(j['units'] for j in lost if j['part'] == 'piece')
                none = not any(j['state'] == 'done' for j in pieces)
                self.stop(r, 'stuck', ('None of the frames could be rendered. ' if none else f"{f} frame{'' if f == 1 else 's'} could not be rendered. " if f else 'The frames are done, but the video could not be made. ') + cap(r['info'].get('last', '')))
        elif r['video'] and r['hi'] > r['lo'] and not joins:
            self.join(r, pieces)
        else:
            self.done(r, pieces, joins)

    def read(self, r, j):
        """The check is back: decide whether to go on, ask, or stop."""
        try:
            i = json.loads((self.f.data / 'store' / str(j['id']) / 'scene.json').read_text())
            w, h = map(int, i['size'])
            info = {**r['info'], 'fps': min(1000.0, max(.1, float(i['fps']))), 'size': [w, h], 'engine': str(i['engine'])[:40], 'camera': bool(i['camera']), 'scripts': bool(i['scripts']), 'sound': bool(i['sound']),
                    'saved': str(i['saved'])[:20], 'outside': [str(x)[:120] for x in i['outside'][:200]], 'unbaked': [str(x)[:60] for x in i['unbaked'][:10]]}
            lo, hi = (r['lo'], r['hi']) if r['lo'] is not None else (int(i['start']), int(i['end']))
        except (OSError, ValueError, KeyError, TypeError):
            return self.stop(r, 'failed', 'The check came back damaged. Try again')
        self.save(r, info=info, lo=lo, hi=hi)
        if not info['camera']:
            return self.stop(r, 'failed', 'The scene has no camera. Add one in Blender, save, and send it again')
        if not 0 <= lo <= hi:
            return self.stop(r, 'failed', f'The scene says it runs from frame {lo} to {hi}. Choose the frames yourself')
        if hi - lo >= MOST:
            return self.stop(r, 'failed', f'The scene has {hi - lo + 1} frames, and one render can have up to {MOST}')
        ask = []
        if n := len(info['outside']):
            names = ', '.join(info['outside'][:4]) + (f' and {n - 4} more' if n > 4 else '')
            ask.append(f"{'A file is' if n == 1 else f'{n} files are'} not packed into the scene, so the other machines won't have {'it' if n == 1 else 'them'}: {names}. In Blender, choose File > External Data > Pack Resources, save, and send it again.")
        if info['unbaked'] and hi > lo:
            ask.append(f"The {' and '.join(info['unbaked'])} {'is' if len(info['unbaked']) == 1 and not info['unbaked'][0].endswith('s') else 'are'} not baked, so things may jump where one machine takes over from another. Bake the physics in Blender, save, and send it again.")
        if ask:
            self.stop(r, 'ask', '\n'.join(ask))
        else:
            self.go(r)

    def go(self, r):
        """Start drawing: one frame per free slot first, spread over the scene, to learn the pace and show how it looks."""
        n = r['hi'] - r['lo'] + 1
        slots = max(1, sum(m['slots'] for m in self.usable(r['skip'])))
        first = list(range(n)) if n <= 2 * slots else [(2 * k + 1) * n // (2 * slots) for k in range(slots)]
        self.save(r, state='draw', why='', began=time.time(), info={**r['info'], 'planned': int(len(first) == n)})
        for k in first:
            self.piece(r, r['lo'] + k, 1)
        self.f.say(f"{self.called(r)}: rendering {n} frame{'' if n == 1 else 's'}")
        self.f.dispatch()

    def piece(self, r, lo, n):
        self.put(r, 'piece', RUN.format('scene.blend ') + f' -o out/frame_#### -s {lo} -e {lo + n - 1} -a -- piece', lo, n)

    def plan_rest(self, r, pieces):
        """The first frame is in, so the pace is known: cut up everything that isn't covered yet."""
        paces = [x['secs'] for j in pieces if j['state'] == 'done' and (x := reading(j['tail']))]
        each = max(.02, min(paces, default=5))
        gaps, at = [], r['lo']
        for j in pieces:
            gaps.append((at, j['lo'] - at))
            at = j['lo'] + j['units']
        gaps = [(a, n) for a, n in gaps + [(at, r['hi'] + 1 - at)] if n > 0]
        left = sum(n for _, n in gaps)
        slots = max(1, sum(m['slots'] for m in self.usable(r['skip'])))
        size = max(1, min(round(AIM / each), -(-left // (slots * 3))), -(-left // 500))
        for a, n in gaps:
            parts = -(-n // size)
            for k in range(parts):   # even pieces, rather than a tiny last one
                x, y = a + n * k // parts, a + n * (k + 1) // parts
                self.piece(r, x, y - x)
        self.save(r, info={**r['info'], 'planned': 1})
        self.f.dispatch()

    def frames(self, r):
        """Every finished frame: its number, the job it came from, and its file."""
        rows = self.f.all("select o.job,o.path,o.size,o.sha from outputs o join jobs j on j.id=o.job where j.scene=? and j.part='piece' and j.state='done'", r['id'])
        return sorted(({**o, 'n': int(m[1])} for o in rows if (m := re.fullmatch(r'frame_(\d+)\.png', o['path']))), key=lambda o: o['n'])

    def join(self, r, pieces):
        files = []
        for k, o in enumerate(self.frames(r), 1):
            to = self.f.data / 'inputs' / o['sha']
            if not to.exists():
                src = self.f.data / 'store' / str(o['job']) / o['path']
                try:
                    os.link(src, to)   # the same file under a second name, so it takes no space
                except OSError:
                    shutil.copyfile(src, to)
            files.append({'name': f'frames/{k:06}.png', 'sha': o['sha']})
        slug = re.sub(r'[^A-Za-z0-9_-]+', '-', r['name']).strip('-') or 'video'
        self.put(r, 'join', RUN.format('') + f" -- join {r['info']['fps']} {slug}", units=len(files), files=files)
        self.f.say(f'{self.called(r)}: all frames are in, making the video')
        self.f.dispatch()

    def done(self, r, pieces, joins):
        seen = sorted(set(r['info'].get('blender', {}).values()))
        if len(seen) > 1:
            r['info']['mixed'] = seen
        for j in joins:
            old = json.loads(self.f.job(j['id'])['files'])
            self.f.run("update jobs set files='[]' where id=?", j['id'])
            self.f.drop({x['sha'] for x in old})
        self.stop(r, 'done', '')
        self.f.offer(f"r{r['id']}")

    def stop(self, r, state, why):
        """Nothing more happens by itself, so say so."""
        now, name = time.time(), self.called(r)
        self.save(r, state=state, why=why, finished=now, info=r['info'])
        n = (r['hi'] or 0) - (r['lo'] or 0) + 1
        self.f.say(f'{name}: ' + {'done': f"finished, {n} frame{'' if n == 1 else 's'}", 'ask': 'the scene needs a look', 'stuck': why, 'failed': why, 'cancelled': 'stopped'}[state])
        if state == 'done' and now - r['created'] > 60:
            self.f.alert(f'{name} is finished', f"Your {'video is' if r['video'] and n > 1 else 'frames are' if n > 1 else 'picture is'} ready.", 'review', f"render {r['id']}")
        elif state in ('ask', 'stuck', 'failed'):
            self.f.alert(f"{name} {'needs a look' if state != 'failed' else 'could not be rendered'}", why[:300], 'fleet', f"render {r['id']}")

    # ---- buttons
    def act(self, do, i, need):
        r = self.get(i)
        need(r, 'No such render', 404)
        if do == 'render-go':
            need(r['state'] == 'ask', 'That render is not waiting for you', 409)
            self.go(r)
        elif do == 'render-stop':
            need(r['state'] in ('check', 'draw', 'ask', 'stuck'), 'That render already ended', 409)
            self.f.run("update jobs set state='cancelled',finished=? where scene=? and state in('wait','run','pub')", time.time(), r['id'])
            self.stop(r, 'cancelled', '')
        elif do == 'render-again':
            need(r['state'] in ('stuck', 'failed', 'cancelled'), 'That render is not stopped', 409)
            need((self.f.data / 'inputs' / r['sha']).exists(), 'The scene is no longer on the server. Send it again')
            for k in ('bad', 'out', 'last'):
                r['info'].pop(k, None)
            self.f.keep(SCRIPT.read_bytes())
            pieces = self.jobs(r, 'piece')   # without any, start over from the check
            self.f.run("update jobs set state='wait',machine=null,fixes=0,p=null,code=null,why='',avoid=? where scene=? and (state in('failed','cancelled') or ?)", json.dumps(r['skip']), r['id'], not pieces)
            self.save(r, state='draw' if pieces else 'check', why='', finished=None, reviewed=0, info=r['info'])
            self.f.say(f'{self.called(r)}: carrying on')
            self.settle(r)
        elif do == 'render-ok':
            need(r['state'] in ('done', 'failed', 'cancelled', 'stuck', 'ask'), 'That render is still going', 409)
            self.save(r, reviewed=1)
        else:
            need(False, 'Unknown action')

    # ---- what the page shows
    def outline(self, r, js):
        pieces = [j for j in js if j['part'] == 'piece']
        n = r['hi'] - r['lo'] + 1 if r['hi'] is not None else 0
        got = sum(j['units'] * (1 if j['state'] in ('done', 'pub') else (j['p'] or 0) if j['state'] == 'run' else 0) for j in pieces)
        joining = any(j['part'] == 'join' and j['state'] != 'done' for j in js)
        gone = time.time() - (r['began'] or time.time())
        shown = max((j for j in pieces if j['state'] == 'done'), key=lambda j: j['finished'], default=None)
        return {'id': r['id'], 'q': r['project'], 'label': r['label'], 'name': r['name'], 'state': 'join' if r['state'] == 'draw' and joining else r['state'], 'why': r['why'], 'reviewed': bool(r['reviewed']), 'created': r['created'],
                'total': n, 'done': sum(j['units'] for j in pieces if j['state'] == 'done'), 'p': got / n if n else 0, 'on': sorted({j['machine'] for j in js if j['state'] in ('run', 'pub')}),
                'left': gone * (n - got) / got if r['state'] == 'draw' and got > n * .08 and got < n else None, 'took': r['finished'] - r['created'] if r['finished'] else None,
                'pic': {'job': shown['id'], 'path': frame(shown['lo'] + shown['units'] - 1)} if shown else None, 'video': next(({'job': j['id']} for j in js if j['part'] == 'join' and j['state'] == 'done'), None)}

    def recent(self):
        out = []
        for x in self.f.all("select id from renders order by reviewed, id desc limit 30"):
            r = self.get(x['id'])
            out.append(self.outline(r, self.f.all('select id,part,state,units,p,lo,machine,finished from jobs where scene=? order by lo,id', r['id'])))
        return out

    def show(self, r):
        js = self.jobs(r)
        o, i = self.outline(r, js), r['info']
        if o['video']:
            o['video'] = self.f.one("select job,path,size from outputs where job=? and path like '%.mp4'", o['video']['job'])
        notes = []
        if i.get('sound') and r['video']:
            notes.append('The scene has sound, but the video will be silent. Add the sound in a video editor.')
        if i.get('scripts'):
            notes.append('Scripts inside the scene were not run, to keep your computers safe.')
        if i.get('mixed'):
            notes.append(f"Your machines have different Blender versions ({', '.join(i['mixed'])}), so frames may look slightly different.")
        for m in i.get('out', []):
            notes.append(f'{m} was left out because it failed twice.')
        return {**o, 'lo': r['lo'], 'hi': r['hi'], 'size': i.get('size'), 'fps': i.get('fps'), 'last': i.get('last', ''), 'notes': notes, 'cards': i.get('on', {}), 'wants': bool(r['video']),
                'pieces': [{k: j[k] for k in ('id', 'lo', 'units', 'state', 'machine', 'p')} for j in js if j['part'] == 'piece']}


def frame(n):
    return f'frame_{n:04}.png'


def cap(t):
    return t[:1].upper() + t[1:]


def reading(tail):
    """The last pace a piece printed."""
    m = PACE.findall(tail or '')
    try:
        d = json.loads(m[-1])
        return {**d, 'secs': float(d['secs'])}
    except (IndexError, ValueError, KeyError, TypeError):
        return None


def reason(tail, why):
    """Blender often says what went wrong and then carries on, so look for that."""
    bad = [l.strip() for l in (tail or '').splitlines() if re.search(r'\b(?:Error|Exception|Failed)\b|out of memory|unable to', l, re.I) and 'quit' not in l.lower()]
    return (f'{bad[-1][:180]} ({why})' if bad else why)[:300]


def zipped(frames, store, out):
    """All frames as one file, written as it is sent."""
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_STORED, allowZip64=True) as z:
        for f in frames:
            z.write(store / str(f['job']) / f['path'], f['path'])
