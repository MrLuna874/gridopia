#!/usr/bin/env python3
"""Add a Gridopia job from the command line.

  python3 submit.py --project shorts --on metal --file scene.blend "blender -b scene.blend -o out/f_#### -F PNG -s 1 -e 24 -a"

The files you attach land beside the command. Anything it writes to out/ comes back.
On another computer, add --server and set GRIDOPIA_PASSWORD, or type the password when asked.
"""
import argparse, getpass, json, os, sys, urllib.error, urllib.request
from pathlib import Path

KINDS = {'cpu': 'CPU', 'metal': 'Metal', 'optix': 'OptiX', 'hip': 'HIP', 'any': 'any'}
a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
a.add_argument('command')
a.add_argument('--project', required=True)
a.add_argument('--on', choices=KINDS, default='any', help='what it needs: metal is Apple graphics, optix NVIDIA, hip AMD (default: any machine)')
a.add_argument('--pin', help='only run on this machine')
a.add_argument('--slots', type=int, default=1)
a.add_argument('--careful', action='store_true', help='for a command you did not write: lock it in its own folder, and ask you first if it looks risky')
a.add_argument('--file', action='append', default=[], help='a file to send along; repeat for more')
a.add_argument('--server', default='http://127.0.0.1:8420')
a.add_argument('--data', default=str(Path(__file__).resolve().parent / 'data'))
a = a.parse_args()

secret = Path(a.data) / 'secrets.json'
word = os.environ.get('GRIDOPIA_PASSWORD') or (json.loads(secret.read_text())['password'] if secret.exists() else getpass.getpass('Gridopia password: '))
web = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def send(method, path, data, **head):
    try:
        with web.open(urllib.request.Request(a.server.rstrip('/') + path, data, {'Authorization': 'Bearer ' + word, **head}, method=method)) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        sys.exit(json.loads(e.read())['error'])
    except OSError as e:
        sys.exit(f'Could not reach {a.server}: {getattr(e, "reason", e)}')


files = []
for f in map(Path, a.file):
    with open(f, 'rb') as o:
        files.append({'name': f.name, 'sha': send('PUT', '/api/input', o, **{'Content-Length': str(f.stat().st_size), 'Content-Type': 'application/octet-stream'})['sha']})
j = send('POST', '/api/jobs', json.dumps({'project': a.project, 'cmd': a.command, 'need': KINDS[a.on], 'pin': a.pin, 'slots': a.slots, 'files': files, 'careful': a.careful}).encode(), **{'Content-Type': 'application/json'})
print(f"Added job {j['id']}" + (', which needs your yes in the dashboard: it ' + ' and '.join(j['ask']) if j['ask'] else ''))
