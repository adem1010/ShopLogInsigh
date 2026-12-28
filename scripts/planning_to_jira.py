"""Convertit PLANNING.md en CSV importable dans Jira Cloud (1 epic par sprint, 1 tâche par case).

Usage : python3 scripts/planning_to_jira.py [PLANNING.md] [docs/jira/shoplog-jira.csv]
"""
from __future__ import annotations

import csv
import re
import sys
import unicodedata
from pathlib import Path

HEADER = ["Work item ID", "Work type", "Parent", "Summary", "Description", "Status", "Priority", "Labels", "Labels"]
MAX_SUMMARY = 200  # limite Jira : 255


def plain(text: str) -> str:
    return re.sub(r"\*\*|`|(?<!\w)\*(?=\w)|(?<=[\w)])\*(?!\w)", "", text).strip()


def slug(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def shorten(text: str) -> str:
    return text if len(text) <= MAX_SUMMARY else text[:MAX_SUMMARY].rsplit(" ", 1)[0] + "…"


def parse(md: str) -> list[dict]:
    sprints, sprint, section = [], None, ""
    for line in md.splitlines():
        if line.startswith("## "):
            m = re.match(r"## (Sprint (\d+) — .+)", line)
            sprint = {"num": m[2], "title": m[1], "notes": [], "tasks": []} if m else None
            section = ""
            if sprint:
                sprints.append(sprint)
        elif sprint is None:
            continue
        elif line.startswith("### "):
            section = line[4:].strip()
        elif m := re.match(r"(\s*)- \[([ x])\] (.+)", line):
            if m[1]:  # sous-case : reste dans la description de la tâche parente
                sprint["tasks"][-1]["subs"].append(f"- [{m[2]}] {plain(m[3])}")
            else:
                sprint["tasks"].append({"text": m[3], "done": m[2] == "x", "section": section, "subs": []})
        elif line.strip() and line.strip() != "---":
            sprint["notes"].append(plain(line))
    return sprints


def status(task: dict) -> str:
    if task["done"]:
        return "Terminé"
    # case ouverte avec une note en italique « en place… », « fait pour… » : commencée
    return "En cours" if re.search(r"— \*(fait|en cours|en place|importés)", task["text"]) else "À faire"


def priority(sprint: dict) -> str:
    return "High" if "(P0)" in sprint["title"] else "Medium"


def rows(sprints: list[dict]) -> list[list[str]]:
    out, next_id = [], 1
    for sp in sprints:
        epic, states = next_id, [status(t) for t in sp["tasks"]]
        next_id += 1
        epic_status = "Terminé" if set(states) == {"Terminé"} else "À faire" if set(states) == {"À faire"} else "En cours"
        label = f"sprint-{sp['num']}"
        out.append([epic, "Epic", "", sp["title"], "\n".join(sp["notes"]), epic_status, priority(sp), label, ""])
        for t, st in zip(sp["tasks"], states):
            text = plain(t["text"])
            desc = "\n".join(filter(None, [t["section"] and f"Section : {t['section']}", text, *t["subs"]]))
            out.append([next_id, "Task", epic, shorten(text), desc, st, priority(sp), label, slug(t["section"].split(" (")[0])])
            next_id += 1
    return out


def main() -> None:
    src = Path(sys.argv[1] if len(sys.argv) > 1 else "PLANNING.md")
    dst = Path(sys.argv[2] if len(sys.argv) > 2 else "docs/jira/shoplog-jira.csv")
    data = rows(parse(src.read_text(encoding="utf-8")))
    dst.parent.mkdir(parents=True, exist_ok=True)
    with dst.open("w", encoding="utf-8", newline="") as fh:
        csv.writer(fh).writerows([HEADER, *data])
    print(f"{dst} : {len(data)} tickets")


if __name__ == "__main__":
    main()
