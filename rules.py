"""What a job may do without asking. Applies to jobs an AI sends, and to ones you mark "be careful with this".

The lock on each machine is what really stops a command: it can write only in its own folder, can't reach the internet
and can't read personal files. Reading the command, as done here, only decides when to ask you first.
"""
import hashlib, json, re

_START = r'(?:^|[\s;&|(`"\'])'
RISKS = (
    ('installs software', re.compile(_START + r'(?:(?:pip3?|npm|pnpm|yarn|bun|brew|apt|apt-get|dnf|snap|winget|choco|scoop|gem|cargo|uv)\s+(?:\S+\s+)?(?:install|add|i|ci|upgrade)\b|npx\s|msiexec\b)', re.I)),
    ('sends or fetches something over the internet', re.compile(_START + r'(?:curl|wget|ssh|scp|sftp|rsync|ftp|nc|ncat|rclone|gsutil|aws|gh|tailscale|sendmail|iwr|irm|Invoke-WebRequest|Invoke-RestMethod|Start-BitsTransfer)(?:\.exe)?\s|\bgit\s+(?:push|pull|fetch|clone)\b', re.I)),
    ('changes system settings', re.compile(_START + r'(?:sudo|su|systemctl|launchctl|crontab|schtasks|reg|setx|netsh|sc|diskutil|mkfs\S*|dd|shutdown|reboot|defaults\s+write|osascript)(?:\.exe)?\s', re.I)),
    ('touches files outside its own folder', re.compile(r'(?:^|[\s"\'=(:<>])(?:~[/\\]|\.\.(?:[/\\]|\s|$)|/(?:Users|home|root|etc|var|tmp|Volumes|mnt|media|srv|Library|Applications)\b|[A-Za-z]:[\\/]|%(?:USERPROFILE|APPDATA|LOCALAPPDATA|TEMP|HOMEPATH)%|\$\{?HOME\b|\$env:)', re.I)),
)
_URL = re.compile(r'https?://', re.I)

_WORD = r'(?:"[^"$`\\%!^&|<>]+"|[A-Za-z0-9_.,/#-]+)'
_BLENDER = re.compile(rf'blender (?:-Y )?-b (?P<file>{_WORD})(?P<rest>(?: (?:-o|-F|-E|-s|-e|-j|-f|-t) {_WORD})*(?: -a)?(?: -- --cycles-device [A-Za-z+]+)?)')


def risks(cmd, scripts=()):
    """Plain reasons to ask first. scripts is [(name, text)] for the readable files sent along."""
    found = [why for why, r in RISKS if r.search(cmd)]
    if _URL.search(cmd) and RISKS[1][0] not in found:
        found.append(RISKS[1][0])
    for name, text in scripts:
        found += [f'{why} ({name})' for why, r in RISKS if r.search(text) and why not in found]
    return found


def blender_render(cmd, names):
    """The command, with scripts inside the scene turned off, if it is a plain render of an attached scene. Otherwise None."""
    m = _BLENDER.fullmatch(' '.join(cmd.split()))
    if not m or m['file'].strip('"') not in names:
        return None
    out = re.findall(rf' -o ({_WORD})', m['rest'])
    if len(out) != 1 or not out[0].strip('"').startswith('out/') or '..' in out[0]:
        return None
    return f"blender -Y -b {m['file']}{m['rest']}"


# A scene can name other files to write, or carry a line-drawing script, even with its scripts turned off. This takes both out of
# the copy in memory before anything is drawn. If it can't, Blender stops.
_CLEAN = ("import bpy; T=[*bpy.data.node_groups, *[t for t in [getattr(s, 'node_tree', None) for s in bpy.data.scenes] if t]]; "
          "[t.nodes.remove(n) for t in T for n in list(t.nodes) if n.bl_idname == 'CompositorNodeOutputFile']; "
          "[setattr(v, 'use_freestyle', False) for s in bpy.data.scenes for v in s.view_layers if v.freestyle_settings.mode == 'SCRIPT']")


def lone_render(cmd, names):
    """For a project whose renders you trust: the command for a machine that can't lock it in, if all it does is draw one attached scene.
    Nothing else may come along, because Windows would run a program called blender.exe from the job's own folder. Otherwise None."""
    safe = blender_render(cmd, names)
    if not safe or len(names) != 1 or not names[0].lower().endswith('.blend'):
        return None
    m = _BLENDER.fullmatch(' '.join(cmd.split()))
    return f'blender -Y -b {m["file"]} --python-exit-code 1 --python-expr "{_CLEAN}"{m["rest"]}'


def same(project, cmd, files):
    """One exact command with exactly these files, in one project."""
    return hashlib.sha256(json.dumps([project, cmd, sorted((f['name'], f['sha']) for f in files)]).encode()).hexdigest()
