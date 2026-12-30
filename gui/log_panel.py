"""The network log at the bottom of the window: the same lines as on the console."""

import tkinter as tk
from tkinter import ttk

MAX_LINES = 200


class LogPanel(ttk.Frame):
    def __init__(self, parent, code_font):
        super().__init__(parent, padding=(10, 4, 10, 0))
        self.text = tk.Text(self, height=9, wrap="none", state="disabled", font=(code_font, 9),
                            background="#1f2328", foreground="#d7dce2", borderwidth=0,
                            highlightthickness=0, padx=8, pady=4)
        scrollbar = ttk.Scrollbar(self, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)

    def add(self, line):
        """Only call this in the Tk thread. It also works while the panel is hidden."""
        at_end = self.text.yview()[1] >= 1.0      # don't scroll away from what is being read
        self.text.configure(state="normal")
        self.text.insert("end", line + "\n")
        extra = int(self.text.index("end-1c").split(".")[0]) - 1 - MAX_LINES
        if extra > 0:
            self.text.delete("1.0", f"{extra + 1}.0")
        self.text.configure(state="disabled")
        if at_end:
            self.show_end()

    def show_end(self):
        self.text.yview_moveto(1.0)
