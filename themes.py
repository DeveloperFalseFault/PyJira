from __future__ import annotations

import plistlib
import re
import subprocess
import sys
from dataclasses import dataclass


@dataclass(frozen=True)
class Palette:
    background: str
    foreground: str
    header: str
    navigation: str
    button: str
    active: str
    tree: str
    heading: str
    field: str
    field_text: str
    selection: str
    selection_text: str


_EXISTING_PALETTES = {
    ("Default", "Dark"): Palette(
        "#303030", "#f2f2f2", "#1c1c1c", "#111111", "#484848", "#555555",
        "#252525", "#3d3d3d", "#ffffff", "#202020", "#39658a", "#ffffff",
    ),
    ("Default", "Light"): Palette(
        "#f3f5f7", "#20252b", "#dce3eb", "#d5dce5", "#e0e5eb", "#c5d0dc",
        "#ffffff", "#e1e6eb", "#ffffff", "#20252b", "#c5dafa", "#20252b",
    ),
    ("Omolon", "Dark"): Palette(
        "#172d47", "#f5f8ff", "#091e3a", "#091e3a", "#30547b", "#2869c5",
        "#132840", "#27466a", "#ffffff", "#192636", "#2869c5", "#ffffff",
    ),
    ("Purple Love", "Dark"): Palette(
        "#362039", "#fff5f8", "#251329", "#251329", "#753a88", "#9d336f",
        "#2d1c30", "#563057", "#ffffff", "#281928", "#a52b63", "#ffffff",
    ),
    ("Windy", "Light"): Palette(
        "#edf9f7", "#1a3033", "#acb6e5", "#dbecef", "#86fde8", "#6fddcd",
        "#ffffff", "#cad9ed", "#ffffff", "#1a3033", "#a9dfd6", "#1a3033",
    ),
    ("Mango", "Light"): Palette(
        "#fff5dc", "#352718", "#ffe259", "#fbe0a0", "#ffa751", "#ffd083",
        "#fffdf6", "#ffe2a6", "#ffffff", "#352718", "#ffd38a", "#352718",
    ),
}

GRADIENTS = {
    "Omolon": ("#091e3a", "#2d9ee0"),
    "Purple Love": ("#cc2b5e", "#753a88"),
    "Windy": ("#acb6e5", "#86fde8"),
    "Mango": ("#ffe259", "#ffa751"),
    "Farhan": ("#9400d3", "#4b0082"),
    "Purple": ("#c84e89", "#f15f79"),
    "Ibtesam": ("#00f5a0", "#00d9f5"),
    "Radioactive Heat": ("#f7941e", "#00a651"),
    "The Sky And The Sea": ("#f7941e", "#004e8f"),
    "From Ice To Fire": ("#72c6ef", "#004e8f"),
    "Blue & Orange": ("#fd8112", "#0085ca"),
    "Purple Dream": ("#bf5ae0", "#a811da"),
    "Blu": ("#00416a", "#e4e5e6"),
    "Summer Breeze": ("#fbed96", "#abecd6"),
    "Ver": ("#ffe000", "#799f0c"),
    "Ver Black": ("#f7f8f8", "#acbb78"),
    "Combi": ("#00416a", "#ffe000"),
    "Anwar": ("#334d50", "#cbcaa5"),
    "Bluelagoo": ("#0052d4", "#6fb1fc"),
    "Lunada": ("#5433ff", "#a5fecb"),
    "Reaqua": ("#799f0c", "#acbb78"),
    "Royal Blue": ("#536976", "#292e49"),
    "Royal Blue + Petrol": ("#bbd2c5", "#292e49"),
    "Copper": ("#b79891", "#94716b"),
    "Anamnisar": ("#9796f0", "#fbc7d4"),
    "Petrol": ("#bbd2c5", "#536976"),
    "Sky": ("#076585", "#ffffff"),
    "Sel": ("#00467f", "#a5cc82"),
    "Afternoon": ("#000c40", "#607d8b"),
    "Skyline": ("#1488cc", "#2b32b2"),
    "DIMIGO": ("#ec008c", "#fc6767"),
    "Sexy Blue": ("#2193b0", "#6dd5ed"),
    "Blooker20": ("#e65c00", "#f9d423"),
    "Sea Blue": ("#2b5876", "#4e4376"),
    "Nimvelo": ("#314755", "#26a0da"),
    "Hazel": ("#77a1d3", "#e684ae"),
    "Noon to Dusk": ("#ff6e7f", "#bfe9ff"),
    "Cool Brown": ("#603813", "#b29f94"),
    "Harmonic Energy": ("#16a085", "#f4d03f"),
    "Playing with Reds": ("#d31027", "#ea384d"),
    "Sunny Days": ("#ede574", "#e1f5c4"),
    "Green Beach": ("#02aab0", "#00cdac"),
    "Intuitive Purple": ("#da22ff", "#9733ee"),
    "Emerald Water": ("#348f50", "#56b4d3"),
    "Lemon Twist": ("#3ca55c", "#b5ac49"),
    "Monte Carlo": ("#cc95c0", "#7aa1d2"),
    "Horizon": ("#003973", "#e5e5be"),
    "Rose Water": ("#e55d87", "#5fc3e4"),
    "Frozen": ("#403b4a", "#e7e9bb"),
    "Mango Pulp": ("#f09819", "#edde5d"),
    "Bloody Mary": ("#ff512f", "#dd2476"),
    "Aubergine": ("#aa076b", "#61045f"),
    "Aqua Marine": ("#1a2980", "#26d0ce"),
    "Sunrise": ("#ff512f", "#f09819"),
    "Purple Paradise": ("#1d2b64", "#f8cdda"),
    "Sea Weed": ("#4cb8c4", "#3cd3ad"),
    "Pinky": ("#dd5e89", "#f7bb97"),
    "Cherry": ("#eb3349", "#f45c43"),
    "Mojito": ("#1d976c", "#93f9b9"),
    "Juicy Orange": ("#ff8008", "#ffc837"),
    "Mirage": ("#16222a", "#3a6073"),
    "Steel Gray": ("#1f1c2c", "#928dab"),
    "Kashmir": ("#614385", "#516395"),
    "Electric Violet": ("#4776e6", "#8e54e9"),
    "Venice Blue": ("#085078", "#85d8ce"),
    "Bora Bora": ("#2bc0e4", "#eaecc6"),
    "Moss": ("#134e5e", "#71b280"),
    "Shroom Haze": ("#5c258d", "#4389a2"),
    "Mystic": ("#757f9a", "#d7dde8"),
    "Midnight City": ("#232526", "#414345"),
    "Sea Blizz": ("#1cd8d2", "#93edc7"),
    "Opa": ("#3d7eaa", "#ffe47a"),
    "Titanium": ("#283048", "#859398"),
    "Mantle": ("#24c6dc", "#514a9d"),
    "Dracula": ("#dc2424", "#4a569d"),
    "Peach": ("#ed4264", "#ffedbc"),
    "Moonrise": ("#dae2f8", "#d6a4a4"),
    "Clouds": ("#ece9e6", "#ffffff"),
    "Stellar": ("#7474bf", "#348ac7"),
    "Bourbon": ("#ec6f66", "#f3a183"),
    "Calm Darya": ("#5f2c82", "#49a09d"),
    "Shrimpy": ("#e43a15", "#e65245"),
    "Army": ("#414d0b", "#727a17"),
    "Miaka": ("#fc354c", "#0abfbc"),
    "Pinot Noir": ("#4b6cb7", "#182848"),
    "Day Tripper": ("#f857a6", "#ff5858"),
    "Namn": ("#a73737", "#7a2828"),
    "Blurry Beach": ("#d53369", "#cbad6d"),
    "Vasily": ("#e9d362", "#333333"),
    "A Lost Memory": ("#de6262", "#ffb88c"),
    "Petrichor": ("#666600", "#999966"),
    "Jonquil": ("#ffeeee", "#ddefbb"),
    "Sirius Tamed": ("#efefbb", "#d4d3dd"),
    "Kyoto": ("#c21500", "#ffc500"),
    "Misty Meadow": ("#215f00", "#e4e4d9"),
    "Aqualicious": ("#50c9c3", "#96deda"),
    "Moor": ("#616161", "#9bc5c3"),
    "Almost": ("#ddd6f3", "#faaca8"),
    "Forever Lost": ("#5d4157", "#a8caba"),
}


def _mix(base: str, accent: str, amount: float) -> str:
    channels = (
        round(int(base[i:i + 2], 16) * (1 - amount) + int(accent[i:i + 2], 16) * amount)
        for i in (1, 3, 5)
    )
    return "#" + "".join(f"{channel:02x}" for channel in channels)


def _readable_mix(base: str, accent: str, amount: float, foreground: str) -> str:
    def luminance(color: str) -> float:
        channels = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        red, green, blue = [
            value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
            for value in channels
        ]
        return 0.2126 * red + 0.7152 * green + 0.0722 * blue

    text_luminance = luminance(foreground)
    while amount > 0:
        color = _mix(base, accent, amount)
        surface_luminance = luminance(color)
        low, high = sorted((text_luminance, surface_luminance))
        if (high + 0.05) / (low + 0.05) >= 4.5:
            return color
        amount = max(0, amount - 0.02)
    return base


def _gradient_palette(start: str, end: str, mode: str) -> Palette:
    if mode == "Dark":
        foreground = "#f4f5f8"
        background = _mix("#14171e", start, 0.22)
        button = _readable_mix("#242936", end, 0.52, foreground)
        active = _readable_mix("#202632", end, 0.57, foreground)
        return Palette(
            background, foreground, _mix("#101218", start, 0.24),
            _mix("#0c0e14", end, 0.24), button, active,
            _mix("#10131a", start, 0.17), _readable_mix("#20242e", start, 0.43, foreground),
            "#ffffff", "#20252b", active, foreground,
        )
    foreground = "#20252b"
    background = _mix("#f5f7f9", start, 0.16)
    button = _readable_mix("#e4e8ed", end, 0.55, foreground)
    active = _readable_mix("#d5dce3", end, 0.58, foreground)
    selection = _readable_mix("#d2dbe4", end, 0.55, foreground)
    return Palette(
        background, foreground, _mix("#e5e9ed", start, 0.33),
        _mix("#dfe4e9", end, 0.32), button, active, _mix("#ffffff", start, 0.08),
        _mix("#e1e6eb", start, 0.28), "#ffffff", foreground, selection, foreground,
    )


PALETTES: dict[str, dict[str, Palette]] = {
    "Default": {
        "Dark": _EXISTING_PALETTES[("Default", "Dark")],
        "Light": _EXISTING_PALETTES[("Default", "Light")],
    }
}
for _name, (_start, _end) in GRADIENTS.items():
    PALETTES[_name] = {
        _mode: _EXISTING_PALETTES.get((_name, _mode)) or _gradient_palette(_start, _end, _mode)
        for _mode in ("Dark", "Light")
    }


class SystemThemeError(Exception):
    pass


def system_theme() -> str:
    return _system_theme_for_platform(sys.platform)


def _system_theme_for_platform(platform: str) -> str:
    if platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            ) as key:
                value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
        except OSError as error:
            raise SystemThemeError(f"Could not read the Windows app theme: {error}") from error
        if value not in (0, 1):
            raise SystemThemeError("Windows returned an invalid app theme preference.")
        return "Light" if value == 1 else "Dark"

    if platform == "darwin":
        try:
            result = subprocess.run(
                ["defaults", "export", "-g", "-"], capture_output=True, check=True, timeout=2
            )
            preferences = plistlib.loads(result.stdout)
        except (OSError, subprocess.SubprocessError, plistlib.InvalidFileException, ValueError) as error:
            raise SystemThemeError(f"Could not read the macOS appearance: {error}") from error
        if not isinstance(preferences, dict):
            raise SystemThemeError("macOS returned invalid appearance preferences.")
        return "Dark" if preferences.get("AppleInterfaceStyle") == "Dark" else "Light"

    if platform.startswith("linux"):
        no_preference = False
        try:
            result = subprocess.run(
                [
                    "gdbus", "call", "--session", "--dest", "org.freedesktop.portal.Desktop",
                    "--object-path", "/org/freedesktop/portal/desktop", "--method",
                    "org.freedesktop.portal.Settings.Read", "org.freedesktop.appearance", "color-scheme",
                ],
                capture_output=True, text=True, check=True, timeout=2,
            )
            match = re.search(r"uint32\s+([012])", result.stdout)
            if match:
                if match.group(1) == "1":
                    return "Dark"
                if match.group(1) == "2":
                    return "Light"
                no_preference = True
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            result = subprocess.run(
                ["gsettings", "get", "org.gnome.desktop.interface", "color-scheme"],
                capture_output=True, text=True, check=True, timeout=2,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        else:
            preference = result.stdout.strip().strip("'")
            if preference == "prefer-light":
                return "Light"
            if preference == "prefer-dark":
                return "Dark"
            if preference != "default":
                raise SystemThemeError("Linux returned an invalid appearance preference.")
            no_preference = True
        try:
            result = subprocess.run(
                ["gsettings", "get", "org.gnome.desktop.interface", "gtk-theme"],
                capture_output=True, text=True, check=True, timeout=2,
            )
        except (OSError, subprocess.SubprocessError) as error:
            if no_preference:
                return "Light"
            raise SystemThemeError(f"Could not read the Linux appearance: {error}") from error
        gtk_theme = result.stdout.strip().strip("'")
        if not gtk_theme:
            raise SystemThemeError("Linux returned an invalid GTK theme.")
        return "Dark" if "dark" in gtk_theme.casefold() else "Light"

    raise SystemThemeError(f"System appearance is not supported on {platform}.")
