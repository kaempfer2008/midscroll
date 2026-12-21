# Fork notes (kaempfer2008/midscroll)

Changes on top of upstream gnhen/midscroll:

- **TOGGLE_HOLD_MS** (upstream PR #5): short middle clicks pass through natively
  (tab close / link open), holding starts autoscroll.
- **Toggle mode anchors the pointer** at the scroll origin; motion only drives
  scroll speed. Ghost cursor follows the hand.
- **Hold >= TOGGLE_HOLD_MS enters scroll mode while the button is still held**
  (and moving beyond the dead zone starts it immediately), so the icon is the cue.
- **Left-click stop** warps the pointer to the ghost position; **middle-click
  stop** leaves it at the anchor.
- **Overlay draws real theme cursors**: `all-scroll` at the anchor, directional
  `n/s/e/w` + diagonals for the ghost (Chromium `MiddleClickAutoscrollCursor`
  mapping); diagonal only when the minor axis is >= 50 % of the major one.
- **Hides the real cursor while scrolling**: swaps KWin to a blank cursor theme
  (`~/.local/share/icons/midscroll-blank`) and uses XFixesHideCursor for
  XWayland apps (Steam); both restored afterwards, crash-safe via state file.
- Cursors drawn fully opaque.

Install: `sudo ./setup.sh` (Arch/CachyOS). Config: `/etc/midscroll.conf`.
