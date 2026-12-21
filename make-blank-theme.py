#!/usr/bin/env python3
"""Create ~/.local/share/icons/midscroll-blank - every cursor 1x1 transparent."""
import os
import struct

w = h = 1
chunk = struct.pack("<9I", 40, 0xfffd0002, 24, 1, w, h, 0, 0, 0) + struct.pack("<I", 0)
toc = struct.pack("<III", 0xfffd0002, 24, 16 + 12)
data = b"Xcur" + struct.pack("<III", 16, 0x10000, 1) + toc + chunk

theme = os.path.expanduser("~/.local/share/icons/midscroll-blank")
os.makedirs(theme + "/cursors", exist_ok=True)
open(theme + "/cursors/__blank__", "wb").write(data)
src = "/usr/share/icons/breeze_cursors/cursors"
names = os.listdir(src) if os.path.isdir(src) else []
extra = ["default", "left_ptr", "all-scroll", "fleur", "n-resize", "s-resize",
         "e-resize", "w-resize", "ne-resize", "nw-resize", "se-resize",
         "sw-resize", "top_side", "bottom_side", "left_side", "right_side",
         "top_left_corner", "top_right_corner", "bottom_left_corner",
         "bottom_right_corner"]
for n in sorted(set(names) | set(extra)):
    tgt = theme + "/cursors/" + n
    if not os.path.lexists(tgt):
        os.symlink("__blank__", tgt)
open(theme + "/index.theme", "w").write(
    "[Icon Theme]\nName=midscroll-blank\nComment=hidden cursor during autoscroll\n")
print("midscroll-blank theme written:", theme)
