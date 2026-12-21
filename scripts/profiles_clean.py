#!/usr/bin/env python3
"""Housekeeping for browser profiles made by scripts/login_account.py.

    python scripts/profiles_clean.py                    # size report + delete caches of every profile
    python scripts/profiles_clean.py --dry-run          # only show what would be removed
    python scripts/profiles_clean.py --prune-orphans    # also delete profiles whose account is not in accounts.json
    python scripts/profiles_clean.py --wipe acc_003     # delete one profile completely (cookies stay in accounts.json)

Cookies, local storage and preferences of a profile are never touched by the cache cleanup.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.config import load_settings  # noqa: E402
from src.profiles import (  # noqa: E402
    clean_profile,
    dir_size,
    find_orphan_profiles,
    fmt_size,
    list_profiles,
    load_accounts,
    validate_account_id,
    wipe_profile,
)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--accounts", help="accounts.json path (default: ACCOUNTS_FILE)")
    ap.add_argument("--profiles-dir", help="profiles dir (default: PROFILES_DIR)")
    ap.add_argument("--dry-run", action="store_true", help="show, do not delete")
    ap.add_argument("--prune-orphans", action="store_true", help="delete profiles of accounts that are not in accounts.json")
    ap.add_argument("--wipe", metavar="ID", help="delete the whole profile of one account")
    args = ap.parse_args()

    settings = load_settings()
    profiles_dir = Path(args.profiles_dir or settings.profiles_dir)
    known = {a.get("id") for a in load_accounts(args.accounts or settings.accounts_file) if isinstance(a, dict)}
    limit = settings.profile_max_mb * 1024 * 1024

    if args.wipe:
        target = profiles_dir / validate_account_id(args.wipe)
        if not target.is_dir():
            print(f"no profile {target}")
            return 1
        if args.dry_run:
            print(f"would wipe {target} ({fmt_size(dir_size(target))})")
        else:
            print(f"wiped {target}: {fmt_size(wipe_profile(target))} freed")
        return 0

    total_before = total_after = 0
    for prof in list_profiles(profiles_dir):
        before = dir_size(prof)
        freed, removed = clean_profile(prof, dry_run=args.dry_run)
        after = before - freed if args.dry_run else dir_size(prof)
        total_before += before
        total_after += after
        flag = "  ORPHAN (account not in accounts.json)" if prof.name not in known else ""
        over = f"  ABOVE {settings.profile_max_mb} MB" if after > limit else ""
        print(f"{prof.name:<16} {fmt_size(before):>10} -> {fmt_size(after):>10}  ({len(removed)} junk dirs){flag}{over}")
    print(f"total: {fmt_size(total_before)} -> {fmt_size(total_after)}{' (dry run)' if args.dry_run else ''}")

    orphans = find_orphan_profiles(profiles_dir, {k for k in known if k})
    if orphans and args.prune_orphans:
        for prof in orphans:
            if args.dry_run:
                print(f"would delete orphan {prof.name} ({fmt_size(dir_size(prof))})")
            else:
                print(f"deleted orphan {prof.name}: {fmt_size(wipe_profile(prof))}")
    elif orphans:
        print(f"{len(orphans)} orphan profile(s): {', '.join(p.name for p in orphans)} (use --prune-orphans to delete)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
