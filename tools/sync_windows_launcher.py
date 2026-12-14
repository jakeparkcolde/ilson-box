"""Sync readable Windows launcher sources into standalone ASCII course/install-windows.ps1.

Usage:
    python3 -B tools/sync_windows_launcher.py          # write ico & update install-windows.ps1
    python3 -B tools/sync_windows_launcher.py --check  # verify exact sync without writing
"""
import argparse
import base64
from pathlib import Path
import re
import struct
import sys

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / 'course/install-windows.ps1'
LAUNCHER_PY = ROOT / 'course/windows_launcher.py'
LAUNCHER_UI = ROOT / 'course/windows_launcher_ui.ps1'
LAUNCHER_INSTALL = ROOT / 'course/windows_launcher_install.ps1'
LAUNCHER_ICO = ROOT / 'course/windows_launcher.ico'

BEGIN_MARKER = '# COURSE_LAUNCHER_BEGIN'
END_MARKER = '# COURSE_LAUNCHER_END'
FORBIDDEN_IN_INSTALL_BLOCK = (
    "K '",
    "FromBase64String('",
    'ExecutionPolicy',
    'Net.WebClient',
    'Invoke-WebRequest',
    'Invoke-RestMethod',
    'HttpClient',
    'Start-BitsTransfer',
    'DownloadFile',
    'DownloadString',
    'WebRequest]::Create',
)


def build_ilson_ico_bytes():
    """Generate a deterministic 32x32 32-bit BGRA Windows ICO (BMP DIB, zero dependencies)."""
    w, h = 32, 32
    bg_navy = (0x2A, 0x17, 0x0F, 0xFF)   # #0F172A in BGRA
    accent = (0xF8, 0xBD, 0x38, 0xFF)    # #38BDF8 in BGRA
    white = (0xFF, 0xFF, 0xFF, 0xFF)
    clear = (0x00, 0x00, 0x00, 0x00)

    def in_rounded_box(x, y):
        if x < 2 or x >= 30 or y < 2 or y >= 30:
            return False
        dx = max(6 - x, 0, x - 25)
        dy = max(6 - y, 0, y - 25)
        return dx * dx + dy * dy <= 16

    pixels = bytearray()
    # BMP DIB stores rows bottom-to-top.
    for row in range(h - 1, -1, -1):
        for col in range(w):
            if not in_rounded_box(col, row):
                px = clear
            elif 8 <= col <= 23 and 8 <= row <= 11:
                px = accent
            elif (8 <= col <= 11 or 20 <= col <= 23) and 12 <= row <= 23:
                px = white
            elif 8 <= col <= 23 and (16 <= row <= 18 or 21 <= row <= 23):
                px = white
            else:
                px = bg_navy
            pixels.extend(px)

    and_mask = bytearray(h * 4)  # 32px wide -> 4 bytes/row, 0 = use alpha channel
    dib_header = struct.pack(
        '<IIIHHIIIIII',
        40,              # biSize
        w,               # biWidth
        h * 2,           # biHeight (XOR + AND)
        1,               # biPlanes
        32,              # biBitCount
        0,               # BI_RGB
        len(pixels) + len(and_mask),
        0, 0, 0, 0,
    )
    image_data = dib_header + bytes(pixels) + bytes(and_mask)
    ico_header = struct.pack('<HHH', 0, 1, 1)
    ico_entry = struct.pack('<BBBBHHII', w, h, 0, 0, 1, 32, len(image_data), 6 + 16)
    return ico_header + ico_entry + image_data


def build_embedded_block():
    py_bytes = LAUNCHER_PY.read_bytes()
    ui_bytes = LAUNCHER_UI.read_bytes()
    ico_bytes = build_ilson_ico_bytes()
    install_text = LAUNCHER_INSTALL.read_text(encoding='ascii')

    for forbidden in FORBIDDEN_IN_INSTALL_BLOCK:
        if forbidden in install_text:
            raise ValueError(f'Forbidden token {forbidden!r} found in {LAUNCHER_INSTALL}')

    py_b64 = base64.b64encode(py_bytes).decode('ascii')
    ui_b64 = base64.b64encode(ui_bytes).decode('ascii')
    ico_b64 = base64.b64encode(ico_bytes).decode('ascii')

    block = (
        f"{BEGIN_MARKER}\n"
        f"$script:CourseLauncherPy='{py_b64}'\n"
        f"$script:CourseLauncherUiPs1='{ui_b64}'\n"
        f"$script:CourseLauncherIco='{ico_b64}'\n"
        f"{install_text.rstrip()}\n"
        f"{END_MARKER}"
    )
    block.encode('ascii')
    return block, ico_bytes


def sync_installer(check_only=False):
    block, ico_bytes = build_embedded_block()
    source = INSTALLER.read_text(encoding='ascii')
    pattern = re.compile(
        r'(?ms)^' + re.escape(BEGIN_MARKER) + r'\n.*?\n' + re.escape(END_MARKER) + r'$'
    )
    matches = list(pattern.finditer(source))
    if len(matches) != 1:
        raise RuntimeError(f'{INSTALLER}: expected 1 launcher marker block, found {len(matches)}')
    updated = pattern.sub(lambda _: block, source, count=1)
    updated.encode('ascii')

    ico_matches = LAUNCHER_ICO.is_file() and LAUNCHER_ICO.read_bytes() == ico_bytes
    installer_matches = (updated == source)

    if check_only:
        if not ico_matches:
            print(f'OUT_OF_SYNC: {LAUNCHER_ICO}', file=sys.stderr)
        if not installer_matches:
            print(f'OUT_OF_SYNC: {INSTALLER}', file=sys.stderr)
        return 0 if (ico_matches and installer_matches) else 1

    if not ico_matches:
        LAUNCHER_ICO.write_bytes(ico_bytes)
    if not installer_matches:
        with INSTALLER.open('w', encoding='ascii', newline='\n') as stream:
            stream.write(updated)
    print('SYNC_OK: course/windows_launcher.ico and course/install-windows.ps1 are in sync.')
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description='Sync Windows launcher sources into course/install-windows.ps1')
    parser.add_argument('--check', action='store_true', help='Verify sync without writing files')
    args = parser.parse_args(argv)
    return sync_installer(check_only=args.check)


if __name__ == '__main__':
    sys.exit(main())
