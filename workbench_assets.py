"""Small image helpers for the desktop workbench."""
from functools import lru_cache
from pathlib import Path

import customtkinter as ctk
from PIL import Image, ImageOps


ASSETS = Path(__file__).resolve().parent / 'assets' / 'workbench'
FONT = 'Microsoft YaHei UI'


@lru_cache(maxsize=48)
def _lucide_images(name, colors=('#544980', '#BDB4E7')):
    with Image.open(ASSETS / f'{name}.png') as original:
        mask = original.convert('RGBA').getchannel('A')
    images = []
    for color in colors:
        image = Image.new('RGBA', mask.size, color)
        image.putalpha(mask)
        images.append(image)
    return tuple(images)


def lucide(name, size=18, colors=('#544980', '#BDB4E7')):
    # PhotoImages belong to their Tcl interpreter, so keep only PIL data cached.
    light, dark = _lucide_images(name, colors)
    return ctk.CTkImage(light_image=light, dark_image=dark, size=(size, size))


def map_thumbnail(map_path, size=(216, 144)):
    """Return a padded thumbnail from disk or None, preserving the source ratio."""
    if not map_path:
        return None
    try:
        with Image.open(Path(map_path) / 'icon.png', formats=('PNG',)) as source:
            if source.width * source.height > 16_000_000:
                return None
            image = ImageOps.contain(source.convert('RGBA'), size, Image.Resampling.LANCZOS)
        canvas = Image.new('RGBA', size)
        canvas.alpha_composite(image, ((size[0] - image.width) // 2, (size[1] - image.height) // 2))
        return canvas
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
