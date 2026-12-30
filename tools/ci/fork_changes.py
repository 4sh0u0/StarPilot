#!/usr/bin/env python3
"""List what this fork changes relative to the upstream commit it was last synced to.

Upstream already tests its own code, so fork checks only cover the files listed here:
  files  Python files the fork added or edited
  py     pytest files the fork added or edited, or that are named after a file it edited
  mjs    the same for the Galaxy web page's Node tests
"""
import argparse
import subprocess
from pathlib import PurePosixPath


def git(*args):
  return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.splitlines()


def changed_files(base):
  files = []
  for line in git("diff", "--raw", "--no-abbrev", "--no-renames", "--diff-filter=d", base, "HEAD"):
    metadata, path = line.split("\t", 1)
    _, _, before, after, _ = metadata.split()
    if before != after:  # skip files where only the mode differs
      files.append(PurePosixPath(path))
  return files


def is_test(path, suffix):
  return path.suffix == suffix and path.name.startswith("test_")


def named_after(test, source):
  """test_dsu_bypass_callers.py covers dsu_bypass.py; one-word names only count next to the source."""
  subject = source.stem.replace("-", "_")
  if "_" in subject:
    return f"_{subject}_" in f"{test.stem}_"
  package = source.parent
  while package.name in ("js", "css", "web"):
    package = package.parent
  return test.stem == f"test_{subject}" and test.parent == package / "tests"


def affected_tests(changed, suffix):
  sources = [path for path in changed if "tests" not in path.parts and path.suffix in (".py", ".js", ".sh")]
  tests = [path for path in map(PurePosixPath, git("ls-files", f"*test_*{suffix}")) if is_test(path, suffix)]
  return [test for test in tests if test in changed or any(named_after(test, source) for source in sources)]


def main():
  parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  parser.add_argument("base", help="upstream commit the fork was last synced to")
  parser.add_argument("kind", choices=("files", "py", "mjs"))
  args = parser.parse_args()
  changed = changed_files(args.base)
  selected = [path for path in changed if path.suffix == ".py"] if args.kind == "files" else affected_tests(changed, f".{args.kind}")
  for path in selected:
    print(path)


if __name__ == "__main__":
  main()
