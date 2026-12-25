"""Runs inside Blender on the machines, for "Render a scene". The words after "--" say what to do:

  check           look at the scene and write out/scene.json, without rendering
  piece [cpu]     get the scene ready. Blender's own -s, -e and -a then render the frames
  join FPS NAME   make out/NAME.mp4 from frames/*.png
"""
import json, os, sys, time
from pathlib import Path

import bpy

OUT = Path(os.environ.get('GRIDOPIA_OUT') or 'out')
VERSION = bpy.app.version_string


def outside_files():
    """Files the scene needs that are not packed into it. They can't travel with it."""
    names = set()
    for p in bpy.utils.blend_paths(absolute=False, packed=False, local=False):
        q = p.replace('\\', '/')
        if q and not q.startswith('<') and '/datafiles/' not in q:   # Blender brings its own
            names.add(q.rstrip('/').rsplit('/', 1)[-1])
    return sorted(names)


def unbaked(scene):
    """Physics that is worked out frame by frame, so it would jump where one machine takes over from another."""
    found = set()
    if scene.rigidbody_world and scene.rigidbody_world.enabled and not scene.rigidbody_world.point_cache.is_baked:
        found.add('rigid bodies')
    for o in scene.objects:
        if o.hide_render:
            continue
        for m in o.modifiers:
            if not m.show_render:
                continue
            if m.type in ('CLOTH', 'SOFT_BODY') and not m.point_cache.is_baked:
                found.add(m.type.replace('_', ' ').lower())
            elif m.type == 'FLUID' and m.fluid_type == 'DOMAIN':
                found.add('fluid or smoke')
            elif m.type == 'DYNAMIC_PAINT' and m.canvas_settings:
                found.add('dynamic paint')
            elif m.type == 'PARTICLE_SYSTEM':
                s = m.particle_system
                if s.settings.type == 'EMITTER' and not s.point_cache.is_baked:
                    found.add('particles')
            elif m.type == 'NODES' and m.node_group and simulates(m.node_group, set()):
                bakes = getattr(m, 'bakes', None)
                if not bakes or getattr(m, 'bake_target', '') != 'PACKED':
                    found.add('a simulation in geometry nodes')
    return sorted(found)


def simulates(tree, seen):
    if tree.name in seen:
        return False
    seen.add(tree.name)
    return any(n.type == 'SIMULATION_OUTPUT' or n.type == 'GROUP' and n.node_tree and simulates(n.node_tree, seen) for n in tree.nodes)


def strips(scene):
    e = scene.sequence_editor
    return list(getattr(e, 'strips_all', None) or getattr(e, 'sequences_all', None) or []) if e else []


def check():
    s = bpy.context.scene
    r, k = s.render, strips(s)
    shows = r.use_sequencer and any(x.type != 'SOUND' for x in k)
    info = {'start': s.frame_start, 'end': s.frame_end, 'fps': round(r.fps / r.fps_base, 3), 'engine': r.engine, 'blender': VERSION, 'saved': '.'.join(map(str, bpy.data.version[:2])),
            'size': [r.resolution_x * r.resolution_percentage // 100, r.resolution_y * r.resolution_percentage // 100],
            'camera': bool(s.camera or shows or any(m.camera for m in s.timeline_markers)),
            'outside': outside_files(), 'unbaked': unbaked(s), 'scripts': bool(getattr(bpy.app, 'autoexec_fail', False)),
            'sound': any(x.type == 'SOUND' for x in k) or any(o.type == 'SPEAKER' for o in s.objects)}
    OUT.mkdir(exist_ok=True)
    (OUT / 'scene.json').write_text(json.dumps(info))
    print('Checked the scene:', json.dumps(info), flush=True)


def graphics(scene):
    """Use the graphics card for Cycles if there is one, and say which. Other engines pick for themselves."""
    if scene.render.engine != 'CYCLES':
        return ''
    try:
        p = bpy.context.preferences.addons['cycles'].preferences
        for kind in ('OPTIX', 'CUDA', 'HIP', 'METAL', 'ONEAPI'):
            try:
                p.compute_device_type = kind
            except TypeError:   # not on this system
                continue
            p.get_devices()
            cards = [d for d in p.devices if d.type == kind]
            if cards:
                for d in p.devices:
                    d.use = d.type == kind
                scene.cycles.device = 'GPU'
                return cards[0].name
    except Exception as e:
        print('Could not set up the graphics card:', e, flush=True)
    return processor(scene)


def processor(scene):
    if scene.render.engine != 'CYCLES':
        return ''
    scene.cycles.device = 'CPU'
    return 'processor'


def piece(*a):
    s = bpy.context.scene
    on = processor(s) if 'cpu' in a else graphics(s)
    r = s.render
    as_png(s, 'RGBA' if r.film_transparent else 'RGB')
    r.use_file_extension = r.use_overwrite = True
    r.use_placeholder = False
    s.frame_step = 1
    if hasattr(r, 'use_multiview'):
        r.use_multiview = False
    at = [time.time()]
    took = []

    def wrote(*_):
        took.append(time.time() - at[0])
        at[0] = time.time()
        # The first frame also loads the scene, so later ones say more about the pace.
        pace = sum(took[1:]) / len(took[1:]) if len(took) > 1 else took[0]
        print('PIECE', json.dumps({'secs': round(pace, 3), 'frames': len(took), 'on': on, 'blender': VERSION}), flush=True)
    bpy.app.handlers.render_init.append(lambda *_: at.__setitem__(0, time.time()) if not took else None)
    bpy.app.handlers.render_write.append(wrote)


def as_png(scene, color):
    i = scene.render.image_settings
    if hasattr(i, 'media_type'):   # Blender 5
        i.media_type = 'IMAGE'
    i.file_format, i.color_mode, i.color_depth = 'PNG', color, '8'


def join(fps, name):
    files = sorted(Path('frames').resolve().glob('*.png'))
    if not files:
        sys.exit('There are no frames to join')
    s = bpy.context.scene
    img = bpy.data.images.load(str(files[0]))
    w, h = img.size
    r = s.render
    r.resolution_x, r.resolution_y, r.resolution_percentage = w // 2 * 2, h // 2 * 2, 100   # this kind of video needs even sizes
    r.pixel_aspect_x = r.pixel_aspect_y = 1
    whole = max(1, round(float(fps)))
    r.fps, r.fps_base = whole, whole / float(fps)
    s.view_settings.view_transform = 'Standard'   # the frames already have their final colors
    s.view_settings.look = 'None'
    s.view_settings.exposure, s.view_settings.gamma = 0, 1
    s.sequencer_colorspace_settings.name = 'sRGB'
    e = s.sequence_editor_create()
    all_strips = getattr(e, 'strips', None)
    all_strips = e.sequences if all_strips is None else all_strips
    strip = all_strips.new_image(name='frames', filepath=str(files[0]), channel=1, frame_start=1, fit_method='ORIGINAL')
    for f in files[1:]:
        strip.elements.append(f.name)
    if hasattr(strip.transform, 'filter'):
        strip.transform.filter = 'NEAREST'   # an odd size sits half a pixel off, which would blur
    s.frame_start, s.frame_end, s.frame_step = 1, len(files), 1
    r.use_sequencer, r.use_compositing = True, False
    i = r.image_settings
    if hasattr(i, 'media_type'):
        i.media_type = 'VIDEO'
    i.file_format = 'FFMPEG'
    i.color_mode = 'RGB'
    f = r.ffmpeg
    f.format, f.codec, f.constant_rate_factor, f.ffmpeg_preset, f.gopsize = 'MPEG4', 'H264', 'PERC_LOSSLESS', 'GOOD', max(1, whole // 2)
    f.audio_codec = 'NONE'
    r.use_file_extension = False
    OUT.mkdir(exist_ok=True)
    to = OUT.resolve() / f'{name}.mp4'
    r.filepath = str(to)
    n = [0]

    def wrote(*_):
        n[0] += 1
        if n[0] % 10 == 0 or n[0] == len(files):
            print(f'PROGRESS {n[0] / len(files):.3f}', flush=True)
    bpy.app.handlers.render_post.append(wrote)
    bpy.ops.render.render(animation=True)
    if not to.exists() or to.stat().st_size < 100:
        sys.exit('Blender did not write the video')
    print(f'Joined {len(files)} frames, {w} x {h}, {fps} a second', flush=True)


if __name__ == '__main__':
    args = sys.argv[sys.argv.index('--') + 1:]
    {'check': check, 'piece': piece, 'join': join}[args[0]](*args[1:])
