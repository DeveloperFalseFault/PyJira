from __future__ import annotations

import configparser
import csv
import getpass
import logging
import subprocess
import sys
from io import BytesIO, StringIO
from pathlib import Path

from PIL import Image, UnidentifiedImageError


MAX_AVATAR_BYTES = 2_000_000
AVATAR_SIZE = 48


def prepare_avatar(content: bytes) -> bytes:
    if len(content) > MAX_AVATAR_BYTES:
        raise ValueError("Avatar image is too large.")
    try:
        with Image.open(BytesIO(content)) as image:
            if image.width > 4096 or image.height > 4096:
                raise ValueError("Avatar dimensions are too large.")
            image.thumbnail((AVATAR_SIZE, AVATAR_SIZE), Image.Resampling.LANCZOS)
            output = BytesIO()
            image.convert("RGBA").save(output, format="PNG")
            return output.getvalue()
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as error:
        raise ValueError(f"Could not decode avatar: {error}") from error


def read_avatar_file(path: Path) -> bytes:
    with path.open("rb") as file:
        content = file.read(MAX_AVATAR_BYTES + 1)
    return prepare_avatar(content)


def system_avatar(platform: str | None = None) -> bytes | None:
    if platform is None:
        platform = sys.platform
    try:
        if platform == "win32":
            import winreg

            result = subprocess.run(
                ["whoami", "/user", "/fo", "csv", "/nh"],
                check=True, capture_output=True, text=True, errors="replace", timeout=5,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            row = next(csv.reader(StringIO(result.stdout)))
            if len(row) != 2 or not row[1].startswith("S-1-"):
                raise ValueError("Could not identify the Windows account.")
            key_path = "SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\AccountPicture\\Users\\" + row[1]
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path) as key:
                for name in ("Image192", "Image448", "Image1080", "Image96", "Image72", "Image40", "Image32"):
                    try:
                        path, _ = winreg.QueryValueEx(key, name)
                    except FileNotFoundError:
                        continue
                    if isinstance(path, str) and path:
                        return read_avatar_file(Path(path))
            return None
        if platform == "darwin":
            user = getpass.getuser()
            for attribute in ("JPEGPhoto", "Picture"):
                result = subprocess.run(
                    ["dscl", ".", "-read", f"/Users/{user}", attribute],
                    capture_output=True, text=True, timeout=5,
                )
                if result.returncode:
                    continue
                _, _, value = result.stdout.partition(":")
                value = value.strip()
                if attribute == "JPEGPhoto" and value:
                    return prepare_avatar(bytes.fromhex(value))
                if attribute == "Picture" and value:
                    return read_avatar_file(Path(value))
            return None
        if platform.startswith("linux"):
            user = getpass.getuser()
            config = configparser.ConfigParser(interpolation=None)
            config.read(Path("/var/lib/AccountsService/users") / user, encoding="utf-8")
            icon = config.get("User", "Icon", fallback="")
            if icon:
                return read_avatar_file(Path(icon))
            face = Path.home() / ".face"
            if face.is_file():
                return read_avatar_file(face)
        return None
    except (OSError, ValueError, StopIteration, subprocess.SubprocessError, configparser.Error) as error:
        logging.warning("Could not load computer account picture: %s", error)
        return None
