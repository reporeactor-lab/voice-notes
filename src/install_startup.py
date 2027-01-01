"""Add (default) or remove (--remove) Voice Notes from the programs that start when you log in."""
import plistlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parent.resolve().parent  # project root


def windows(remove: bool) -> None:
    """A shortcut in the Startup folder that runs app.py without a console."""
    pythonw = ROOT / ".venv" / "Scripts" / "pythonw.exe"
    ps_startup = "[Environment]::GetFolderPath('Startup')"
    startup = Path(subprocess.check_output(["powershell", "-NoProfile", "-Command", ps_startup], text=True).strip())
    link = startup / "Voice Notes.lnk"
    if remove:
        link.unlink(missing_ok=True)
        print(f"Removed {link}")
        return
    script = (
        f"$s=(New-Object -ComObject WScript.Shell).CreateShortcut('{link}');"
        f"$s.TargetPath='{pythonw}';$s.Arguments='\"{ROOT / 'src' / 'app.py'}\"';"
        f"$s.WorkingDirectory='{ROOT}';$s.Save()"
    )
    subprocess.check_call(["powershell", "-NoProfile", "-Command", script])
    print(f"Created {link}")


def mac(remove: bool) -> None:
    """A login agent that opens the launcher in Terminal, because Terminal is what has the microphone permission."""
    agent = Path.home() / "Library" / "LaunchAgents" / "local.voice-notes.plist"
    if remove:
        agent.unlink(missing_ok=True)
        print(f"Removed {agent}")
        return
    launcher = ROOT / "Voice Notes.command"
    launcher.chmod(0o755)
    agent.parent.mkdir(parents=True, exist_ok=True)
    agent.write_bytes(plistlib.dumps({"Label": "local.voice-notes", "RunAtLoad": True,
                                      "ProgramArguments": ["/usr/bin/open", "-g", "-a", "Terminal", str(launcher)]}))
    print(f"Created {agent}. Voice Notes starts at your next login.")


if __name__ == "__main__":
    (mac if sys.platform == "darwin" else windows)("--remove" in sys.argv)
