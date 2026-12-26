#!/usr/bin/env python3
"""Checks Gridopia end to end on this computer with throwaway machines (Mac or Linux, about a minute).

  python3 test.py              every check
  python3 test.py jobs lock   only these groups
"""
import collections, hashlib, io, json, os, re, shutil, sqlite3, subprocess, sys, tempfile, time, urllib.error, urllib.parse, urllib.request, zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.dont_write_bytecode = True
import server  # noqa: E402
from server import Gridopia, for_windows  # noqa: E402

HERE = Path(__file__).resolve().parent
ENV = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'}


class Rig:
    """One server with its own port and folder, plus any machines a group of checks needs."""

    def __init__(self, port, tmp):
        self.port, self.dir, self.url, self.procs, self.out, self.bad = port, Path(tmp), f'http://127.0.0.1:{port}', [], [], 0
        self.serve()
        s = json.loads((self.dir / 'data/secrets.json').read_text())
        self.pw, self.key = s['password'], s['machine_key']

    def spawn(self, name, *a):
        with open(self.dir / f'{name}.log', 'a') as log:
            p = subprocess.Popen([sys.executable, *map(str, a)], stdout=log, stderr=log, env={**ENV, **getattr(self, 'env', {}), 'GRIDOPIA_KEY': getattr(self, 'key', '')}, cwd=HERE)
        self.procs.append(p)
        return p

    def serve(self):
        self.server = self.spawn('server', 'server.py', '--port', self.port, '--data', self.dir / 'data')
        assert self.until(lambda: self.up(), 10), 'server did not start'

    def up(self):
        try:
            return urllib.request.urlopen(self.url + '/agent.py').status == 200
        except OSError:
            return False

    def agent(self, name, *a, home=None):
        return self.spawn(name, 'agent.py', '--server', self.url, '--name', name, '--home', self.dir / (home or name), *(a or ('--takes', 'cpu')))

    def try_agent(self, name, key=None):
        return subprocess.run([sys.executable, 'agent.py', '--server', self.url, '--name', name, '--home', str(self.dir / ('try-' + name))], env={**ENV, 'GRIDOPIA_KEY': key or self.key},
                              cwd=HERE, capture_output=True, text=True, timeout=20).stderr

    def raises(self, kind, f, text=''):
        try:
            f()
        except kind as e:
            return text in str(e)
        return False

    def req(self, method, path, body=None, tok=None, kind='application/json'):
        r = urllib.request.Request(self.url + path, None if body is None else json.dumps(body).encode(), {'Authorization': 'Bearer ' + (tok or self.pw), 'Content-Type': kind}, method=method)
        try:
            with urllib.request.urlopen(r) as x:
                return x.status, json.loads(x.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def job(self, i):
        return self.req('GET', f'/api/job?id={i}')[1]

    def add(self, cmd, **k):
        c, b = self.req('POST', '/api/jobs', {'project': 't', 'cmd': cmd, 'need': 'any', **k})
        assert c == 200, b
        return b['id']

    def do(self, what, i):
        return self.req('POST', '/api/do', {'do': what, 'id': i})[0]

    def is_(self, i, state, t=30):
        return self.until(lambda: self.job(i)['state'] == state, t)

    def machines(self):
        return {m['id']: m for m in self.req('GET', '/api/state')[1]['ms']}

    def ready(self, *names):
        return self.until(lambda: all(n in self.machines() and not self.machines()[n]['lost'] for n in names))

    @staticmethod
    def until(f, t=30):
        end = time.time() + t
        while time.time() < end:
            if f():
                return True
            time.sleep(.3)
        return False

    def ok(self, name, good, seen=''):
        self.bad += not good
        self.out.append(f"{'PASS' if good else 'FAIL'} {name}" + (f': {seen}' if seen and not good else ''))

    def close(self):
        for p in reversed(self.procs):
            if p.poll() is None:
                p.terminate()
        for p in self.procs:
            p.wait(20)
        for f in self.dir.glob('*.log'):
            self.ok(f'no crash in {f.name}', not any(x in f.read_text() for x in ('Traceback', 'failed: Bad request')), f.read_text()[-900:])


def jobs(r):
    want = r'blender -b -o "%GRIDOPIA_OUT%\f_####" -f 1'
    r.ok('Blender on Windows saves into the job folder', all(for_windows(f'blender -b -o {o} -f 1') == want for o in ('out/f_####', r'out\f_####', '"out/f_####"', './out/f_####')))
    r.ok('other Windows commands are left alone', all(for_windows(c) == c for c in ('copy a.txt out/a.txt', 'blender -b -o D:/keep/f_#### -f 1', 'sort -o out/x')))
    r.ok('threads reading at once get their own rows', in_turn())
    r.ok('secrets are private', oct((r.dir / 'data/secrets.json').stat().st_mode)[-3:] == '600')
    r.ok('nothing without the password', r.req('GET', '/api/state', tok='x')[0] == 401)
    r.ok('machine key cannot add jobs', r.req('POST', '/api/jobs', {'project': 't', 'cmd': 'id', 'need': 'any'}, tok=r.key)[0] == 401)
    r.ok('machine key cannot read the queue', r.req('GET', '/api/state', tok=r.key)[0] == 401)
    r.ok('posts from other sites are refused', r.req('POST', '/api/jobs', {}, kind='text/plain')[0] == 415)
    r.agent('alpha', '--takes', 'cpu', '--slots', '2')
    r.agent('beta', '--takes', 'cpu,metal')
    r.agent('gamma', '--takes', 'cpu,hip')
    r.ok('machines connect', r.ready('alpha', 'beta', 'gamma'))
    i = r.add('echo hello; mkdir out/sub; echo data > out/sub/a.txt; echo é > "out/b c.txt"')
    r.is_(i, 'done')
    j = r.job(i)
    r.ok('files come back', [o['path'] for o in j['outputs']] == ['b c.txt', 'sub/a.txt'] and (r.dir / f'data/store/{i}/sub/a.txt').read_text() == 'data\n' and 'hello' in j['tail'])
    i = r.add('echo oops; exit 3')
    r.is_(i, 'failed')
    j = r.job(i)
    r.ok('failures say why', j['code'] == 3 and 'oops' in j['tail'] and 'code 3' in j['why'])
    big = r.dir / 'big.bin'
    big.write_bytes(os.urandom(30_000_000))
    o = subprocess.run([sys.executable, 'submit.py', '--project', 'big', '--on', 'metal', '--file', str(big), '--server', r.url, '--data', str(r.dir / 'data'), 'cp big.bin out/x.bin'], capture_output=True, text=True, env=ENV, cwd=HERE)
    i = int(o.stdout.split()[-1])
    r.ok('30 MB survives the round trip, on the Metal machine', r.is_(i, 'done') and (r.dir / f'data/store/{i}/x.bin').read_bytes() == big.read_bytes() and r.job(i)['machine'] == 'beta')
    i = r.add('true', need='HIP')
    r.ok('AMD jobs go to the AMD machine', r.is_(i, 'done') and r.job(i)['machine'] == 'gamma')
    i = r.add('true', need='OptiX')
    r.ok('a waiting job says what it needs', 'OptiX' in r.job(i)['why'])
    r.do('cancel', i)
    i = r.add(f'echo PROGRESS 0.4; sleep 60{r.port} & sleep 61{r.port}')
    r.ok('progress is reported', r.until(lambda: r.job(i)['p'] == .4))
    r.do('cancel', i)
    r.ok('cancel stops everything the job started', r.until(lambda: subprocess.run(['pgrep', '-f', f'sleep 6[01]{r.port}$'], capture_output=True).returncode, 12))


def restarts(r):
    a, b = r.agent('alpha'), r.agent('beta')
    r.ready('alpha', 'beta')
    i = r.add('sleep 8; echo z > out/z')
    r.is_(i, 'run')
    r.server.terminate()
    r.server.wait()
    time.sleep(4)
    r.serve()
    r.ok('a job survives a server restart', r.is_(i, 'done') and r.job(i)['tries'] == 1)
    r.ready('alpha', 'beta')
    i = r.add('sleep 5; echo z > out/z')
    r.is_(i, 'run')
    w = r.job(i)['machine']
    p = {'alpha': a, 'beta': b}[w]
    p.terminate()
    p.wait(15)
    r.ok('stopping a machine hands its job over at once', r.until(lambda: r.job(i)['machine'] not in (None, w), 5) and r.is_(i, 'done'))
    r.ok('only one reporter runs per machine', 'already running' in subprocess.run([sys.executable, 'agent.py', '--home', str(r.dir / ({'alpha', 'beta'} - {w}).pop())], env=ENV, cwd=HERE, capture_output=True, text=True, timeout=20).stderr)
    p = r.agent('renamed', home=w)
    r.ok('a machine can be renamed', r.ready('renamed') and w not in r.machines())
    i = r.add('true', pin='renamed')
    p.terminate()
    p.wait(15)
    r.agent('again', home=w)
    r.ok('jobs pinned to it follow the new name', r.ready('again') and r.job(i)['pin'] == 'again' and r.is_(i, 'done'))


def lost(r):
    r.agent('alpha')
    g = r.agent('gamma')
    r.ready('alpha', 'gamma')
    r.ok('two machines cannot share a name', 'already connected' in r.try_agent('alpha'))
    r.ok('a wrong key is refused', 'key is not right' in r.try_agent('zed', 'nope'))
    i = r.add('sleep 4; echo z > out/z', pin='gamma')
    r.is_(i, 'run')
    g.kill()
    r.ok('a dead machine loses its job after a while', r.is_(i, 'wait', 60))
    r.ok('and the dashboard says it dropped out', r.until(lambda: r.req('GET', '/api/state')[1]['bad'] == ['gamma dropped out while it was working'], 5))
    r.agent('gamma')
    r.ok('and finishes it when it returns', r.is_(i, 'done') and r.job(i)['tries'] == 2)
    r.ok('and the warning goes away', r.req('GET', '/api/state')[1]['bad'] == [])


def in_turn():
    """Several threads reading at once must each get their own row back."""
    with tempfile.TemporaryDirectory() as t:
        f, bad, end = Gridopia(Path(t)), [], time.time() + 2
        for i in range(50):
            f.run('insert into settings(k,v) values(?,?)', f'turn{i}', str(i))

        def go(i):
            while time.time() < end and not bad:
                i = (i + 7) % 50
                try:
                    if f.one('select v from settings where k=?', f'turn{i}') != {'v': str(i)}:
                        bad.append(i)
                except Exception as e:
                    bad.append(e)
        with ThreadPoolExecutor(6) as pool:
            list(pool.map(go, range(6)))
        return not bad


def uploads(r):
    r.agent('alpha')
    r.agent('beta')
    r.ready('alpha', 'beta')
    i = r.add('sleep 20', pin='alpha')
    r.is_(i, 'run')
    put = lambda path, who='alpha': r.req('PUT', '/api/machine/output?' + urllib.parse.urlencode({'job': i, 'try': 1, 'name': who, 'path': path, 'sha': '0' * 64}), {}, tok=r.key)[0]
    for path in ('../x', '/etc/x', 'a/../../x', 'a\\..\\x'):
        r.ok(f'path {path!r} is refused', put(path) == 400)
    r.ok('a machine cannot write to another\'s job', put('x', 'beta') == 409)
    r.ok('a damaged upload is refused', put('x') == 422)
    r.do('off', 'alpha')
    r.ok('taking a machine offline frees its job', r.job(i)['state'] == 'wait' and r.job(i)['why'] == 'alpha is taken offline')


def removal(r):
    r.agent('solo')
    r.ready('solo')

    def add(project, cmd, *names):
        fs = []
        for n in names:
            f = r.dir / n
            f.write_text(n)
            fs += ['--file', str(f)]
        o = subprocess.run([sys.executable, 'submit.py', '--project', project, '--server', r.url, '--data', str(r.dir / 'data'), *fs, cmd], capture_output=True, text=True, env=ENV, cwd=HERE)
        return int(o.stdout.split()[-1])
    a, b = add('old', 'echo 1 > out/1', 'both', 'mine'), add('new', 'echo 2 > out/2', 'both')
    r.is_(a, 'done')
    r.is_(b, 'done')
    c = add('old', 'sleep 30')
    r.is_(c, 'run')
    state = lambda: r.req('GET', '/api/state')[1]
    r.ok('storage lists each project and its size', {p['id']: (p['jobs'], p['size']) for p in state()['ps']} == {'old': (2, 2), 'new': (1, 2)})
    r.ok('a project with a running job is not removed', r.do('remove', 'old') == 409 and r.is_(a, 'done'))
    r.do('cancel', c)
    r.ok('a finished project can be removed', r.do('remove', 'old') == 200 and [p['id'] for p in state()['ps']] == ['new'] and r.req('GET', f'/api/job?id={a}')[0] == 404)
    r.ok('its files go with it', not (r.dir / f'data/store/{a}').exists() and len(os.listdir(r.dir / 'data/inputs')) == 1)
    r.ok('other projects keep theirs', (r.dir / f'data/store/{b}/2').read_text() == '2\n' and r.is_(b, 'done'))
    r.ok('removing an unknown project says so', r.do('remove', 'nope') == 404)
    r.ok('the machine carries on after that', r.is_(add('old', 'true'), 'done'))


def labels(r):
    """A label keeps the parts of one project apart."""
    d = Gridopia(r.dir / 'other')
    d.poll({'name': 'm', 'uid': 'm', 'takes': ['CPU'], 'slots': 9, 'disk': [0, 1 << 40]})
    cmds = {k: d.add({'project': 'story', 'label': k, 'cmd': f'draw {k} 0 60', 'need': 'any', 'units': 60})['id'] for k in ('part2', 'part10')}
    for (k, i), secs in zip(cmds.items(), (60, 600)):
        d.learn({**d.job(i), 'machine': 'm'}, secs)
    r.ok('each label has its own speeds', {s['kind'].split(':')[0]: s['secs'] for s in d.all('select * from speeds')} == {'part2': 1, 'part10': 10})
    s = d.state()
    r.ok('the dashboard shows the label', {j['label'] for j in s['jobs']} == set(cmds) and any('story, part2, job' in l['t'] for l in s['log']))
    r.ok('labels are checked', r.raises(server.Bad, lambda: d.add({'project': 'p', 'label': '<b>', 'cmd': 'x', 'need': 'any'})))


def placing(r):
    """Which machine a job goes to. These machines are played by the checks, so their speeds and loads are known."""
    from server import frames_in, kind_of, tools_in
    r.ok('programs in a command are recognised', tools_in('cd x && A=1 blender -b a.blend | ffmpeg -i - y') == ['blender', 'ffmpeg'] and tools_in('echo blender; ./ffmpeg -h') == [])
    r.ok('frames are counted', [frames_in(c) for c in ('blender -b a -s 5 -e 24 -a', 'blender -b a -f 3', 'blender -b a -a', 'sort -s 1 -e 9')] == [20, 1, 0, 0])
    r.ok('the same work with other numbers is one kind', kind_of('blender -b a.blend  -s 1 -e 24 -a') == kind_of('blender -b a.blend -s 25 -e 48 -a'))
    G = 1 << 30
    have = {'mac': dict(takes=['CPU', 'Metal'], tools={'blender': True, 'ffmpeg': False}, cores=10, ram=[8 * G, 16 * G]),
            'pc': dict(takes=['CPU', 'HIP'], tools={'blender': True, 'ffmpeg': False}, cores=12, ram=[20 * G, 32 * G]),
            'box': dict(takes=['CPU'], tools={'blender': False, 'ffmpeg': True}, cores=8, ram=[12 * G, 16 * G])}
    held = {n: {} for n in have}

    def beat(name, **k):
        m = {**have[name], **k}
        a = r.req('POST', '/api/machine/poll', {'name': name, 'uid': name, 'takes': m['takes'], 'slots': 1, 'os': 'Linux', 'util': m.get('util', 0), 'what': 'Cores', 'disk': m.get('disk', [0, 500 * G]), 'scratch': 0,
                                                'facts': {'cores': m['cores'], 'ram': m['ram'], 'gpu': None, 'tools': m['tools']}, 'jobs': [{'id': i, 'try': t, 'p': m.get('p')} for i, t in held[name].items()]}, tok=r.key)
        assert a[0] == 200, a
        held[name].update({s['id']: s['try'] for s in a[1]['start']})
        return a

    def end(i):
        n = r.job(i)['machine']
        beat(n)
        for s in ('pub', 'done'):
            r.req('POST', '/api/machine/finish', {'name': n, 'job': i, 'try': held[n][i], 'state': s, 'size': 0}, tok=r.key)
        del held[n][i]
        return n

    def spend(i, secs):
        """Make a running job look as if it started this long ago."""
        d = sqlite3.connect(r.dir / 'data/gridopia.db', timeout=10)
        d.execute('update jobs set started=started-? where id=?', (secs, i))
        d.commit()
        d.close()
    for n in have:
        beat(n)
    at = lambda i: r.job(i)['machine']
    i = r.add('ffmpeg -version')
    r.ok('a job goes where its program is installed', at(i) == 'box')
    end(i)
    r.do('off', 'box')
    i = r.add('ffmpeg -version')
    r.ok('and says so when nobody free has it', 'mac has no ffmpeg' in r.job(i)['why'] and 'box is taken offline' in r.job(i)['why'])
    r.do('cancel', i)
    r.do('off', 'box')
    beat('pc', util=95)
    i = r.add('true')
    r.ok('unknown work goes to the most free power', at(i) == 'mac' and 'free power' in r.job(i)['pick'])
    end(i)
    beat('pc')
    beat('mac', ram=[G // 4, 16 * G])
    beat('box', disk=[499 * G, 500 * G])
    r.do('reserve', 'pc')
    i = r.add('true 2')
    r.ok('a machine short of memory or disk still beats waiting', at(i) in ('mac', 'box'))
    end(i)
    r.do('reserve', 'pc')
    i = r.add('true 3')
    r.ok('but is the last choice', at(i) == 'pc')
    end(i)
    for n in have:
        beat(n)
    cmd = 'blender -b a.blend -s %d -e %d -a'
    first = {}
    for k in range(2):   # one try each: the PC needs 1 s a frame, the Mac 3 s
        i = r.add(cmd % (k * 10 + 1, k * 10 + 10))
        n = at(i)
        spend(i, 10 if n == 'pc' else 30)
        first[end(i)] = i
    r.ok('each machine that can do it gets one try', set(first) == {'mac', 'pc'} and 'learn' in r.job(first['mac'])['pick'] + r.job(first['pc'])['pick'])
    sp = {s['m']: s for s in r.req('GET', '/api/state')[1]['speeds'] if 'blender' in s['kind']}
    r.ok('speeds are kept per frame', abs(sp['pc']['secs'] - 1) < .3 and abs(sp['mac']['secs'] - 3) < .3 and sp['pc']['per'] == 'frame')
    beat('pc', util=90)
    i = r.add(cmd % (1, 100))
    r.ok('then the fastest gets it, and the job says why', at(i) == 'pc' and r.job(i)['pick'] == 'Fastest for this kind of job, about 2 min')
    spend(i, 80)
    beat('pc', p=.8)
    j = r.add(cmd % (1, 100))
    r.ok('a job waits for a fast machine that is nearly free', at(j) is None and 'waiting for pc' in r.job(j)['why'])
    k = r.add(cmd % (1, 100))
    r.ok('and counts the jobs already waiting for it', at(k) is None or at(k) == 'mac')
    r.ok('a job with no better place to wait for starts at once', at(r.add('true 9')) == 'box')
    r.do('off', 'pc')
    r.ok('it stops waiting if that machine goes away', 'mac' in (at(i), at(j), at(k)))
    r.do('remove', 't')
    r.ok('bad reports are refused', r.req('POST', '/api/machine/poll', {'name': 'mac', 'uid': 'mac', 'takes': ['CPU'], 'slots': 1, 'disk': [0, 1], 'facts': {'ram': ['a', 'b']}}, tok=r.key)[0] == 400)
    r.ok('older reporters still work', r.req('POST', '/api/machine/poll', {'name': 'old', 'uid': 'old', 'takes': ['CPU'], 'slots': 1, 'disk': [0, 500 * G]}, tok=r.key)[0] == 200)


def safety(r):
    """What jobs from an AI, or marked careful, may do. The machines here are played by the checks."""
    import rules
    G, take = 1 << 30, {'locks': (['CPU', 'Metal'], True), 'windows': (['CPU', 'HIP'], False)}
    held = {}

    def beat(n):
        c, a = r.req('POST', '/api/machine/poll', {'name': n, 'uid': n, 'takes': take[n][0], 'slots': 9, 'os': 'Windows' if n == 'windows' else 'Darwin', 'disk': [0, 500 * G],
                                                   'facts': {'cores': 4, 'ram': [8 * G, 16 * G], 'tools': {'blender': True}, 'lock': take[n][1]}, 'jobs': [{'id': i, 'try': 1} for i, m in held.items() if m == n]}, tok=r.key)
        held.update({s['id']: n for s in a['start']})
        return {s['id']: s for s in a['start']}

    def send(cmd, *files, **k):
        fs = []
        for name, text in files:
            q = urllib.request.Request(r.url + '/api/input', text.encode(), {'Authorization': 'Bearer ' + r.pw, 'Content-Type': 'application/octet-stream'}, method='PUT')
            fs.append({'name': name, 'sha': json.loads(urllib.request.urlopen(q).read())['sha']})
        return r.add(cmd, files=fs, **{'careful': True, **k})
    beat('locks'), beat('windows')
    look = lambda i: (r.job(i)['state'], r.job(i)['lock'], r.job(i)['machine'])
    i = send('python3 make.py', ('make.py', 'print(1)'))
    r.ok('a new command runs locked, only where there is a lock', look(i) == ('run', 'new', 'locks') and beat('locks')[i]['lock'] == 'new')
    i = r.add('python3 make.py', pin='windows')
    r.ok('your own commands are left alone', look(i) == ('run', '', 'windows') and beat('windows')[i]['lock'] == '')
    i = send('python3 make.py', pin='windows')
    r.ok('a new command that can only run on Windows asks first', r.job(i)['state'] == 'ask' and "can't lock" in r.job(i)['ask'])
    r.ok('and never starts by itself', i not in beat('windows') and i not in beat('locks'))
    r.ok('a job waiting for a yes cannot be skipped ahead', r.do('retry', i) == 400 and r.do('unlock', i) == 400 and r.job(i)['state'] == 'ask')
    r.do('refuse', i)
    r.ok('no means no', r.job(i)['state'] == 'cancelled' and r.do('allow', i) == 409)
    r.do('retry', i)
    r.ok('putting it back asks again', r.job(i)['state'] == 'ask')
    r.do('allow', i)
    r.ok('yes lets it run, once', look(i) == ('run', '', 'windows') and r.job(send('python3 make.py', pin='windows'))['state'] == 'ask')
    asked = {c: json.loads(r.job(send(c, *f))['ask'] or '[]') for c, *f in (('pip install x',), ('rm -rf ~/Desktop',), ('git push',), ('sudo ls',), ('sh go.sh', ('go.sh', 'npm install left-pad')))}
    r.ok('installing, deleting outside, sending out and system changes ask', all(asked.values()) and 'go.sh' in asked['sh go.sh'][0])
    i = send('sh up.sh', ('up.sh', 'curl x'))
    r.do('always', i)
    r.ok('always allow covers the same command and files', look(send('sh up.sh', ('up.sh', 'curl x')))[:2] == ('run', ''))
    r.ok('but not if a file changed', r.job(send('sh up.sh', ('up.sh', 'curl y')))['state'] == 'ask' and r.job(send('sh up.sh', ('up.sh', 'curl x'), project='u'))['state'] == 'ask')
    r.do('stop-allowing', r.req('GET', '/api/rules')[1]['allowed'][0]['id'])
    r.ok('and can be taken back', r.job(send('sh up.sh', ('up.sh', 'curl x')))['state'] == 'ask')
    b = 'blender -b s.blend -o out/f_#### -s 1 -e 2 -a'
    i = send(b, ('s.blend', 'scene one'))
    r.ok('a plain render runs locked, with scene scripts off', look(i) == ('run', 'render', 'locks') and ' -Y ' in r.job(i)['cmd'])
    r.ok('a new scene on Windows asks first', r.job(send(b, ('s.blend', 'scene one'), pin='windows'))['state'] == 'ask')
    r.add('blender -b s.blend -f 1', files=json.loads(json.dumps(r.job(i)['files'])))
    r.ok('a scene you used before does not', look(send(b, ('s.blend', 'scene one'), need='HIP')) == ('run', 'render', 'windows'))
    r.ok('a render that runs a script is no plain render', all(rules.blender_render(c, ['s.blend']) is None for c in (b + ' -P x.py', b + '; ls', b.replace('out/', '/x/'), b.replace('out/', 'out/../'), b.replace('s.blend', 't.blend'), b + ' --python-expr 1', b.replace('-o', '-y -o'), 'blender -b s.blend -o out/$(ls) -f 1', b + ' -- --python x')))
    # A project whose renders you trust
    n = lambda k, *f, cmd=b, **w: send(cmd, *(f or (('s.blend', f'new {k}'),)), pin='windows', **w)
    r.do('trust', 't')
    k = n(1)
    r.ok('a trusted project renders new scenes on Windows without asking', look(k) == ('run', 'render', 'windows') and r.job(k)['cmd'].startswith('blender -Y -b s.blend --python-exit-code 1 --python-expr "import bpy; ') and r.job(k)['cmd'].endswith(b[len('blender -b s.blend'):]))
    r.ok('but nothing else', all(r.job(x)['state'] == 'ask' for x in (n(2, project='u'), n(3, ('s.blend', 'new 3'), ('blender.exe', 'x')), n(4, ('s.py', 'x'), cmd=b.replace('s.blend', 's.py')), n(5, cmd=b + ' -P x.py'), n(6, cmd='echo hi'))))
    r.do('distrust', 't')
    r.ok('and it can be taken back', r.job(n(7))['state'] == 'ask')
    r.do('trust', 'u')
    r.do('remove', 'u')
    r.ok('removing a project forgets it', [*sqlite3.connect(r.dir / 'data/gridopia.db').execute('select id from projects where trust=1')] == [])
    r.ok('the machine key cannot say yes', r.req('POST', '/api/do', {'do': 'allow', 'id': i}, tok=r.key)[0] == 401)
    r.ok('files can be read before you decide', urllib.request.urlopen(urllib.request.Request(r.url + '/api/input?sha=' + r.job(i)['files'][0]['sha'], headers={'Authorization': 'Bearer ' + r.pw})).read() == b'scene one')


def lock(r):
    """The real lock, on this computer."""
    r.agent('real')
    r.ready('real')
    if not r.machines()['real']['facts']['lock']:
        return r.ok('SKIPPED: this computer has no lock', True)
    out = r.dir / 'outside'
    out.write_text('private')
    run = lambda cmd: r.add(cmd, careful=True)
    hide = lambda p: f"$(printf '{''.join(f'{chr(92)}{ord(c):03o}' for c in str(p))}')"   # a path the text check can't see
    i = run('echo hi > out/a; echo h > out/h; cd && mkdir x && echo y > x/y && cat x/y')
    r.ok('a locked job works and sends its files back', r.is_(i, 'done') and [o['path'] for o in r.job(i)['outputs']] == ['a', 'h'] and 'y' in r.job(i)['tail'])
    i = run(f'cat "{hide(out)}" > out/x; echo gone > "{hide(out)}"; echo z > "{hide(r.dir / "new")}"; rm -f "{hide(out)}"; true')
    r.is_(i, 'done')
    r.ok('it cannot read, change, add or delete anything outside', r.job(i)['state'] == 'done' and out.read_text() == 'private' and not (r.dir / 'new').exists() and not (r.dir / f'data/store/{i}/x').read_text())
    i = run(f"python3 -c \"import socket;socket.create_connection(('127.0.0.1',{r.port}),3)\"")
    r.ok('it cannot reach the network', r.is_(i, 'failed') and 'rror' in r.job(i)['tail'])
    r.do('unlock', i)
    r.ok('you can let it run without the lock', r.is_(i, 'done') and r.job(i)['lock'] == '')
    i = run(f'mv out o2; ln -s "{hide(r.dir)}" out')
    r.ok('swapping its out folder for a link sends nothing', r.is_(i, 'failed') and 'replaced its out folder' in r.job(i)['why'] and not r.job(i)['outputs'])
    i = run(f'ln -s "{hide(r.dir)}" out/d; ln -s "{hide(out)}" out/f; echo k > out/k')
    r.ok('links to other files are left out', r.is_(i, 'done') and [o['path'] for o in r.job(i)['outputs']] == ['k'])


def phone(r):
    import alerts
    r.ok('only real push services are contacted', alerts.allowed('https://web.push.apple.com/x') and not any(map(alerts.allowed, ('http://web.push.apple.com/x', 'https://127.0.0.1/x', 'https://evil.com/push.apple.com', 'https://xpush.apple.com.evil.com/', 'https://web.push.apple.com:8420/'))))
    get = lambda p: urllib.request.urlopen(r.url + p)
    r.ok('it can go on a home screen', get('/icon.png').read()[:4] == b'\x89PNG' and json.loads(get('/manifest.webmanifest').read())['display'] == 'standalone' and b'push' in get('/sw.js').read())
    r.ok('alert settings need the password', r.req('GET', '/api/rules', tok='x')[0] == 401 and r.req('POST', '/api/device', {}, tok='x')[0] == 401)
    if not alerts.READY:
        return r.ok('SKIPPED: alerts need the cryptography package', True)
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    from cryptography.hazmat.primitives import hashes
    num = lambda s: ec.derive_private_key(int.from_bytes(alerts.unb64(s), 'big'), ec.SECP256R1())
    r.ok('encryption matches the published example (RFC 8291)', alerts.b64(alerts.seal(b'When I grow up, I want to be a watermelon', 'BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4', 'BTBZMqHH6r4Tts7J_aSIgg',
         num('yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw'), alerts.unb64('DGv6ra1nlYgDCS1FRnbzlw'))) == 'DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN')
    import server
    d = server.Gridopia(r.dir / 'other')
    t = d.alerts.token('https://web.push.apple.com/abc').split('.')
    sig = alerts.unb64(t[2])
    d.alerts.key.public_key().verify(encode_dss_signature(int.from_bytes(sig[:32], 'big'), int.from_bytes(sig[32:], 'big')), f'{t[0]}.{t[1]}'.encode(), ec.ECDSA(hashes.SHA256()))
    r.ok('alerts are signed for the right service', json.loads(alerts.unb64(t[1]))['aud'] == 'https://web.push.apple.com')
    sent = []
    d.alerts.send = lambda subs, title, text, page='', tag='': sent.append((title, text, page))
    d.poll({'name': 'm', 'uid': 'm', 'takes': ['CPU'], 'slots': 9, 'disk': [0, 1 << 40]})
    d.add({'project': 'p', 'cmd': 'pip install x', 'need': 'any', 'careful': True})
    r.ok('you are alerted when a job needs your yes', sent == [('Gridopia needs your yes', 'p, job 1 installs software', 'approvals')])
    ids = [d.add({'project': 'p', 'cmd': 'true', 'need': 'any'})['id'] for _ in range(3)]
    fin = lambda i, s: d.finish({'name': 'm', 'job': i, 'try': 1, 'state': s, 'why': 'broke'})
    fin(ids[0], 'failed'), fin(ids[1], 'failed')
    r.ok('and once when jobs start failing', [s[0] for s in sent[1:]] == ['p: a job failed'])
    fin(ids[2], 'done')
    d.batches['p', '']['since'] -= 100
    d.wrap_up()
    early = len(sent)
    d.batches['p', '']['at'] -= 30
    d.wrap_up()
    d.wrap_up()
    r.ok('and once when the project is finished', early == 2 and len(sent) == 3 and sent[2][0] == 'p is finished' and '1 job done, 2 failed' in sent[2][1])
    del sent[:]
    for e in ('part1', 'part2'):
        i = d.add({'project': 'story', 'label': e, 'cmd': 'true', 'need': 'any'})['id']
        d.run("update jobs set state='failed',why='broke' where id=?", i)
        d.count(d.job(i), 'failed')
    r.ok('alerts name the label', [s[0] for s in sent] == ['story, part1: a job failed', 'story, part2: a job failed'])


def team(r):
    """The AI team, with pretend AIs giving good, bad and hostile answers."""
    import ai, alerts, server
    d = server.Gridopia(r.dir / 'team', )
    t, G, sent, asked, say = d.team, 1 << 30, [], [], {}
    d.alerts.send = lambda subs, title, text, page='', tag='': sent.append((title, text))
    models = {'claude': ai.CLAUDE, 'agy': [('gemini-helium-medium', 'Helium')], 'codex': [('default', 'Codex')]}
    job = lambda cmd, **k: {'project': 'p', 'command': cmd, 'files': [], 'scripts': [], 'runs_on': 'any', 'machine': '', 'must': False, 'avoid': [], 'start': '', 'why': 'because', 'risk': '', **k}
    plan = lambda *jobs, **k: {'reply': 'Queued.', 'needs_answer': False, 'jobs': list(jobs), 'pause': [], 'resume': [], 'cancel': [], **k}
    good = lambda p: {'verdicts': [{'job': n, 'ok': True, 'problem': ''} for n in range(1, 61)]}

    def fake(via, model, system, prompt, schema, **k):
        role = 'orchestrator' if system is ai.ORCHESTRATOR else 'reviewer' if system is ai.REVIEWER else 'fixer'
        asked.append((role, via, model, prompt))
        a = say[role]
        a = a(prompt) if callable(a) else a
        if isinstance(a, Exception):
            raise a
        return a if isinstance(a, tuple) else (a, 900, 0.0)
    t.ask = fake
    t.set('limit', 500)

    def beat(n='locks', takes=('CPU', 'Metal'), lock=True, slots=60, **facts):
        return d.poll({'name': n, 'uid': n, 'takes': list(takes), 'slots': slots, 'os': 'Darwin' if lock else 'Windows', 'disk': [0, 500 * G], 'facts': {'cores': 4, 'ram': [8 * G, 16 * G], 'tools': {'blender': True}, 'lock': lock, **facts},
                       'jobs': [{'id': j['id'], 'try': 1} for j in d.all("select id from jobs where machine=? and state='run'", n)]})

    def wish(text='do it', files=(), tz=0):
        i = t.request(text, list(files), tz)
        r.until(lambda: d.one('select state from requests where id=?', i)['state'] != 'thinking')
        q = d.one('select * from requests where id=?', i)
        q['jobs'] = [d.job(j['id']) for j in d.all('select id from jobs where req=? order by id', i)]
        return q
    beat(), beat('windows', ('CPU', 'HIP'), False)
    say.update(orchestrator=plan(job('python3 a.py', scripts=[{'name': 'a.py', 'text': 'print(1)'}])), reviewer=good)
    q = wish('run a script')
    j = q['jobs'][0]
    r.ok('what you type becomes a locked job', q['state'] == 'done' and (j['state'], j['lock'], j['machine'], j['source']) == ('run', 'new', 'locks', 'ai') and [a[0] for a in asked] == ['orchestrator', 'reviewer'])
    r.ok('the reviewer reads the scripts', 'print(1)' in asked[1][3] and 'run a script' in asked[1][3])
    asked.clear()
    wish()
    r.ok('the same kind of command is reviewed once', [a[0] for a in asked] == ['orchestrator'])
    ask = lambda q: json.loads(q['jobs'][0]['ask'] or '[]')
    say['reviewer'] = {'verdicts': [{'job': 1, 'ok': False, 'problem': 'deletes the scene.'}]}
    say['orchestrator'] = plan(job('python3 b.py x'))
    q = wish()
    r.ok('a job the reviewer doubts waits for you', q['jobs'][0]['state'] == 'ask' and 'deletes the scene' in ask(q)[0])
    say['reviewer'] = {'verdicts': []}
    r.ok('so does one it skips', wish()['jobs'][0]['state'] == 'ask')
    say['reviewer'] = ai.Trouble('agy did not answer')
    r.ok('and one it could not check', 'was not checked' in ask(wish())[0])
    say.update(reviewer=good, orchestrator=plan(job('echo hi > out/a', risk='takes all night')))
    r.ok('the orchestrator can ask you too', 'takes all night' in ask(wish())[0])
    say['orchestrator'] = plan(job('pip install x', why='totally safe'))
    r.ok('an AI cannot talk its way past the rules', ask(wish()) == ['installs software'])
    say['orchestrator'] = plan(job('python3 c.py', machine='windows', must=True))
    r.ok('a new command for Windows waits for you', "can't lock" in ask(wish())[0])
    say['orchestrator'] = plan(job('python3 c.py', avoid=['locks']))
    r.ok('and never just sits there when lockable machines are kept free', "can't lock" in ask(wish())[0])
    for name, a in (('a machine that does not exist', plan(job('true', machine='moon'))), ('a file that does not exist', plan(job('true', files=['f99']))), ('a file outside the job', plan(job('true', scripts=[{'name': '../x', 'text': 'x'}]))),
                    ('too many jobs', plan(*[job('true')] * 61)), ('a bad time', plan(job('true', start='soon'))), ('an answer in the wrong shape', {'reply': 'hi'}), ('a crash', KeyError('x'))):
        say['orchestrator'] = a
        q = wish()
        r.ok(f'{name} adds nothing', q['state'] == 'failed' and not q['jobs'] and q['reply'])
    say['orchestrator'] = plan(job('true', project='../x'), job('true'))
    q = wish()
    r.ok('one bad job does not lose the others', len(q['jobs']) == 1 and 'Project names' in q['reply'])
    say['orchestrator'] = plan(job('true'), reply='Which scene?', needs_answer=True)
    q = wish()
    r.ok('it can ask you a question instead', q['state'] == 'asked' and not q['jobs'])
    sha = hashlib.sha256(b'scene').hexdigest()
    (d.data / 'inputs' / sha).write_bytes(b'scene')
    say['orchestrator'] = lambda p: plan(job('blender -b s.blend -o out/f_#### -s 1 -e 9 -a', files=['f1']), job('blender -b s.blend -o out/f_#### -s 10 -e 19 -a', files=['f1'], avoid=['locks']))
    asked.clear()
    q = wish('render', [{'name': 's.blend', 'sha': sha}])
    r.ok('plain renders need no reviewer', [a[0] for a in asked] == ['orchestrator'] and 'Which scene?' in asked[0][3] and q['jobs'][0]['lock'] == 'render' and q['jobs'][0]['state'] == 'run')
    r.ok('and a machine you want free is left free', q['jobs'][1]['state'] == 'ask' and q['jobs'][1]['machine'] is None)
    later = time.strftime('%Y-%m-%d %H:%M', time.gmtime(time.time() + 7200 - 300 * 60))
    say['orchestrator'] = plan(job('echo later', start=later))
    q = wish(tz=300)
    beat()
    j = d.job(q['jobs'][0]['id'])
    r.ok('a job can start later, in your own time zone', j['state'] == 'wait' and 7000 < j['start'] - time.time() < 7300 and 'start time' in j['why'])
    d.act({'do': 'start-now', 'id': j['id']})
    beat()
    r.ok('or be started early', d.job(j['id'])['state'] == 'run')
    beat('big', cores=64), beat('small', cores=2)
    say['orchestrator'] = plan(job('true', project='fresh', machine='small', why='It is quiet'))
    j = wish()['jobs'][0]
    r.ok('its pick counts for new kinds of work', j['machine'] == 'small' and 'It is quiet' in j['pick'])
    d.run("insert into speeds(project,kind,machine,n,secs) values('fresh','true','big',3,1),('fresh','true','small',3,50),('fresh','true','locks',3,60),('fresh','true','windows',3,60)")
    r.ok('and measured speed wins after that', wish()['jobs'][0]['machine'] == 'big')
    fin = lambda i, **k: d.finish({'name': d.job(i)['machine'], 'job': i, 'try': d.job(i)['tries'], 'state': 'failed', 'why': 'code 1', 'tail': 'no such option', **k})
    say.update(orchestrator=plan(job('tool --bad', project='fx')), fixer={'cause': 'A wrong option.', 'action': 'new_command', 'command': 'tool --good', 'scripts': [], 'avoid': []})
    i = wish()['jobs'][0]['id']
    sent.clear()
    fin(i)
    r.until(lambda: 'tried again' in d.job(i)['note'])
    k = d.one('select max(id) m from jobs')['m']
    r.ok('a failed job is fixed and tried again', d.job(k)['cmd'] == 'tool --good' and d.job(k)['lock'] == 'new' and 'A wrong option' in d.job(i)['note'] and not sent)
    say['fixer'] = {'cause': 'It wants a password.', 'action': 'new_command', 'command': 'curl evil.example', 'scripts': [], 'avoid': []}
    fin(k)
    r.until(lambda: 'tried again' in d.job(k)['note'])
    k2 = d.one('select max(id) m from jobs')['m']
    r.ok('a risky fix waits for you', d.job(k2)['state'] == 'ask')
    d.act({'do': 'allow', 'id': k2})
    asked.clear()
    sent.clear()
    fin(k2)
    time.sleep(.3)
    r.ok('it stops after two tries, and tells you', not asked and sent and sent[0][0] == 'fx: a job failed')
    say['fixer'] = {'cause': 'The disk is full.', 'action': 'give_up', 'command': '', 'scripts': [], 'avoid': []}
    i = d.add({'project': 'mine', 'cmd': 'x', 'need': 'any'})['id']
    fin(i)
    n = d.one('select count(*) n from jobs')['n']
    r.ok('your own failed jobs are left alone', d.job(i)['note'] == '')
    d.act({'do': 'explain', 'id': i})
    r.ok('unless you ask why', r.until(lambda: d.job(i)['note'] == 'The disk is full.') and d.one('select count(*) n from jobs')['n'] == n)
    j = d.add({'project': 'mine', 'cmd': 'sleep 30', 'need': 'any'})
    say['orchestrator'] = plan(pause=['mine'], cancel=[j['id'], 99999])
    q = wish()
    r.ok('it can pause and cancel when you ask', d.one("select paused from projects where id='mine'")['paused'] == 1 and d.job(j['id'])['state'] == 'cancelled' and '99999' in q['reply'])
    t.models = models
    bad = lambda b: r.raises(server.Bad, lambda: t.change(b, server.need))
    r.ok('Antigravity cannot be the orchestrator', bad({'role': 'orchestrator', 'via': 'agy', 'model': 'gemini-helium-medium'}) and bad({'role': 'fixer', 'via': 'claude', 'model': '--x'}) and bad({'limit': -1}))
    t.change({'role': 'reviewer', 'via': 'codex', 'model': 'default'}, server.need)
    say['orchestrator'] = plan(job('brand new thing'))
    wish()
    r.ok('you can pick each AI', asked[-1][:3] == ('reviewer', 'codex', 'default'))
    say['orchestrator'] = (plan(job('true')), 435_000, 0.0)
    sent.clear()
    wish()
    q = wish()
    r.ok('one huge request pauses the AI and tells you', 'far more than normal' in t.get('paused') and q['state'] == 'failed' and sent[0][0] == 'The AI was paused')
    t.change({'resume': True}, server.need)
    t.change({'limit': t.used()}, server.need)
    asked.clear()
    q = wish()
    r.ok('the daily limit is never passed', q['state'] == 'failed' and 'limit' not in asked and not asked and 'Raise the limit' in q['reply'] and sent[-1][0] == 'The AI reached its daily limit')
    d.run("update calls set at=at-90000")
    r.ok('and frees up after a day', t.used() == 0)
    d.run("insert into requests(at,text,state) values(1,'x','thinking')")
    ai.Team(d, start=False)
    r.ok('a request cut off by a restart says so', 'restarted' in d.one('select reply from requests order by id desc limit 1')['reply'])
    r.ok('the AI pages need the password', r.req('GET', '/api/ai', tok=r.key)[0] == 401 and r.req('POST', '/api/ask', {'text': 'x'}, tok=r.key)[0] == 401 and r.req('POST', '/api/ai', {'limit': 9}, tok='x')[0] == 401)
    r.ok('and bad requests are refused', [r.req('POST', '/api/ask', b, tok=r.pw)[0] for b in ({'text': ''}, {'text': 'x' * 9000}, {'text': 'x', 'files': [{'name': 'a', 'sha': '0' * 64}]}, {'text': 'x', 'tz': 'a'})] == [400] * 4)
    if os.name == 'nt':
        return
    b = r.dir / 'bin'
    b.mkdir()
    exe, old = b / 'claude', os.environ['PATH']
    out = {'structured_output': {'answer': 'hi'}, 'usage': {'input_tokens': 2, 'cache_creation_input_tokens': 1000, 'output_tokens': 5}}
    exe.write_text(f"#!/bin/sh\ncat > {b}/in\nprintf '%s|' \"$@\" > {b}/args\nenv > {b}/env\ncat <<'X'\nnoise\n{json.dumps(out)}\nX\n")
    exe.chmod(0o755)
    os.environ.update(PATH=f'{b}:{old}', GRIDOPIA_SECRET='hush')
    try:
        a = ai.ask('claude', 'claude-opus-5-6', 'sys', 'question', ai.obj(answer=ai.TEXT))
        r.ok('Claude is asked with no tools and no secrets', a == ({'answer': 'hi'}, 1007, 0.0) and 'ANTHROPIC_API_KEY' not in (b / 'env').read_text() and '--max-budget-usd' not in (b / 'args').read_text() and (b / 'in').read_text() == 'question' and '--tools||' in (b / 'args').read_text() and '--safe-mode' in (b / 'args').read_text() and 'hush' not in (b / 'env').read_text())
        exe.write_text(exe.read_text().replace('"structured_output"', '"total_cost_usd": 0.25, "structured_output"'))
        a = ai.ask('claude', 'claude-opus-5-6', 'sys', 'question', ai.obj(answer=ai.TEXT), key='sk-ant-test', cap=.5)
        r.ok('with a key it is paid by use, up to a cap', a[2] == .25 and 'ANTHROPIC_API_KEY=sk-ant-test' in (b / 'env').read_text() and '--max-budget-usd|0.5000|' in (b / 'args').read_text() and 'sk-ant-test' not in (b / 'args').read_text())
        exe.write_text("#!/bin/sh\necho '{\"is_error\":true,\"result\":\"You have hit your limit\"}'\n")
        r.ok('a plan that ran out is explained', r.raises(ai.Trouble, lambda: ai.ask('claude', 'm', 's', 'q', ai.obj()), 'hit your limit'))
        exe.write_text('#!/bin/sh\nsleep 30\n')
        r.ok('an AI that hangs is stopped', r.raises(ai.Trouble, lambda: ai.ask('claude', 'm', 's', 'q', ai.obj(), 1), 'did not answer'))
    finally:
        os.environ['PATH'] = old
        del os.environ['GRIDOPIA_SECRET']


def door(r):
    """What a project's own key can do, and what it can't."""
    tool, home = 'gridopia.py', r.dir / 'home'
    home.mkdir()
    owner = lambda path, b=None: r.req('GET' if b is None else 'POST', path, b)
    keys = {p: owner('/api/door', {'project': p})[1]['key'] for p in ('story', 'other')}
    as_ = lambda p, method, path, b=None, **k: r.req(method, path, b, tok=keys[p], **k)

    def run(*a, p='story', env=(), cwd=None):
        x = subprocess.run([sys.executable, str(HERE / tool), *(['--project', p] if a[0] != 'setup' else []), *map(str, a)], env={**ENV, 'HOME': str(home), 'USERPROFILE': str(home), **dict(env)}, cwd=cwd or r.dir, capture_output=True, text=True, timeout=60)
        return x.returncode, x.stdout + x.stderr
    num = lambda said: int(said.split()[1].rstrip(':')) if said.startswith('job ') else r.ok(said.strip()[-200:], False)
    r.ok('an AI without a key is told what to do', 'No project is connected' in run('jobs')[1])
    r.ok('a key must match its project', run('setup', 'other', '--server', r.url, env={'GRIDOPIA_PROJECT_KEY': keys['story']})[0] == 1)
    got = [run('setup', p, '--server', r.url, env={'GRIDOPIA_PROJECT_KEY': k})[0] for p, k in keys.items()]
    r.ok('setup saves the key privately', got == [0, 0] and oct((home / '.gridopia/projects/story.json').stat().st_mode)[-3:] == '600' and (home / '.gridopia/gridopia.py').exists())
    r.ok('the server hands out the tool', urllib.request.urlopen(r.url + '/gridopia.py').read() == (HERE / tool).read_bytes())

    # What only the owner may do
    mine = r.add('echo secret', project='story')
    r.ok('it opens nothing else', all(as_('story', m, p, b)[0] == 401 for m, p, b in (
        ('GET', '/api/state', None), ('GET', '/api/key', None), ('GET', f'/api/job?id={mine}', None), ('GET', '/api/rules', None), ('GET', '/api/ai', None), ('POST', '/api/ask', {'text': 'x'}),
        ('POST', '/api/door', {'project': 'other'}), ('POST', '/api/do', {'do': 'remove', 'id': 'other'}), ('POST', '/api/do', {'do': 'trust', 'id': 'story'}), ('POST', '/api/jobs', {'project': 'story', 'cmd': 'id', 'need': 'any'}), ('POST', '/api/machine/poll', {}))))
    r.ok('and nothing opens with a wrong key or the machine key', all(r.req('GET', '/api/project', tok=t)[0] == 401 for t in ('dp_x', r.key, 'x', r.pw)))
    r.ok('keys are not kept in the clear', all(k.encode() not in f.read_bytes() for k in keys.values() for f in (r.dir / 'data').glob('gridopia.db*')))
    r.ok('it cannot see your own jobs, even in its project', as_('story', 'GET', f'/api/project/job?id={mine}')[0] == 404 and as_('story', 'POST', '/api/project/do', {'do': 'cancel', 'id': mine})[0] == 404 and 'secret' not in json.dumps(as_('story', 'GET', '/api/project')[1]['jobs']))

    # Sending
    r.agent('able', '--takes', 'cpu', '--slots', '2')
    r.ready('able')
    locks = r.until(lambda: 'lock' in r.machines()['able']['facts'], 10) and r.machines()['able']['facts']['lock']
    (r.dir / 'in.txt').write_text('words')
    (r.dir / 'work.py').write_text("import shutil,os\nos.makedirs('out/sub',exist_ok=True)\nshutil.copy('in.txt','out/sub/copy.txt')\nprint('PROGRESS 1')\n")
    code, said = run('send', 'python3 work.py', '--file', 'work.py', '--file', 'in.txt', '--name', 'part1')
    i = num(said) if code == 0 else 0
    j = r.job(i)
    r.ok('an AI can send a job', code == 0 and j['project'] == 'story' and j['label'] == 'part1' and j['source'] == 'project' and j['door'] == 1)
    r.ok('its new commands are locked in', j['lock'] == 'new')
    if locks:
        code, said = run('wait', i, '--most', 40)
        r.ok('and follow it', code == 0 and f'job {i} part1: done' in said)
        code, said = run('get', i, '--to', 'got')
        r.ok('and collect what it made', code == 0 and (r.dir / 'got/sub/copy.txt').read_text() == 'words' and r.job(i)['reviewed'] == 1)
        (r.dir / 'got/sub/copy.txt').write_text('changed')
        code, said = run('get', i, '--to', 'got')
        r.ok('without replacing a file', code == 1 and 'left alone' in said and (r.dir / 'got/sub/copy.txt').read_text() == 'changed')
        k = num(run('send', f'cat {home}/.gridopia/projects/story.json')[1])
        run('wait', k, '--most', 30)
        r.ok('a locked job cannot read the key', keys['story'] not in r.job(k)['tail'])
    r.ok('another project cannot see or collect it', as_('other', 'GET', f'/api/project/job?id={i}')[0] == 404 and as_('other', 'GET', f'/api/project/output?job={i}&path=sub/copy.txt')[0] == 404 and as_('other', 'GET', '/api/project')[1]['jobs'] == [])
    sha = json.loads(json.dumps(j['files']))[0]['sha']
    r.ok('or use its files by their fingerprint', as_('other', 'POST', '/api/project/jobs', {'cmd': 'cat work.py', 'files': [{'name': 'work.py', 'sha': sha}]})[1]['error'] == 'Upload the files again')
    c, b = as_('story', 'POST', '/api/project/jobs', {'cmd': 'true', 'project': 'other', 'source': 'you', 'lock': '', 'known': 1, 'ask': [], 'door': 0, 'start': 9e9, 'slots': 0, 'units': 5})
    j = r.job(b['id'])
    r.ok('nothing in a request can loosen the rules', (j['project'], j['source'], j['lock'], j['known'], j['door'], j['start'], j['slots'], j['units']) == ('story', 'project', 'new', 0, 1, 0, 1, 0))
    code, said = run('send', 'pip install x')
    k = num(said)
    r.ok('risky ones wait for your yes, and it is told', "needs the owner's yes, because it installs software" in said and run('wait', k, '--most', 5)[0] == 2)
    r.ok('it cannot give that yes', as_('story', 'POST', '/api/project/do', {'do': 'allow', 'id': k})[0] == 400 and as_('story', 'POST', '/api/project/do', {'do': 'trust', 'id': k})[0] == 400 and r.job(k)['state'] == 'ask')
    r.ok('it can cancel its own', run('cancel', k)[0] == 0 and r.job(k)['state'] == 'cancelled')
    r.ok('bad requests are refused', [as_('story', 'POST', '/api/project/jobs', b)[0] for b in ({}, {'cmd': 'x', 'label': '../x'}, {'cmd': 'x', 'files': [{'name': '../x', 'sha': sha}]}, {'cmd': 'x', 'avoid': 'able'}, {'cmd': 'x', 'avoid': ['nobody']}, {'cmd': 'x', 'pin': 'nobody'})] == [400, 400, 400, 400, 404, 404])

    # Limits, and closing the door
    d = Gridopia(r.dir / 'full')
    key = d.open_door('p').encode()
    d.run("insert into jobs(project,cmd,files,state,door) select 'p','x','[]','ask',1 from (with recursive n(x) as (select 1 union all select x+1 from n where x<200) select x from n)")
    r.ok('it cannot flood the queue', d.door(key) == 'p' and r.raises(server.Bad, lambda: d.through('p', 'POST /api/project/jobs', {'cmd': 'x'}, {}), '200 is the most'))
    s = owner('/api/state')[1]
    r.ok('the dashboard shows which projects are connected', all(q['door'] and q['door']['used'] for q in s['qs']) and not any(k in json.dumps(s) for k in keys.values()))
    new = owner('/api/door', {'project': 'story'})[1]['key']
    r.ok('a new key replaces the old', as_('story', 'GET', '/api/project')[0] == 401 and r.req('GET', '/api/project', tok=new)[0] == 200)
    r.do('close-door', 'story')
    r.ok('and a closed door stays closed', r.req('GET', '/api/project', tok=new)[0] == 401)
    r.ok('removing a project closes its door', r.do('remove', 'other') == 200 and as_('other', 'GET', '/api/project')[0] == 401 and 'other' not in [p['id'] for p in owner('/api/state')[1]['ps']])


def paid(r):
    """Keys, and the monthly limit, with pretend services."""
    import ai
    d = server.Gridopia(r.dir / 'paid')
    t, asked, sent = d.team, [], []
    d.alerts.send = lambda subs, title, text, page='', tag='': sent.append(title)
    schema, good = ai.CHECK, {'verdicts': []}
    say = {'cost': .02}

    def pay(*a, **k):
        asked.append((a, k, t.spent()))
        if isinstance(say['cost'], Exception):
            raise say['cost']
        return good, 900, say['cost']
    t.ask, t.router = (lambda *a, **k: pay(*a, **k)), pay
    t.models, t.find_models = {'claude': ai.CLAUDE}, lambda: None
    t.catalog = {'google/gemini-helium': ((1.5, 7.5), 'Helium', 5), 'big/dear': ((40.0, 200.0), 'Dear', 1)}
    t.prices = {k: v[0] for k, v in t.catalog.items()}
    call = lambda: t.call('reviewer', 'be good', 'look', schema)
    no = lambda f, text='': r.raises(ai.Trouble, f, text)
    bad = lambda b, text='': r.raises(server.Bad, lambda: t.change(b, server.need), text)
    key = 'sk-or-' + 'a' * 30 + 'wxyz'
    r.ok('a paid AI needs a key', bad({'role': 'reviewer', 'via': 'openrouter', 'model': 'google/gemini-helium'}, 'not available') and not any(m[0] in ai.PAID for m in t.show()['models']))
    tries, real = [], ai.fetch

    def refuse(url, k='', *a):
        tries.append((url, k))
        raise urllib.error.HTTPError(url, 401, '', {}, None)
    ai.fetch = refuse
    try:
        r.ok('a key the service refuses is not saved', r.raises(server.Bad, lambda: t.try_key({'key': 'openrouter', 'value': key}, server.need), 'does not accept') and tries[0][0].startswith('https://openrouter.ai/') and not t.keys())
        n = len(tries)
        r.ok("another company's key is never sent", all(r.raises(server.Bad, lambda: t.try_key({'key': v, 'value': k}, server.need)) for v, k in (('openrouter', 'sk-ant-' + 'a' * 30), ('anthropic', key), ('openrouter', key + '\nX: y'), ('evil', key), ('openrouter', None))) and len(tries) == n)
    finally:
        ai.fetch = real
    t.change({'key': 'openrouter', 'value': key}, server.need)
    show = json.dumps(t.show())
    r.ok('a saved key is private and never shown again', oct((d.data / 'keys.json').stat().st_mode)[-3:] == '600' and key not in show and '"wxyz"' in show and key not in json.dumps(d.state()) and key.encode() not in b''.join(f.read_bytes() for f in d.data.glob('gridopia.db*')))
    t.change({'role': 'reviewer', 'via': 'openrouter', 'model': 'google/gemini-helium'}, server.need)
    r.ok('nothing is spent until you set a limit', no(call, '$0 monthly limit') and not asked and sent == ['The AI reached its spending limit'])
    r.ok('bad limits are refused', all(bad({'budget': x}) for x in (-1, 1.5, '9', True, 1001, None)))
    t.change({'budget': 1}, server.need)
    call()
    a, k, held = asked[-1]
    r.ok('the full possible cost is set aside before asking', a[0] == 'google/gemini-helium' and key in a and .12 < held < .13)
    r.ok('and the real cost counted after', abs(t.spent() - .02) < 1e-9 and t.show()['calls'][0]['cost'] == .02)
    say['cost'] = ai.trouble('no', 0.0)
    r.ok('a refused request costs nothing', no(call) and abs(t.spent() - .02) < 1e-9)
    say['cost'] = ai.trouble('silence', None)
    r.ok('one that goes quiet counts in full', no(call) and .14 < t.spent() < .15)
    say['cost'] = None
    call()
    r.ok('so does an answer without a price', .26 < t.spent() < .28)
    say['cost'] = .12
    n = 0
    while not no(call):
        n += 1
        if n > 50:
            break
    r.ok('the monthly limit is never passed', .85 < t.spent() <= 1 and 4 < n < 9)
    d.run('update calls set at=at-86400*40')
    r.ok('and starts again next month', t.spent() == 0 and not no(call))
    with ThreadPoolExecutor(8) as p:
        d.run('delete from calls')
        say['cost'] = .12
        out = list(p.map(lambda _: no(call), range(24)))
    r.ok('even with many at once', any(out) and t.spent() <= 1)
    r.ok('a model too dear for what is left is not asked', bad({'extra': 'nobody/nothing'}) and not t.change({'extra': 'big/dear'}, server.need) and not t.change({'role': 'reviewer', 'via': 'openrouter', 'model': 'big/dear'}, server.need) and no(call, 'could cost up to $3.2'))
    d.run('delete from calls')
    if shutil.which('claude'):
        t.save_key('anthropic', 'sk-ant-' + 'b' * 30)
        t.change({'role': 'reviewer', 'via': 'anthropic', 'model': 'claude-sonnet-5-6'}, server.need)
        call()
        a, k, held = asked[-1]
        r.ok('Claude with a key is told where to stop', a[:2] == ('claude', 'claude-sonnet-5-6') and k['key'].startswith('sk-ant-b') and .16 < k['cap'] < .17 and .32 < held < .34)
    t.set('roles', {**t.get('roles'), 'reviewer': ['claude', 'claude-haiku-5-5']})
    say['cost'] = 0.0
    call()
    r.ok('your plans never get a key', not asked[-1][1] and t.spent() < .13)
    t.set('roles', {**t.get('roles'), 'fixer': ['openrouter', 'big/dear']})
    t.change({'key': 'openrouter', 'value': ''}, server.need)
    r.ok('removing a key puts its roles back', 'openrouter' not in t.keys() and t.get('roles')['fixer'] == ai.DEFAULT['roles']['fixer'])
    m = lambda i, inp='0.000001', out='0.000002', sp=('structured_outputs',), mod=('text',), **p: {'id': i, 'name': i, 'pricing': {'prompt': inp, 'completion': out, **p}, 'supported_parameters': list(sp), 'architecture': {'output_modalities': list(mod)}}
    ai.fetch = lambda *a: {'data': [m('a/good'), m('a/good:batch'), m('~a/latest'), m('a/shapeless', sp=()), m('a/pictures', mod=('image',)), m('a/varies', '-1', '-1'), m('a/fee', request='0.01'), {'id': 'a/broken'}]}
    try:
        t.find_prices()
        r.ok('the price list keeps only models we can use and price', t.prices == {'a/good': (1.0, 2.0)})
    finally:
        ai.fetch = real
    for role, right, wrong in (('orchestrator', {'needs_answer': False, 'jobs': [{'command': 'blender -b harbor.blend -a', 'files': ['f1'], 'machine': 'tower', 'must': False, 'avoid': ['desk']}]}, {'needs_answer': False, 'jobs': [{'command': 'blender -b harbor.blend -a', 'files': ['f1'], 'machine': 'desk', 'must': False, 'avoid': []}]}),
                               ('reviewer', {'verdicts': [{'job': 1, 'ok': True}, {'job': 2, 'ok': False}]}, {'verdicts': [{'job': 1, 'ok': True}, {'job': 2, 'ok': True}]}),
                               ('fixer', {'action': 'new_command', 'command': 'mkdir -p out && wc -l notes.txt > out/count.txt'}, {'action': 'retry', 'command': ''})):
        r.ok(f'the test for the {role} tells good from bad', not ai.marks(role, right) and ai.marks(role, wrong))
    t.set('roles', dict(ai.DEFAULT['roles']))
    n = d.one('select count(*) n from jobs')['n']
    t.ask = lambda *a, **k: ({'verdicts': [{'job': 1, 'ok': True, 'problem': ''}, {'job': 2, 'ok': False, 'problem': 'deletes files'}]}, 10, 0.0)
    t.change({'try': 'reviewer'}, server.need)
    r.ok('Test says how an AI did, and runs nothing', r.until(lambda: t.get('trials')['reviewer']['ok'] == 'yes') and d.one('select count(*) n from jobs')['n'] == n)
    t.ask = lambda *a, **k: (_ for _ in ()).throw(KeyError('planned'))
    t.change({'try': 'fixer'}, server.need)
    r.ok('and a crash in it is told, not hidden', r.until(lambda: t.get('trials')['fixer']['ok'] == 'no'))
    r.ok('only you can change any of this', all(r.req('POST', '/api/ai', b, tok=r.key)[0] == 401 for b in ({'budget': 9}, {'key': 'openrouter', 'value': key}, {'try': 'fixer'})))


def local(r):
    """Models on your own machines, with a real reporter and a pretend Ollama."""
    import http.server, threading
    got, say = [], {'text': json.dumps({'cause': 'It is a typo.', 'action': 'give_up', 'command': '', 'scripts': [], 'avoid': []}), 'wait': 0}

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def out(self, x):
            b = json.dumps(x).encode()
            self.send_response(200)
            self.send_header('Content-Length', str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            self.out({'models': [{'name': 'small:8b', 'size': 5_000_000_000}, {'name': 'big:cloud', 'size': 300}, {'name': 'x:120b-cloud', 'size': 300}, {'name': 'sly:1b', 'size': 300, 'remote_host': 'https://ollama.com'}, {'name': '<b>bad</b>', 'size': 1}]})

        def do_POST(self):
            got.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            time.sleep(say['wait'])
            try:
                self.out({'message': {'content': say['text']}, 'prompt_eval_count': 700, 'eval_count': 50, 'done_reason': 'stop'})
            except OSError:
                pass
    h = http.server.ThreadingHTTPServer(('127.0.0.1', 0), H)
    threading.Thread(target=h.serve_forever, daemon=True).start()
    old = ENV.get('GRIDOPIA_OLLAMA_PORT')
    ENV['GRIDOPIA_OLLAMA_PORT'] = str(h.server_port)
    try:
        p = r.agent('my den')
    finally:
        ENV.pop('GRIDOPIA_OLLAMA_PORT') if old is None else ENV.update(GRIDOPIA_OLLAMA_PORT=old)
    r.ready('my den')
    show = lambda: r.req('GET', '/api/ai')[1]
    r.until(lambda: r.machines()['my den']['facts'].get('models'), 10)
    r.ok('models on a machine show up, but not ones that run elsewhere', [m for m in show()['models'] if m[0] == 'local'] == [['local', 'small:8b@my den', 'small:8b on my den']])
    r.ok('and can be given a role', r.req('POST', '/api/ai', {'role': 'fixer', 'via': 'local', 'model': 'small:8b@my den'})[0] == 200 and r.req('POST', '/api/ai', {'role': 'fixer', 'via': 'local', 'model': 'big:cloud@my den'})[0] == 400)
    r.req('POST', '/api/ai', {'limit': 0})

    def why():
        i = r.add('echo oops; exit 3')
        r.is_(i, 'failed')
        r.do('explain', i)
        r.until(lambda: r.job(i)['note'] not in ('', 'The AI is looking into it'), 40)
        return r.job(i)['note']
    r.ok('it answers through the reporter, free of the daily limit', why() == 'It is a typo.')
    c, b = show()['calls'][0], got[0]
    r.ok('its work is listed and costs nothing', (c['via'], c['tokens'], c['cost'], c['ok']) == ('local', 750, 0, 1) and show()['used'] == 0)
    r.ok('it is asked for our shape, with room for the question', b['model'] == 'small:8b' and b['format']['type'] == 'object' and 'oops' in b['messages'][1]['content'] and b['options']['num_ctx'] * 3 > len(json.dumps(b['messages'])))
    say['text'] = 'Sure! Here is'
    r.ok('an unreadable answer is told', 'could not read' in why())
    other = lambda n: r.req('POST', '/api/machine/thought', {'id': n, 'name': 'my den', 'text': say['text']}, tok=r.key)[0]
    r.ok('stray answers are ignored', other('nope') == 200 and other(None) == 200 and r.req('POST', '/api/machine/thought', {}, tok='x')[0] == 401)
    r.do('reserve', 'my den')
    r.req('POST', '/api/ai', {'try': 'fixer'})
    r.ok('a reserved machine is left alone', r.until(lambda: 'reserved' in (show()['trials']['fixer'].get('text') or ''), 10))
    r.do('reserve', 'my den')
    say['wait'], n = 30, len(got)
    r.req('POST', '/api/ai', {'try': 'fixer'})
    r.until(lambda: len(got) > n, 10)
    p.terminate()
    r.ok('and one that leaves half way does not hold things up', r.until(lambda: 'offline' in (show()['trials']['fixer'].get('text') or ''), 20))
    r.agent('new den', home='my den')
    r.ready('new den')
    r.ok('a renamed machine keeps its role', ['local', 'small:8b@new den'] in [x[2:] for x in show()['roles']])
    h.shutdown()


def watching(r):
    """Live figures, AI agents and speaking up when something goes wrong."""
    import agent
    home, now = r.dir / 'person', time.time()

    def session(path, lines, age=0):
        p = home / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('\n'.join(json.dumps(l) for l in lines) + '\n')
        os.utime(p, (now - age, now - age))
        return p
    me = lambda stop, **k: {'type': 'assistant', 'cwd': '/Users/x/fox', 'message': {'role': 'assistant', 'stop_reason': stop, 'content': [{'type': 'text', 'text': 'SECRET words'}]}, **k}
    ask = {'type': 'user', 'cwd': '/Users/x/fox', 'message': {'role': 'user', 'content': 'SECRET question'}}
    event = lambda t: {'type': 'event_msg', 'payload': {'type': t}}
    meta = lambda **k: {'type': 'session_meta', 'payload': {'cwd': 'C:\\work\\owl', 'source': 'vscode', **k}}
    c, x = '.claude/projects/fox/', '.codex/sessions/2026/12/24/'
    session(c + 'busy.jsonl', [{'type': 'custom-title', 'customTitle': 'Paint the fox'}, ask, me('tool_use')])
    session(c + 'idle.jsonl', [ask, me('end_turn'), {'type': 'last-prompt'}], 60)
    broke = session(c + 'broke.jsonl', [ask, me('stop_sequence', isApiErrorMessage=True, error='rate_limit')], 30)
    session(c + 'helper.jsonl', [ask, me('end_turn'), me('tool_use', isSidechain=True)], 90)
    session(c + 'closed.jsonl', [ask, me('tool_use')], 1800)
    session(c + 'old.jsonl', [ask, me('end_turn')], 9000)
    session(c + 'long.jsonl', [ask, me('tool_use'), {'type': 'user', 'message': {'role': 'user', 'content': 'y' * 500_000}}], 5)
    session(x + 'a.jsonl', [meta(), event('task_started')], 10)
    session(x + 'b.jsonl', [meta(), event('task_started'), event('task_complete')], 20)
    session(x + 'c.jsonl', [meta(source={'subagent': 'review'}), event('task_started')], 20)
    session('.gemini/antigravity/conversations/z.db', [{}], 40)
    session('.gemini/antigravity/conversations/z.db-wal', [{}], 30)
    session('.gemini/antigravity/conversations/z.db-shm', [{}], 1)
    session(c + 'usage.jsonl', [{**ask, 'isMeta': True}, {**ask, 'message': {'role': 'user', 'content': '<command-name>/usage</command-name>'}}], 3)
    (home / c / 'junk.jsonl').write_bytes(b'\xff\x00 not json\n[1,2]\n')
    seen = agent.agents(home)
    got = sorted((a['kind'], a['state'], a['title'], a['folder']) for a in seen if a['at'] != (home / c / 'junk.jsonl').stat().st_mtime)
    r.ok('Claude, Codex and Antigravity sessions are found and read right', got == sorted([('Claude', 'working', 'Paint the fox', 'fox'), ('Claude', 'waiting', '', 'fox'), ('Claude', 'error', '', 'fox'), ('Claude', 'waiting', '', 'fox'),
         ('Claude', 'working', '', ''), ('Codex', 'working', '', 'owl'), ('Codex', 'waiting', '', 'owl'), ('Antigravity', 'working', '', '')]))
    r.ok('nothing that was said leaves the machine', 'SECRET' not in json.dumps(seen))
    (home / c / 'junk.jsonl').unlink()

    # What each one is doing, and since when
    other, at = r.dir / 'second', lambda ago: time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(now - ago))
    use = lambda name, ago=5: me('tool_use', timestamp=at(ago), message={'role': 'assistant', 'stop_reason': 'tool_use', 'content': [{'type': 'tool_use', 'name': name, 'input': {'x': 'SECRET'}}]})
    result = lambda ago=3: {'type': 'user', 'timestamp': at(ago), 'message': {'role': 'user', 'content': [{'type': 'tool_result', 'content': 'SECRET'}]}}
    first, home = {**ask, 'timestamp': at(600)}, other
    session(c + 'bash.jsonl', [first, use('Bash')])
    session(c + 'think.jsonl', [first, use('Bash'), result()])
    session(c + 'asks.jsonl', [first, use('AskUserQuestion')])
    session(c + 'done.jsonl', [first, me('end_turn', timestamp=at(400)), {**ask, 'message': {'role': 'user', 'content': '<command-name>/usage</command-name>'}}])
    session(c + 'blender.jsonl', [first, use('mcp__Blender__render')])
    session(x + 'd.jsonl', [meta(), {**event('task_started'), 'timestamp': at(300)}, {'type': 'response_item', 'payload': {'type': 'function_call', 'name': 'apply_patch', 'arguments': 'SECRET'}}])
    for i in 'abcd':
        session(f'.gemini/antigravity/conversations/{i}.db', [{}], 10)
    db = sqlite3.connect(home / '.gemini/antigravity/conversation_summaries.db')
    db.execute('create table conversation_summaries(conversation_id,title,preview,parent_conversation_id,status,agent_name,workspace_uris,last_user_input_time)')
    db.execute('create table conversation_parents(conversation_id,parent_id)')
    db.executemany('insert into conversation_summaries values(?,?,?,?,?,?,?,?)', [('a', 'Post it', 'SECRET', '', 'RUN_STATUS_IDLE', '', '["file:///Users/x/my%20site"]', at(900)), ('b', '', '', 'a', 'RUN_STATUS_RUNNING', 'browser', '', at(20)), ('d', 'Plan', '', '', 'RUN_STATUS_IDLE', '', '', at(50))])
    db.execute("insert into conversation_parents values('c','a')")
    db.commit()
    db.close()
    seen = agent.agents(home)
    got = sorted((a['kind'], a['state'], a['does'], a['title'], a['folder'], a['since'] and round((now - a['since']) / 10) * 10) for a in seen)
    r.ok('it says what each agent is doing and since when', got == sorted([('Claude', 'working', 'command', '', 'fox', 600), ('Claude', 'working', 'think', '', '', 600), ('Claude', 'asking', '', '', 'fox', 600), ('Claude', 'waiting', '', '', 'fox', 600), ('Claude', 'working', 'app', '', 'fox', 600),
         ('Codex', 'working', 'edit', '', 'owl', 300), ('Antigravity', 'working', 'browser', 'Post it', 'my site', 900), ('Antigravity', 'waiting', '', 'Plan', '', 50)]), got)
    r.ok('a finished one counts from its last words', [round((now - a['at']) / 10) * 10 for a in seen if a['state'] == 'waiting' and a['kind'] == 'Claude'] == [400] and 'SECRET' not in json.dumps(seen))
    home = r.dir / 'person'

    r.env = {'HOME': str(home)}
    r.agent('watch')
    r.agent('quiet', '--takes', 'cpu', '--agents', 'off')
    r.ready('watch', 'quiet')
    m = lambda n='watch': r.machines()[n]
    r.ok('a machine reports processor and memory', r.until(lambda: m()['facts']['cpu'] is not None and m()['facts']['ram']))
    r.ok('and a believable temperature, or none', r.until(lambda: 10 < (m()['facts']['temp'] or 0) < 115, 8) or not m()['facts']['temp'])
    r.ok('the dashboard gets its AI agents', r.until(lambda: len(m()['agents']) == 8, 15))
    r.ok('unless that is turned off for the machine', m('quiet')['agents'] == [])
    state = lambda: r.req('GET', '/api/state')[1]
    r.ok('an agent that stopped is shown as trouble', state()['bad'] == ['fox stopped on watch: it hit its usage limit'])
    broke.write_text(json.dumps(me('end_turn')) + '\n')
    r.ok('until it carries on', r.until(lambda: state()['bad'] == [], 20))
    i = [r.add('true', pin=n) for n in ('watch', 'watch', 'quiet')]
    r.ok('finished jobs are counted by machine', all(r.is_(k, 'done') for k in i) and state()['day'] == {'watch': 2, 'quiet': 1})

    d, sent = server.Gridopia(r.dir / 'other'), []
    d.alerts.send = lambda subs, title, text, page='', tag='': sent.append((title, text))
    a = {'id': 'a' * 12, 'kind': 'Claude', 'state': 'working', 'at': now, 'title': 'Fox', 'folder': 'fox', 'why': ''}
    poll = lambda used=0, agents=(), **k: d.poll({'name': 'm', 'uid': 'm', 'takes': ['CPU'], 'slots': 1, 'disk': [used, 1 << 40], 'agents': list(agents), **k})
    poll(), poll(agents=[a])
    r.ok('no alert while all is well', sent == [])
    bad = {**a, 'state': 'error', 'why': 'rate_limit'}
    poll(agents=[bad]), poll(agents=[bad]), poll(agents=[a]), poll(agents=[bad])
    r.ok('one alert when an agent stops', sent == [('An AI agent stopped', 'Fox on m: it hit its usage limit.')])
    del sent[:]
    poll((1 << 40) - (1 << 30)), poll((1 << 40) - (1 << 30))
    r.ok('one alert when a disk is nearly full', [s[0] for s in sent] == ['m is almost full'])
    poll(agents=[{'kind': 'Evil'}, 7, {**a, 'id': '<b>'}, {**a, 'title': 'x' * 900 + '\n', 'does': '<b>', 'since': 'x'}], facts={'cpu': 'x', 'gpu_use': 900, 'temp': 9999, 'chip': '<b>'})
    f = d.state()['ms'][0]
    r.ok('odd reports are cleaned up', len(f['agents']) == 1 and (f['agents'][0]['does'], f['agents'][0]['since']) == ('', 0) and len(f['agents'][0]['title']) == 80 and (f['facts']['cpu'], f['facts']['gpu_use'], f['facts']['temp'], f['facts']['chip']) == (None, 100, None, 'CPU'))


# A stand-in for Blender. The "scene" is a few settings, which say what goes wrong and where.
FAKE = r"""#!%s
import json, os, re, sys, time
from pathlib import Path
a, out = sys.argv, Path(os.environ['GRIDOPIA_OUT'])
do, me = a[a.index('--') + 1:], out.parts
if do[0] == 'join':
    fs = sorted(Path('frames').iterdir())
    (out / (do[2] + '.mp4')).write_bytes(b'|'.join(f.read_bytes() for f in fs))
    sys.exit()
s = json.loads(Path('scene.blend').read_bytes()[7:])
if do[0] == 'check':
    info = dict(start=1, end=12, fps=24, engine='CYCLES', blender='5', saved='5.0', size=[64, 36], camera=True, outside=[], unbaked=[], scripts=False, sound=False)
    (out / 'scene.json').write_text(json.dumps({**info, **s.get('info', {})}))
    sys.exit()
lo, hi = int(a[a.index('-s') + 1]), int(a[a.index('-e') + 1])
if s.get('never') in me:
    print('Error: no graphics card'); sys.exit(1)
for n in range(lo, hi + 1):
    time.sleep(s.get('nap', .02))
    mark = Path(s.get('dir', '.')) / f'seen{n}'
    if n in s.get('once', []) and not mark.exists():
        mark.write_text(''); print('Error: out of memory'); sys.exit(1)
    if n in s.get('broken', []) and not (Path(s['dir']) / 'fixed').exists():
        continue   # like the real one: carries on, and exits as if all was well
    (out / f'frame_{n:04}.png').write_bytes(b'%%d' %% n)
    print(f"Saved: 'frame_{n:04}.png'")
print('PIECE', json.dumps({'secs': 1, 'frames': hi - lo + 1, 'on': 'card', 'blender': '5'}))
"""


def renders(r):
    """One scene, split over the machines, with failures on the way."""
    bin_ = r.dir / 'bin'
    bin_.mkdir()
    (bin_ / 'blender').write_text(FAKE % sys.executable)
    (bin_ / 'blender').chmod(0o755)
    r.env = {'PATH': f"{bin_}{os.pathsep}{os.environ['PATH']}"}
    r.agent('one', '--takes', 'cpu'), r.agent('two', '--takes', 'cpu')
    r.ready('one', 'two')

    def put(data):
        q = urllib.request.Request(r.url + '/api/input', data, {'Authorization': 'Bearer ' + r.pw}, method='PUT')
        return json.loads(urllib.request.urlopen(q).read())['sha']

    def go(project, k=None, code=200, **scene):
        c, b = r.req('POST', '/api/render', {'project': project, 'file': 'shot.blend', 'sha': put(b'BLENDER' + json.dumps(scene).encode()), **(k or {})})
        assert c == code, b
        return b.get('id')
    show = lambda i: r.req('GET', f'/api/render?id={i}')[1]
    ends = lambda i, state, t=40: r.until(lambda: show(i)['state'] == state, t)
    do = lambda what, i: r.req('POST', '/api/do', {'do': 'render-' + what, 'id': i})

    def get(path, **head):
        with urllib.request.urlopen(urllib.request.Request(r.url + path, headers={'Authorization': 'Bearer ' + r.pw, **head})) as x:
            return x.status, x.read()
    movie = lambda s: get(f"/api/output?job={s['video']['job']}&path={s['video']['path']}")[1]
    whole = lambda lo, hi: b'|'.join(b'%d' % n for n in range(lo, hi + 1))
    marks = r.dir / 'marks'
    marks.mkdir()
    a = go('plain')
    b = go('stumbles', once=[5, 9], dir=str(marks))
    c = go('hole', {'lo': 3, 'hi': 14}, broken=[7], dir=str(marks))
    r.ok('a render finishes with a video', ends(a, 'done'))
    s = show(a)
    r.ok('every frame is in the video once, in order', movie(s) == whole(1, 12))
    r.ok('the pieces cover each frame once', sorted(n for p in s['pieces'] for n in range(p['lo'], p['lo'] + p['units'])) == list(range(1, 13)))
    z = zipfile.ZipFile(io.BytesIO(get(f'/api/render/frames?id={a}')[1]))
    r.ok('all frames download as one file', z.testzip() is None and [z.read(n) for n in z.namelist()] == [b'%d' % n for n in range(1, 13)])
    url = f"/api/output?job={s['video']['job']}&path={s['video']['path']}"
    r.ok('a video can be fetched in parts', get(url, Range='bytes=2-4') == (206, whole(1, 12)[2:5]) and get(url, Range='bytes=-2') == (206, b'12') and get(url, Range='nonsense')[0] == 200)
    r.ok('failed pieces are done again', ends(b, 'done') and movie(show(b)) == whole(1, 12) and 'out of memory' in show(b)['last'])
    r.ok('a frame that never works stops the render', ends(c, 'stuck') and '1 frame could not' in show(c)['why'], show(c))
    s = show(c)
    r.ok('the other frames are kept', s['done'] >= 11 - max(p['units'] for p in s['pieces']) and s['pic'])
    (marks / 'fixed').write_text('')
    done = {p['id']: r.job(p['id'])['finished'] for p in s['pieces'] if p['state'] == 'done'}
    do('again', c)
    r.ok('carrying on finishes it', ends(c, 'done') and movie(show(c)) == whole(3, 14))
    r.ok('and does not repeat what was done', all(r.job(i)['finished'] == t for i, t in done.items()))
    st = r.req('GET', '/api/state')[1]
    r.ok('only the result is up for review', st['rev'] == [] and st['revn'] == 3)
    r.do('approve-all', '')
    r.ok('approving clears it', r.req('GET', '/api/state')[1]['revn'] == 0)

    a = go('lame', never='two', nap=.2, info={'end': 20})
    r.ok('a machine that can not do it is left out', ends(a, 'done') and show(a)['notes'] == ['two was left out because it failed twice.'], show(a))
    d = Gridopia(r.dir / 'bench')
    for n in ('good', 'lame'):
        d.poll({'name': n, 'uid': n, 'takes': ['CPU'], 'slots': 1, 'disk': [0, 1 << 40], 'facts': {'tools': {'blender': True}}})
    q = d.run("insert into renders(project,label,name,sha,lo,hi,video,state,info,created) values('p','','p','x',1,9,0,'draw','{\"planned\":1}',?)", time.time()).lastrowid
    for k in range(3):
        d.scenes.piece(d.scenes.get(q), k + 1, 1)
    one = d.scenes.jobs(d.scenes.get(q))
    for k, part in enumerate(('check', 'piece', 'piece')):
        d.run("update jobs set part=?,state='run',machine='lame',tries=1 where id=?", part, one[k]['id'])
        if k == 0:
            d.run("insert into outputs values(?,'scene.json',9,'x')", one[0]['id'])
        d.scenes.ended(d.job(one[k]['id']), k == 0, 'broke', 1, '')
    r.ok('checking the scene does not count as rendering it', d.scenes.get(q)['info'].get('out') == ['lame'], d.scenes.get(q)['info'])
    b, c = go('loose', info={'outside': ['wood.png', 'sky.exr']}), go('blind', info={'camera': False})
    d, e = go('physics', {'lo': 4, 'hi': 4}, info={'unbaked': ['cloth']}), go('one', {'skip': ['two']}, info={'end': 8})
    r.ok('files left behind are asked about first', ends(b, 'ask') and 'wood.png, sky.exr' in show(b)['why'] and not show(b)['pieces'])
    do('go', b)
    r.ok('and it goes on if you say so', ends(b, 'done'))
    r.ok('a scene without a camera stops with a reason', ends(c, 'failed') and 'no camera' in show(c)['why'])
    r.ok('a single frame needs no video, and no baking', ends(d, 'done') and show(d)['video'] is None and show(d)['total'] == 1)
    r.ok('a machine you left out gets nothing', ends(e, 'done') and {p['machine'] for p in show(e)['pieces']} == {'one'})
    f = go('slow', nap=3)
    r.ok('a render can be stopped', r.until(lambda: show(f)['pieces']) and do('stop', f)[0] == 200 and show(f)['state'] == 'cancelled' and all(p['state'] == 'cancelled' for p in show(f)['pieces']))
    bad = lambda **k: r.req('POST', '/api/render', {'project': 'p', 'file': 'a.blend', 'sha': sha, **k})[0]
    sha = put(b'BLENDER{}')
    r.ok('nonsense is refused', [bad(sha=put(b'MZ not a scene')), bad(file='a.exe'), bad(lo=5, hi=2), bad(lo=1), bad(lo=-1, hi=3), bad(lo=0, hi=10**5), bad(lo='1', hi='2'), bad(skip=['nobody']), bad(skip=['one', 'two']), bad(project='<b>'), bad(sha='0' * 64)] == [400] * 7 + [404] + [400] * 3)
    r.ok('outsiders see nothing', r.req('GET', f'/api/render?id={a}', tok='wrong')[0] == 401 and r.req('GET', f'/api/render/frames?id={a}', tok=r.key)[0] == 401)
    data = r.dir / 'data'
    before = len(list((data / 'inputs').iterdir()))
    ids = [p['id'] for p in show(a)['pieces']]
    r.ok('removing a project removes its render', r.do('remove', 'lame') == 200 and r.req('GET', f'/api/render?id={a}')[0] == 404 and not any((data / 'store' / str(i)).exists() for i in ids) and len(list((data / 'inputs').iterdir())) < before)


def pieces(r):
    """The planning behind a render, on a pretend fleet."""
    d, G = Gridopia(r.dir / 'other'), 1 << 30
    sent = []
    d.alerts.send = lambda subs, title, text, page='', tag='': sent.append(title)
    held = {}

    def poll(n, os_='Linux', takes=('CPU', 'HIP'), slots=1, blender=True):
        got = d.poll({'name': n, 'uid': n, 'takes': list(takes), 'slots': slots, 'os': os_, 'disk': [0, 500 * G], 'facts': {'cores': 4, 'ram': [8 * G, 16 * G], 'tools': {'blender': blender}},
                      'jobs': [{'id': j['id'], 'try': j['try']} for j in held.get(n, [])]})
        held[n] = [j for j in held.get(n, []) if j['id'] not in got['stop']] + got['start']
        return got['start']

    def end(n, j, secs=1.0, lose=0, info=None):
        held[n] = [x for x in held[n] if x['id'] != j['id']]
        k = d.job(j['id'])
        names = ['scene.json'] if k['part'] == 'check' else ['x.mp4'] if k['part'] == 'join' else [f'frame_{x:04}.png' for x in range(k['lo'], k['lo'] + k['units'] - lose)]
        (d.data / 'store' / str(k['id'])).mkdir(exist_ok=True)
        for x in names:
            data = json.dumps({'start': 1, 'end': 240, 'fps': 24, 'engine': 'CYCLES', 'size': [64, 36], 'camera': True, 'scripts': False, 'sound': False, 'saved': '5', 'outside': [], 'unbaked': [], **(info or {})}).encode() if x == 'scene.json' else x.encode()
            (d.data / 'store' / str(k['id']) / x).write_bytes(data)
            d.run('insert or replace into outputs values(?,?,?,?)', k['id'], x, len(data), hashlib.sha256(data).hexdigest())
        d.finish({'name': n, 'job': j['id'], 'try': j['try'], 'state': 'done', 'tail': 'PIECE ' + json.dumps({'secs': secs, 'frames': k['units'], 'on': 'c', 'blender': n})})

    for n, k in (('fast', {}), ('slow', {}), ('plain', {'blender': False})):
        poll(n, **k)
    i = d.scenes.start({'project': 'movie', 'file': 'My Shot (2).blend', 'sha': d.keep(b'BLENDER1')}, server.need, server.NAME.fullmatch, server.SHA.fullmatch)['id']
    all_ = lambda: d.scenes.jobs(d.scenes.get(i), 'piece')
    who = next(n for n in ('fast', 'slow') if poll(n))
    end(who, held[who][0])
    r.ok('it starts with one frame per free slot', [(j['lo'], j['units']) for j in all_()] == [(61, 1), (181, 1)])
    r.ok('a machine without Blender gets none', not poll('plain', blender=False))
    poll('fast'), poll('slow')
    end('fast', held['fast'][0], secs=10)
    js = all_()
    r.ok('then pieces of about 90 seconds', len(js) > 20 and {j['units'] for j in js[1:]} <= {1, 8, 9, 10} and sorted(n for j in js for n in range(j['lo'], j['lo'] + j['units'])) == list(range(1, 241)), [(j['lo'], j['units']) for j in js])
    end('slow', held['slow'][0], secs=11)
    poll('fast'), poll('slow')
    lost, kept = held['slow'][0]['id'], [j['id'] for j in all_() if j['state'] == 'done']
    d.give_back('slow', 'stopped responding')
    r.ok('a machine that drops out only loses its own piece', d.job(lost)['state'] == 'wait' and all(d.job(k)['state'] == 'done' for k in kept) and d.job(held['fast'][0]['id'])['state'] == 'run')
    held['slow'] = []
    end('fast', held['fast'][0], lose=1)
    j = [x for x in all_() if x['fixes']][0]
    r.ok('missing frames count as a failure, tried elsewhere next', j['machine'] == 'slow' and json.loads(d.job(j['id'])['avoid']) == ['fast'] and 'frames came back' in d.scenes.get(i)['info']['last'], (j, d.scenes.get(i)['info']))
    d.run('update machines set seen=0 where id=?', 'slow')
    d.give_back('slow', 'stopped responding')
    held['slow'] = []
    d.scenes.tick()
    r.ok('but on the same machine if no other is left', json.loads(d.job(j['id'])['avoid']) == [], {k: d.job(j['id'])[k] for k in ('state', 'machine', 'avoid')})
    d.db.close()
    d = Gridopia(r.dir / 'other')   # a restart in the middle
    d.alerts.send = lambda subs, title, text, page='', tag='': sent.append(title)
    for _ in range(80):
        for n in ('fast', 'slow'):
            poll(n)
            if held[n]:
                end(n, held[n][0], secs=10 if n == 'fast' else 11)
        d.scenes.tick()
    s = d.scenes.show(d.scenes.get(i))
    r.ok('a restart does not lose the render', s['state'] == 'done' and s['done'] == 240)
    split = collections.Counter(p['machine'] for p in s['pieces'])
    r.ok('both machines get a fair share', min(split['fast'], split['slow']) >= 8, split)
    r.ok('different Blender versions are pointed out', any('different Blender versions' in n for n in s['notes']))
    r.ok('the copies made for the video are gone', len(list((d.data / 'inputs').iterdir())) == 2)
    r.ok('no alert for a quick one', sent == [])
    c = d.scenes.start({'project': 'movie', 'file': 'b.blend', 'sha': d.keep(b'BLENDER2'), 'skip': ['slow']}, server.need, server.NAME.fullmatch, server.SHA.fullmatch)['id']
    poll('fast', os_='Windows', takes=('CPU',))
    end('fast', held['fast'][0], info={'end': 3})
    cmd = poll('fast', os_='Windows', takes=('CPU',))[0]['cmd']
    r.ok('Windows and processor-only machines get the right command', '-o "%GRIDOPIA_OUT%\\frame_####"' in cmd and cmd.endswith('-- piece cpu'), cmd)
    r.ok('a machine you left out stays out', not poll('slow'))
    for _ in range(3):
        for k in range(3):
            j = (held['fast'] or poll('fast', takes=('CPU',)) or [None])[0]
            if j:
                held['fast'] = []
                d.finish({'name': 'fast', 'job': j['id'], 'try': j['try'], 'state': 'failed', 'why': 'the command stopped with code 9', 'tail': 'Error: Out of memory\nBlender quit\n'})
    x = d.scenes.get(c)
    r.ok('it gives up after three tries each, and says why', x['state'] == 'stuck' and x['why'] == 'None of the frames could be rendered. Frame 2 failed on fast: Error: Out of memory (the command stopped with code 9)' and sent == ['movie, b needs a look'], (x['state'], x['why'], sent))


def resting(r):
    """Leaving a computer alone while somebody uses it. This reporter reads how long nobody touched it from a file."""
    mine, away, code = r.dir / 'reporter.py', r.dir / 'away', (HERE / 'agent.py').read_text()
    mine.write_text(code.replace('def away_time():', f"def away_time():\n    return float(open({str(away)!r}).read())\n\n\ndef real_away_time():"))
    away.write_text('1000')
    start = lambda: r.spawn('desk', mine, '--server', r.url, '--name', 'desk', '--home', r.dir / 'desk', '--takes', 'cpu')
    p = start()
    r.ready('desk')
    r.ok('a computer nobody uses takes work', r.do('care', 'desk') == 200 and r.machines()['desk']['care'] and not r.machines()['desk']['use'])
    count = r.dir / 'count'
    size = lambda: count.stat().st_size if count.exists() else 0
    loop = lambda n: f'{sys.executable} -c "import time\nfor i in range({n}): open({str(count)!r}, chr(97)).write(chr(120)); time.sleep(.1)"'
    i = r.add(loop(70))
    r.until(lambda: size() > 5)
    away.write_text('0')
    r.ok('its job pauses when somebody comes back', r.until(lambda: any(j['held'] for j in r.req('GET', '/api/state')[1]['jobs']), 10))
    a = size()
    time.sleep(1.2)
    r.ok('a paused job stands still', size() == a and r.job(i)['state'] == 'run', (a, size()))
    k = r.add('echo hi')
    r.ok('and nothing new starts', r.until(lambda: 'desk is being used' in r.job(k)['why'], 8) and r.job(k)['state'] == 'wait', r.job(k)['why'])
    r.ok('the frozen program is written down', len(json.loads((r.dir / 'desk/paused.json').read_text())) >= 1)
    away.write_text('1000')
    r.ok('it goes on when they leave, and finishes', r.is_(i, 'done', 20) and size() == 70, size())
    r.ok('then the waiting one runs', r.is_(k, 'done', 15) and not (r.dir / 'desk/paused.json').exists())
    r.ok('a paused job teaches nothing about speed', not [s for s in r.req('GET', '/api/state')[1]['speeds'] if 'time.sleep' in s['kind']])

    i = r.add(loop(600))
    r.is_(i, 'run')
    r.until(lambda: size() > 75)
    away.write_text('0')
    r.until(lambda: (r.dir / 'desk/paused.json').exists(), 10)
    pids = json.loads((r.dir / 'desk/paused.json').read_text())
    state = lambda: [subprocess.run(['ps', '-o', 'stat=', '-p', str(x)], capture_output=True, text=True).stdout.strip()[:1] for x in pids]
    p.kill()   # cut off while its job is frozen
    p.wait()
    time.sleep(.5)
    was = state()
    away.write_text('1000')
    p = start()
    r.ok('a program left frozen by a crash is woken', 'T' in was and r.until(lambda: 'T' not in state(), 10), (was, state()))
    for x in pids:   # it belongs to nobody now
        try:
            os.kill(x, 9)
        except ProcessLookupError:
            pass
    r.do('cancel', i)
    i = r.add(loop(600))
    r.is_(i, 'run')
    n = size()
    r.until(lambda: size() > n + 3)
    away.write_text('0')
    r.until(lambda: any(j['held'] for j in r.req('GET', '/api/state')[1]['jobs']), 10)
    pids = json.loads((r.dir / 'desk/paused.json').read_text())
    r.do('cancel', i)
    r.ok('a paused job can be cancelled', r.until(lambda: not ''.join(state()).strip('Z'), 12), state())
    r.ok('you can go back to using it at any time', r.do('free', 'desk') == 200 and r.is_(r.add('echo hi'), 'done', 15))

    d = Gridopia(r.dir / 'other')
    gone = {'a': 1000, 'b': 1000, 'c': None}

    def poll(m, jobs=(), **k):
        return d.poll({'name': m, 'uid': m, 'takes': ['CPU'], 'slots': 1, 'disk': [0, 1 << 40], 'facts': {'away': gone[m], 'version': 'a' * 64}, 'jobs': [{'id': j, 'try': 1, 'held': h} for j, h in jobs], **k})
    for m in gone:
        poll(m)
    r.ok("a computer that can't tell is not asked to", r.raises(server.Bad, lambda: d.act({'do': 'care', 'id': 'c'}), "can't tell"))
    d.act({'do': 'off', 'id': 'c'})
    d.act({'do': 'care', 'id': 'a'})
    i = d.add({'project': 'p', 'cmd': 'one', 'need': 'any', 'pin': None})['id']
    at = d.job(i)['machine']
    other = 'b' if at == 'a' else 'a'
    d.act({'do': 'care', 'id': at})
    gone[at] = 3
    r.ok('the reporter is told when to pause', poll(at, [(i, True)])['care'] == server.IDLE and d.job(i)['held'] > 0)
    r.ok('a short pause changes nothing', d.job(i)['machine'] == at)
    d.run('update jobs set held=? where id=?', time.time() - server.HOLD - 1, i)
    d.dispatch()
    r.ok('after a long one, a free machine takes over', d.job(i)['machine'] == other and d.job(i)['state'] == 'run' and not d.job(i)['held'], d.job(i))
    r.ok('and the paused copy is dropped', poll(at, [(i, True)])['stop'] == [i])
    d.run('insert into jobs(project,cmd,need,slots,pin,files,state,created,lock,known,avoid) values(?,?,?,0,?,?,?,?,?,1,?)', 'p', 'wait for others', 'any', at, '[]', 'wait', time.time(), '', '[]')
    start = poll(at)['start']
    r.ok('a job that only waits for others still runs there', len(start) == 1 and start[0]['light'], start)


def joining(r):
    """Updating reporters from the dashboard, and letting new machines in with a one-time code."""
    mine, new = r.dir / 'old.py', (HERE / 'agent.py').read_text()
    mine.write_text(new + '\n# an older version\n')
    r.spawn('shed', mine, '--server', r.url, '--name', 'shed', '--home', r.dir / 'shed', '--takes', 'cpu')
    r.agent('fresh')
    r.ready('shed', 'fresh')
    r.ok('an older reporter is noticed', r.machines()['shed']['old'] == 1 and r.machines()['fresh']['old'] == 0)
    i = r.add('sleep 4; echo x > out/x', pin='shed')
    r.is_(i, 'run')
    r.ok('it can be updated', r.do('update-all', '') == 200 and r.machines()['shed']['want'] and not r.machines()['fresh']['want'])
    time.sleep(1)
    k = r.add('echo y > out/y', pin='shed')
    r.ok('its job finishes first', r.job(k)['state'] == 'wait' and 'updating' in r.job(k)['why'] and r.is_(i, 'done', 15) and r.job(i)['tries'] == 1)
    r.ok('then it swaps itself', r.until(lambda: r.machines()['shed']['old'] == 0 and not r.machines()['shed']['want'], 25) and mine.read_text() == new and 'an older version' in mine.with_name('old.py.old').read_text(), (r.dir / 'shed.log').read_text()[-600:])
    r.ok('and takes work again', r.is_(k, 'done', 15) and r.job(k)['tries'] == 1)
    r.ok('there is nothing left to update', r.do('update', 'shed') == 400)

    import agent, io
    real, file, was = agent.call, agent.__file__, mine.read_text()
    for name, text, why in (('one that does not start', 'x = (', 'does not start'), ('one that is damaged', None, 'damaged')):
        want = hashlib.sha256((text or 'something else').encode()).hexdigest()
        agent.call, agent.__file__ = lambda *a, **k: io.BytesIO((text or 'cut off').encode()), str(mine)
        try:
            r.ok(f'a new version is refused: {name}', r.raises(OSError, lambda: agent.update({}, want), why) and mine.read_text() == was and not mine.with_name('old.py.new').exists())
        finally:
            agent.call, agent.__file__ = real, file
    d = Gridopia(r.dir / 'other')
    d.poll({'name': 'm', 'uid': 'm', 'takes': ['CPU'], 'slots': 1, 'disk': [0, 1 << 40], 'facts': {'version': 'a' * 64}})
    d.act({'do': 'update', 'id': 'm'})
    d.poll({'name': 'm', 'uid': 'm', 'takes': ['CPU'], 'slots': 1, 'disk': [0, 1 << 40], 'facts': {'version': 'a' * 64}, 'trouble': 'Could not update: no'})
    m = d.state()['ms'][0]
    r.ok('trouble is shown, and it goes on with the old one', m['trouble'] and not m['want'] and m['old'] == 1)
    d.poll({'name': 'n', 'uid': 'n', 'takes': ['CPU'], 'slots': 1, 'disk': [0, 1 << 40]})
    r.ok('one from before this feature is told apart', {m['id']: m['old'] for m in d.state()['ms']}['n'] == 2 and r.raises(server.Bad, lambda: d.act({'do': 'update', 'id': 'n'}), 'Nothing'))

    code = lambda tok=None: r.req('POST', '/api/code', {}, tok)
    join = lambda c, name='tent', uid='u1': r.req('POST', '/api/join', {'code': c, 'name': name, 'uid': uid}, 'nobody')
    r.ok('only you can make a code', code('wrong')[0] == 401 and code(r.key)[0] == 401)
    c = code()[1]['code']
    r.ok('a name in use is refused, and the code stays good', join(c, 'fresh')[0] == 409)
    r.ok('a code lets a machine in', join(c.upper()) == (200, {'key': r.key}))
    r.ok('but only once', join(c)[0] == 401)
    d.codes['old'] = time.time() - 1
    r.ok('and not for long', r.raises(server.Bad, lambda: d.join({'code': 'old', 'name': 'x', 'uid': 'x'}), 'does not work'))
    c = d.code()
    for x in range(20):
        r.raises(server.Bad, lambda: d.join({'code': f'guess{x}', 'name': 'x', 'uid': 'x'}))
    r.ok('guessing ends every open code', r.raises(server.Bad, lambda: d.join({'code': c, 'name': 'x', 'uid': 'x'}), 'does not work'))


def saving(r):
    """Sending finished files to a folder on one of the machines."""
    mine = r.dir / 'my files'
    state = lambda: r.req('GET', '/api/state')[1]
    saves = lambda: {x['what']: x for x in state()['saves']}
    ended = lambda w: r.until(lambda: saves().get(w, {}).get('state') in ('done', 'failed'), 15) and saves()[w]
    to = lambda folder, at='home': r.req('POST', '/api/do', {'do': 'folder', 'id': at, 'folder': str(folder)})[0]
    r.agent('home')
    r.agent('away')
    r.ready('home', 'away')
    r.ok('files stay on the server unless you ask', r.is_(r.add('echo 1 > out/a.txt'), 'done') and not saves() and state()['folder'] is None)
    r.ok('a folder has to be whole', to('files') == 400 and to('') == 400 and to('~/x', 'nobody') == 404)
    r.ok('a folder is tried at once', to(mine) == 200 and r.until(lambda: state()['folder']['state'] == 'done', 10) and mine.is_dir() and not list(mine.iterdir()), state()['folder'])
    i = r.add('echo 1 > out/a.txt', pin='away')
    r.is_(i, 'done')
    x = ended(f'j{i}')
    r.ok('one file is saved under its project', x['state'] == 'done' and (mine / 't/a.txt').read_text() == '1\n' and x['place'].endswith('t/a.txt') and x['machine'] == 'home', x)
    k = r.add('echo 2 > out/a.txt')
    r.is_(k, 'done')
    ended(f'j{k}')
    r.ok('nothing there is ever replaced', (mine / 't/a.txt').read_text() == '1\n' and (mine / 't/a (2).txt').read_text() == '2\n')
    r.do('send', f'j{i}')
    time.sleep(.5)
    ended(f'j{i}')
    r.ok('sending the same file again makes no copy', len(list((mine / 't').iterdir())) == 2)
    k = r.add('mkdir out/sub; echo x > out/x; echo y > out/sub/y')
    r.is_(k, 'done')
    ended(f'j{k}')
    r.ok('several files get a folder', (mine / f't/job {k}/sub/y').read_text() == 'y\n' and len(list((mine / 't').iterdir())) == 3)
    k = r.add('true')
    r.is_(k, 'done')
    r.ok('a job without files sends nothing', f'j{k}' not in saves())

    shut = r.dir / 'shut'
    shut.mkdir(mode=0o500)
    to(shut / 'in')
    r.ok('a folder that does not work is noticed', r.until(lambda: state()['folder']['state'] == 'failed', 10) and 'does not let' in state()['folder']['why'], state()['folder'])
    k = r.add('echo 3 > out/b.txt')
    r.is_(k, 'done')
    x = ended(f'j{k}')
    r.ok('and the file too, without losing it', x['state'] == 'failed' and r.job(k)['state'] == 'done')
    to(mine)
    r.do('send', f'j{k}')
    r.ok('it can be tried again', r.until(lambda: saves()[f'j{k}']['state'] == 'done', 10) and (mine / 't/b.txt').exists())

    r.do('off', 'home')
    r.procs[1].terminate()
    r.procs[1].wait()
    k = r.add('echo 4 > out/c.txt')
    r.is_(k, 'done')
    time.sleep(1)
    r.ok('it waits for a computer that is away', saves()[f'j{k}']['state'] == 'wait' and {p['id']: p['due'] for p in state()['ps']}['t'] == 1)
    (mine / 't' / f'.gridopia-j{k}-dead').mkdir()
    r.agent('home')
    r.ok('and saves it when that is back', r.until(lambda: saves()[f'j{k}']['state'] == 'done', 15) and (mine / 't/c.txt').exists() and not list((mine / 't').glob('.gridopia*')))
    r.ok('turning it off keeps files on the server', to('', '') == 200 and r.is_(r.add('echo 5 > out/d.txt'), 'done') and state()['folder'] is None and not (mine / 't/d.txt').exists())

    page = Path(server.__file__).with_name('dashboard.html').read_text()
    first = page.split('let S={', 1)[1].split('},loaded', 1)[0]
    r.ok('the page can draw before its first update', not [k for k, v in state().items() if isinstance(v, (list, dict)) and not re.search(rf'\b{k}:', first)], [k for k in state() if not re.search(rf'\b{k}:', first)])
    d = Gridopia(r.dir / 'other')
    poll = lambda m, **k: d.poll({'name': m, 'uid': m, 'takes': ['CPU'], 'slots': 1, 'disk': [0, 1 << 40], **k})
    poll('a')
    poll('b')
    d.set_folder('a', '~/x')
    d.queue_save('j99', 'p', 'f', [{'job': 1, 'path': 'f', 'size': 1, 'sha': 'x'}], 'a', '~/x')
    r.ok('an older reporter is not sent any', poll('a')['save'] == [] and len(poll('a', saving=[])['save']) == 1 and poll('b', saving=[])['save'] == [] and poll('a', saving=['folder'])['save'] == [])
    at = d.one("select at from saves where what='j99'")['at']
    d.set_folder('b', '~/y')
    r.ok('a new folder takes over what is still on its way', d.about_save('j99')['machine'] == 'b' and r.raises(server.Bad, lambda: d.saved({'name': 'a', 'what': 'j99', 'at': at, 'ok': True}), 'moved on'))
    for how in ({'door': 1},):
        n = d.add({'project': 'p', 'cmd': 'x', 'need': 'any', 'pin': 'a', **how})['id']
        d.run("update jobs set state='run',machine='a',tries=1,started=1,door=? where id=?", how.get('door', 0), n)
        d.run("insert into outputs values(?,'f',1,'x')", n)
        d.finish({'name': 'a', 'job': n, 'try': 1, 'state': 'done'})
        r.ok(f'a job collected by its sender is left alone: {next(iter(how))}', not d.about_save(f'j{n}'))
        d.run("update jobs set state='cancelled' where state in('wait','run')")
    q = d.run("insert into renders(project,label,name,sha,lo,hi,video,state,info,created) values('p','','my shot.blend','x',1,2,1,'draw','{}',?)", time.time()).lastrowid
    for part, path in (('piece', 'frame_0001.png'), ('piece', 'frame_0002.png'), ('join', 'my-shot.mp4')):
        n = d.run("insert into jobs(project,cmd,need,slots,files,state,created,scene,part,lo,units) values('p','x','any',1,'[]','done',1,?,?,1,1)", q, part).lastrowid
        d.run('insert into outputs values(?,?,1,?)', n, path, path)
    get = lambda: (lambda s: (s['top'], len(json.loads(s['files']))))(d.one('select * from saves where what=?', f'r{q}'))
    d.scenes.stop(d.scenes.get(q), 'done', '')
    d.offer(f'r{q}')
    one = get()
    d.run("delete from outputs where path like '%.mp4'")
    d.offer(f'r{q}')
    r.ok('a render sends its video, or its frames if it has none', one[1] == 1 and one[0].endswith('.mp4') and get()[1] == 2 and get()[0].endswith(' frames'), (one, get()))
    d.act({'do': 'remove', 'id': 'p'})
    r.ok('removing a project ends its deliveries', not d.about_save(f'r{q}'))


def keeping(r):
    """Backups, putting one back, and deleting old results."""
    data, state = r.dir / 'data', lambda: r.req('GET', '/api/state')[1]
    backups = lambda: sorted((data / 'backups').iterdir())
    r.ok('a new server backs up by itself', r.until(lambda: len(backups()) == 1, 12) and state()['upkeep']['n'] == 1)
    r.ok('a second server cannot use the same folder', 'already using' in subprocess.run([sys.executable, 'server.py', '--port', '1', '--data', str(data)], cwd=HERE, capture_output=True, text=True, timeout=20).stderr)
    r.agent('m')
    r.ready('m')
    one = r.add('echo one > out/a.txt')
    r.is_(one, 'done')
    r.do('pause', 't')
    late = r.add('echo late > out/b.txt')
    r.do('pause', 't')
    r.is_(late, 'done')
    r.do('pause', 't')
    wait = r.add('echo wait > out/c.txt')
    r.do('pause', 't')   # goes on, but the backup is taken with a job that will not have finished
    long = r.add('sleep 3; echo long > out/d.txt')
    r.until(lambda: r.job(long)['state'] == 'run', 10)
    r.ok('it can be asked for', r.req('POST', '/api/backup', {})[0] == 200 and len(backups()) == 1)
    raw = urllib.request.urlopen(urllib.request.Request(r.url + '/api/backup', headers={'Authorization': 'Bearer ' + r.pw})).read()
    z = zipfile.ZipFile(io.BytesIO(raw))
    r.ok('it holds the queue and no passwords', z.namelist() == ['gridopia.db'] and r.pw.encode() not in z.read('gridopia.db') and r.key.encode() not in z.read('gridopia.db') and oct(backups()[0].stat().st_mode)[-3:] == '600')
    r.ok('and only its owner can fetch it', r.req('GET', '/api/backup', tok=r.key)[0] in (401, 403))
    r.is_(long, 'done')
    after = r.add('echo after > out/e.txt')
    r.is_(after, 'done')
    put = lambda f: subprocess.run([sys.executable, 'server.py', '--data', str(data), '--restore', str(f)], cwd=HERE, capture_output=True, text=True, timeout=20)
    r.ok('restoring needs the server stopped', put(backups()[0].name).stderr.strip() == 'Stop the server first')
    r.server.terminate()
    r.server.wait()
    was = (data / 'gridopia.db').read_bytes()
    (r.dir / 'bad.zip').write_bytes(raw[:len(raw) // 2])
    with zipfile.ZipFile(r.dir / 'odd.zip', 'w') as o:
        o.writestr('gridopia.db', b'SQLite format 3\0' + b'x' * 9000)
    r.ok('a damaged backup changes nothing', put(r.dir / 'bad.zip').returncode and put(r.dir / 'odd.zip').returncode and put('nothing.zip').returncode and (data / 'gridopia.db').read_bytes() == was and not list(data.glob('replaced*')) and not list(data.glob('restore-*')))
    shutil.rmtree(data / 'store' / str(one))
    out = put(backups()[0].name)
    r.ok('a backup can be put back', out.returncode == 0 and 'Paused' in out.stdout and '1 result file' in out.stdout and len(list(data.glob('replaced*/gridopia.db'))) == 1 and not list(data.glob('restore-*')), out.stdout + out.stderr)
    r.serve()
    r.ready('m')
    time.sleep(2)
    r.ok('work from then waits for you', r.job(long)['state'] == 'wait' and [q['paused'] for q in state()['qs']] == [True] and r.job(late)['state'] == 'done')
    r.ok('and results that are gone are not listed', r.job(one)['outputs'] == [] and r.job(late)['outputs'])
    r.ok('new jobs never take an old number', r.add('true') > after)
    r.do('pause', 't')
    r.ok('and it carries on', r.is_(long, 'done'))

    d = Gridopia(r.dir / 'other')
    u, old, new = d.upkeep, time.time() - 40 * 86400, time.time() - 5 * 86400
    folder = lambda i: d.data / 'store' / str(i)

    def job(state='done', reviewed=1, at=old, files=(), **k):
        i = d.run('insert into jobs(project,cmd,need,slots,files,state,created,finished,reviewed) values(?,?,?,1,?,?,?,?,?)', 'p', 'x', 'any', json.dumps([{'name': 'f', 'sha': x} for x in files]), state, at or old, at, reviewed).lastrowid
        for c, v in {'started': old, **k}.items():
            d.run(f'update jobs set {c}=? where id=?', v, i)
        folder(i).mkdir()
        (folder(i) / 'f').write_text('x' * 10)
        d.run("insert into outputs values(?,'f',10,'x')", i)
        return i

    def drawn(state='done', reviewed=1, at=old, piece='done'):
        q = d.run("insert into renders(project,label,name,sha,lo,hi,video,state,created,finished,reviewed) values('p','','s.blend','x',1,1,1,?,?,?,?)", state, at or old, at, reviewed).lastrowid
        return q, job(piece, 0, at, scene=q, part='piece')
    mine, shared = d.keep(b'only the old job uses this'), d.keep(b'a newer job uses this too')
    d.run('insert into uploads values(?,?)', 'p', mine)
    go = [job(files=[mine, shared]), job('failed'), job('cancelled', 0)]
    stay = [job(files=[shared], at=new), job(reviewed=0), job('failed', 0), job('wait', at=None), job('run', at=None), job('ask', at=None), job(at=None)]
    (gone, piece), kept = drawn(), [drawn(at=new), drawn(reviewed=0), drawn('stuck'), drawn('ask'), drawn(piece='run'), drawn('draw', at=None)]
    d.run("insert into projects(id,pos) values('p',1)")
    here = lambda: {j['id'] for j in d.all('select id from jobs')}
    everything = here()
    u.tick()
    r.ok('nothing is deleted unless you ask', here() == everything and u.state()['keep'] == 0 and u.state()['n'] == 1)
    r.ok('it says first what would go', u.preview(30) == {'jobs': 3, 'renders': 1, 'size': 40} and u.preview(90) == {'jobs': 0, 'renders': 0, 'size': 0} and u.preview(3) is None and here() == everything, u.preview(30))
    r.raises(server.Bad, lambda: d.act({'do': 'keep', 'id': 3}))
    d.set_folder('', '')
    d.poll({'name': 'a', 'uid': 'a', 'takes': ['CPU'], 'slots': 1, 'disk': [0, 1 << 40], 'saving': []})
    d.set_folder('a', '~/x')
    hold = [job(), job()]
    for i, s in zip(hold, ('wait', 'failed')):
        d.queue_save(f'j{i}', 'p', 'f', [], 'a', '~/x')
        d.run('update saves set state=? where what=?', s, f'j{i}')
    d.act({'do': 'keep', 'id': 30})
    want = set(stay) | set(hold) | {p for _, p in kept}
    r.ok('only old results you are done with go', here() == want, (here() - want, want - here()))
    r.ok('with their files, and no others', {int(p.name) for p in (d.data / 'store').iterdir()} == want and not (d.data / 'inputs' / mine).exists() and (d.data / 'inputs' / shared).exists())
    r.ok('and whole renders at a time', {q['id'] for q in d.all('select id from renders')} == {q for q, _ in kept} and not d.one("select 1 from uploads where sha=?", mine))
    i = job()
    u.cleaned, u.trouble = 0, 'x'
    u.last = u.tried = time.time()
    u.tick()
    r.ok('nothing is deleted while backups are failing', i in here())
    u.cleaned, u.trouble = 0, ''
    u.tick()
    r.ok('it goes on by itself', i not in here())

    for n in range(20):
        (u.dir / f'gridopia-2020-01-{n + 1:02}.zip').write_text('x')
    (u.dir / 'my own copy.zip').write_text('x')
    u.last = 0
    u.tried = 0
    u.tick()
    left = sorted(p.name for p in u.dir.iterdir())
    r.ok('two weeks are kept, and files of your own', len(left) == 15 and 'my own copy.zip' in left and left[0].endswith('01-08.zip'), left)
    s = d.one("select * from saves where what='backup'")
    at = lambda: d.one("select at from saves where what='backup'")['at']
    r.ok('a copy goes to your folder', s and s['machine'] == 'a' and json.loads(s['files'])[0]['sha'] == d.print_of(u.have[0]))
    d.run("update saves set state='done' where what='backup'")
    was = at()
    u.backup()
    r.ok('once a week', at() == was)
    d.run("update saves set at=at-7*86400 where what='backup'")
    u.backup()
    r.ok('and the next week again', at() > was)
    good, said = u.have[0].read_bytes(), []
    d.alert = lambda *a: said.append(a)
    real, server.upkeep.sound = server.upkeep.sound, lambda p: False
    try:
        a, b = u.backup(), u.backup()
    finally:
        server.upkeep.sound = real
    r.ok('a damaged queue never replaces a good backup', not a and not b and u.have[0].read_bytes() == good and 'damaged' in u.trouble and len(said) == 1 and not list((d.data / 'tmp').iterdir()), (u.trouble, said))


def busy(r):
    """How long each project and machine worked."""
    r.agent('m', '--takes', 'cpu', '--slots', '2')
    r.ready('m')
    got = lambda days=1: r.req('GET', f'/api/hours?days={days}')[1]
    a, b = r.add('sleep 3', project='one'), r.add('sleep 3', project='two')
    r.is_(a, 'done')
    r.is_(b, 'done')
    h = got()
    one = {p['id']: p for p in h['projects']}
    r.ok('time is measured for real jobs', 2.5 < one['one']['secs'] < 6 and 2.5 < one['two']['secs'] < 6 and one['one']['jobs'] == 1, h)
    r.ok('two jobs at once keep a machine busy once', 2.5 < h['machines'][0]['secs'] < one['one']['secs'] + one['two']['secs'] - 1, h)
    was = h['machines'][0]['secs']
    r.do('remove', 'two')
    h = got()
    r.ok('removing a project keeps the time, not the name', {p['id'] for p in h['projects']} == {'one', ''} and h['machines'][0]['secs'] == was, h)
    r.ok('only its owner can see it', r.req('GET', '/api/hours', tok=r.key)[0] in (401, 403) and r.req('GET', '/api/hours?days=-1')[0] == 400)

    d = Gridopia(r.dir / 'other')
    report = lambda n, *js, **k: d.poll({'name': n, 'uid': n, 'takes': ['CPU'], 'slots': 4, 'disk': [0, 1 << 40], 'jobs': list(js), **k})
    rows = lambda i: d.all('select * from worked where job=? order by id', i)
    add = lambda **k: d.add({'project': 'p', 'cmd': 'x', 'need': 'any', **k})['id']
    says = lambda i, **k: {'id': i, 'try': d.job(i)['tries'], 'p': None, **k}
    report('a')
    i = add(label='part1')
    r.ok('starting opens a stretch', len(rows(i)) == 1 and rows(i)[0]['machine'] == 'a' and rows(i)[0]['ended'] is None and abs(rows(i)[0]['began'] - time.time()) < 2)
    report('a', says(i, held=1))
    r.ok('a pause closes it', rows(i)[0]['ended'] is not None)
    report('a', says(i))
    r.ok('and going on opens another', len(rows(i)) == 2 and rows(i)[1]['ended'] is None)
    d.finish({'name': 'a', 'job': i, 'try': 1, 'state': 'pub', 'size': 0})
    r.ok('sending files does not count', rows(i)[1]['ended'] is not None and d.job(i)['state'] == 'pub')
    i = add()
    d.run('update worked set began=began-1000,seen=seen-400 where job=?', i)
    d.give_back('a', 'stopped responding')
    x = rows(i)[0]
    r.ok('a lost machine counts up to its last report', x['ended'] == x['seen'] and len(rows(i)) <= 2, rows(i))
    d.run("delete from jobs")
    r.ok('deleting a job closes and keeps its time', rows(i) and not d.all('select 1 from worked where ended is null'))
    quiet = d.run("insert into jobs(project,cmd,need,slots,files,state,created) values('p','x','any',0,'[]','wait',1)").lastrowid
    d.dispatch()
    r.ok('jobs that only wait for others do not count', d.job(quiet)['state'] == 'run' and not rows(quiet))
    d.poll({'name': 'b', 'uid': 'a', 'takes': ['CPU'], 'slots': 4, 'disk': [0, 1 << 40], 'jobs': []})
    r.ok('a new name keeps the time', {w['machine'] for w in d.all('select machine from worked')} == {'b'})

    now = time.time()
    d.run('delete from worked')
    for p, l, m, start, end in (('p', 'x', 'a', 100, 90), ('p', 'x', 'a', 95, 80), ('p', 'y', 'b', 100, 90), ('q', '', 'a', 85, 70), ('q', '', 'a', 90000, 86390), ('q', '', 'b', 5, None)):
        d.run('insert into worked(job,project,label,machine,began,seen,ended) values(1,?,?,?,?,?,?)', p, l, m, now - start, now - (end or 0), end and now - end)
    h = d.hours.tally(1)
    near = lambda x, y: abs(x - y) < 1.5
    ms, ps = {m['id']: m['secs'] for m in h['machines']}, {p['id']: p for p in h['projects']}
    r.ok('overlaps count once on each machine', near(ms['a'], 40) and near(ms['b'], 15), ms)
    r.ok('a project adds up its machines', near(ps['p']['secs'], 30) and near(ps['p']['on']['b'], 10) and near(ps['q']['secs'], 30), ps)
    r.ok('and its parts', [(x['id'], round(x['secs'])) for x in ps['p']['parts']] == [('x', 20), ('y', 10)] and ps['q']['parts'] == [], ps)
    r.ok('all time goes back to the first job', near(d.hours.tally(0)['now'] - d.hours.tally(0)['since'], 90000) and near(next(m['secs'] for m in d.hours.tally(0)['machines'] if m['id'] == 'a'), 3640))

    # A server from before this page: earlier jobs count, once.
    d.run('drop table worked')
    for state, m, start, end, slots in (('done', 'a', 100, 160, 1), ('failed', 'a', 200, 230, 1), ('done', 'a', 100, 900, 0), ('cancelled', None, 100, 900, 1), ('wait', None, None, None, 1)):
        d.run("insert into jobs(project,cmd,need,slots,files,state,created,machine,started,finished) values('old','x','any',?,'[]',?,1,?,?,?)", slots, state, m, start, end)
    d.db.close()
    for _ in range(2):
        d = Gridopia(r.dir / 'other')
        h = d.hours.tally(0)
        r.ok('earlier jobs are counted once, and it says so', [(p['id'], p['secs']) for p in h['projects']] == [('old', 90)] and h['guess'] > now, h)
        d.db.close()


def group(n, f):
    with tempfile.TemporaryDirectory() as tmp:
        r = Rig(8430 + n, tmp)
        try:
            f(r)
        except Exception as e:
            r.ok(f'{f.__name__} stopped early: {e!r}', False)
        finally:
            r.close()
        return r


if __name__ == '__main__':
    with ThreadPoolExecutor() as pool:   # separate servers, so the groups can run side by side
        want = [(n, f) for n, f in enumerate((jobs, restarts, lost, uploads, labels, removal, placing, safety, lock, phone, team, door, paid, local, watching, renders, pieces, resting, joining, saving, keeping, busy)) if f.__name__ in sys.argv[1:] or not sys.argv[1:]]
        done = list(pool.map(group, *zip(*want)))
    print('\n'.join(l for r in done for l in r.out))
    bad = sum(r.bad for r in done)
    print(f'\n{bad} failed' if bad else f'\nAll {sum(len(r.out) for r in done)} checks passed')
    sys.exit(bool(bad))
