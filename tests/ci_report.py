"""For CI: turn a unittest log into GitHub annotations, one per failing test, which anyone can
read on the run's page (the full log needs a login). Usage: python tests/ci_report.py LOG"""
import re
import sys


def escape(text):
    return text.replace("%", "%25").replace("\r", "").replace("\n", "%0A")


text = open(sys.argv[1], encoding="utf-8", errors="replace").read()
for block in re.split(r"\n={70}\n", text)[1:]:
    head, _, body = block.partition("\n" + "-" * 70 + "\n")
    body = body.split("\n" + "-" * 70 + "\n")[0]
    print(f"::error title={escape(head.strip()[:120])}::{escape(body[-3500:])}")
