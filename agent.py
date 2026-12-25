#!/usr/bin/env python3
"""Gridopia reporter: run this on each machine that should take jobs.

  python3 agent.py --server http://100.x.y.z:8420     first time; asks for the machine key
  python3 agent.py                                    after that
  python3 agent.py --startup on                       start by itself from now on, with no window (Mac and Windows)

It reports load and disk space, runs the jobs the server hands it, and sends back whatever each job
writes to its out/ folder. Works on macOS, Linux and Windows. Needs Python 3.9+ and nothing else.
"""
import argparse, collections, getpass, glob, hashlib, json, os, platform, re, shutil, signal, subprocess, sys, threading, time, urllib.error, urllib.request, uuid
from pathlib import Path
from urllib.parse import quote, urlencode

WIN, MAC = os.name == 'nt', sys.platform == 'darwin'
QUIET = {'creationflags': 0x08000000} if WIN else {}   # no console window flashes on Windows
TOOLS = ('blender', 'ffmpeg', 'node', 'git', 'docker', 'ollama', 'claude', 'codex', 'agy')   # programs the server likes to know about
KINDS = {'cpu': 'CPU', 'metal': 'Metal', 'optix': 'OptiX', 'hip': 'HIP'}   # Metal is Apple graphics, OptiX NVIDIA, HIP AMD
web = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class Moved(Exception):
    """The server gave this job to someone else, or cancelled it."""


def call(cfg, method, path, data=None, head=None, timeout=20):
    req = urllib.request.Request(cfg['server'] + path, data, {'Authorization': 'Bearer ' + cfg['key'], **(head or {})}, method=method)
    return web.open(req, timeout=timeout)


def post(cfg, path, body, timeout=20):
    with call(cfg, 'POST', path, json.dumps(body).encode(), {'Content-Type': 'application/json'}, timeout) as r:
        return json.loads(r.read())


def problem(e):
    if isinstance(e, urllib.error.HTTPError):
        try:
            return json.loads(e.read())['error']
        except (ValueError, KeyError, OSError):
            return f'server error {e.code}'
    return str(getattr(e, 'reason', e))


# ---- what this machine is doing
def output(*cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=10, **QUIET).stdout
    except (OSError, subprocess.SubprocessError):
        return ''


def detect():
    if output('nvidia-smi', '-L').strip():
        return ['CPU', 'OptiX']
    if WIN and re.search(r'Radeon (RX|PRO)\b', output('powershell', '-NoProfile', '-Command', '(Get-CimInstance Win32_VideoController).Name'), re.I):
        return ['CPU', 'HIP']
    return ['CPU', 'Metal'] if MAC and platform.machine() == 'arm64' else ['CPU']


def memory():
    """[free, total] in bytes. Free counts what the system can hand over at once."""
    try:
        if WIN:
            import ctypes
            v = (ctypes.c_ulonglong * 8)()   # MEMORYSTATUSEX: two 4-byte fields, then total and available memory
            ctypes.cast(v, ctypes.POINTER(ctypes.c_ulong))[0] = 64
            ctypes.windll.kernel32.GlobalMemoryStatusEx(v)
            return [v[2], v[1]]
        if MAC:
            t = output('vm_stat')
            page = int(re.search(r'page size of (\d+)', t)[1])
            free = sum(int(re.search(rf'Pages {k}:\s+(\d+)', t)[1]) for k in ('free', 'inactive', 'speculative'))
            return [free * page, int(output('sysctl', '-n', 'hw.memsize'))]
        v = dict(l.split(':') for l in open('/proc/meminfo'))
        return [int(v[k].split()[0]) * 1024 for k in ('MemAvailable', 'MemTotal')]
    except (OSError, ValueError, TypeError, KeyError):
        return None


def graphics():
    """The graphics card's name and its own memory in bytes, or None. Macs share the main memory, so theirs is 0."""
    if MAC:
        return {'name': output('sysctl', '-n', 'machdep.cpu.brand_string').strip(), 'mem': 0}
    cards = [l.rsplit(',', 1) for l in output('nvidia-smi', '--query-gpu=name,memory.total', '--format=csv,noheader,nounits').splitlines() if re.search(r',\s*\d+\s*$', l)]
    found = [(int(m) << 20, n.strip()) for n, m in cards]
    if WIN and not found:
        import winreg
        for i in range(10):
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, rf'SYSTEM\CurrentControlSet\Control\Class\{{4d36e968-e325-11ce-bfc1-08002be10318}}\{i:04}') as k:
                    found.append((int(winreg.QueryValueEx(k, 'HardwareInformation.qwMemorySize')[0]), winreg.QueryValueEx(k, 'DriverDesc')[0]))
            except (OSError, ValueError, TypeError):
                pass
    return {'name': max(found)[1], 'mem': max(found)[0]} if found else None


# ---- the lock: a command may write only in its own folder, can't reach the internet, and can't read personal files
MAC_LOCK = """(version 1)
(allow default)
(deny network*)
(deny appleevent-send lsopen job-creation mach-register)
(deny signal)
(allow signal (target same-sandbox))
(deny mach-lookup)
(allow mach-lookup
  (global-name "com.apple.system.logger") (global-name "com.apple.system.notification_center") (global-name "com.apple.system.opendirectoryd.libinfo")
  (global-name "com.apple.cvmsServ") (global-name "com.apple.MTLCompilerService") (xpc-service-name "com.apple.MTLCompilerService") (global-name "com.apple.SystemConfiguration.configd"))
(deny file-write*)
(allow file-write* (subpath (param "JOB")) (literal "/dev/null") (literal "/dev/zero") (literal "/dev/dtracehelper") (literal "/dev/tty"))
(deny file-read-data file-read-xattr (subpath "/Users") (subpath "/Volumes") (subpath (param "HOME")) (subpath "/private/tmp") (subpath "/private/var/folders"))
(deny file-link)
(allow file-read-data file-read-xattr file-read-metadata (subpath (param "JOB")))
(allow file-link (subpath (param "JOB")))
"""

# Apple graphics needs the window system and a cache. Only for plain Blender renders, which can't run scripts.
MAC_GRAPHICS = """
(allow mach-lookup)
(deny mach-lookup (global-name "com.apple.pasteboard.1") (global-name "com.apple.SecurityServer") (global-name "com.apple.securityd.xpc") (global-name "com.apple.coreservices.appleevents"))
(allow file-write* file-read-data file-read-xattr file-read-metadata (subpath (param "GFX")) (subpath (param "GFXSYS")))
"""


def locked(cmd, d, graphics=None):
    """The arguments that run a shell command inside the lock, or None where there is no lock.
    graphics is a folder for Blender's saved graphics programs, which take over a minute to build the first time."""
    if MAC and os.path.exists('/usr/bin/sandbox-exec'):
        more = ['-D', f'GFX={graphics}', '-D', 'GFXSYS=' + os.path.realpath(output('getconf', 'DARWIN_USER_CACHE_DIR').strip()) + '/org.blenderfoundation.blender'] if graphics else []
        return ['/usr/bin/sandbox-exec', '-D', f'JOB={d}', '-D', f'HOME={Path.home().resolve()}', *more, '-p', MAC_LOCK + (MAC_GRAPHICS if graphics else ''), '/bin/sh', '-c', cmd]
    if not MAC and not WIN and (tool := shutil.which('bwrap')):
        hide = [x for p in ('/home', '/root', '/run', '/tmp', '/var/tmp', '/mnt', '/media', '/srv', str(Path.home().resolve())) if os.path.isdir(p) and not os.path.islink(p) for x in ('--tmpfs', p)]
        cards = [x for p in ['/dev/dri', *glob.glob('/dev/nvidia*')] for x in ('--dev-bind-try', p, p)]
        return [tool, '--unshare-all', '--die-with-parent', '--ro-bind', '/', '/', *hide, '--dev', '/dev', *cards, '--proc', '/proc', '--bind', str(d), str(d), '--chdir', str(d), '/bin/sh', '-c', cmd]
    return None


def lock_works(home):
    """Prove it before promising it: writing inside must work, and writing or reading outside must not."""
    d, out = home / 'locktest', home / 'locktest-outside'
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir()
    out.write_text('private')
    try:
        run = locked(f'echo x > in; echo x > "{out}"; cat "{out}" > read; true', d.resolve())
        if not run:
            return False
        subprocess.run(run, cwd=d, capture_output=True, timeout=20)
        return (d / 'in').exists() and out.read_text() == 'private' and 'private' not in ((d / 'read').read_text() if (d / 'read').exists() else '')
    except (OSError, subprocess.SubprocessError):
        return False
    finally:
        shutil.rmtree(d, ignore_errors=True)
        out.unlink(missing_ok=True)


def facts():
    """What changes rarely: checked at the start and every ten minutes."""
    return {'cores': os.cpu_count(), 'gpu': graphics(), 'tools': {t: bool(shutil.which(t)) for t in TOOLS}}


# Prints the temperature every few seconds, in a program of its own so that trouble with a sensor can't touch a job.
# It ends when the reporter does, because its input closes then.
UNTIL = """
import ctypes as C, os, sys, threading, time
threading.Thread(target=lambda: (sys.stdin.read(), os._exit(0)), daemon=True).start()
"""
MAC_TEMP = UNTIL + """
cf, io = (C.CDLL(f'/System/Library/Frameworks/{n}.framework/{n}') for n in ('CoreFoundation', 'IOKit'))
P = C.c_void_p
def f(l, n, r, *a):
    x = getattr(l, n); x.restype = r; x.argtypes = a; return x
text, num, free = f(cf, 'CFStringCreateWithCString', P, P, C.c_char_p, C.c_uint32), f(cf, 'CFNumberCreate', P, P, C.c_int, P), f(cf, 'CFRelease', None, P)
table = f(cf, 'CFDictionaryCreate', P, P, P, P, C.c_long, P, P)
count, at, get = f(cf, 'CFArrayGetCount', C.c_long, P), f(cf, 'CFArrayGetValueAtIndex', P, P, C.c_long), f(cf, 'CFStringGetCString', C.c_bool, P, C.c_char_p, C.c_long, C.c_uint32)
prop, event, value = f(io, 'IOHIDServiceClientCopyProperty', P, P, P), f(io, 'IOHIDServiceClientCopyEvent', P, P, C.c_int64, C.c_int32, C.c_int64), f(io, 'IOHIDEventGetFloatValue', C.c_double, P, C.c_int32)
U, page, use = 0x08000100, C.c_int32(0xff00), C.c_int32(5)
keys, vals = (P * 2)(text(None, b'PrimaryUsagePage', U), text(None, b'PrimaryUsage', U)), (P * 2)(num(None, 3, C.byref(page)), num(None, 3, C.byref(use)))
backs = [C.addressof(C.c_char.in_dll(cf, n)) for n in ('kCFTypeDictionaryKeyCallBacks', 'kCFTypeDictionaryValueCallBacks')]
c = f(io, 'IOHIDEventSystemClientCreate', P, P)(None)
f(io, 'IOHIDEventSystemClientSetMatching', C.c_int, P, P)(c, table(None, keys, vals, 2, *backs))
l, product, chip = f(io, 'IOHIDEventSystemClientCopyServices', P, P)(c), text(None, b'Product', U), []
for i in range(count(l) if l else 0):
    s, b = at(l, i), C.create_string_buffer(99)
    n = prop(s, product)
    if n and get(n, b, 99, U) and (b'tdie' in b.value or b'MTR Temp' in b.value):
        chip.append(s)
while chip:
    t = []
    for s in chip:
        e = event(s, 15, 0, 0)
        if e:
            t.append(value(e, 15 << 16)); free(e)
    print(max([x for x in t if 0 < x < 130], default=0), flush=True)
    time.sleep(4)
"""
WIN_TEMP = UNTIL + """
a, kept = C.WinDLL('atiadlxx.dll'), []
@C.CFUNCTYPE(C.c_void_p, C.c_int)
def room(n):
    kept.append(C.create_string_buffer(n)); return C.addressof(kept[-1])
class One(C.Structure): _fields_ = [('has', C.c_int), ('value', C.c_int)]
class All(C.Structure): _fields_ = [('size', C.c_int), ('s', One * 256)]
c, n = C.c_void_p(), C.c_int()
if a.ADL2_Main_Control_Create(room, 1, C.byref(c)): sys.exit()
a.ADL2_Adapter_NumberOfAdapters_Get(c, C.byref(n))
while True:
    t = 0
    for i in range(min(n.value, 16)):
        o = All(size=C.sizeof(All))
        if a.ADL2_New_QueryPMLogData_Get(c, i, C.byref(o)) == 0 and o.s[8].has:   # 8 is the edge of the graphics chip
            t = max(t, o.s[8].value)
    print(t, flush=True)
    time.sleep(4)
"""


def linux_temp():
    t = [0.0]
    for h in Path('/sys/class/hwmon').glob('hwmon*'):
        try:
            if (h / 'name').read_text().strip() in ('coretemp', 'k10temp', 'zenpower', 'cpu_thermal'):
                t += [int(f.read_text()) / 1000 for f in h.glob('temp*_input')]
        except (OSError, ValueError):
            pass
    return max(t)


# ---- AI agents at work on this computer. Claude Code, Codex and the apps built on them keep a file for each session, and
# its last lines say where it stands. Only the state, title and folder name leave this file, never what was said.
AWAY, STALE = 7200, 900   # seconds until a session that waits is dropped, and until one that went silent counts as closed
known = {}


def ending(p, size, most):
    with open(p, 'rb') as f:
        f.seek(max(0, size - most))
        l = f.read().splitlines()
    for x in reversed(l[1:] if size > most else l):
        try:
            j = json.loads(x)
        except ValueError:
            continue
        if isinstance(j, dict):
            yield j


def look_claude(p, size, most):
    r = {'state': '', 'title': '', 'folder': '', 'why': ''}
    for j in ending(p, size, most):
        if j.get('type') == 'custom-title' and not r['title']:
            r['title'] = str(j.get('customTitle') or '')
        if j.get('type') in ('user', 'assistant') and not j.get('isSidechain') and not r['state']:
            m = j.get('message') if isinstance(j.get('message'), dict) else {}
            c = m.get('content')
            said = c if isinstance(c, str) else ''.join(str(b.get('text') or '') for b in c if isinstance(b, dict)) if isinstance(c, list) else ''
            r['folder'] = re.split(r'[\\/]', str(j.get('cwd') or '').rstrip('\\/'))[-1]
            if j.get('isApiErrorMessage'):
                r.update(state='error', why=str(j.get('error') or ''))
            else:
                r['state'] = 'waiting' if m.get('stop_reason') in ('end_turn', 'stop_sequence', 'refusal') or said.startswith('[Request interrupted') else 'working'
        if r['state'] and r['title']:
            break
    return r


def look_codex(p, size, most):
    r = {'state': '', 'title': '', 'folder': '', 'why': ''}
    with open(p, 'rb') as f:
        d = json.loads(f.readline(5_000_000)).get('payload') or {}
    if isinstance(d.get('source'), dict):   # a helper another session started
        return None
    r['folder'] = re.split(r'[\\/]', str(d.get('cwd') or '').rstrip('\\/'))[-1]
    for j in ending(p, size, most):
        t = j['payload'].get('type') if j.get('type') == 'event_msg' and isinstance(j.get('payload'), dict) else ''
        if t in ('task_complete', 'turn_complete', 'turn_aborted', 'task_started', 'turn_started', 'error'):
            r['state'] = {'error': 'error', 'task_started': 'working', 'turn_started': 'working'}.get(t, 'waiting')
            break
    return r


def agents(home=None):
    home, now, out = home or Path.home(), time.time(), []
    for kind, look, where in (('Claude', look_claude, '.claude/projects/*/*.jsonl'), ('Codex', look_codex, '.codex/sessions/*/*/*/*.jsonl'), ('Antigravity', None, '.gemini/antigravity/conversations/*')):
        for p in home.glob(where):
            try:
                s = p.stat()
                if now - s.st_mtime > AWAY:
                    known.pop(p, None)
                    continue
                if known.get(p, ((), 0))[0] != (s.st_mtime, s.st_size):
                    r = look(p, s.st_size, 400_000) if look else {'state': 'working', 'title': '', 'folder': '', 'why': ''}
                    if r and not r['state']:
                        r = look(p, s.st_size, 12_000_000)
                        r['state'] = r['state'] or 'working'
                    known[p] = ((s.st_mtime, s.st_size), r)
                r = known[p][1]
            except (OSError, ValueError, KeyError, AttributeError, TypeError):
                continue
            if r and not (r['state'] == 'working' and now - s.st_mtime > (STALE if look else 120)):   # silent this long: it was closed
                out.append({**r, 'id': hashlib.sha256(str(p).encode()).hexdigest()[:12], 'kind': kind, 'at': s.st_mtime, 'title': r['title'][:80], 'folder': r['folder'][:60]})
    return sorted(out, key=lambda a: -a['at'])[:40]


OLLAMA = f"http://127.0.0.1:{int(os.environ.get('GRIDOPIA_OLLAMA_PORT') or 11434)}"   # only ever this computer


def ollama(path, body=None, timeout=3):
    req = urllib.request.Request(OLLAMA + path, json.dumps(body).encode() if body else None, {'Content-Type': 'application/json'})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as r:
        return json.loads(r.read())


def models():
    """AI models kept on this computer. Ollama also lists ones that run on its own servers; those would send your words away."""
    try:
        return [{'name': m['name'], 'size': m.get('size') or 0} for m in ollama('/api/tags')['models']
                if not m.get('remote_host') and not m.get('remote_model') and not re.search(r'[:-]cloud$', m['name'])]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def think(cfg, busy, t):
    """Ask a model on this computer something for the server, and send back what it says."""
    out = {'id': t['id'], 'name': cfg['name']}
    try:
        if t['body']['model'] not in [m['name'] for m in models()]:
            raise ValueError('it is not on this machine, or Ollama is not running')
        r = ollama('/api/chat', t['body'], t['wait'])
        out.update(text=r['message']['content'], tokens=(r.get('prompt_eval_count') or 0) + (r.get('eval_count') or 0))
        if r.get('done_reason') == 'length':
            out['error'] = 'its answer was too long'
    except urllib.error.HTTPError as e:
        out['error'] = 'Ollama said: ' + e.read(300).decode(errors='replace')
    except (OSError, ValueError, KeyError, TypeError) as e:
        out['error'] = 'it took too long' if 'timed out' in str(e) else str(e)
    for _ in range(5):
        try:
            post(cfg, '/api/machine/thought', out)
            break
        except (OSError, ValueError):
            time.sleep(3)
    busy.discard(t['id'])


# Prints how busy the busiest part of the graphics card is, every few seconds. Stops when the reporter does.
WATCH_GPU = r"""
$ErrorActionPreference = 'Stop'
while (Get-Process -Id PARENT -ErrorAction SilentlyContinue) {
  $use = @{ none = 0 }
  foreach ($s in (Get-Counter '\GPU Engine(*)\Utilization Percentage' -ErrorAction SilentlyContinue).CounterSamples) {
    if ($s.InstanceName -match 'luid_.*') { $use[$matches[0]] += $s.CookedValue }
  }
  [Console]::Out.WriteLine([int]($use.Values | Measure-Object -Maximum).Maximum)
  Start-Sleep 3
}"""


class Load:
    def __init__(self, takes, watching=True):
        self.cpu, self.gpu, self.old, self.radeon, self.temp, self.chip = 0.0, None, None, None, 0.0, 'CPU'
        self.agents, self.watching = [], watching
        threading.Thread(target=self.watch_agents, daemon=True).start()
        if MAC or WIN:
            threading.Thread(target=self.watch_temp, daemon=True).start()
        self.facts, self.ram, self.checked, self.models, self.asked = facts(), memory(), time.time(), models(), time.time()
        if WIN and 'HIP' in takes:
            threading.Thread(target=self.watch_radeon, daemon=True).start()

    def watch_agents(self):
        while self.watching:
            try:
                self.agents = agents()
            except Exception as e:   # never worth losing a job over
                print(f'Could not look at the AI agents: {type(e).__name__}', flush=True)
            time.sleep(8)

    def watch_temp(self):
        """Apple's chip, or an AMD card on Windows. Windows gives the processor's temperature only to administrators."""
        try:
            p = subprocess.Popen([sys.executable, '-c', MAC_TEMP if MAC else WIN_TEMP], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, **QUIET)
            for line in p.stdout:
                self.temp, self.chip = float(line), 'Chip' if MAC else 'GPU'
        except (OSError, ValueError):
            pass

    def watch_radeon(self):
        p = subprocess.Popen(['powershell', '-NoProfile', '-Command', WATCH_GPU.replace('PARENT', str(os.getpid()))], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, **QUIET)
        for line in p.stdout:
            if line.strip().isdigit():
                self.radeon = min(100.0, float(line))
        self.radeon = None

    def times(self):
        """(idle, total) processor time so far, or None on macOS."""
        if WIN:
            import ctypes
            t = [ctypes.c_ulonglong() for _ in range(3)]
            ctypes.windll.kernel32.GetSystemTimes(*map(ctypes.byref, t))
            return t[0].value, t[1].value + t[2].value
        if not MAC:
            v = [int(x) for x in open('/proc/stat').readline().split()[1:9]]
            return v[3] + v[4], sum(v)

    def loop(self):
        while True:
            try:
                if MAC:
                    self.cpu = 100 - float(output('iostat', '-w', '1', '-c', '2').split()[-4])
                    g = re.findall(r'"Device Utilization %"=(\d+)', output('ioreg', '-r', '-d', '1', '-w', '0', '-c', 'IOAccelerator'))
                else:
                    new = self.times()
                    if self.old and new[1] > self.old[1]:
                        self.cpu = 100 * (1 - (new[0] - self.old[0]) / (new[1] - self.old[1]))
                    self.old = new
                    g = re.findall(r'\d+', output('nvidia-smi', '--query-gpu=utilization.gpu', '--format=csv,noheader,nounits'))
                    if WIN and g:
                        self.temp, self.chip = max(map(float, re.findall(r'\d+', output('nvidia-smi', '--query-gpu=temperature.gpu', '--format=csv,noheader,nounits'))), default=0.0), 'GPU'
                    elif not WIN:
                        self.temp = linux_temp()
                self.gpu = max(map(float, g), default=self.radeon)
                self.ram = memory()
                if time.time() - self.asked > 30:
                    self.models, self.asked = models(), time.time()
                if time.time() - self.checked > 600:
                    find_blender()
                    self.facts, self.checked = facts(), time.time()
            except (OSError, ValueError, IndexError):
                pass
            time.sleep(2)


def size_of(d):
    n = 0
    for root, _, files in os.walk(d):
        for f in files:
            try:
                n += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return n


def no_links(path, flags):
    """Open a job's file, refusing a link that points somewhere else on this machine."""
    return os.open(path, flags | (0x20000000 if MAC else getattr(os, 'O_NOFOLLOW', 0)))   # on macOS, no links anywhere in the path


# ---- one job
class Progress:
    """Reads how far along a job is from what it prints: Blender frames and samples, 'PROGRESS 0.4', or '40%'."""

    def __init__(self, cmd):
        a, b = re.search(r'(?:-s|--frame-start)[ =]+(\d+)', cmd), re.search(r'(?:-e|--frame-end)[ =]+(\d+)', cmd)
        one = re.search(r'(?:-f|--render-frame)[ =]+(\d+)(?![\d.,])', cmd)
        self.range = (int(a[1]), int(b[1])) if a and b else (int(one[1]), int(one[1])) if one else None
        self.frame, self.part, self.p = None, 0.0, None

    def feed(self, line):
        m = re.search(r'\bPROGRESS\s+([01](?:\.\d+)?)\b', line)
        if m:
            self.p = float(m[1])
            return
        f, s = re.search(r'\bFra:\s*(\d+)', line), re.search(r'\b(?:Sample|Rendering) (\d+) ?/ ?(\d+)', line)
        saved = re.search(r"Saved: '.*?(\d+)\.\w+'", line)
        if f and int(f[1]) != self.frame:
            self.frame, self.part = int(f[1]), 0.0
        if s and int(s[2]):
            self.part = int(s[1]) / int(s[2])
        if saved and self.range:
            self.frame, self.part = int(saved[1]), 1.0
        if f or s or saved:
            if self.range:
                a, b = self.range
                fr = a if self.frame is None else min(max(self.frame, a), b)
                self.p = max(self.p or 0, min(1.0, (fr - a + self.part) / max(1, b - a + 1)))
            return
        m = re.search(r'(?<![\d.])(\d{1,3}(?:\.\d+)?)\s?%', line)
        if m and float(m[1]) <= 100:
            self.p = float(m[1]) / 100


def copy(a, b):
    """Copy a file and return its fingerprint."""
    h = hashlib.sha256()
    with open(a, 'rb') as i, open(b, 'wb') as o:
        while c := i.read(1 << 20):
            o.write(c)
            h.update(c)
    return h.hexdigest()


def keep_file(src, kept):
    """Remember a big input for two days, since the next piece of the same scene needs it too. Never fills up the disk."""
    try:
        size = src.stat().st_size
        if size < 1 << 20:
            return
        kept.parent.mkdir(exist_ok=True)
        have = sorted(((p.stat().st_mtime, p.stat().st_size, p) for p in kept.parent.iterdir()), reverse=True)
        room = 10 << 30
        for at, n, p in have:   # newest first
            room -= n
            if time.time() - at > 2 * 86400 or room < size:
                p.unlink(missing_ok=True)
        if shutil.disk_usage(kept.parent).free < size + (5 << 30):
            return
        tmp = kept.with_name(uuid.uuid4().hex)
        copy(src, tmp)
        os.replace(tmp, kept)
    except OSError:
        pass   # it only saves time


class Job(threading.Thread):
    def __init__(self, cfg, work, spec):
        super().__init__(daemon=True)
        self.cfg, self.spec = cfg, spec
        self.dir = work / f"{spec['id']}-{spec['try']}"
        self.tail, self.lock = collections.deque(maxlen=200), threading.Lock()
        self.halt, self.proc, self.over = threading.Event(), None, False
        self.prog, self.stage, self.sent, self.size = Progress(spec['cmd']), 'run', 0, 0
        self.who = {'name': cfg['name'], 'job': spec['id'], 'try': spec['try']}

    def text(self):
        with self.lock:
            return ''.join(self.tail)[-20000:]

    def report(self):
        p = (self.sent / self.size if self.size else 0) if self.stage == 'pub' else self.prog.p
        return {'id': self.spec['id'], 'try': self.spec['try'], 'p': p, 'sent': self.sent, 'size': self.size, 'tail': self.text()}

    def stubborn(self, fn):
        """Keep trying through network trouble. Stops only if the job is called off."""
        wait = 1
        while True:
            if self.halt.is_set():
                raise Moved
            try:
                return fn()
            except urllib.error.HTTPError as e:
                if e.code == 409:
                    raise Moved
                if e.code in (400, 401, 404):
                    raise RuntimeError(problem(e))
            except OSError:
                pass
            self.halt.wait(wait)
            wait = min(30, wait * 2)

    def run(self):
        keep = False
        try:
            self.work()
        except Moved:
            pass
        except Exception as e:
            keep = True
            print(f"job {self.spec['id']} failed: {e}", flush=True)
            try:
                self.end('failed', why=str(e), code=self.proc.returncode if self.proc else None)
            except (Moved, RuntimeError):
                pass
        finally:
            self.kill()
            if not keep:
                shutil.rmtree(self.dir, ignore_errors=True)
            self.over = True

    def end(self, state, **k):
        self.stubborn(lambda: post(self.cfg, '/api/machine/finish', {**self.who, 'state': state, 'tail': self.text(), **k}))

    def fetch(self, f):
        dest = self.dir / f['name']
        dest.parent.mkdir(parents=True, exist_ok=True)
        kept = self.dir.parent.parent / 'files' / f['sha']
        try:
            if copy(kept, dest) == f['sha']:
                os.utime(kept)
                return
        except OSError:
            pass
        h = hashlib.sha256()
        with call(self.cfg, 'GET', '/api/machine/input?sha=' + f['sha'], timeout=60) as r, open(dest, 'wb') as o:
            while c := r.read(1 << 20):
                o.write(c)
                h.update(c)
        if h.hexdigest() != f['sha']:
            raise OSError('damaged download')
        keep_file(dest, kept)

    def work(self):
        s, out = self.spec, self.dir / 'out'
        if s.get('lock') and not self.cfg['lock']:
            raise RuntimeError('this machine cannot lock commands in')
        shutil.rmtree(self.dir, ignore_errors=True)
        if self.dir.exists():   # another program still holds on to it, such as the reporter this one replaced
            self.dir = self.dir.with_name(f'{self.dir.name}-{uuid.uuid4().hex[:6]}')
            out = self.dir / 'out'
        out.mkdir(parents=True)
        for f in s['files']:
            self.stubborn(lambda f=f: self.fetch(f))
        print(f"job {s['id']} started: {s['cmd'][:100]}", flush=True)
        env = {**os.environ, 'GRIDOPIA_JOB': str(s['id']), 'GRIDOPIA_PROJECT': s['project'], 'GRIDOPIA_OUT': str(out), 'PYTHONUNBUFFERED': '1'}
        group = {'creationflags': 0x08000200} if WIN else {'start_new_session': True}
        run = s['cmd']
        if s.get('lock'):   # its own home and temporary folders, since the real ones are closed to it
            for k, n in (('HOME', 'home'), ('TMPDIR', 'tmp'), ('XDG_CACHE_HOME', 'home/cache')):
                (self.dir / '.lock' / n).mkdir(parents=True, exist_ok=True)
                env[k] = str(self.dir / '.lock' / n)
            graphics = self.dir.parent.parent / 'graphics' if s['lock'] == 'render' else None
            if graphics and MAC:
                graphics.mkdir(exist_ok=True)
                env['CFFIXED_USER_HOME'] = str(graphics)
            run = locked(run, self.dir, graphics)
            for k in [k for k in env if re.search(r'KEY|TOKEN|SECRET|PASSWORD|SSH_|DBUS_|XDG_RUNTIME', k)]:
                del env[k]
        self.proc = subprocess.Popen(run, shell=isinstance(run, str), cwd=self.dir, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     text=True, encoding='utf-8', errors='replace', **group)
        if MAC:   # don't fall asleep in the middle of a job
            subprocess.Popen(['caffeinate', '-i', '-w', str(self.proc.pid)], stdin=subprocess.DEVNULL)
        if WIN:   # same; Windows drops this when the job's thread ends
            import ctypes
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
        if self.halt.is_set():
            raise Moved
        for line in self.proc.stdout:
            with self.lock:
                self.tail.append(line[:2000])
            self.prog.feed(line)
        code = self.proc.wait()
        if self.halt.is_set():
            raise Moved
        if code:
            raise RuntimeError(f'the command stopped with code {code}')
        self.kill()   # nothing it left running may touch the files while they are read
        if out.is_symlink() or not out.is_dir():
            raise RuntimeError('the job replaced its out folder')
        files = sorted(p for p in out.rglob('*') if p.is_file() and not p.is_symlink())
        self.size = sum(p.stat().st_size for p in files)
        self.end('pub', size=self.size)
        self.stage = 'pub'
        for p in files:
            self.stubborn(lambda p=p: self.send(p, p.relative_to(out).as_posix()))
        self.end('done')
        print(f"job {s['id']} done, {len(files)} file(s) sent", flush=True)

    def send(self, p, name):
        h = hashlib.sha256()
        with open(p, 'rb', opener=no_links) as f:
            while c := f.read(1 << 20):
                h.update(c)
        n, before, me = p.stat().st_size, self.sent, self

        class Counted:
            def __init__(self, f):
                self.f = f

            def read(self, k=-1):
                if me.halt.is_set():
                    raise Moved
                c = self.f.read(1 << 18)
                me.sent += len(c)
                return c
        try:
            with open(p, 'rb', opener=no_links) as f:
                call(self.cfg, 'PUT', '/api/machine/output?' + urlencode({**self.who, 'path': name, 'sha': h.hexdigest()}, quote_via=quote), Counted(f),
                     {'Content-Length': str(n), 'Content-Type': 'application/octet-stream'}, timeout=120).close()
        except BaseException:
            self.sent = before
            raise

    def kill(self):
        p = self.proc
        if not p:
            return
        if WIN:
            if p.poll() is None:
                output('taskkill', '/F', '/T', '/PID', str(p.pid))
            return
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(p.pid, sig)
            except (ProcessLookupError, PermissionError):
                return
            for _ in range(30):
                p.poll()
                try:
                    os.killpg(p.pid, 0)
                except (ProcessLookupError, PermissionError):
                    return
                time.sleep(.1)

    def stop(self):
        self.halt.set()
        threading.Thread(target=self.kill, daemon=True).start()


# ---- starting by itself
LABEL = 'gridopia.reporter'


def only_one(home, wait):
    """Hold a lock so two reporters never share one folder. Returns None if another has it and we shouldn't wait."""
    f = open(home / 'lock', 'a+')
    while True:
        try:
            if WIN:
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except OSError:
            if not wait:
                return None
            time.sleep(2)


def startup(on, home):
    """Start the reporter at sign-in from now on, or stop doing so. It runs from its own copy in the settings folder."""
    me, copy = Path(__file__).resolve(), home / 'agent.py'
    if on and me != copy:
        shutil.copyfile(me, copy)
    if MAC:
        import plistlib
        plist, who = Path.home() / f'Library/LaunchAgents/{LABEL}.plist', f'gui/{os.getuid()}'
        subprocess.run(['launchctl', 'bootout', f'{who}/{LABEL}'], capture_output=True)
        if not on:
            plist.unlink(missing_ok=True)
            return print('It no longer starts by itself, and the background reporter is stopped.')
        plist.parent.mkdir(exist_ok=True)
        plist.write_bytes(plistlib.dumps({
            'Label': LABEL, 'ProgramArguments': [sys.executable, str(copy), '--background', '--home', str(home)], 'RunAtLoad': True, 'KeepAlive': {'SuccessfulExit': False},
            'ProcessType': 'Interactive',   # otherwise macOS slows its jobs down
            'EnvironmentVariables': {'PATH': os.environ['PATH']}}))
        for _ in range(20):   # the old one may still be closing
            p = subprocess.run(['launchctl', 'bootstrap', who, str(plist)], capture_output=True, text=True)
            if not p.returncode:
                break
            time.sleep(.5)
        else:
            sys.exit(f'macOS would not start it: {p.stderr.strip()}')
    elif WIN:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\Microsoft\Windows\CurrentVersion\Run', 0, winreg.KEY_SET_VALUE) as k:
            if not on:
                try:
                    winreg.DeleteValue(k, 'Gridopia')
                except FileNotFoundError:
                    pass
                return print('It no longer starts by itself. The one running now stops when you sign out.')
            quiet = Path(sys.executable).with_name('pythonw.exe')
            cmd = [str(quiet if quiet.exists() else sys.executable), str(copy), '--background', '--home', str(home)]
            winreg.SetValueEx(k, 'Gridopia', 0, winreg.REG_SZ, subprocess.list2cmdline(cmd))
        subprocess.Popen(cmd, creationflags=0x208, close_fds=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)   # on its own, with no window
    else:
        sys.exit('On Linux, use a system service instead. The README has one to copy.')
    print(f'Done. It is running in the background now and starts whenever you sign in. What it does is in {home / "agent.log"}')


# ---- setup and main loop
def settings():
    a = argparse.ArgumentParser(description='Gridopia reporter')
    a.add_argument('--server', help='address the server printed, such as http://100.64.0.1:8420')
    a.add_argument('--name', help='what to call this machine (default: its own name)')
    a.add_argument('--takes', help='job kinds it accepts, such as cpu,metal or cpu,optix or cpu,hip (default: worked out)')
    a.add_argument('--slots', type=int, help='jobs to run at once (default: 1)')
    a.add_argument('--agents', choices=('on', 'off'), help='show the AI agents working on this machine in the dashboard (default: on)')
    a.add_argument('--home', default=str(Path.home() / '.gridopia'), help='where settings and job folders are kept')
    a.add_argument('--startup', choices=('on', 'off'), help='start by itself at sign-in, with no window (Mac and Windows)')
    a.add_argument('--background', action='store_true', help=argparse.SUPPRESS)
    a = a.parse_args()
    home = Path(a.home).expanduser().resolve()
    home.mkdir(parents=True, exist_ok=True)
    if a.background:   # no window, so keep a log instead
        log = home / 'agent.log'
        sys.stdout = sys.stderr = open(log, 'w' if log.exists() and log.stat().st_size > 1_000_000 else 'a', encoding='utf-8', errors='replace', buffering=1)
    f = home / 'agent.json'
    c = json.loads(f.read_text()) if f.exists() else {'uid': uuid.uuid4().hex, 'name': re.sub(r'[^A-Za-z0-9._ -]+', '-', platform.node().split('.')[0]).strip('-. ')[:40] or 'machine', 'slots': 1}
    if a.server:
        c['server'] = a.server.rstrip('/')
    if not c.get('server'):
        sys.exit('First run: add --server with the address the Gridopia server printed.')
    if a.name:
        c['name'] = a.name
    if a.agents:
        c['agents'] = a.agents == 'on'
    if a.slots:
        c['slots'] = a.slots
    if a.takes:
        bad = [k for k in a.takes.split(',') if k.strip().lower() not in KINDS]
        if bad:
            sys.exit(f"--takes knows cpu, metal, optix and hip, not {bad[0]}")
        c['only'] = [KINDS[k.strip().lower()] for k in a.takes.split(',')]
    c['takes'] = c.get('only') or detect()   # checked at every start, so new hardware is picked up
    if not c.get('key') and a.background:
        sys.exit('There is no machine key. Run agent.py in a terminal once to enter it.')
    if not c.get('key'):
        c['key'] = os.environ.get('GRIDOPIA_KEY') or getpass.getpass('Machine key (dashboard, Connect a machine): ').strip()
    with os.fdopen(os.open(f, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as o:
        json.dump(c, o, indent=1)
    os.environ.pop('GRIDOPIA_KEY', None)   # jobs must not see it
    return c, home, f, a


def find_blender():
    """Let jobs just say "blender" even where the installer doesn't put it on the path."""
    if not shutil.which('blender'):
        for d in ['/Applications/Blender.app/Contents/MacOS'] + sorted(glob.glob(r'C:\Program Files\Blender Foundation\Blender *'), reverse=True):
            if os.path.isdir(d):
                os.environ['PATH'] += os.pathsep + d
                return


def main():
    for o in filter(None, (sys.stdout, sys.stderr)):   # odd characters in a command must not stop a job
        o.reconfigure(errors='replace')
    cfg, home, file, a = settings()
    if a.startup:
        return startup(a.startup == 'on', home)
    lock = only_one(home, a.background)
    if not lock:
        sys.exit('Gridopia is already running on this machine, so there is nothing to start. Changed settings apply the next time it starts.')
    find_blender()
    work = home / 'work'
    work.mkdir(exist_ok=True)
    cfg['lock'] = lock_works(home)
    load, jobs, thinking, scratch, ok, t = Load(cfg['takes'], cfg.get('agents', True)), {}, set(), 0, None, 0
    threading.Thread(target=load.loop, daemon=True).start()

    me = Path(__file__).resolve()
    version = me.stat().st_mtime

    def quit_(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, quit_)
    if hasattr(signal, 'SIGHUP'):
        signal.signal(signal.SIGHUP, quit_)

    def about(**k):
        d = shutil.disk_usage(work)
        gpu = load.gpu is not None and load.gpu >= load.cpu and cfg['takes'] != ['CPU']
        return {'name': cfg['name'], 'uid': cfg['uid'], 'takes': cfg['takes'], 'slots': cfg['slots'], 'os': platform.system(), 'util': load.gpu if gpu else load.cpu,
                'what': 'Graphics' if gpu else 'Cores', 'disk': [d.total - d.free, d.total], 'scratch': scratch, 'facts': {**load.facts, 'ram': load.ram, 'lock': cfg['lock'], 'models': load.models, 'cpu': load.cpu, 'gpu_use': load.gpu, 'temp': load.temp, 'chip': load.chip}, 'agents': load.agents, **k}
    idle = lambda: [d for d in work.iterdir() if d not in [j.dir for j in jobs.values()]]
    print(f"{cfg['name']} takes {', '.join(cfg['takes'])} jobs, {cfg['slots']} at a time. Press Ctrl-C to stop.", flush=True)
    try:
        while True:
            for i in [i for i, j in jobs.items() if j.over]:
                del jobs[i]
            if time.time() - t > 60:
                scratch, t = sum(map(size_of, idle())), time.time()
            try:
                r = post(cfg, '/api/machine/poll', about(jobs=[j.report() for j in jobs.values()], thinking=list(thinking)))
                if ok is not True:
                    print(f"Connected to {cfg['server']}", flush=True)
                ok = True
                for i in r['stop']:
                    if i in jobs:
                        jobs[i].stop()
                if r['clear']:
                    for d in idle():
                        shutil.rmtree(d, ignore_errors=True)
                    t = 0
                for q in r.get('think') or []:
                    thinking.add(q['id'])
                    threading.Thread(target=think, args=(cfg, thinking, q), daemon=True).start()
                for s in r['start']:
                    if s['id'] not in jobs:
                        jobs[s['id']] = Job(cfg, work, s)
                        jobs[s['id']].start()
            except (OSError, ValueError) as e:
                why = problem(e)
                if isinstance(e, urllib.error.HTTPError) and e.code in (400, 401, 409) and ok is None:
                    if e.code == 401:   # ask again next time
                        cfg.pop('key')
                        file.write_text(json.dumps(cfg, indent=1))
                    sys.exit(f'The server said no: {why}')
                if ok is not False:
                    print(f'Lost the server ({why}). Still trying; running jobs carry on.', flush=True)
                ok = False
            new = me.stat().st_mtime if a.background and not jobs and not thinking and me.exists() else version
            if new != version and time.time() - new > 5:   # a newer copy was put here: let it take over
                print('Restarting with the new version.', flush=True)
                if WIN:
                    subprocess.Popen([sys.executable, *sys.argv], creationflags=0x208, close_fds=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    return
                sys.exit(1)   # macOS starts it again
            time.sleep(2)
    except KeyboardInterrupt:
        print('Stopping. Unfinished jobs go back in the queue.', flush=True)
        for j in jobs.values():
            j.halt.set()
        try:
            post(cfg, '/api/machine/poll', about(bye=True), 5)
        except OSError:
            pass
        for j in jobs.values():
            j.kill()


if __name__ == '__main__':
    main()
