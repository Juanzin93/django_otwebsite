"""Staff page on the AI character's self-review (/srv/hero_brain/self_review): what it noticed, tried and
keeps. Read from a file it writes; the buttons leave a small file it picks up within half a minute."""
import json
import time
import uuid
from datetime import datetime
from pathlib import Path

from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.shortcuts import redirect, render

JOURNAL = Path("/srv/hero_journal")


@staff_member_required
def ai_admin(request):
    if request.method == "POST":
        what, which = request.POST.get("do", ""), request.POST.get("id", "")
        if what in ("pause", "resume") or (what == "veto" and which.isalnum() and len(which) <= 16):
            try:
                tmp = JOURNAL / "commands" / f"{uuid.uuid4().hex}.tmp"
                tmp.write_text(json.dumps({"do": what, "id": which}))
                tmp.rename(tmp.with_suffix(".json"))
                messages.success(request, "Sent. It takes effect within half a minute (a test under way may finish first).")
            except OSError as e:
                messages.error(request, f"Could not leave the note: {e}")
        return redirect("ai_admin")
    try:
        data = json.loads((JOURNAL / "journal.json").read_text())
    except (OSError, ValueError):
        data = {}
    when = lambda t: datetime.fromtimestamp(t).strftime("%b %d %H:%M")  # noqa: E731
    entries = [{**e, "when": when(e["t"])} for e in reversed(data.get("journal") or [])]
    for e in entries:
        e["details"] = (e.get("lines") or []) + [f"{p['title']} (about {p['cost']} experience)" for p in e.get("problems") or []] + [
            f"pair {i + 1}: {p['diff']:+} with it (as he is: {p['a']['exp']} exp, {p['a']['gold']} gold, {p['a']['deaths']} deaths; "
            f"with it: {p['b']['exp']} exp, {p['b']['gold']} gold, {p['b']['deaths']} deaths)"
            for i, p in enumerate((e.get("pairs") or []) + (e.get("general") or []))]
    return render(request, "admin/ai.html", {"d": data, "entries": entries, "updated": when(data["updated"]) if data.get("updated") else "never",
                                             "stale": time.time() - data.get("updated", 0) > 7200})
