"""Read-only information text with normal selection and clipboard actions."""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk


def enable_text_copy(widget):
    """Add consistent shortcuts and a copy menu to a read-only Text widget."""
    def select_all(_event=None):
        widget.tag_add("sel", "1.0", "end-1c")
        return "break"

    def copy_selection(_event=None):
        if widget.tag_ranges("sel"):
            widget.clipboard_clear()
            widget.clipboard_append(widget.get("sel.first", "sel.last"))
        return "break"

    def copy_all():
        widget.clipboard_clear()
        widget.clipboard_append(widget.get("1.0", "end-1c"))

    menu = tk.Menu(widget, tearoff=False)
    menu.add_command(label="复制", command=copy_selection)
    menu.add_command(label="复制全部", command=copy_all)
    menu.add_separator()
    menu.add_command(label="全选", command=select_all)

    def popup(event):
        widget.focus_set()
        menu.entryconfigure(0, state="normal" if widget.tag_ranges("sel") else "disabled")
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
        return "break"

    widget.bind("<Button-1>", lambda _event: widget.focus_set(), add="+")
    widget.bind("<Button-3>", popup)
    for sequence in ("<Control-a>", "<Control-A>", "<<SelectAll>>"):
        widget.bind(sequence, select_all)
    for sequence in ("<Control-c>", "<Control-C>", "<<Copy>>"):
        widget.bind(sequence, copy_selection)
    return menu


class SelectableText(tk.Text):
    """A wrapping label replacement that stays read-only and fits its text."""
    def __init__(self, parent, *, text="", textvariable=None, **kwargs):
        style = ttk.Style(parent)
        defaults = dict(height=1, width=1, wrap="word", borderwidth=0,
                        highlightthickness=0, padx=0, pady=0, cursor="xterm",
                        font="TkDefaultFont", background=style.lookup("TLabel", "background"),
                        foreground=style.lookup("TLabel", "foreground"),
                        exportselection=False, takefocus=True, state="disabled")
        super().__init__(parent, **(defaults | kwargs))
        self.copy_menu = enable_text_copy(self)
        self._variable = textvariable
        self._trace = None
        self._resize_job = None
        self.bind("<Configure>", self._schedule_resize, add="+")
        self.set_text(textvariable.get() if textvariable is not None else text)
        if textvariable is not None:
            self._trace = textvariable.trace_add("write", self._variable_changed)

    def _variable_changed(self, *_args):
        self.set_text(self._variable.get())

    def set_text(self, text):
        if text == self.get("1.0", "end-1c"):
            return
        self.configure(state="normal")
        self.delete("1.0", "end")
        self.insert("1.0", text)
        self.configure(state="disabled")
        self._schedule_resize()

    def _schedule_resize(self, _event=None):
        if self._resize_job is None:
            self._resize_job = self.after_idle(self._resize_to_text)

    def _resize_to_text(self):
        self._resize_job = None
        if self.winfo_width() <= 1:
            return
        lines = self.count("1.0", "end", "displaylines")
        height = max(1, lines[0] if lines else 1)
        if int(self.cget("height")) != height:
            self.configure(height=height)

    def destroy(self):
        if self._resize_job is not None:
            self.after_cancel(self._resize_job)
        if self._trace is not None:
            self._variable.trace_remove("write", self._trace)
        super().destroy()
