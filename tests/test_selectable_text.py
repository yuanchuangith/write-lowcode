"""Clipboard and layout checks for read-only informational text."""
from __future__ import annotations

import unittest

try:
    import tkinter as tk
    from gxp_project_context.text_widgets import SelectableText
except ImportError:
    tk = None


@unittest.skipIf(tk is None, "Tk is not installed")
class SelectableTextTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
            self.root.withdraw()
        except tk.TclError as error:
            self.skipTest("Tk display is unavailable: " + str(error))
        self.addCleanup(self.root.destroy)

    def test_select_copy_menu_and_shortcuts_preserve_read_only_text(self):
        message = "平台拒绝登录（HTTP 403）。\n登录接口：https://fixture.invalid/gxp2/api/auth/login\n项目配置已保留。"
        widget = SelectableText(self.root, text=message)
        widget.insert("1.0", "must not edit")
        widget.delete("1.0", "end")
        self.assertEqual(message, widget.get("1.0", "end-1c"))
        widget.tag_add("sel", "1.0", "1.6")
        widget.copy_menu.invoke(0)
        self.assertEqual("平台拒绝登录", self.root.clipboard_get())
        widget.copy_menu.invoke(1)
        self.assertEqual(message, self.root.clipboard_get())
        widget.event_generate("<<SelectAll>>")
        widget.event_generate("<<Copy>>")
        self.assertEqual(message, self.root.clipboard_get())

    def test_unchanged_variable_update_keeps_selection_and_new_message_updates(self):
        variable = tk.StringVar(self.root, "原项目保留")
        widget = SelectableText(self.root, textvariable=variable)
        widget.tag_add("sel", "1.0", "1.3")
        selected = widget.tag_ranges("sel")
        variable.set(variable.get())
        self.assertEqual(selected, widget.tag_ranges("sel"))
        variable.set("错误内容已更新\n包含第二行")
        self.assertEqual(variable.get(), widget.get("1.0", "end-1c"))
        self.assertEqual("disabled", widget.cget("state"))

    def test_wrapped_height_follows_available_width_and_new_content(self):
        message = "平台拒绝登录（HTTP 403）。请核对登录接口、账号及访问权限；项目配置已保留。\n登录接口：https://fixture.invalid/long-platform-prefix/api/auth/login\n" * 8
        variable = tk.StringVar(self.root, message)
        widget = SelectableText(self.root, textvariable=variable)
        widget.place(x=0, y=0, width=260)
        self.root.update_idletasks()
        narrow_height = int(widget.cget("height"))
        self.assertGreater(narrow_height, 2)
        self.assertEqual(narrow_height, widget.count("1.0", "end", "displaylines")[0])
        widget.place_configure(width=700)
        self.root.update_idletasks()
        self.assertLess(int(widget.cget("height")), narrow_height)
        variable.set("已完成")
        self.root.update_idletasks()
        self.assertEqual(1, int(widget.cget("height")))


if __name__ == "__main__":
    unittest.main()
