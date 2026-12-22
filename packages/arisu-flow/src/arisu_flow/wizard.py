"""Interactive CLI setup wizard (`arisu-flow init`)."""

from __future__ import annotations

import getpass
from collections.abc import Callable
from pathlib import Path

from arisu_flow.env_manager import (
    CHANNEL_SCHEMAS,
    apply_env_update,
    default_user_env_path,
    get_channel_config_status,
    preview_env_update,
)


def run_interactive_init(
    *,
    env_path: Path | str | None = None,
    input_fn: Callable[[str], str] = input,
    secret_fn: Callable[[str], str] = getpass.getpass,
    print_fn: Callable[[str], None] = print,
) -> int:
    """Run an interactive setup wizard for `~/.arisu-flow/.env`."""
    target = Path(env_path) if env_path else default_user_env_path()
    status = get_channel_config_status(target)

    print_fn("arisu-flow init (local .env setup)")
    print_fn("------------------------------------------------------------")
    print_fn(f"Target file: {target}")
    print_fn("Secrets stay local and are masked in every diff preview.")
    print_fn("")
    print_fn("Current channels:")
    for ch_id, ch in status["channels"].items():
        flag = "configured" if ch["configured"] else "not set"
        print_fn(f"  - {ch['label']} ({ch_id}): {flag}")
    print_fn("")

    updates: dict[str, str] = {}
    for _ch_id, schema in CHANNEL_SCHEMAS.items():
        ans = input_fn(f"Configure {schema['label']}? [y/N]: ").strip().lower()
        if ans not in ("y", "yes"):
            continue
        print_fn(f"  {schema['description']}")
        for field in schema["fields"]:
            key = field["key"]
            default_val = field.get("default", "")
            hint = field.get("hint", "")
            suffix = f" [default: {default_val}]" if default_val else ""
            if hint:
                print_fn(f"    {hint}")
            if field.get("secret"):
                val = secret_fn(f"  {field['label']} ({key}, hidden, blank to skip): ").strip()
            else:
                val = input_fn(f"  {field['label']} ({key}){suffix}: ").strip()
                if not val and default_val:
                    val = str(default_val)
            if val:
                updates[key] = val
        print_fn("")

    preview = preview_env_update(target, updates)
    if preview["change_count"] == 0:
        print_fn("No changes to write. Exiting.")
        return 0

    print_fn("------------------------------------------------------------")
    print_fn(f"Planned updates to {target}:")
    for ch in preview["changes"]:
        print_fn(f"  [{ch['action'].upper()}] {ch['key']} = {ch['preview_value']}")
    print_fn("------------------------------------------------------------")

    confirm = input_fn("Write these changes to .env? [y/N]: ").strip().lower()
    if confirm not in ("y", "yes"):
        print_fn("Cancelled. No files were modified.")
        return 0

    result = apply_env_update(target, updates)
    print_fn(f"Saved {result['change_count']} change(s) to {result['env_path']}.")
    print_fn("Next steps:")
    print_fn("  1. Check status : arisu-flow doctor --json")
    print_fn('  2. Dry-run send : arisu-flow dispatch telegram --text "Hello" --dry-run')
    print_fn("  3. Open web UI  : arisu-flow ui")
    return 0
