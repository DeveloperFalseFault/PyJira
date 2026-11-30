from __future__ import annotations

import subprocess
import sys
import wave
from pathlib import Path


def validate_sound_file(path: str) -> None:
    if not path or Path(path).suffix.lower() != ".wav":
        raise ValueError("Choose a WAV sound file.")
    try:
        with wave.open(path, "rb") as sound:
            if sound.getnframes() < 1:
                raise ValueError("The WAV file contains no audio.")
    except (OSError, EOFError, wave.Error) as error:
        raise ValueError(f"Could not read the WAV sound file: {error}") from error


def play_custom_sound(path: str) -> None:
    validate_sound_file(path)
    if sys.platform == "win32":
        import winsound

        winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_NODEFAULT)
    elif sys.platform == "darwin":
        subprocess.run(["afplay", path], check=True, capture_output=True, timeout=30)
    elif sys.platform.startswith("linux"):
        subprocess.run(["aplay", "-q", path], check=True, capture_output=True, timeout=30)
    else:
        raise OSError("Custom notification sounds are not supported on this platform.")


def show_desktop_notification() -> None:
    if sys.platform == "win32":
        script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$n = New-Object System.Windows.Forms.NotifyIcon; "
            "$n.Icon = [System.Drawing.SystemIcons]::Information; "
            "$n.Visible = $true; "
            "$n.ShowBalloonTip(5000, 'PyJira', 'Worklog saved successfully.', "
            "[System.Windows.Forms.ToolTipIcon]::Info); "
            "Start-Sleep -Seconds 6; $n.Dispose()"
        )
        command = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script]
        flags = subprocess.CREATE_NO_WINDOW
    elif sys.platform == "darwin":
        command = ["osascript", "-e", 'display notification "Worklog saved successfully." with title "PyJira"']
        flags = 0
    elif sys.platform.startswith("linux"):
        command = ["notify-send", "--app-name=PyJira", "PyJira", "Worklog saved successfully."]
        flags = 0
    else:
        raise OSError("Desktop notifications are not supported on this platform.")
    subprocess.run(command, check=True, capture_output=True, timeout=15, creationflags=flags)
