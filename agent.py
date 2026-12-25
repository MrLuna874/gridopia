#!/usr/bin/env python3
"""Gridopia reporter: run this on each machine that should take jobs.

  python3 agent.py --server http://100.x.y.z:8420 --join CODE    set up this machine: joins, and starts by itself from now on
  python3 agent.py --server http://100.x.y.z:8420                run it in this window instead; asks for the machine key the first time
  python3 agent.py --startup off                                 stop starting by itself

It reports load and disk space, runs the jobs the server hands it, and sends back whatever each job
writes to its out/ folder. Works on macOS, Linux and Windows. Needs Python 3.9+ and nothing else.
"""
import argparse, collections, getpass, glob, hashlib, json, os, platform, re, shutil, signal, socket, sqlite3, subprocess, sys, threading, time, urllib.error, urllib.request, uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, unquote, urlencode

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


# ---- is somebody using this computer?
def away_time():
    """Seconds since somebody last touched this computer, or None if it can't tell, as on Linux."""
    import ctypes as C
    try:
        if MAC:
            f = C.CDLL('/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics').CGEventSourceSecondsSinceLastEventType
            f.restype, f.argtypes = C.c_double, [C.c_int32, C.c_uint32]
            return max(0.0, f(1, 0xffffffff))
        if WIN:
            class Last(C.Structure):
                _fields_ = [('size', C.c_uint), ('at', C.c_uint)]
            x, mode = Last(C.sizeof(Last)), C.c_int()
            if not C.windll.user32.GetLastInputInfo(C.byref(x)):
                return None
            if not C.windll.shell32.SHQueryUserNotificationState(C.byref(mode)) and mode.value in (2, 3, 4):
                return 0.0   # something fills the screen, such as a game played with a controller, a video or a presentation
            return ((C.windll.kernel32.GetTickCount() - x.at) & 0xffffffff) / 1000
    except (OSError, AttributeError):
        pass
    return None


def family(pid):
    """This program and everything it started, parents first."""
    kids = collections.defaultdict(list)
    if WIN:
        import ctypes as C

        class Entry(C.Structure):
            _fields_ = [('size', C.c_uint32), ('use', C.c_uint32), ('pid', C.c_uint32), ('heap', C.c_size_t), ('module', C.c_uint32), ('threads', C.c_uint32), ('parent', C.c_uint32), ('base', C.c_long), ('flags', C.c_uint32), ('exe', C.c_wchar * 260)]
        k = C.WinDLL('kernel32')
        k.CreateToolhelp32Snapshot.restype = C.c_void_p
        k.Process32FirstW.argtypes = k.Process32NextW.argtypes = [C.c_void_p, C.POINTER(Entry)]
        k.CloseHandle.argtypes = [C.c_void_p]
        h, e = k.CreateToolhelp32Snapshot(2, 0), Entry()
        e.size = C.sizeof(Entry)
        more = k.Process32FirstW(h, C.byref(e))
        while more:
            kids[e.parent].append(e.pid)
            more = k.Process32NextW(h, C.byref(e))
        k.CloseHandle(h)
    else:
        for line in output('ps', '-axo', 'pid=,ppid=').splitlines():
            p, up = map(int, line.split())
            kids[up].append(p)
    found = [pid]
    for p in found:
        found += [c for c in kids[p] if c and c not in found]
    return found


def freeze(pid, on):
    """Stop a program where it is, or let it go on. Returns whether that worked."""
    if not WIN:
        try:
            os.kill(pid, signal.SIGSTOP if on else signal.SIGCONT)
            return True
        except (ProcessLookupError, PermissionError):
            return False
    import ctypes as C
    k, nt = C.WinDLL('kernel32'), C.WinDLL('ntdll')
    k.OpenProcess.restype, k.CloseHandle.argtypes = C.c_void_p, [C.c_void_p]
    nt.NtSuspendProcess.argtypes = nt.NtResumeProcess.argtypes = [C.c_void_p]
    h = k.OpenProcess(0x0800, False, pid)
    if not h:
        return False
    bad = (nt.NtSuspendProcess if on else nt.NtResumeProcess)(h)
    k.CloseHandle(h)
    return not bad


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


DOES = (('command', r'^(Bash|PowerShell|KillShell|BashOutput|TaskOutput)$|terminal|shell|exec'), ('edit', r'^(Edit|Write|MultiEdit|NotebookEdit)$|apply_patch|edit_file|write_file'),
        ('read', r'^(Read|Grep|Glob|LSP|ToolSearch|Skill)$|read_file|list_dir|search_files'), ('web', r'^(WebSearch|WebFetch)$|web_search|web_fetch'),
        ('helpers', r'^(Agent|Task|Workflow)$|delegate_task|spawn'), ('browser', r'browser|preview|chrome|computer'), ('app', r'^mcp__'))
ASKS = ('AskUserQuestion', 'ExitPlanMode')   # tools that wait for the owner's answer


def doing(tool):
    """The kind of thing a tool does. Only this word leaves the machine, not what the tool was asked."""
    return next((k for k, x in DOES if re.search(x, str(tool), re.I)), 'think')


def stamp(t):
    try:
        return datetime.fromisoformat(str(t).replace('Z', '+00:00')).timestamp()
    except ValueError:
        return 0


def leaf(folder):
    return re.split(r'[\\/]', str(folder or '').rstrip('\\/'))[-1]


def blank(**k):
    """does: what a working agent is busy with. since: when it was given its task. at: when it last said something."""
    return {'state': '', 'title': '', 'folder': '', 'why': '', 'does': '', 'since': 0, 'at': 0, **k}


def look_claude(p, size, most):
    r, idle = blank(), False
    for j in ending(p, size, most):
        if j.get('type') == 'custom-title' and not r['title']:
            r['title'] = str(j.get('customTitle') or '')
        if j.get('type') in ('user', 'assistant') and not j.get('isSidechain'):
            m = j.get('message') if isinstance(j.get('message'), dict) else {}
            c = m.get('content')
            parts = [b for b in c if isinstance(b, dict)] if isinstance(c, list) else []
            said = c if isinstance(c, str) else ''.join(str(b.get('text') or '') for b in parts)
            answer = any(b.get('type') == 'tool_result' for b in parts)
            if j['type'] == 'user' and not answer and (j.get('isMeta') or said.startswith(('<local-command', '<command-name>'))):
                idle = True   # a command such as /usage, which no agent works on
                continue
            if not r['state']:
                tool = next((b.get('name') for b in reversed(parts) if b.get('type') == 'tool_use'), '')
                r['folder'], r['at'] = leaf(j.get('cwd')), stamp(j.get('timestamp'))
                if j.get('isApiErrorMessage'):
                    r.update(state='error', why=str(j.get('error') or ''))
                elif tool in ASKS:
                    r['state'] = 'asking'
                elif m.get('stop_reason') in ('end_turn', 'stop_sequence', 'refusal') or said.startswith('[Request interrupted'):
                    r['state'] = 'waiting'
                else:
                    r.update(state='working', does=doing(tool))
            if j['type'] == 'user' and not answer and not r['since']:
                r['since'] = stamp(j.get('timestamp'))
        if r['state'] and r['title'] and r['since']:
            break
    return r if r['state'] or not idle else None


def look_codex(p, size, most):
    r = blank()
    with open(p, 'rb') as f:
        d = json.loads(f.readline(5_000_000)).get('payload') or {}
    if isinstance(d.get('source'), dict):   # a helper another session started
        return None
    r['folder'], does = leaf(d.get('cwd')), ''
    for j in ending(p, size, most):
        x = j.get('payload') if isinstance(j.get('payload'), dict) else {}
        t = x.get('type') if j.get('type') == 'event_msg' else ''
        if j.get('type') == 'response_item' and not does:
            does = 'command' if x.get('type') == 'local_shell_call' else 'web' if x.get('type') == 'web_search_call' else doing(x.get('name')) if x.get('type') in ('function_call', 'custom_tool_call') else 'think'
        if t in ('task_complete', 'turn_complete', 'turn_aborted', 'task_started', 'turn_started', 'error'):
            r['state'] = {'error': 'error', 'task_started': 'working', 'turn_started': 'working'}.get(t, 'waiting')
            r.update({'since': stamp(j.get('timestamp')), 'does': does or 'think'} if r['state'] == 'working' else {'at': stamp(j.get('timestamp'))})
            break
    return r


def antigravity(home, now):
    """Antigravity's conversations. It keeps a list of them, which also says which ones are helpers of another."""
    base, touched, rows, above, out = home / '.gemini/antigravity', {}, {}, {}, {}
    for p in base.glob('conversations/*'):   # each one is a few files
        i = p.name.split('.')[0]
        try:
            s = p.stat()
        except OSError:
            continue
        if s.st_size and not p.name.endswith('-shm'):   # that one changes when anything looks at the conversation
            touched[i] = max(touched.get(i, 0), s.st_mtime)
    touched = {i: t for i, t in touched.items() if now - t < AWAY}
    if not touched:
        return []
    try:
        db = sqlite3.connect((base / 'conversation_summaries.db').resolve().as_uri() + '?mode=ro', uri=True, timeout=1)
        try:
            rows = {x[0]: x for x in db.execute('select conversation_id,title,parent_conversation_id,status,agent_name,workspace_uris,last_user_input_time from conversation_summaries')}
            above = {i: x[2] for i, x in rows.items() if x[2]}
            above.update(db.execute('select conversation_id,parent_id from conversation_parents'))
        finally:
            db.close()
    except sqlite3.Error:   # an older or newer version, which leaves only the files to go by
        pass
    for i, t in touched.items():
        x, top, hops = rows.get(i), i, 0
        while above.get(top) and hops < 9:
            top, hops = above[top], hops + 1
        busy = now - t < 120 if not x else str(x[3]).endswith('RUNNING') and now - t < STALE
        y, r = rows.get(top), out.setdefault(top, blank(id=top, at=0))
        if y:
            place = re.findall(r'file://([^"]+)', str(y[5]))
            r.update(title=str(y[1] or ''), folder=leaf(unquote(place[0])) if place else '', since=stamp(y[6]))
        r['at'] = max(r['at'], t)
        if busy:
            r['state'] = 'working'
            r['does'] = 'browser' if x and hops and 'browser' in str(x[4]) else r['does']
    return [{**r, 'state': r['state'] or 'waiting'} for i, r in out.items() if r['state'] or i in rows]


def agents(home=None):
    home, now, out = home or Path.home(), time.time(), []
    for kind, look, where in (('Claude', look_claude, '.claude/projects/*/*.jsonl'), ('Codex', look_codex, '.codex/sessions/*/*/*/*.jsonl')):
        for p in home.glob(where):
            try:
                s = p.stat()
                if now - s.st_mtime > AWAY:
                    known.pop(p, None)
                    continue
                was = known.get(p, ((), None))
                if was[0] != (s.st_mtime, s.st_size):
                    r = look(p, s.st_size, 400_000)
                    if r and r['state'] == 'working' and not r['since'] and was[1] and was[1]['state'] == 'working':
                        r['since'] = was[1]['since']   # it was told long ago, before the part just read
                    elif r and (not r['state'] or r['state'] == 'working' and not r['since']):
                        r = look(p, s.st_size, 12_000_000)
                        if r and not r['state']:
                            r['state'] = 'working'
                    known[p] = ((s.st_mtime, s.st_size), r)
                r = known[p][1]
            except (OSError, ValueError, KeyError, AttributeError, TypeError):
                continue
            if r and not (r['state'] == 'working' and now - s.st_mtime > STALE) and now - (r['at'] or now) < AWAY:   # silent this long: it was closed
                out.append({**r, 'id': str(p), 'kind': kind, 'at': s.st_mtime if r['state'] == 'working' else r['at'] or s.st_mtime})
    try:
        out += [{**r, 'kind': 'Antigravity'} for r in antigravity(home, now)]
    except (OSError, ValueError, TypeError):
        pass
    for a in out:
        a.update(id=hashlib.sha256(a['id'].encode()).hexdigest()[:12], title=a['title'][:80], folder=a['folder'][:60])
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
        self.agents, self.watching, self.temps, self.cards = [], watching, None, None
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
            p = self.temps = subprocess.Popen([sys.executable, '-c', MAC_TEMP if MAC else WIN_TEMP], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, **QUIET)
            for line in p.stdout:
                self.temp, self.chip = float(line), 'Chip' if MAC else 'GPU'
        except (OSError, ValueError):
            pass

    def watch_radeon(self):
        p = self.cards = subprocess.Popen(['powershell', '-NoProfile', '-Command', WATCH_GPU.replace('PARENT', str(os.getpid()))], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, **QUIET)
        for line in p.stdout:
            if line.strip().isdigit():
                self.radeon = min(100.0, float(line))
        self.radeon = None

    def quit(self):
        for p in (self.temps, self.cards):
            if p:
                p.kill()
                p.wait()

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


# ---- saving finished files here
def free_name(place, top, files):
    """A name nothing has yet, so nothing is ever replaced. Also says whether the same files are there already."""
    def print_of(p):
        h = hashlib.sha256()
        with open(p, 'rb') as f:
            while c := f.read(1 << 20):
                h.update(c)
        return h.hexdigest()

    def same(p):
        if len(files) == 1:
            return p.is_file() and p.stat().st_size == files[0]['size'] and print_of(p) == files[0]['sha']
        there = [x for x in p.rglob('*') if x.is_file()] if p.is_dir() else []
        return len(there) == len(files) and all((p / f['path']).is_file() and (p / f['path']).stat().st_size == f['size'] and print_of(p / f['path']) == f['sha'] for f in files)
    stem, dot = (Path(top).stem, Path(top).suffix) if len(files) == 1 else (top, '')
    for k in range(1, 10000):
        p = place / (f'{stem}{dot}' if k == 1 else f'{stem} ({k}){dot}')
        if not os.path.lexists(p):
            return p, False
        if same(p):
            return p, True
    raise OSError('too many files with that name')


def save(cfg, saving, s):
    """Put finished files in the folder the dashboard names. With no files, only see whether the folder works."""
    tmp, out = None, {'name': cfg['name'], 'what': s['what'], 'at': s['at']}

    def keep_trying(fn):
        wait, hurt = 1, 0
        while True:
            try:
                if fn() is not False:
                    return
                hurt += 1
                if hurt == 5:
                    raise OSError('the file keeps arriving damaged')
            except urllib.error.HTTPError as e:
                if e.code < 500:
                    raise
            except (urllib.error.URLError, ConnectionError, socket.timeout):
                pass
            time.sleep(wait)
            wait = min(30, wait * 2)

    def fetch(n, f):
        dest, h = tmp / f['path'], hashlib.sha256()
        if tmp.resolve() not in dest.resolve().parents:
            raise OSError('that file name is not allowed')
        dest.parent.mkdir(parents=True, exist_ok=True)
        with call(cfg, 'GET', '/api/machine/save?' + urlencode({'what': s['what'], 'name': cfg['name'], 'at': repr(s['at']), 'n': n}), timeout=60) as r, open(dest, 'wb') as o:
            while c := r.read(1 << 20):
                o.write(c)
                h.update(c)
        return h.hexdigest() == f['sha']
    try:
        folder = Path(s['folder']).expanduser()
        if not folder.is_absolute():
            raise OSError('that is not a whole folder name on this kind of computer')
        folder.mkdir(parents=True, exist_ok=True)
        folder = folder.resolve()
        if s['files']:
            place = folder / s['project']
            place.mkdir(exist_ok=True)
            for old in place.glob(f".gridopia-{s['what']}-*"):   # cut off last time
                shutil.rmtree(old, ignore_errors=True)
            target, there = free_name(place, s['top'], s['files'])
            if not there:
                size, free = sum(f['size'] for f in s['files']), shutil.disk_usage(place).free
                if free - size < 2 << 30:
                    raise OSError(f'not enough space: it needs {size / 1e9:.1f} GB and only {free / 1e9:.1f} GB is free')
                tmp = place / f".gridopia-{s['what']}-{uuid.uuid4().hex[:8]}"
                tmp.mkdir()
                for n, f in enumerate(s['files']):
                    keep_trying(lambda: fetch(n, f))
                target, there = free_name(place, s['top'], s['files'])   # something may have turned up meanwhile
                for k in range(10 if not there else 0):
                    try:
                        os.rename(tmp / s['files'][0]['path'] if len(s['files']) == 1 else tmp, target)
                        break
                    except PermissionError:   # on Windows a virus scanner may still be reading it
                        if k == 9:
                            raise
                        time.sleep(.5)
            out.update(ok=True, place=str(target))
        else:
            tmp = folder / f'.gridopia-try-{uuid.uuid4().hex[:8]}'
            tmp.mkdir()
            (tmp / 'x').write_text('x')
            out.update(ok=True, place=str(folder))
    except urllib.error.HTTPError as e:
        out['why'] = problem(e)
    except PermissionError:
        out['why'] = 'this computer does not let Gridopia write there.' + (' On a Mac, a folder of its own such as ~/Gridopia works best, since Desktop, Documents, Downloads and other drives need your permission first' if MAC else '')
    except (OSError, ValueError, RuntimeError) as e:
        out['why'] = getattr(e, 'strerror', None) or str(e)
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
    try:
        keep_trying(lambda: post(cfg, '/api/machine/saved', out))
    except OSError:
        pass   # called off meanwhile
    if s['files']:
        print(f"saved {out['place']}" if out.get('ok') else f"could not save {s['top']}: {out.get('why')}", flush=True)
    saving.discard(s['what'])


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
        self.frozen, self.icy = [], threading.Lock()   # programs of this job that are paused

    def text(self):
        with self.lock:
            return ''.join(self.tail)[-20000:]

    def report(self):
        p = (self.sent / self.size if self.size else 0) if self.stage == 'pub' else self.prog.p
        return {'id': self.spec['id'], 'try': self.spec['try'], 'p': p, 'sent': self.sent, 'size': self.size, 'tail': self.text(), 'held': bool(self.frozen)}

    def pause(self, on):
        """Freeze the job while somebody uses this computer, or let it go on. Called again and again, to catch programs it just started."""
        with self.icy:
            if on and self.proc and self.stage == 'run' and self.proc.poll() is None and not self.halt.is_set() and not self.spec.get('light'):
                self.frozen += [p for p in family(self.proc.pid) if p not in self.frozen and freeze(p, True)]
            elif self.frozen and not on:
                for p in self.frozen[::-1]:
                    freeze(p, False)
                self.frozen = []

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
        self.pause(False)   # a frozen program can't tidy up after itself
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
    """Start the reporter by itself from now on, or stop doing so. It runs from its own copy in the settings folder."""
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
        unit, ctl = Path.home() / f'.config/systemd/user/{LABEL}.service', ['systemctl', '--user']
        if not on:
            subprocess.run([*ctl, 'disable', '--now', unit.name], capture_output=True)
            unit.unlink(missing_ok=True)
            return print('It no longer starts by itself, and the background reporter is stopped.')
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.write_text(f'[Unit]\nDescription=Gridopia reporter\n\n[Service]\nExecStart="{sys.executable}" "{copy}" --background --home "{home}"\nEnvironment="PATH={os.environ["PATH"]}"\nRestart=on-failure\nRestartSec=5\n\n[Install]\nWantedBy=default.target\n')
        subprocess.run([*ctl, 'daemon-reload'], capture_output=True)
        subprocess.run([*ctl, 'enable', unit.name], capture_output=True)
        p = subprocess.run([*ctl, 'restart', unit.name], capture_output=True, text=True)
        if p.returncode:
            sys.exit(f'Linux would not start it: {p.stderr.strip()}\nThe README has a system service you can use instead.')
        subprocess.run(['loginctl', 'enable-linger'], capture_output=True)
        if 'yes' not in output('loginctl', 'show-user', str(os.getuid()), '-p', 'Linger'):
            print('It will stop when you sign out. To keep it running, and start it at boot: sudo loginctl enable-linger $USER')
    print(f'It is running in the background now and starts by itself from here on. What it does is in {home / "agent.log"}')


# ---- updates
VERSION = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def update(cfg, want):
    """Swap this file for the server's newer one, but only once that one is known to start here."""
    me = Path(__file__).resolve()
    if hashlib.sha256(me.read_bytes()).hexdigest() == want:   # the file is new already, only what runs is old
        return
    with call(cfg, 'GET', '/agent.py') as r:
        new = r.read()
    if hashlib.sha256(new).hexdigest() != want:
        raise OSError('the download was damaged')
    tmp = me.with_name(me.name + '.new')
    try:
        tmp.write_bytes(new)
        p = subprocess.run([sys.executable, str(tmp), '--check'], capture_output=True, text=True, timeout=60, **QUIET)
        if p.returncode or p.stdout.strip() != want:
            raise OSError('the new version does not start here: ' + ((p.stderr or p.stdout).strip().splitlines() or ['no reason given'])[-1][:200])
        shutil.copyfile(me, me.with_name(me.name + '.old'))
        os.replace(tmp, me)
    finally:
        tmp.unlink(missing_ok=True)


def restart(lock, background):
    """Start again from the file on disk, with the same settings."""
    print('Restarting with the new version.', flush=True)
    args = [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]]
    if not WIN:
        os.execv(sys.executable, args)
    if background:
        subprocess.Popen(args, creationflags=0x208, close_fds=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os._exit(0)
    lock.close()   # the new one runs in this same window
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    os._exit(subprocess.call(args))


# ---- setup and main loop
def settings():
    a = argparse.ArgumentParser(description='Gridopia reporter')
    a.add_argument('--server', help='address the server printed, such as http://100.64.0.1:8420')
    a.add_argument('--name', help='what to call this machine (default: its own name)')
    a.add_argument('--takes', help='job kinds it accepts, such as cpu,metal or cpu,optix or cpu,hip (default: worked out)')
    a.add_argument('--slots', type=int, help='jobs to run at once (default: 1)')
    a.add_argument('--agents', choices=('on', 'off'), help='show the AI agents working on this machine in the dashboard (default: on)')
    a.add_argument('--home', default=str(Path.home() / '.gridopia'), help='where settings and job folders are kept')
    a.add_argument('--startup', choices=('on', 'off'), help='start by itself from now on, with no window')
    a.add_argument('--join', metavar='CODE', help='the one-time code from Connect a machine in the dashboard. Also turns on --startup')
    a.add_argument('--check', action='store_true', help=argparse.SUPPRESS)
    a.add_argument('--background', action='store_true', help=argparse.SUPPRESS)
    a = a.parse_args()
    if a.check:   # an older version asks whether this one works here
        away_time(), detect(), print(VERSION)
        sys.exit()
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
    if a.join:
        try:
            c['key'] = post({**c, 'key': ''}, '/api/join', {'code': a.join, 'name': c['name'], 'uid': c['uid']})['key']
        except OSError as e:
            sys.exit(f'Could not join: {problem(e)}')
        a.startup = a.startup or 'on'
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
        log = home / 'agent.log'
        size = log.stat().st_size if log.exists() else 0
        startup(a.startup == 'on', home)
        for _ in range(40 if a.join else 0):
            new = log.read_bytes() if log.exists() else b''
            if b'Connected to' in new[size if len(new) >= size else 0:]:
                return print(f"{cfg['name']} is connected. You can close this window and delete the agent.py you downloaded.")
            time.sleep(.5)
        if a.join:
            print('It has not connected yet. If Gridopia already runs in another window here, close that one and this takes over.')
        return
    lock = only_one(home, a.background)
    if not lock:
        sys.exit('Gridopia is already running on this machine, so there is nothing to start. Changed settings apply the next time it starts.')
    find_blender()
    work = home / 'work'
    work.mkdir(exist_ok=True)
    cfg['lock'] = lock_works(home)
    load, jobs, thinking, saving, scratch, ok, t = Load(cfg['takes'], cfg.get('agents', True)), {}, set(), set(), 0, None, 0
    threading.Thread(target=load.loop, daemon=True).start()

    try:   # programs an earlier reporter paused and then could not wake, because it was cut off
        for p in json.loads((home / 'paused.json').read_text()):
            freeze(int(p), False)
        (home / 'paused.json').unlink()
    except (OSError, ValueError, TypeError):
        pass
    me = Path(__file__).resolve()
    version, care, resting, trouble = me.stat().st_mtime, 0, False, ''

    def quit_(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, quit_)
    if hasattr(signal, 'SIGHUP'):
        signal.signal(signal.SIGHUP, quit_)

    def about(**k):
        d = shutil.disk_usage(work)
        gpu = load.gpu is not None and load.gpu >= load.cpu and cfg['takes'] != ['CPU']
        return {'name': cfg['name'], 'uid': cfg['uid'], 'takes': cfg['takes'], 'slots': cfg['slots'], 'os': platform.system(), 'util': load.gpu if gpu else load.cpu,
                'what': 'Graphics' if gpu else 'Cores', 'disk': [d.total - d.free, d.total], 'scratch': scratch, 'facts': {**load.facts, 'ram': load.ram, 'lock': cfg['lock'], 'away': away_time(), 'version': VERSION, 'models': load.models, 'cpu': load.cpu, 'gpu_use': load.gpu, 'temp': load.temp, 'chip': load.chip}, 'agents': load.agents, **k}
    idle = lambda: [d for d in work.iterdir() if d not in [j.dir for j in jobs.values()]]
    print(f"{cfg['name']} takes {', '.join(cfg['takes'])} jobs, {cfg['slots']} at a time. Press Ctrl-C to stop.", flush=True)
    try:
        while True:
            for i in [i for i, j in jobs.items() if j.over]:
                del jobs[i]
            if time.time() - t > 60:
                scratch, t = sum(map(size_of, idle())), time.time()
            gone = away_time() if care else None   # decided here, so it works without the server too
            rest = gone is not None and gone < care
            for j in list(jobs.values()):
                j.pause(rest)
            if rest != resting:
                print('Somebody is using this computer, so its jobs pause.' if rest else 'Nobody is using this computer, so its jobs go on.', flush=True)
                resting = rest
            ice = [p for j in jobs.values() for p in j.frozen]
            if ice:
                (home / 'paused.json').write_text(json.dumps(ice))
            else:
                (home / 'paused.json').unlink(missing_ok=True)
            try:
                r = post(cfg, '/api/machine/poll', about(jobs=[j.report() for j in jobs.values()], thinking=list(thinking), saving=list(saving), trouble=trouble))
                care, trouble = r.get('care') or 0, ''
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
                for s in r.get('save') or []:
                    if s['what'] not in saving:
                        saving.add(s['what'])
                        threading.Thread(target=save, args=(cfg, saving, s), daemon=True).start()
                if r.get('update') and not jobs and not thinking and not saving:
                    try:
                        update(cfg, r['update'])
                    except (OSError, subprocess.SubprocessError) as e:
                        trouble = f'Could not update: {problem(e)}'[:300]
                        print(trouble, flush=True)
                    else:
                        load.quit()
                        restart(lock, a.background)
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
            new = me.stat().st_mtime if a.background and not jobs and not thinking and not saving and me.exists() else version
            if new != version and time.time() - new > 5:   # a newer copy was put here: let it take over
                load.quit()
                restart(lock, a.background)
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
