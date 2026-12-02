# SPDX-FileCopyrightText: 2026 Rafael Rueda
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import functools
import io
import os
from typing import Callable

import cairo
from gi.repository import GdkPixbuf, Gio, GLib, Gtk

from . import jxl
from .background import run_in_background
from .document import MAX_SIZE, Document, Layer, flatten, new_surface
from .i18n import _
from .pixbufs import pixbuf_from_surface, surface_from_pixbuf
from .openraster import OpenRasterError, read_openraster, write_openraster

EXTENSION_FORMATS = {
    ".png": "png",
    ".jpg": "jpeg",
    ".jpeg": "jpeg",
    ".jxl": "jxl",
    ".bmp": "bmp",
    ".tiff": "tiff",
    ".tif": "tiff",
    ".webp": "webp",
    ".ico": "ico",
    ".ora": "ora",
}
# The one format that keeps the layers; the rest get the picture as it shows.
LAYERED_FORMAT = "ora"
FLATTEN_FORMATS = {"jpeg", "bmp"}
# The formats that ask how good a file to make.
QUALITY_FORMATS = {"jpeg", "jxl"}
# Readable image types, for the Open dialog and the desktop file. GIF and ICO
# open like the rest; GIF just cannot be written back. JPEG XL needs a reader
# GdkPixbuf may not have, which readable_mime_types() leaves it out without.
OPEN_MIME_TYPES = (
    "image/png",
    "image/jpeg",
    "image/jxl",
    "image/bmp",
    "image/tiff",
    "image/webp",
    "image/gif",
    "image/vnd.microsoft.icon",
    "image/openraster",
)
# The ICO format stores its size in a byte, where 0 means 256.
ICO_MAX_SIZE = 256
DEFAULT_EXTENSION = ".png"
LAYERED_EXTENSION = ".ora"
LOAD_CHUNK = 64 * 1024
# No image that fits on a canvas is anywhere near this big; an uncompressed
# 8192 × 8192 TIFF, the worst case Tempera can hold, is about 256 MB.
MAX_FILE_BYTES = 512 * 1024 * 1024
# How a JPEG XL file starts: bare, or in its container.
JXL_SIGNATURES = (b"\xff\x0a", b"\x00\x00\x00\x0cJXL \r\n\x87\n")


@functools.cache
def reads_jxl() -> bool:
    """Whether GdkPixbuf has a reader for JPEG XL: through glycin, as GNOME and
    the Flatpak have it, or libjxl's own loader. Not every system has either."""
    return any(
        each.get_name() == "jxl" or "image/jxl" in each.get_mime_types()
        for each in GdkPixbuf.Pixbuf.get_formats()
    )


def _unreadable_jxl(start: bytes) -> bool:
    return start.startswith(JXL_SIGNATURES) and not reads_jxl()


def readable_mime_types() -> tuple[str, ...]:
    """The image types this system can open, for the Open dialog."""
    return tuple(each for each in OPEN_MIME_TYPES if each != "image/jxl" or reads_jxl())


def _filter_formats() -> dict[str, tuple[str, str]]:
    """The formats a file dialog names: each one's filter name and type."""
    return {
        "png": (_("PNG image"), "image/png"),
        "jpeg": (_("JPEG image"), "image/jpeg"),
        "jxl": (_("JPEG XL image"), "image/jxl"),
        LAYERED_FORMAT: (_("OpenRaster image, with layers"), "image/openraster"),
    }


def image_filters(layered_only: bool = False, saving: bool = False) -> Gio.ListStore:
    """What a file dialog offers to show: every image, or with `layered_only`
    the ones that keep layers first. When `saving`, a format that cannot be
    written is not offered."""
    store = Gio.ListStore.new(Gtk.FileFilter)

    if not layered_only:
        images = Gtk.FileFilter(name=_("Images"))
        for mime in readable_mime_types():
            images.add_mime_type(mime)
        store.append(images)

    for image_format, (name, mime) in _filter_formats().items():
        if layered_only and image_format != LAYERED_FORMAT:
            continue
        if saving and image_format == "jxl" and not jxl.available():
            continue
        each = Gtk.FileFilter(name=name)
        each.add_mime_type(mime)
        store.append(each)

    every = Gtk.FileFilter(name=_("All files"))
    every.add_pattern("*")
    store.append(every)
    return store


def format_of_filter(chosen: Gtk.FileFilter | None) -> str | None:
    """The format a file dialog's filter stands for, or None for one that is not a
    single format: then the name of the file decides."""
    if chosen is None:
        return None
    for image_format, (name, _mime) in _filter_formats().items():
        if name == chosen.get_name():
            return image_format
    return None


def image_error(message: str) -> GLib.Error:
    """A failure to read or write an image, raised the way GdkPixbuf reports its own."""
    return GLib.Error.new_literal(Gio.io_error_quark(), message, Gio.IOErrorEnum.FAILED)


def fits(width: int, height: int) -> bool:
    return width <= MAX_SIZE and height <= MAX_SIZE


def check_image_size(width: int, height: int) -> None:
    """Refuse an image bigger than a canvas can be, before its pixels are copied."""
    if not fits(width, height):
        # Short enough for a toast at the window's default width.
        raise image_error(
            _("Too large at {width} × {height} px (the limit is {limit})").format(
                width=width, height=height, limit=MAX_SIZE
            )
        )


def check_readable(file: Gio.File) -> None:
    """Refuse anything that is not an ordinary local file of a sensible size.

    Reading from a named pipe or a device such as /dev/zero would otherwise
    never finish, hanging the app with no way out.
    """
    if file.get_path() is None:
        # Tempera stays offline, so a web or network address is never fetched.
        raise image_error(
            _("“{name}” is not a file on this computer").format(name=file.get_basename())
        )

    info = file.query_info(
        "standard::type,standard::size", Gio.FileQueryInfoFlags.NONE, None
    )
    if info.get_file_type() != Gio.FileType.REGULAR:
        raise image_error(
            _("“{name}” is not an ordinary file").format(name=file.get_basename())
        )
    size = info.get_size()
    if size > MAX_FILE_BYTES:
        limit = MAX_FILE_BYTES // (1024 * 1024)
        raise image_error(
            _("Too big at {size} MB (the limit is {limit} MB)").format(
                size=size // (1024 * 1024), limit=limit
            )
        )


def is_openraster(file: Gio.File) -> bool:
    """Whether a file holds layers as OpenRaster: by its first bytes, which say so,
    or else by its name."""
    if os.path.splitext(file.get_basename())[1].lower() == ".ora":
        return True
    stream = file.read(None)
    try:
        start = stream.read_bytes(64, None).get_data()
    finally:
        stream.close(None)
    # A zip whose first member, stored as it is, is named "mimetype" and says so.
    return start[:4] == b"PK\x03\x04" and start[30:54] == b"mimetypeimage/openraster"


def _read_layers(file: Gio.File, lost: list[str] | None = None) -> list[Layer]:
    try:
        with open(file.get_path(), "rb") as stream:
            _width, _height, layers = read_openraster(stream, lost)
    except OpenRasterError as error:
        raise image_error(str(error)) from None
    except OSError as error:
        raise image_error(error.strerror or str(error)) from None
    except MemoryError:
        raise image_error(_("There is not enough memory to open the image")) from None
    return layers


def load_layers(file: Gio.File, lost: list[str] | None = None) -> list[Layer]:
    """The layers of an image file, bottom first: its own if it keeps them, or one
    of the picture. Raises GLib.Error when it cannot be read.

    `lost` is given the names of what the file holds that Tempera cannot, as
    read_openraster() tells them.
    """
    check_readable(file)
    if is_openraster(file):
        return _read_layers(file, lost)
    return [Layer(_decode(file), _("Background"))]


def load_surface(file: Gio.File) -> cairo.ImageSurface:
    """Decode an image file into a surface, raising GLib.Error when it cannot be.

    A file with layers comes as the picture it shows.
    """
    check_readable(file)
    if is_openraster(file):
        layers = _read_layers(file)
        surface = layers[0].surface
        return flatten(layers, 0, 0, surface.get_width(), surface.get_height())
    return _decode(file)


def _decode(file: Gio.File) -> cairo.ImageSurface:
    """Decode a flat image file, one GdkPixbuf can read.

    A small file can declare enormous dimensions, so the size is checked as soon
    as the loader has read the header rather than after decoding gigabytes.
    """
    declared = (0, 0)
    read_bytes = 0

    def on_size_prepared(loader, width, height):
        nonlocal declared
        declared = (width, height)
        if not fits(width, height):
            # The loader goes on to decode into whatever size is set here, so
            # shrink it to nothing rather than let it allocate the real thing.
            loader.set_size(1, 1)

    # Opened first: a loader that is never closed warns when it is freed.
    stream = file.read(None)
    loader = GdkPixbuf.PixbufLoader()
    loader.connect("size-prepared", on_size_prepared)
    try:
        while fits(*declared) and read_bytes <= MAX_FILE_BYTES:
            chunk = stream.read_bytes(LOAD_CHUNK, None)
            if chunk.get_size() == 0:
                break
            if read_bytes == 0 and _unreadable_jxl(chunk.get_data()):
                # Clearer than GdkPixbuf's "Unrecognized image file format".
                raise image_error(_("This system has no reader for JPEG XL images"))
            # A file can grow, or report a size it does not keep to.
            read_bytes += chunk.get_size()
            loader.write_bytes(chunk)
        loader.close()
    except GLib.Error:
        # Closing twice is harmless.
        try:
            loader.close()
        except GLib.Error:
            pass
        # Cutting a too-large image short is expected to upset the decoder.
        if fits(*declared):
            raise
    finally:
        stream.close(None)

    check_image_size(*declared)
    # Cameras and phones store a photo sideways and say which way up it goes;
    # ignoring that would open portrait photos lying on their side.
    return surface_from_pixbuf(loader.get_pixbuf().apply_embedded_orientation())


def load_document(file: Gio.File) -> Document:
    lost: list[str] = []
    document = Document(layers=load_layers(file, lost))
    document.file = file
    document.lost = tuple(lost)
    return document


def default_extension(layered: bool) -> str:
    """What a name gets when it needs one: OpenRaster for a picture with layers to keep."""
    return LAYERED_EXTENSION if layered else DEFAULT_EXTENSION


def with_format(file: Gio.File, image_format: str) -> Gio.File:
    """The file named for a format: an extension Tempera knows is replaced, and any
    other name is added to."""
    if EXTENSION_FORMATS.get(_extension(file)) == image_format:
        return file
    extension = next(key for key, value in EXTENSION_FORMATS.items() if value == image_format)
    name = file.get_basename()
    if _extension(file) in EXTENSION_FORMATS:
        name = os.path.splitext(name)[0]
    return file.get_parent().get_child(name + extension)


def picked_format(chosen: Gio.File, suggested: str, filter_format: str | None) -> str | None:
    """The format the save window asks for: the one picked in its list, unless the
    name was given another extension that Tempera writes.

    The window cannot change the name when a format is picked, so a name still
    ending as `suggested` did is taken to follow the list, while one typed with a
    different extension, such as "scan.tiff" with "PNG image" picked, is taken at
    its word rather than quietly saved as "scan.png".
    """
    if filter_format is None or format_for(chosen) is None:
        return filter_format
    if _extension(chosen) == os.path.splitext(suggested)[1].lower():
        return filter_format
    return None


def with_default_extension(
    file: Gio.File, layered: bool = False, chosen_format: str | None = None
) -> Gio.File:
    """The file to save to, in the `chosen_format` if one was picked in the dialog,
    else with .png added unless the name ends in a format Tempera writes.

    Otherwise a name without an extension, or with one such as .gif, would get
    PNG data under a name that says something else. A picture with layers gets
    .ora instead, which keeps them.
    """
    if chosen_format is not None:
        return with_format(file, chosen_format)
    if format_for(file) is not None:
        return file
    return file.get_parent().get_child(file.get_basename() + default_extension(layered))


def save_as_name(file: Gio.File | None, layered: bool = False) -> str:
    """The name Save As suggests for a file: its own, or as PNG if its format cannot be written.

    For a picture with layers, the name is kept but made OpenRaster, so the
    layers are kept too unless the user picks otherwise.
    """
    if file is None:
        return _("Untitled") + default_extension(layered)
    name = file.get_basename()
    if layered:
        return os.path.splitext(name)[0] + LAYERED_EXTENSION
    if format_for(file) is not None:
        return name
    return os.path.splitext(name)[0] + DEFAULT_EXTENSION


def export_name(file: Gio.File | None) -> str:
    """The name Export As suggests: the picture's own, as PNG."""
    name = file.get_basename() if file is not None else _("Untitled") + DEFAULT_EXTENSION
    return os.path.splitext(name)[0] + DEFAULT_EXTENSION


def _extension(file: Gio.File) -> str:
    # The name rather than the path, which a network location does not have.
    return os.path.splitext(file.get_basename())[1].lower()


def format_for(file: Gio.File) -> str | None:
    """The format a file's extension asks for, or None if Tempera cannot write it."""
    image_format = EXTENSION_FORMATS.get(_extension(file))
    if image_format == "jxl" and not jxl.available():
        return None
    return image_format


def image_to_save(document: Document, file: Gio.File) -> tuple[object, str]:
    """What to write and the format to write it in, or raise if it cannot be done.

    For OpenRaster that is copies of the layers; for PNG the picture as it
    shows, as a surface; and for the other formats, the same as a pixbuf.

    Taken on the main thread, before the encoding goes off to a worker: it is a
    copy, so painting on while the file is written cannot change what is saved.
    """
    image_format = format_for(file)
    if image_format is None:
        extension = os.path.splitext(file.get_basename())[1]
        raise image_error(
            _("Cannot save images as {extension}").format(extension=extension)
            if extension
            else _("Cannot save an image without a file extension")
        )
    if image_format == "ico" and max(document.width, document.height) > ICO_MAX_SIZE:
        raise image_error(
            _("ICO images can be at most {size} × {size} px").format(size=ICO_MAX_SIZE)
        )

    if image_format == LAYERED_FORMAT:
        layers = [layer.copy() for layer in document.layers]
        return (layers, document.width, document.height), image_format
    if image_format == "png":
        # Cairo writes this one itself: in half the time GdkPixbuf's encoder
        # takes for a photo, and without a second copy of it made here first.
        return document.flattened(), image_format
    if image_format in FLATTEN_FORMATS:
        # These formats have no alpha channel, so composite onto white first.
        flattened = new_surface(document.width, document.height)
        cr = cairo.Context(flattened)
        cr.set_source_surface(document.flattened(), 0, 0)
        cr.paint()
        with_alpha = pixbuf_from_surface(flattened)
        # These encoders reject an alpha channel outright, so drop it.
        pixbuf = GdkPixbuf.Pixbuf.new(
            GdkPixbuf.Colorspace.RGB, False, 8, document.width, document.height
        )
        pixbuf.fill(0xFFFFFFFF)
        with_alpha.composite(
            pixbuf, 0, 0, document.width, document.height,
            0, 0, 1, 1, GdkPixbuf.InterpType.NEAREST, 255,
        )
    else:
        pixbuf = document.to_pixbuf()
    return pixbuf, image_format


def encode_image(picture, image_format: str, quality: int) -> GLib.Bytes:
    """Encode what image_to_save() gave, in memory. Slow for a large picture, so worth a worker thread."""
    if image_format == LAYERED_FORMAT:
        stream = io.BytesIO()
        write_openraster(stream, *picture)
        return GLib.Bytes.new(stream.getvalue())
    if image_format == "png":
        stream = io.BytesIO()
        try:
            picture.write_to_png(stream)
        except (cairo.Error, MemoryError) as error:
            raise image_error(str(error)) from None
        return GLib.Bytes.new(stream.getvalue())
    pixbuf = picture
    if image_format == "jxl":
        data = jxl.encode(pixbuf, quality)
        if data is None:
            raise image_error(_("The picture could not be written as JPEG XL"))
        return GLib.Bytes.new(data)
    options = (["quality"], [str(quality)]) if image_format == "jpeg" else ([], [])
    _ok, data = pixbuf.save_to_bufferv(image_format, *options)
    return GLib.Bytes.new(data)


def save_document(document: Document, file: Gio.File, quality: int = 90) -> None:
    """Save now, in this thread. The window uses save_document_async instead."""
    picture, image_format = image_to_save(document, file)
    document.save_point()
    data = encode_image(picture, image_format, quality)
    # Encoded in memory first, then swapped in whole: writing straight to the
    # file would truncate the original before an encoder or a full disk failed.
    file.replace_contents(data.get_data(), None, False, Gio.FileCreateFlags.NONE, None)
    document.file = file
    document.mark_saved()


def load_surface_async(
    file: Gio.File,
    on_surface: Callable[[cairo.ImageSurface], None],
    on_error: Callable[[str], None],
) -> None:
    """Decode an image in the background, so a big or slow file does not freeze the window."""

    def done(result):
        if isinstance(result, GLib.Error):
            on_error(result.message)
        else:
            on_surface(result)

    run_in_background(lambda: load_surface(file), done)


def load_document_async(
    file: Gio.File,
    on_document: Callable[[Document], None],
    on_error: Callable[[str], None],
) -> None:
    def done(result):
        if isinstance(result, GLib.Error):
            on_error(result.message)
            return
        # Made here rather than in the worker: a document is only ever touched
        # on the UI thread.
        document = Document(layers=result)
        document.file = file
        document.lost = tuple(lost)
        on_document(document)

    lost: list[str] = []
    run_in_background(lambda: load_layers(file, lost), done)


def save_document_async(
    document: Document,
    file: Gio.File,
    on_saved: Callable[[], None],
    on_error: Callable[[str], None],
    quality: int = 90,
    copy: bool = False,
) -> None:
    """Encode in the background and write asynchronously, marking what was written as saved.

    As a `copy`, as an export writes, the picture keeps its own file, and
    whether it has changes that are not saved.
    """
    try:
        picture, image_format = image_to_save(document, file)
    except GLib.Error as error:
        on_error(error.message)
        return
    if not copy:
        document.save_point()

    def on_written(source, result):
        try:
            source.replace_contents_finish(result)
        except GLib.Error as error:
            on_error(error.message)
            return
        if not copy:
            document.file = file
            document.mark_saved()
        on_saved()

    def done(result):
        if isinstance(result, GLib.Error):
            on_error(result.message)
            return
        file.replace_contents_bytes_async(
            result, None, False, Gio.FileCreateFlags.NONE, None, on_written
        )

    run_in_background(lambda: encode_image(picture, image_format, quality), done)
