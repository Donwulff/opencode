"""Read the optional per-pool filesystem admission policy beside a ledger."""

import json
import os
from pathlib import Path


def storage_gate(database, pool):
    policy_path = database.with_name(database.name + '.storage.json')
    try:
        policy = json.loads(policy_path.read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return 'storage_policy_unavailable'
    if not isinstance(policy, dict):
        return 'storage_policy_invalid'
    checks = policy.get(pool, [])
    if not isinstance(checks, list):
        return 'storage_policy_invalid'
    for check in checks:
        if not isinstance(check, dict) or set(check) != {'path', 'min_bytes', 'min_inodes', 'mountpoint'}:
            return 'storage_policy_invalid'
        path, min_bytes, min_inodes, mountpoint = (check[key] for key in
            ('path', 'min_bytes', 'min_inodes', 'mountpoint'))
        if (not isinstance(path, str) or not Path(path).is_absolute()
                or type(min_bytes) is not int or min_bytes < 0
                or type(min_inodes) is not int or min_inodes < 0
                or type(mountpoint) is not bool):
            return 'storage_policy_invalid'
        try:
            if mountpoint and not os.path.ismount(path):
                return f'storage_path_unavailable:{path}'
            usage = os.statvfs(path)
        except (OSError, ValueError):
            return f'storage_path_unavailable:{path}'
        available = usage.f_bavail * usage.f_frsize
        if available < min_bytes:
            return f'storage_bytes:{path}:{available}<{min_bytes}'
        if usage.f_files and usage.f_favail < min_inodes:
            return f'storage_inodes:{path}:{usage.f_favail}<{min_inodes}'
    return None
