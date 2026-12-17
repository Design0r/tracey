import os
import struct
import sys
import zlib
from array import array
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

import numpy as np
import pyvips

SIGNATURE = b"8BIM"
TIFF_LAYER_HEADER = b"Adobe Photoshop Document Data Block\0"
TIFF_LAYER_TAG = 37724
TIFF_UNDEFINED = 7
MAX_PSD_SIZE = 30000
MM_PER_INCH = 25.4
UNTAGGED_DPI = 72.0

BLEND_RANGES = b"\x00\x00\xff\xff" * 10
FLAG_PROTECT_TRANSPARENCY = 0x01
FLAG_PS5 = 0x08
COMPRESSION_RAW = 0
COMPRESSION_ZIP = 2
ZIP_LEVEL = 6
MAX_CHANNEL_THREADS = 4  # each holds a raw channel, 48 MB at 6000 x 4000 16-bit

RESOURCE_RESOLUTION = 1005
RESOURCE_ICC = 1039
ICC_PROFILE = "icc-profile-data"
PHOTOSHOP_DATA = "photoshop-data"
JPEG_PHOTOSHOP = b"Photoshop 3.0\0"
JPEG_SEGMENT_MAX = 65533  # payload of a JPEG segment, after its length field

DEPTHS = {"uchar": 8, "ushort": 16}
MODE_GRAYSCALE = 1
MODE_RGB = 3
MODE_CMYK = 4

PSD_EXTENSIONS = {".psd", ".psb"}
HEADER = struct.Struct(">4sH6sHIIHH")
VERSION_PSD = 1
VERSION_PSB = 2
COMPRESSION_RLE = 1
RESOURCE_VERSION_INFO = 1057
LAYER_KEYS = {b"Layr", b"Lr16", b"Lr32"}
MERGED_TRANSPARENCY_KEYS = {b"Mtrn", b"Mt16", b"Mt32"}
PSB_LONG_KEYS = {
    b"LMsk",
    b"Lr16",
    b"Lr32",
    b"Layr",
    b"Mt16",
    b"Mt32",
    b"Mtrn",
    b"Alph",
    b"FMsk",
    b"lnk2",
    b"FEid",
    b"FXid",
    b"PxSD",
}
MODE_BANDS = {MODE_GRAYSCALE: 1, MODE_RGB: 3, MODE_CMYK: 4}
SAMPLE_TYPES = {8: np.dtype(">u1"), 16: np.dtype(">u2")}
INTERPRETATIONS = {
    (MODE_GRAYSCALE, 8): "b-w",
    (MODE_GRAYSCALE, 16): "grey16",
    (MODE_RGB, 8): "srgb",
    (MODE_RGB, 16): "rgb16",
    (MODE_CMYK, 8): "cmyk",
    (MODE_CMYK, 16): "cmyk",
}


class PsdError(Exception):
    pass


@dataclass
class Layer:
    name: str
    image: pyvips.Image
    background: bool = False
    opacity: int = 255


class Encoder:
    def __init__(self, little_endian: bool):
        self.little_endian = little_endian
        self.order = "<" if little_endian else ">"

    def pack(self, fmt: str, *values: int) -> bytes:
        return struct.pack(self.order + fmt, *values)

    def key(self, key: bytes) -> bytes:
        return key[::-1] if self.little_endian else key


def pad(data: bytes, multiple: int) -> bytes:
    return data + b"\0" * (-len(data) % multiple)


def color_bands(image: pyvips.Image) -> int:
    return image.bands - (1 if image.hasalpha() else 0)


def depth(image: pyvips.Image) -> int:
    if image.format not in DEPTHS:
        raise PsdError("Photoshop layers need 8 or 16-bit images")
    return DEPTHS[str(image.format)]


def mode(image: pyvips.Image) -> int:
    match color_bands(image):
        case 1:
            return MODE_GRAYSCALE
        case 3 if image.interpretation != "cmyk":
            return MODE_RGB
        case 4 if image.interpretation == "cmyk":
            return MODE_CMYK
        case _:
            raise PsdError(
                f"Photoshop export does not support {image.interpretation} images"
            )


def plane(image: pyvips.Image, band: int, invert: bool, encoder: Encoder) -> bytes:
    channel = image.extract_band(band)
    if invert:
        maximum = 255 if image.format == "uchar" else 65535
        channel = channel.linear(-1, maximum).cast(image.format)

    data = channel.write_to_memory()
    # samples stay big-endian even inside little-endian TIFF layer data
    if image.format == "ushort" and sys.byteorder == "little":
        samples = array("H")
        samples.frombytes(data)
        samples.byteswap()
        data = samples.tobytes()
    return data


def channels(image: pyvips.Image) -> list[tuple[int, int, bool]]:
    """The layer channels of `image` as (channel id, band, inverted)."""
    cmyk = mode(image) == MODE_CMYK
    bands = color_bands(image)
    result: list[tuple[int, int, bool]] = []
    if image.hasalpha():
        result.append((-1, bands, False))
    result.extend((band, band, cmyk) for band in range(bands))
    return result


def compressed(image: pyvips.Image, band: int, invert: bool, encoder: Encoder) -> bytes:
    raw = plane(image, band, invert, encoder)
    return encoder.pack("H", COMPRESSION_ZIP) + zlib.compress(raw, ZIP_LEVEL)


def pascal_name(name: str) -> bytes:
    encoded = name.encode("latin-1", "replace")[:255]
    return pad(bytes([len(encoded)]) + encoded, 4)


def layer_info(layers: list[Layer], transparent: bool, encoder: Encoder) -> bytes:
    records: list[bytes] = []
    data: list[bytes] = []

    # libvips and zlib let go of the GIL, so the channels encode side by side
    tasks = [(layer.image, *ch) for layer in layers for ch in channels(layer.image)]

    def encode(task: tuple[pyvips.Image, int, int, bool]) -> bytes:
        image, _, band, invert = task
        return compressed(image, band, invert, encoder)

    threads = max(1, min(len(tasks), MAX_CHANNEL_THREADS, os.cpu_count() or 1))
    with ThreadPoolExecutor(threads, thread_name_prefix="channel") as pool:
        chunks = iter(list(pool.map(encode, tasks)))

    for layer in layers:
        image = layer.image
        encoded = [(channel_id, next(chunks)) for channel_id, _, _ in channels(image)]
        flags = FLAG_PS5 | (FLAG_PROTECT_TRANSPARENCY if layer.background else 0)
        extra = (
            encoder.pack("I", 0)
            + encoder.pack("I", len(BLEND_RANGES))
            + BLEND_RANGES
            + pascal_name(layer.name)
        )

        records.append(
            encoder.pack("iiii", 0, 0, image.height, image.width)
            + encoder.pack("H", len(encoded))
            + b"".join(encoder.pack("hI", cid, len(chunk)) for cid, chunk in encoded)
            + encoder.key(SIGNATURE)
            + encoder.key(b"norm")
            + bytes([layer.opacity, 0, flags, 0])
            + encoder.pack("I", len(extra))
            + extra
        )
        data.extend(chunk for _, chunk in encoded)

    count = -len(layers) if transparent else len(layers)
    return encoder.pack("h", count) + b"".join(records) + b"".join(data)


def tagged_block(key: bytes, data: bytes, encoder: Encoder) -> bytes:
    return (
        encoder.key(SIGNATURE)
        + encoder.key(key)
        + encoder.pack("I", len(data))
        + pad(data, 4)
    )


def layer_key(bits: int) -> bytes:
    return b"Layr" if bits == 8 else b"Lr16"


def image_resource(resource_id: int, data: bytes) -> bytes:
    return (
        SIGNATURE
        + struct.pack(">H", resource_id)
        + b"\0\0"
        + struct.pack(">I", len(data))
        + pad(data, 2)
    )


def fixed_dpi(pixels_per_mm: float) -> int:
    dpi = pixels_per_mm * MM_PER_INCH if pixels_per_mm > 1.0 else UNTAGGED_DPI
    return round(dpi * 65536)


def resources(image: pyvips.Image) -> bytes:
    resolution = struct.pack(
        ">IHHIHH", fixed_dpi(image.xres), 1, 1, fixed_dpi(image.yres), 1, 1
    )
    blocks = [image_resource(RESOURCE_RESOLUTION, resolution)]
    if image.get_typeof(ICC_PROFILE) != 0:
        blocks.append(image_resource(RESOURCE_ICC, image.get(ICC_PROFILE)))
    if image.get_typeof(PHOTOSHOP_DATA) != 0:
        blocks.append(bytes(image.get(PHOTOSHOP_DATA)))  # saved and clipping paths
    return b"".join(blocks)


def embed_jpeg_resources(path: Path, data: bytes) -> None:
    """Adds Photoshop resources (paths) to a JPEG as APP13 segments, like Photoshop."""
    jpeg = path.read_bytes()
    if jpeg[:2] != b"\xff\xd8":
        raise PsdError("not a JPEG file")

    # after SOI and the APPn segments (JFIF, Exif, XMP, ICC) that libvips wrote
    position = 2
    while jpeg[position] == 0xFF and 0xE0 <= jpeg[position + 1] <= 0xEF:
        (length,) = struct.unpack(">H", jpeg[position + 2 : position + 4])
        position += 2 + length

    chunk = JPEG_SEGMENT_MAX - len(JPEG_PHOTOSHOP)
    segments = b"".join(
        b"\xff\xed"
        + struct.pack(">H", 2 + len(JPEG_PHOTOSHOP) + len(part))
        + JPEG_PHOTOSHOP
        + part
        for part in (data[i : i + chunk] for i in range(0, len(data), chunk))
    )
    path.write_bytes(jpeg[:position] + segments + jpeg[position:])


def write_section(file: BinaryIO, data: bytes) -> None:
    file.write(struct.pack(">I", len(data)))
    file.write(data)


def matte_white(image: pyvips.Image) -> pyvips.Image:
    # Photoshop stores the color of a transparent composite blended with white.
    if not image.hasalpha():
        return image

    maximum = 255 if image.format == "uchar" else 65535
    bands = color_bands(image)
    white = 0 if image.interpretation == "cmyk" else maximum
    color = image.flatten(background=[white] * bands, max_alpha=maximum)
    return color.cast(image.format).bandjoin(image.extract_band(bands))


def save_psd(path: Path, composite: pyvips.Image, layers: list[Layer]) -> None:
    if composite.width > MAX_PSD_SIZE or composite.height > MAX_PSD_SIZE:
        raise PsdError(f"PSD is limited to {MAX_PSD_SIZE} pixels per side")

    bits = depth(composite)
    color_mode = mode(composite)
    encoder = Encoder(little_endian=False)

    layer_section = b""
    if layers:
        info = layer_info(layers, composite.hasalpha(), encoder)
        if bits == 8:
            layer_section = encoder.pack("I", len(pad(info, 4))) + pad(info, 4)
            layer_section += encoder.pack("I", 0)
        else:
            layer_section = encoder.pack("II", 0, 0)
            layer_section += tagged_block(layer_key(bits), info, encoder)

    with path.open("wb") as file:
        file.write(b"8BPS" + struct.pack(">H", 1) + b"\0" * 6)
        file.write(
            struct.pack(
                ">HIIHH",
                composite.bands,
                composite.height,
                composite.width,
                bits,
                color_mode,
            )
        )
        write_section(file, b"")
        write_section(file, resources(composite))
        write_section(file, layer_section)

        file.write(struct.pack(">H", COMPRESSION_RAW))
        merged = matte_white(composite)
        cmyk = color_mode == MODE_CMYK
        for band in range(merged.bands):
            invert = cmyk and band < color_bands(merged)
            file.write(plane(merged, band, invert, encoder))


def tiff_layer_data(layers: list[Layer], little_endian: bool) -> bytes:
    encoder = Encoder(little_endian)
    bits = depth(layers[0].image)
    info = layer_info(layers, False, encoder)
    return TIFF_LAYER_HEADER + tagged_block(layer_key(bits), info, encoder)


def embed_tiff_layers(path: Path, layers: list[Layer]) -> None:
    with path.open("r+b") as file:
        header = file.read(8)
        if header[:2] == b"II":
            order = "<"
        elif header[:2] == b"MM":
            order = ">"
        else:
            raise PsdError("not a TIFF file")

        magic, ifd_offset = struct.unpack(order + "HI", header[2:8])
        if magic != 42:
            raise PsdError("Photoshop layers cannot be added to a BigTIFF")

        file.seek(ifd_offset)
        (count,) = struct.unpack(order + "H", file.read(2))
        entries = [file.read(12) for _ in range(count)]
        next_ifd = file.read(4)
        entries = [
            e for e in entries if struct.unpack(order + "H", e[:2])[0] != TIFF_LAYER_TAG
        ]

        data = tiff_layer_data(layers, order == "<")

        file.seek(0, 2)
        file.write(b"\0" * (file.tell() % 2))
        data_offset = file.tell()
        file.write(data)
        file.write(b"\0" * (file.tell() % 2))
        new_ifd_offset = file.tell()
        if new_ifd_offset + 6 + 12 * (len(entries) + 1) > 0xFFFFFFFF:
            raise PsdError("TIFF is too large for Photoshop layers")

        entries.append(
            struct.pack(
                order + "HHII", TIFF_LAYER_TAG, TIFF_UNDEFINED, len(data), data_offset
            )
        )
        entries.sort(key=lambda e: struct.unpack(order + "H", e[:2])[0])
        file.write(struct.pack(order + "H", len(entries)))
        file.write(b"".join(entries))
        file.write(next_ifd)

        file.seek(4)
        file.write(struct.pack(order + "I", new_ifd_offset))


@dataclass
class PsdHeader:
    psb: bool
    channels: int
    height: int
    width: int
    bits: int
    mode: int


def is_psd(path: Path) -> bool:
    return path.suffix.lower() in PSD_EXTENSIONS


def read_exactly(file: BinaryIO, size: int) -> bytes:
    data = file.read(size)
    if len(data) != size:
        raise PsdError("the Photoshop file is cut short")
    return data


def read_uint(file: BinaryIO, long: bool = False) -> int:
    size = 8 if long else 4
    return int.from_bytes(read_exactly(file, size), "big")


def read_header(file: BinaryIO) -> PsdHeader:
    signature, version, _, channels, height, width, bits, color_mode = HEADER.unpack(
        read_exactly(file, HEADER.size)
    )
    if signature != b"8BPS" or version not in (VERSION_PSD, VERSION_PSB):
        raise PsdError("not a Photoshop file")
    if bits not in SAMPLE_TYPES:
        raise PsdError(
            f"{bits}-bit Photoshop files are not supported, only 8 and 16-bit"
        )
    if color_mode not in MODE_BANDS:
        raise PsdError("only RGB, CMYK and grayscale Photoshop files are supported")
    return PsdHeader(version == VERSION_PSB, channels, height, width, bits, color_mode)


def resource_blocks(data: bytes) -> dict[int, bytes]:
    blocks: dict[int, bytes] = {}
    position = 0
    while position + 12 <= len(data) and data[position : position + 4] == SIGNATURE:
        (resource_id,) = struct.unpack_from(">H", data, position + 4)
        name_length = data[position + 6]
        position += 6 + name_length + 1 + (name_length + 1) % 2
        (size,) = struct.unpack_from(">I", data, position)
        position += 4
        blocks[resource_id] = data[position : position + size]
        position += size + size % 2
    return blocks


def has_merged_data(blocks: dict[int, bytes]) -> bool:
    version_info = blocks.get(RESOURCE_VERSION_INFO)
    return version_info is None or len(version_info) < 5 or version_info[4] != 0


def resolution(blocks: dict[int, bytes]) -> tuple[float, float]:
    data = blocks.get(RESOURCE_RESOLUTION)
    if data is None or len(data) < 16:
        return UNTAGGED_DPI / MM_PER_INCH, UNTAGGED_DPI / MM_PER_INCH
    horizontal, _, _, vertical, _, _ = struct.unpack_from(">IHHIHH", data)
    return horizontal / 65536 / MM_PER_INCH, vertical / 65536 / MM_PER_INCH


def merged_transparency(file: BinaryIO, psb: bool) -> bool:
    end = read_uint(file, psb)
    end += file.tell()
    info_length = read_uint(file, psb)
    if info_length >= 2:
        (count,) = struct.unpack(">h", read_exactly(file, 2))
        file.seek(end)
        return count < 0

    file.seek(info_length, os.SEEK_CUR)
    if file.tell() + 4 <= end:
        file.seek(read_uint(file), os.SEEK_CUR)
    transparent = False
    while file.tell() + 12 <= end:
        signature = read_exactly(file, 4)
        key = read_exactly(file, 4)
        if signature not in (b"8BIM", b"8B64"):
            break
        length = read_uint(file, psb and key in PSB_LONG_KEYS)
        if key in MERGED_TRANSPARENCY_KEYS:
            transparent = True
        if key in LAYER_KEYS and length >= 2:
            (count,) = struct.unpack(">h", read_exactly(file, 2))
            transparent = transparent or count < 0
            length -= 2
        file.seek(length + (-length % 4), os.SEEK_CUR)
    file.seek(end)
    return transparent


def unpack_bits(data: bytes, size: int) -> bytes:
    output = bytearray()
    position = 0
    end = len(data)
    while position < end:
        header = data[position]
        position += 1
        if header < 128:
            output += data[position : position + header + 1]
            position += header + 1
        elif header > 128:
            output += data[position : position + 1] * (257 - header)
            position += 1
    if len(output) < size:
        raise PsdError("the image data of the Photoshop file is damaged")
    return bytes(output[:size])


def read_planes(file: BinaryIO, header: PsdHeader, planes: int) -> np.ndarray:
    sample_type = SAMPLE_TYPES[header.bits]
    size = planes * header.height * header.width * sample_type.itemsize
    (compression,) = struct.unpack(">H", read_exactly(file, 2))
    if compression == COMPRESSION_RAW:
        data = read_exactly(file, size)
    elif compression == COMPRESSION_RLE:
        count_type = ">I" if header.psb else ">H"
        rows = header.channels * header.height
        counts = np.frombuffer(
            read_exactly(file, rows * struct.calcsize(count_type)), count_type
        )
        packed = read_exactly(file, int(counts[: planes * header.height].sum()))
        data = unpack_bits(packed, size)
    else:
        raise PsdError("the composite image of the Photoshop file is ZIP compressed")
    samples = np.frombuffer(data, sample_type).astype(sample_type.newbyteorder("="))
    return samples.reshape(planes, header.height, header.width)


def unmatte_white(image: pyvips.Image, maximum: int, white: int) -> pyvips.Image:
    bands = color_bands(image)
    alpha = image.extract_band(bands).cast("float") / maximum
    color = image.extract_band(0, n=bands).cast("float")
    unmatted = (color - white * (1 - alpha)) / alpha
    color = (alpha == 0).ifthenelse(0, unmatted).clamp(min=0, max=maximum)
    return (
        color.cast(image.format)
        .bandjoin(image.extract_band(bands))
        .copy(interpretation=image.interpretation)
    )


def load_psd(path: Path) -> pyvips.Image:
    try:
        return read_psd(path)
    except (struct.error, ValueError) as e:
        raise PsdError("the Photoshop file is damaged") from e


def read_psd(path: Path) -> pyvips.Image:
    with path.open("rb") as file:
        header = read_header(file)
        file.seek(read_uint(file), os.SEEK_CUR)
        resource_data = read_exactly(file, read_uint(file))
        blocks = resource_blocks(resource_data)
        if not has_merged_data(blocks):
            raise PsdError(
                "the Photoshop file has no composite image, save it with"
                " Maximize Compatibility turned on"
            )
        transparent = merged_transparency(file, header.psb)
        bands = MODE_BANDS[header.mode]
        if transparent and header.channels > bands:
            bands += 1
        planes = read_planes(file, header, bands)

    maximum = 255 if header.bits == 8 else 65535
    cmyk = header.mode == MODE_CMYK
    if cmyk:
        planes[:4] = maximum - planes[:4]
    image = pyvips.Image.new_from_array(
        np.ascontiguousarray(np.moveaxis(planes, 0, -1)),
        interpretation=INTERPRETATIONS[header.mode, header.bits],
    )
    if image.hasalpha():
        image = unmatte_white(image, maximum, 0 if cmyk else maximum)

    xres, yres = resolution(blocks)
    image = image.copy(xres=xres, yres=yres)
    if RESOURCE_ICC in blocks:
        image.set_type(pyvips.GValue.blob_type, ICC_PROFILE, blocks[RESOURCE_ICC])
    if resource_data:
        image.set_type(pyvips.GValue.blob_type, PHOTOSHOP_DATA, resource_data)
    return image
