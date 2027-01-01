# Mouse tracking is a terminal emulator mode, separate from the kernel's tty settings.
MOUSE_OFF = b"".join(
    f"\x1b[?{mode}l".encode() for mode in (9, 1000, 1001, 1002, 1003, 1005, 1006, 1015, 1016)
)
