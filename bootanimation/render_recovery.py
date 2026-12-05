# Vmax
# Recovery copy of render.py: -- [output pattern] [start-end | f1,f2,...]
import sys
import bpy

args = sys.argv[sys.argv.index('--') + 1:] if '--' in sys.argv else []
pattern = args[0] if args else '//render/recovery/loop#####'
spec = args[1] if len(args) > 1 else '0-29'
if '#####' not in pattern:
    raise ValueError('Use ##### for the five-digit recovery frame number')
if '-' in spec:
    first, last = map(int, spec.split('-'))
    frames = list(range(first, last + 1))
else:
    frames = list(map(int, spec.split(',')))
if not frames or any(frame < 0 or frame > 29 for frame in frames):
    raise ValueError('Recovery frames must be within 0-29')

scene = bpy.context.scene
if (scene.frame_start, scene.frame_end, scene.render.resolution_x,
        scene.render.resolution_y, scene.render.fps) != (0, 29, 800, 800, 30):
    raise ValueError('Open vmax_recoveryanim.blend with its 30-frame, 800x800, 30 fps setup')
preferences = bpy.context.preferences.addons['cycles'].preferences
preferences.compute_device_type = 'OPTIX'
preferences.refresh_devices()
for device in preferences.devices:
    device.use = device.type == 'OPTIX'
    print('DEVICE', device.type, device.name, device.use)
scene.cycles.device = 'GPU'
scene.render.resolution_percentage = 100
scene.render.use_motion_blur = True
scene.render.motion_blur_shutter = 0.5  # 180-degree shutter: 1/60 second at 30 fps.
scene.render.image_settings.file_format = 'PNG'
scene.render.image_settings.color_mode = 'RGB'
scene.render.image_settings.color_depth = '8'
for frame in frames:
    scene.frame_set(frame)
    scene.render.filepath = pattern.replace('#####', f'{frame:05d}')
    bpy.ops.render.render(write_still=True)
