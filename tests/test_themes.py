import plistlib
import subprocess
import sys
import unittest
from unittest.mock import MagicMock, patch

import themes


class PaletteTests(unittest.TestCase):
    def test_all_100_palette_families_have_readable_distinct_variants(self):
        self.assertEqual(len(themes.PALETTES), 100)
        self.assertEqual(next(iter(themes.PALETTES)), "Default")

        def luminance(color):
            channels = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
            red, green, blue = [
                value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
                for value in channels
            ]
            return 0.2126 * red + 0.7152 * green + 0.0722 * blue

        def contrast(first, second):
            low, high = sorted((luminance(first), luminance(second)))
            return (high + 0.05) / (low + 0.05)

        pairs = set()
        for name, variants in themes.PALETTES.items():
            with self.subTest(palette=name):
                self.assertEqual(set(variants), {"Dark", "Light"})
                dark, light = variants["Dark"], variants["Light"]
                self.assertLess(luminance(dark.background), luminance(light.background))
                pairs.add((dark, light))
                for palette in (dark, light):
                    for surface in (
                        "background", "header", "navigation", "button", "active", "tree", "heading",
                    ):
                        self.assertGreaterEqual(
                            contrast(palette.foreground, getattr(palette, surface)), 4.5,
                            f"{name} has insufficient contrast on {surface}",
                        )
                    self.assertGreaterEqual(contrast(palette.selection_text, palette.selection), 4.5)
                    self.assertGreaterEqual(contrast(palette.field_text, palette.field), 4.5)
        self.assertEqual(len(pairs), 100)


class SystemThemeTests(unittest.TestCase):
    def test_windows_uses_app_preference(self):
        winreg = MagicMock()
        winreg.QueryValueEx.return_value = (0, 0)
        with patch.object(sys, "platform", "win32"), patch.dict(sys.modules, {"winreg": winreg}):
            self.assertEqual(themes.system_theme(), "Dark")
            winreg.QueryValueEx.return_value = (1, 0)
            self.assertEqual(themes.system_theme(), "Light")
            winreg.QueryValueEx.side_effect = OSError("unavailable")
            with self.assertRaises(themes.SystemThemeError):
                themes.system_theme()

    def test_macos_uses_global_appearance(self):
        result = MagicMock(stdout=plistlib.dumps({"AppleInterfaceStyle": "Dark"}))
        with patch.object(sys, "platform", "darwin"), patch.object(themes.subprocess, "run", return_value=result):
            self.assertEqual(themes.system_theme(), "Dark")
            result.stdout = plistlib.dumps({})
            self.assertEqual(themes.system_theme(), "Light")

    def test_linux_uses_portal_then_gsettings(self):
        with patch.object(sys, "platform", "linux"), patch.object(themes.subprocess, "run") as run:
            run.return_value.stdout = "(<uint32 1>,)"
            self.assertEqual(themes.system_theme(), "Dark")
            run.side_effect = [
                subprocess.CalledProcessError(1, "gdbus"),
                MagicMock(stdout="'prefer-light'\n"),
            ]
            self.assertEqual(themes.system_theme(), "Light")
            run.side_effect = [
                MagicMock(stdout="(<uint32 0>,)"),
                MagicMock(stdout="'default'"),
                MagicMock(stdout="'Adwaita-dark'"),
            ]
            self.assertEqual(themes.system_theme(), "Dark")
            run.side_effect = FileNotFoundError("unavailable")
            with self.assertRaises(themes.SystemThemeError):
                themes.system_theme()


if __name__ == "__main__":
    unittest.main()
