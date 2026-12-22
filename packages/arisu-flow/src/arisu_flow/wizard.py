"""Interactive, transparent CLI setup wizard (`arisu-flow init`)."""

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
    """Run an interactive, user-controlled setup wizard for `~/.arisu-flow/.env`."""
    target = Path(env_path) if env_path else default_user_env_path()
    status = get_channel_config_status(target)

    print_fn("============================================================")
    print_fn("  Arisu Flow Setup Wizard (BYOK, Lokal, 100% Transparan)")
    print_fn("============================================================")
    print_fn(f"File konfigurasi target : {target}")
    print_fn("Semua token/password disimpan lokal dan tidak pernah dikirim ke pihak ketiga.")
    print_fn("")
    print_fn("Status channel saat ini:")
    for ch_id, ch in status["channels"].items():
        flag = "TERKONFIGURASI" if ch["configured"] else "belum diatur"
        print_fn(f"  - {ch['label']} ({ch_id}): {flag}")
    print_fn("")

    updates: dict[str, str] = {}
    for _ch_id, schema in CHANNEL_SCHEMAS.items():
        ans = input_fn(f"Atur channel {schema['label']} sekarang? [y/N]: ").strip().lower()
        if ans not in ("y", "ya", "yes"):
            continue
        print_fn(f"  {schema['description']}")
        for field in schema["fields"]:
            key = field["key"]
            default_val = field.get("default", "")
            hint = field.get("hint", "")
            suffix = f" [default: {default_val}]" if default_val else ""
            prompt = f"  {field['label']} ({key}){suffix}: "
            if hint:
                print_fn(f"    Info: {hint}")
            if field.get("secret"):
                val = secret_fn(f"  {field['label']} ({key}, tersembunyi, kosong=lewati): ").strip()
            else:
                val = input_fn(prompt).strip()
                if not val and default_val:
                    val = str(default_val)
            if val:
                updates[key] = val
        print_fn("")

    preview = preview_env_update(target, updates)
    if preview["change_count"] == 0:
        print_fn("Tidak ada perubahan yang perlu disimpan. Keluar dengan aman.")
        return 0

    print_fn("------------------------------------------------------------")
    print_fn(f"Preview perubahan pada {target}:")
    for ch in preview["changes"]:
        print_fn(f"  [{ch['action'].upper()}] {ch['key']} = {ch['preview_value']}")
    print_fn("------------------------------------------------------------")

    confirm = input_fn("Simpan perubahan ke file .env tersebut? [y/N]: ").strip().lower()
    if confirm not in ("y", "ya", "yes"):
        print_fn("Dibatalkan oleh pengguna. Tidak ada file yang diubah.")
        return 0

    result = apply_env_update(target, updates)
    print_fn(f"Tersimpan ({result['change_count']} perubahan) di: {result['env_path']}")
    print_fn("Langkah berikutnya:")
    print_fn("  1. Cek status  : arisu-flow doctor --json")
    print_fn('  2. Uji preview : arisu-flow dispatch telegram --text "Halo" --dry-run')
    print_fn("  3. Buka GUI    : arisu-flow ui")
    return 0
