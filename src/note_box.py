"""Small window to type or paste a note. Usage: note_box.py <output_file>
Ctrl+S (Cmd+S on a Mac), Ctrl/Cmd+Enter or Save writes the text to <output_file>; Esc or Cancel writes nothing."""
import subprocess
import sys
from pathlib import Path

IS_MAC = sys.platform == "darwin"

try:  # crisp text on high-DPI screens
    import ctypes
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
except Exception:
    pass


def simple_dialog(out: Path) -> None:
    """For Macs whose Python has no tkinter (Homebrew's, by default)."""
    script = ('text returned of (display dialog "Type or paste your note. Start with \\"recall\\" or \\"search\\" to ask your notes '
              'instead." with title "Voice Notes" default answer (return & return & return) '
              'buttons {"Cancel", "Save"} default button "Save" cancel button "Cancel")')
    done = subprocess.run(["osascript", "-"], input=script.encode("utf-8"), capture_output=True)
    text = done.stdout.decode("utf-8", "replace").strip()
    if done.returncode == 0 and text:
        out.write_text(text, encoding="utf-8")


def main() -> None:
    out = Path(sys.argv[1])
    try:
        import tkinter as tk
    except ImportError:
        if IS_MAC:
            return simple_dialog(out)
        raise
    root = tk.Tk()
    root.title("Voice Notes - add a note")
    root.attributes("-topmost", True)
    scale = 1 if IS_MAC else root.winfo_fpixels("1i") / 96  # window size in real pixels on high-DPI screens
    w, h = int(640 * scale), int(400 * scale)
    root.geometry(f"{w}x{h}+{(root.winfo_screenwidth() - w) // 2}+{(root.winfo_screenheight() - h) // 3}")
    root.minsize(int(420 * scale), int(260 * scale))

    def save(event=None):
        text = box.get("1.0", "end").strip()
        if text:
            out.write_text(text, encoding="utf-8")
        root.destroy()
        return "break"

    # Pack order matters: the button bar goes first (at the bottom) so the text box can never push it off-screen.
    bar = tk.Frame(root)
    bar.pack(side="bottom", fill="x", padx=12, pady=10)
    tk.Label(bar, text=f"{'Cmd' if IS_MAC else 'Ctrl'}+S = save    Esc = cancel", fg="#666").pack(side="left")
    tk.Button(bar, text="Save", width=10, command=save).pack(side="right")
    tk.Button(bar, text="Cancel", width=10, command=root.destroy).pack(side="right", padx=8)

    tk.Label(root, anchor="w", justify="left",
             text='Type or paste your note. Start with "recall" or "search" to ask your notes instead.'
             ).pack(side="top", fill="x", padx=12, pady=(12, 4))
    box = tk.Text(root, wrap="word", font=("Helvetica Neue", 14) if IS_MAC else ("Segoe UI", 11), undo=True, padx=6, pady=6, height=6)
    box.pack(side="top", fill="both", expand=True, padx=12)

    held = set()  # modifiers currently down

    def on_press(e):
        if e.keysym[:3] in ("Con", "Alt"):
            held.add(e.keysym[:3])
        elif e.keysym.lower() == "t" and held >= {"Con", "Alt"}:
            return "break"  # the global Ctrl+Alt+T hotkey pressed again must not type a character

    def on_release(e):
        held.discard(e.keysym[:3])

    box.bind("<KeyPress>", on_press)
    box.bind("<KeyRelease>", on_release)
    for seq in ("<Control-s>", "<Control-S>", "<Control-Return>", *(("<Command-s>", "<Command-Return>") if IS_MAC else ())):
        root.bind(seq, save)
    root.bind("<Escape>", lambda e: root.destroy())
    root.after(100, lambda: (root.focus_force(), box.focus_set()))
    root.mainloop()


if __name__ == "__main__":
    main()
