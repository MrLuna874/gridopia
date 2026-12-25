#!/usr/bin/env python3
"""Send work from one project to Gridopia, the owner's job system, which runs it on their other computers.

  python3 gridopia.py machines                         the computers, what they have, and how busy they are
  python3 gridopia.py send "python3 cut.py in.wav" --file cut.py --file in.wav --name chapter1
  python3 gridopia.py wait 12 13                       until they finish, or 100 seconds; run it again if they need longer
  python3 gridopia.py job 12                           how it is going and what it printed
  python3 gridopia.py get 12 --to results              bring back what it made; never replaces a file
  python3 gridopia.py jobs                             the jobs you sent, newest first
  python3 gridopia.py cancel 12

How a job runs:
- The command runs in its own empty folder, next to the files you attach. Only what it writes to out/ comes back.
- It is locked in: no internet, and no files other than its own. Print PROGRESS 0.4 or 40% to show progress.
- It uses sh on Mac and Linux, and cmd on Windows. Leave the choice of computer to Gridopia unless it matters.
- Render Blender scenes in this form, which is trusted: blender -b scene.blend -o out/frame_#### -F PNG -s 1 -e 24 -a

If a job "needs the owner's yes", tell them it is waiting under Approvals in Gridopia, and carry on with something else.
Don't rewrite a command to get around that. You can see and cancel only the jobs sent from this project.

First time, by the owner:  python3 gridopia.py setup PROJECT --server ADDRESS
"""
import argparse, getpass, hashlib, json, os, sys, time, urllib.error, urllib.parse, urllib.request
from pathlib import Path

HOME = Path.home() / '.gridopia'
KEYS = HOME / 'projects'
WORDS = {'wait': 'waiting', 'run': 'running', 'pub': 'sending its files back', 'ask': "needs the owner's yes", 'done': 'done', 'failed': 'failed', 'cancelled': 'cancelled'}
web = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class Door:
    def __init__(self, server, key):
        self.server, self.key = server.rstrip('/'), key

    def open(self, path, data=None, method=None, **head):
        try:
            return web.open(urllib.request.Request(self.server + path, data, {'Authorization': 'Bearer ' + self.key, 'Content-Type': 'application/json', **head}, method=method), timeout=60)
        except urllib.error.HTTPError as e:
            try:
                why = json.loads(e.read())['error']
            except (ValueError, KeyError, TypeError):
                why = str(e)
            sys.exit(f'Gridopia said no: {why}')
        except OSError as e:
            sys.exit(f'Could not reach Gridopia at {self.server}: {getattr(e, "reason", e)}')

    def call(self, path, body=None):
        with self.open(path, None if body is None else json.dumps(body).encode()) as r:
            return json.load(r)

    def upload(self, path):
        with open(path, 'rb') as f, self.open('/api/project/input', f, 'PUT', **{'Content-Type': 'application/octet-stream', 'Content-Length': str(path.stat().st_size)}) as r:
            return json.load(r)['sha']


def setup(project, server):
    key = os.environ.get('GRIDOPIA_PROJECT_KEY') or getpass.getpass('Project key (nothing shows as you paste): ').strip()
    name = Door(server, key).call('/api/project')['project']
    if name != project:
        sys.exit(f'That key is for {name}, not {project}')
    KEYS.mkdir(parents=True, exist_ok=True)
    f = KEYS / f'{project}.json'
    f.unlink(missing_ok=True)
    with os.fdopen(os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as o:
        json.dump({'server': server.rstrip('/'), 'key': key}, o)
    me = HOME / 'gridopia.py'
    if Path(__file__).resolve() != me.resolve():
        me.write_bytes(Path(__file__).read_bytes())
    print(f"{project} is connected. Its AI can now run: {'py' if os.name == 'nt' else 'python3'} {me}")


def door(project):
    have = sorted(KEYS.glob('*.json')) if KEYS.exists() else []
    if project:
        have = [f for f in have if f.stem == project]
    if len(have) != 1:
        sys.exit(f"Add --project with one of: {', '.join(f.stem for f in have)}" if have else 'No project is connected on this computer. The owner can connect one from the Gridopia dashboard')
    s = json.loads(have[0].read_text())
    return Door(s['server'], s['key'])


def line(j):
    s = f"job {j['id']}{' ' + j['label'] if j['label'] else ''}: {WORDS[j['state']]}"
    if j['state'] in ('run', 'pub'):
        s += f" on {j['machine']}" + (f", {j['p']:.0%}" if j['p'] is not None else '')
    if j['state'] == 'ask':
        s += ', because it ' + ' and '.join(j['ask'])
    if j['state'] in ('wait', 'failed') and j['why']:
        s += f" ({j['why']})"
    return s


def wait(d, ids, most):
    """0 if all are done, 1 if one failed, 2 if any needs longer or the owner."""
    end, last = time.time() + most, {}
    while True:
        js = [d.call(f'/api/project/job?id={i}') for i in ids]
        for j in js:
            now = line(j) if j['state'] != 'run' else f"job {j['id']}: running on {j['machine']}"
            if last.get(j['id']) != now:
                last[j['id']] = now
                print(line(j), flush=True)
        if all(j['state'] in ('done', 'failed', 'cancelled') for j in js):
            return int(any(j['state'] != 'done' for j in js))
        if all(j['state'] in ('done', 'failed', 'cancelled', 'ask') for j in js) or time.time() > end:
            print('Not finished yet. Run wait again later.')
            return 2
        time.sleep(2)


def get(d, i, to):
    j = d.call(f'/api/project/job?id={i}')
    if j['state'] != 'done':
        sys.exit(f'Nothing to collect yet: {line(j)}')
    to = Path(to).resolve()
    left = 0
    for o in j['outputs']:
        p = to.joinpath(*o['path'].split('/'))
        if to not in p.resolve().parents:
            sys.exit(f"Gridopia sent a file name that points outside {to}")
        p.parent.mkdir(parents=True, exist_ok=True)
        try:
            f = open(p, 'xb')
        except FileExistsError:
            same = p.is_file() and hashlib.sha256(p.read_bytes()).hexdigest() == o['sha']
            left += not same
            print(f"{p}: {'already here' if same else 'something else has that name, so it was left alone'}")
            continue
        h = hashlib.sha256()
        try:
            with f, d.open('/api/project/output?' + urllib.parse.urlencode({'job': i, 'path': o['path']})) as r:
                for c in iter(lambda: r.read(1 << 20), b''):
                    h.update(c)
                    f.write(c)
            if h.hexdigest() != o['sha']:
                sys.exit(f'{p} was damaged on the way. Try again')
        except BaseException:
            p.unlink(missing_ok=True)   # only the part just written
            raise
        print(p)
    if not left:
        d.call('/api/project/do', {'do': 'collected', 'id': i})
    return int(bool(left))


def main():
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument('--project', help='which project, if several are connected on this computer')
    s = a.add_subparsers(dest='do', required=True, metavar='')
    x = s.add_parser('setup')
    x.add_argument('name')
    x.add_argument('--server', required=True)
    s.add_parser('machines')
    s.add_parser('jobs')
    x = s.add_parser('send')
    x.add_argument('command')
    x.add_argument('--file', action='append', default=[], help='a file to send along; repeat for more')
    x.add_argument('--name', default='', help='which part of the project this belongs to, such as a chapter; each name keeps its own speeds')
    x.add_argument('--needs', choices=('any', 'CPU', 'Metal', 'OptiX', 'HIP'), default='any', help='Metal is Apple graphics, OptiX NVIDIA, HIP AMD')
    x.add_argument('--on', help='only this computer')
    x.add_argument('--avoid', action='append', default=[], help='not this computer; repeat for more')
    x = s.add_parser('wait')
    x.add_argument('id', type=int, nargs='+')
    x.add_argument('--most', type=float, default=100, help='seconds to wait')
    x = s.add_parser('get')
    x.add_argument('id', type=int)
    x.add_argument('--to', required=True, help='a folder')
    for n in ('job', 'cancel'):
        s.add_parser(n).add_argument('id', type=int)
    a = a.parse_args()
    if a.do == 'setup':
        return setup(a.name, a.server)
    d = door(a.project)
    if a.do == 'machines':
        print(json.dumps(d.call('/api/project')['machines'], indent=1))
    elif a.do == 'jobs':
        js = d.call('/api/project')['jobs']
        print('\n'.join(map(line, js)) or 'No jobs yet')
    elif a.do == 'send':
        names = [Path(f).name for f in a.file]
        if len(set(names)) < len(names):
            sys.exit('Two of those files have the same name, and they land in one folder')
        files = [{'name': Path(f).name, 'sha': d.upload(Path(f))} for f in a.file]
        print(line(d.call('/api/project/jobs', {'cmd': a.command, 'files': files, 'label': a.name, 'need': a.needs, 'pin': a.on, 'avoid': a.avoid})))
    elif a.do == 'wait':
        return wait(d, a.id, a.most)
    elif a.do == 'job':
        j = d.call(f'/api/project/job?id={a.id}')
        print(line(j) + ''.join(f"\n  {o['path']} ({o['size']:,} bytes)" for o in j['outputs']) + ('\nIt printed:\n' + j['tail'].strip() if j['tail'].strip() else ''))
    elif a.do == 'get':
        return get(d, a.id, a.to)
    elif a.do == 'cancel':
        d.call('/api/project/do', {'do': 'cancel', 'id': a.id})
        print(f'job {a.id}: cancelled')


if __name__ == '__main__':
    try:
        sys.exit(main())
    except OSError as e:
        sys.exit(str(e))
    except KeyboardInterrupt:
        sys.exit(130)
