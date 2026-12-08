"""Small standard-library terminal editor with local controls and readable output."""
from __future__ import annotations

import codecs
import os
import select
import shutil
import sys
import termios
import tty


class Terminal:
    def __init__(self, prompt):
        self.prompt = prompt
        self.interactive = sys.stdin.isatty() and sys.stdout.isatty()
        self.buffer, self.cursor = "", 0
        self.history, self.history_index = [], 0
        self.sequence, self.pasting = "", False
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.pending = []
        self.attributes = None

    def __enter__(self):
        if self.interactive:
            self.attributes = termios.tcgetattr(sys.stdin.fileno())
            tty.setcbreak(sys.stdin.fileno())
            sys.stdout.write("\x1b[?2004h")
            sys.stdout.flush()
        return self

    def __exit__(self, *_):
        if self.attributes is not None:
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, self.attributes)
            sys.stdout.write("\r\x1b[2K\x1b[?2004l")
            sys.stdout.flush()

    def render(self):
        if not self.interactive:
            return
        prompt = self.prompt()
        before = self.buffer[:self.cursor].replace("\n", " ↵ ")
        after = self.buffer[self.cursor:].replace("\n", " ↵ ")
        width = max(10, shutil.get_terminal_size((80, 24)).columns - len(prompt) - 2)
        visible_before = before[-width:]
        visible_after = after[:max(0, width - len(visible_before))]
        sys.stdout.write("\r\x1b[2K" + prompt + visible_before + visible_after)
        if visible_after:
            sys.stdout.write(f"\x1b[{len(visible_after)}D")
        sys.stdout.flush()

    def write(self, text):
        if self.interactive:
            sys.stdout.write("\r\x1b[2K")
        print(text, flush=True)
        self.render()

    def reset(self):
        self.buffer, self.cursor, self.sequence, self.pasting = "", 0, "", False
        self.render()

    def poll(self, timeout=.1):
        if self.pending:
            return self.pending.pop(0)
        if not select.select([sys.stdin], [], [], timeout)[0]:
            if self.sequence == "\x1b":
                self.sequence = ""
                return "/back"
            return None
        data = os.read(sys.stdin.fileno(), 4096)
        if not data:
            if self.buffer:
                value, self.buffer = self.buffer, ""
                return value
            return "/exit"
        decoded = self.decoder.decode(data)
        if not self.interactive:
            lines = (self.buffer + decoded).split("\n")
            self.buffer = lines.pop()
            self.pending.extend(line.rstrip("\r") for line in lines)
            return self.pending.pop(0) if self.pending else None
        for char in decoded:
            self.key(char)
        self.render()
        return self.pending.pop(0) if self.pending else None

    def key(self, char):
        if self.sequence or char == "\x1b":
            self.sequence += char
            seq = self.sequence
            if seq in ("\x1b", "\x1b[", "\x1bO") or (seq.startswith("\x1b[") and seq[-1].isdigit()):
                return
            self.sequence = ""
            if seq == "\x1b[200~":
                self.pasting = True
            elif seq == "\x1b[201~":
                self.pasting = False
            elif not self.pasting:
                if seq in ("\x1b[A", "\x1b[B") and self.history:
                    self.history_index = max(0, min(len(self.history), self.history_index + (-1 if seq.endswith("A") else 1)))
                    self.buffer = self.history[self.history_index] if self.history_index < len(self.history) else ""
                    self.cursor = len(self.buffer)
                elif seq == "\x1b[D":
                    self.cursor = max(0, self.cursor - 1)
                elif seq == "\x1b[C":
                    self.cursor = min(len(self.buffer), self.cursor + 1)
                elif seq in ("\x1b[H", "\x1bOH", "\x1b[1~"):
                    self.cursor = 0
                elif seq in ("\x1b[F", "\x1bOF", "\x1b[4~"):
                    self.cursor = len(self.buffer)
                elif seq == "\x1b[3~":
                    self.buffer = self.buffer[:self.cursor] + self.buffer[self.cursor + 1:]
            return
        if self.pasting:
            if char == "\r":
                char = "\n"
            if char.isprintable() or char in ("\n", "\t"):
                self.buffer = self.buffer[:self.cursor] + char + self.buffer[self.cursor:]
                self.cursor += len(char)
            return
        if char in ("\n", "\r"):
            value = self.buffer
            self.buffer, self.cursor = "", 0
            self.write(self.prompt() + value)
            if value and (not self.history or self.history[-1] != value):
                self.history.append(value)
                self.history = self.history[-200:]
            self.history_index = len(self.history)
            self.pending.append(value)
        elif char == "\x04":
            if not self.buffer:
                self.pending.append("/exit")
        elif char in ("\x7f", "\x08") and self.cursor:
            self.buffer = self.buffer[:self.cursor - 1] + self.buffer[self.cursor:]
            self.cursor -= 1
        elif char == "\x01":
            self.cursor = 0
        elif char == "\x05":
            self.cursor = len(self.buffer)
        elif char == "\x15":
            self.buffer = self.buffer[self.cursor:]
            self.cursor = 0
        elif char == "\x17":
            left = self.buffer[:self.cursor].rstrip()
            left = left[:left.rfind(" ") + 1]
            self.buffer = left + self.buffer[self.cursor:]
            self.cursor = len(left)
        elif char.isprintable():
            self.buffer = self.buffer[:self.cursor] + char + self.buffer[self.cursor:]
            self.cursor += 1
