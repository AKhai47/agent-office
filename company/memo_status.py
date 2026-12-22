"""Show who has received each company memo, or take one back.

Run from the project folder:
  python -m company.memo_status                    who has read the latest memos
  python -m company.memo_status retract            take back the newest memo
  python -m company.memo_status retract "Title"    take back a memo by its title

An agent counts as having read a memo once the memo was part of its instructions on a run that
reached the model. Agents get memos on their next task, so an agent that hasn't worked since the
memo went out shows as waiting.
"""
import datetime as dt
import json
import sys

from . import org
from .runner import MEMO_FILE, _memo_lock, event, load_memos, load_reads, memo_id


def fmt(ts):
    try:
        return dt.datetime.fromisoformat(ts).astimezone().strftime("%b %d %I:%M %p")
    except Exception:
        return ts


def main():
    memos = load_memos()
    if not memos:
        print("No memos yet.")
        return
    reads = load_reads()
    for m in memos[-3:]:
        got = reads.get(memo_id(m), {})
        team = [a for a in org.AGENTS if a["id"] != m.get("by")]
        done = [a for a in team if a["id"] in got]
        print(f"\n{m['title']}  (posted {fmt(m['at'])})")
        print(f"Read by {len(done)} of {len(team)} agents")
        for a in team:
            mark = f"read {fmt(got[a['id']])}" if a["id"] in got else "waiting (gets it on their next task)"
            print(f"  {'✓' if a['id'] in got else '·'} {a['name']:<28} {mark}")


def retract(title=None):
    with _memo_lock:
        memos = load_memos()
        if not memos:
            print("No memos to retract.")
            return
        gone = [m for m in memos if m["title"] == title] if title else [memos[-1]]
        if not gone:
            print(f'No memo titled "{title}". Titles: ' + "; ".join(m["title"] for m in memos[-5:]))
            return
        keep = [m for m in memos if m not in gone]
        MEMO_FILE.write_text(json.dumps(keep, indent=1), encoding="utf-8")
    for m in gone:
        event(m.get("by") or "ceo", None, "memo_retract", m["title"])
        print(f"Retracted \"{m['title']}\". It is out of every agent's instructions from their next run.")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "retract":
        retract(" ".join(sys.argv[2:]) or None)
    else:
        main()
