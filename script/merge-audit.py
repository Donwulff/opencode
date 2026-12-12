#!/usr/bin/env python3
"""Compare the staged package tree with both parents of an upstream merge."""

import os
import subprocess
import sys
from pathlib import Path


def git(*args):
    return os.fsdecode(subprocess.check_output(["git", *args]))


def paths(*args):
    return set(git("diff", "--no-renames", "--name-only", "-z", *args, "--", "packages/").split("\0")) - {""}


def report(label, files):
    print(f"{label} ({len(files)})")
    for name in sorted(files):
        print(f"  {name}")


os.chdir(Path(__file__).resolve().parents[1])
if len(sys.argv) not in (1, 3):
    sys.exit("Usage: python3 script/merge-audit.py [ours upstream]")
ours, upstream = sys.argv[1:] or ["HEAD", "MERGE_HEAD"]
base = git("merge-base", ours, upstream).strip()
if git("ls-files", "-u"):
    sys.exit("Resolve and stage all conflicts before checking the index.")

# With rename detection off, every rename destination is an addition.
added = paths(ours, upstream, "--diff-filter=A")
previous = paths(base, ours)
current = paths("--cached", upstream)
missing = paths("--cached", upstream, "--diff-filter=D")
unstaged = paths()
print(f"Compared {len(added)} upstream destinations and {len(previous)} previous fork paths")
report("Missing upstream paths", missing)
report("Modified upstream destinations", (added & current) - missing)
report("Previous fork paths now identical to upstream (check for moved or retired behavior)", previous - current)
report("Unstaged package changes", unstaged)
sys.exit(bool(missing or unstaged))
