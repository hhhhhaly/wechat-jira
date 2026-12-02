"""Read-only diagnostic for the visible WeChat message-list control tree.

It does not type, send, download, or modify any WeChat data. The dump is used
to map Enterprise WeChat file-card controls before enabling automated retrieval.
"""

from __future__ import annotations

import argparse


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--group", required=True)
    parser.add_argument("--limit", type=int, default=80)
    parser.add_argument("--windows", action="store_true")
    parser.add_argument("--windows-only", action="store_true")
    args = parser.parse_args()

    from wechatauto.uia_driver import WeChatUIA

    if args.windows:
        import win32gui
        import win32process

        visible = []

        def collect(hwnd, _):
            if not win32gui.IsWindowVisible(hwnd):
                return True
            title = win32gui.GetWindowText(hwnd).strip()
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            area = max(0, right - left) * max(0, bottom - top)
            # Empty-title Qt windows are how newer WeChat builds expose the
            # main frame. Keep large windows as well as titled windows.
            if title or area >= 150000:
                visible.append((pid, hwnd, title, win32gui.GetClassName(hwnd), area))
            return True

        win32gui.EnumWindows(collect, None)
        for pid, hwnd, title, class_name, area in visible:
            print(
                f"WINDOW pid={pid} hwnd={hwnd} class={class_name!r} title={title!r} area={area}",
                flush=True,
            )
        if args.windows_only:
            return 0

    uia = WeChatUIA()
    print(f"ensure_window={uia.ensure_window()}", flush=True)
    print(f"open_chat={uia.open_chat(args.group)}", flush=True)
    message_list = uia._message_list()
    print(f"message_list={bool(message_list)}", flush=True)
    if message_list is None:
        return 1

    for index, control in enumerate(list(message_list.GetChildren())[: args.limit]):
        try:
            rect = control.BoundingRectangle
            print(
                f"CARD {index} class={control.ClassName!r} name={control.Name!r} "
                f"rect=({rect.left},{rect.top},{rect.right},{rect.bottom})",
                flush=True,
            )
            for child_index, child in enumerate(list(control.GetChildren())[:25]):
                print(
                    f"  CHILD {child_index} class={child.ClassName!r} name={child.Name!r}",
                    flush=True,
                )
        except Exception as exc:
            print(f"CARD {index} ERROR {type(exc).__name__}: {exc}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
