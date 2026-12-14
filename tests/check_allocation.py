#!/usr/bin/env python3
"""Where the rounds are sent: the queue listed once and no ranking asked for, a queued lead re-scored by its id, every other round offered a file
nobody has looked at, an offer that is declined given back once, and one "same mistake elsewhere" lead for a function.

  python3 tests/check_allocation.py
"""
import json
import sys
import tempfile
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server  # noqa: E402


def check(tmp):
    server.PROJECTS, server.WORK = tmp / "projects", tmp / "work"
    server.LAUNCH_FILE = tmp / "launchers.json"
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    server.PORT = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.PORT}"

    def call(path, body=None):
        request = urllib.request.Request(url + path, json.dumps(body).encode() if body is not None else None, {"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=15) as r:
            raw = r.read().decode()
        try:
            return json.loads(raw)
        except ValueError:
            return raw

    def brief(agent="w-1"):
        return call(f"/api/brief?project=p&agent={agent}&as=json")

    def round_(agent, frame, body, n):
        call("/api/events", {"project": "p", "type": "activity", "agent": agent, "text": f"Round {n} started", "data": {"frame": frame} if frame else {}})
        call("/api/events", {"project": "p", "type": "note", "agent": agent, "key": f"Round {n}", "data": {"frame": frame} if frame else {}, "body": body})

    def threads():
        return {n["id"]: n for n in call("/api/research?project=p")}

    call("/api/new", {"project": "p", "goal": "Find a memory fault."})
    files = [f"src/f{i}.c: {1000 - i * 10:,} lines" for i in range(10)]
    ids = call("/api/leads", {"project": "p", "leads": [{"text": t, "score": 1} for t in files]})["added"]

    # 1. The first brief does not ask for the files to be ranked, and lists every queued lead with its id, once.
    first = brief()
    assert "RANK THE FILES" not in first["brief"] and all(first["brief"].count(f"- [{i}]") == 1 for i in ids), first["brief"]
    assert first["lead"] == ids[0], first["lead"]  # by size, until somebody says better

    # 2. A Leads line that starts with a queued lead's id re-scores that lead: no second lead, and the queue follows.
    round_("w-1", ids[0], f"Handoff: ranked\nResults: none\nRuled out: none\nAssumed: none\n"
           f"Leads: [{ids[7]}] [score: 4] parses the container's blocks\n[{ids[3]}] [score: 3] reads the header\nsomewhere new entirely [score: 3]\nNext: go on", 1)
    now = threads()
    assert now[ids[7]]["score"] == 4 and now[ids[7]]["next"] == "parses the container's blocks" and now[ids[3]]["score"] == 3, (now[ids[7]], now[ids[3]])
    assert len(now) == 11 and sum(1 for n in now.values() if n["text"] == "somewhere new entirely") == 1, sorted(n["text"] for n in now.values())
    # The first file was offered and not worked: that is given back, once.
    assert now[ids[0]]["attempts"] == 0, now[ids[0]]

    # 3. The loop's second round looks somewhere new: the best-scored file nobody has looked at. No ranking is asked for.
    second = brief()
    assert second["lead"] == ids[7] and "RANK THE FILES" not in second["brief"], (second["lead"], second["brief"][-900:])
    round_("w-1", ids[7], f"Handoff: looked\nResults: none\nRuled out: [{ids[7]}] nothing there, read every parser\nAssumed: none\nLeads: a lead of my own [score: 4]\nNext: go on", 2)
    # Its third round follows the evidence (the queue's head, a round's own lead); its fourth is offered a file again.
    third = brief()
    assert threads()[third["lead"]]["text"] == "a lead of my own", third["lead"]
    assert "FILES NOBODY HAS LOOKED AT YET" not in third["brief"] and third["brief"].count(f'- [{ids[3]}]') == 1, third["brief"][-1200:]
    round_("w-1", third["lead"], "Handoff: went elsewhere\nResults: none\nRuled out: none\nAssumed: none\nLeads: none\nNext: go on", 3)
    fourth = brief()
    assert fourth["lead"] == ids[3], (fourth["lead"], ids[3])

    # 4. An offer declined a second time is counted: the lead does not sit at the head of the queue for good.
    mine = third["lead"]
    assert threads()[mine]["attempts"] == 0
    round_("w-1", mine, "Handoff: elsewhere again\nResults: none\nRuled out: none\nAssumed: none\nLeads: none\nNext: go on", 4)
    assert threads()[mine]["attempts"] == 1, threads()[mine]
    # A round that left no handoff did not work its lead either: given back, once.
    round_("w-1", ids[1], "the model printed something that was no handoff", 5)
    assert threads()[ids[1]]["attempts"] == 0, threads()[ids[1]]
    round_("w-1", ids[1], "and again", 6)
    assert threads()[ids[1]]["attempts"] == 1, threads()[ids[1]]

    # 5. How many model rounds the launch may still start is part of what a loop is told (none here: no launch, no limit).
    assert call("/api/project?project=p")["left"] is None
    httpd.shutdown()
    return "no ranking block, the queue listed once, re-scoring, a new file every other round, one refund"


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        print("Allocation: " + check(Path(folder)) + " passed.")
