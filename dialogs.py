"""Message boxes centred over their parent window (native ones centre on the screen)."""

from __future__ import annotations

from tkinter import LEFT, Misc, Toplevel, messagebox as native, ttk


def _show(kind: str, title: str, message: str, parent: Misc | None, buttons: tuple[str, ...]) -> str:
    if parent is None:
        return ""
    owner = parent.winfo_toplevel()
    dialog = Toplevel(owner)
    dialog.title(title)
    dialog.transient(owner)
    dialog.resizable(False, False)
    background = ttk.Style(owner).lookup("TFrame", "background") or owner.cget("background")
    dialog.configure(background=background)
    result = buttons[-1] if len(buttons) > 1 else buttons[0]

    def finish(value: str) -> None:
        nonlocal result
        result = value
        dialog.destroy()

    ttk.Label(dialog, text=message, wraplength=450, justify=LEFT).pack(padx=20, pady=(20, 14))
    row = ttk.Frame(dialog)
    row.pack(padx=20, pady=(0, 18))
    first = None
    for label in buttons:
        button = ttk.Button(row, text=label, command=lambda value=label: finish(value))
        button.pack(side=LEFT, padx=4)
        first = first or button
    dialog.protocol("WM_DELETE_WINDOW", lambda: finish(buttons[-1] if len(buttons) > 1 else buttons[0]))
    dialog.bind("<Escape>", lambda _: finish(buttons[-1] if len(buttons) > 1 else buttons[0]))
    dialog.bind("<Return>", lambda _: finish(buttons[0]))

    dialog.withdraw()
    owner.update_idletasks()
    dialog.update_idletasks()
    x = owner.winfo_rootx() + (owner.winfo_width() - dialog.winfo_reqwidth()) // 2
    y = owner.winfo_rooty() + (owner.winfo_height() - dialog.winfo_reqheight()) // 2
    dialog.geometry(f"+{max(x, 0)}+{max(y, 0)}")
    dialog.deiconify()
    dialog.grab_set()
    if first is not None:
        first.focus_set()
    dialog.wait_window()
    return result


def showinfo(title: str, message: str, parent: Misc | None = None, **_: object) -> str:
    if parent is None:
        return native.showinfo(title, message)
    return _show("info", title, message, parent, ("OK",))


def showwarning(title: str, message: str, parent: Misc | None = None, **_: object) -> str:
    if parent is None:
        return native.showwarning(title, message)
    return _show("warning", title, message, parent, ("OK",))


def showerror(title: str, message: str, parent: Misc | None = None, **_: object) -> str:
    if parent is None:
        return native.showerror(title, message)
    return _show("error", title, message, parent, ("OK",))


def askyesno(title: str, message: str, parent: Misc | None = None, **_: object) -> bool:
    if parent is None:
        return native.askyesno(title, message)
    return _show("question", title, message, parent, ("Yes", "No")) == "Yes"
