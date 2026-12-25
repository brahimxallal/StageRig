"""Speaks the add-on's line protocol without audio tools. A JSON file says how it behaves, also while it runs.

As the real one, it counts percent only where it can, and reports "gpu" only while it works on the graphics card.

start: seconds before it answers, protocol: number in hello, search: seconds, entries: {typed text: results},
made: what was done other than asked, steps, step: work per phase (step may be {source: seconds}),
die: [source, phase], while separating only on the graphics card,
stay: [source, phase] that it doesn't leave until the plan changes, hang: phase or "ping", deaf: ignores cancel and pace,
error: {source: code}, seconds: length of the recording,
chart: fields that differ, pro: fields that differ after the chords were heard again, big: {source: other content},
nonsense: lines before each answer, with the number of the question in place of "ID".
"""

import json
import os
import queue
import sys
import threading
import time
import wave

RATE = 44100
plan = sys.argv[1]
jobs, cancelled, state, out = queue.Queue(), set(), {"pace": "full", "provider": "cpu"}, threading.Lock()


def conf(key, default=None):
    with open(plan, encoding="utf-8") as f:
        return json.load(f).get(key, default)


if os.name == "nt":
    import msvcrt

    def hold(gate, on):
        msvcrt.locking(gate.fileno(), msvcrt.LK_NBLCK if on else msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def hold(gate, on):
        fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB if on else fcntl.LOCK_UN)


def note(*row):
    """One line in the log. Two writers at once, a thread here or the process before this one, land on top of each
    other on Windows, so one writes at a time."""
    with open(plan + ".lock", "a") as gate:
        while True:
            try:
                hold(gate, True)
                break
            except OSError:
                time.sleep(0.001)
        try:
            with open(plan + ".log", "a", encoding="utf-8") as f:
                f.write(json.dumps(row) + "\n")
        finally:
            hold(gate, False)


def send(**message):
    with out:
        print(json.dumps(message), flush=True)


def read():
    for line in sys.stdin:
        message = json.loads(line)
        if message["op"] == "cancel":
            if not conf("deaf"):
                cancelled.add(message["job"])
        elif message["op"] == "pace":
            note("pace", message["pace"])
            if not conf("deaf"):
                state["pace"] = message["pace"]
        elif message["op"] == "ping":
            if conf("hang") != "ping":
                send(id=message["id"], ok=True)
        else:
            jobs.put(message)
    jobs.put(None)


class Cancelled(Exception):
    pass


def answer(message):
    """One bar of silence, then the music: 4/4 at 120, a chord per bar."""
    made = dict(offset=0.0, downbeat=0.5, meter=[4, 4], factor=1.0, bpm=120.0, lock=True, pitch=0, mute=[])
    made.update({k: v for k, v in message["want"].items() if v is not None}, renderer=2)
    made.update(conf("made", {}))
    music = conf("seconds", 60)
    bars = int(music * made["bpm"] / 240)
    frames = round((bars + 1) * 240 / made["bpm"] * RATE)
    write(message, frames)
    return dict(recording=recording(message), made=made, wav=dict(frames=frames), chart=chart(made, bars), unsure=[])


def write(message, frames):
    with wave.open(message["out"], "wb") as w:
        w.setparams((2, 2, RATE, 0, "NONE", "NONE"))
        w.writeframes(bytes([len(message["source"]) % 251, 0, 0, 0]) * frames)


def recording(message):
    return dict(frames=conf("seconds", 60) * RATE, print=[int(conf("big", {}).get(message["source"], 50))] * 64,
                title="Band - " + message["source"][3:].strip("0").title(), channel="Band")


def cached(message):
    """Where the real one keeps a recording that it has downloaded."""
    return os.path.join(message.get("folder") or os.devnull, "source.npy")


def chart(made, bars, key=""):
    end = 4.0 * (bars + 1)
    second = 60 / made["bpm"]
    value = dict(
        tier="pro", analysis=4, bpm=made["bpm"], meter=made["meter"], beats=end, start=4.0, lock=made["lock"],
        drift_ms=3.0, tonic=0, mode="major", sections=[[4.0, end, "A"]],
        map=[[4.0 * (b + 1), round(made["downbeat"] + 4 * b * second, 4)] for b in range(bars + 1)],
        chords=[[4.0 * (b + 1), 4.0 * (b + 2), (0, 5, 7, 9)[b % 4], (0, 5, 7, 9)[b % 4],
                 "maj7" if key else "maj", 0.9] for b in range(bars)])
    value.update(conf(key or "chart", {}))
    return value


def work(message):
    number, source = message["id"], message["source"]
    code = conf("error", {}).get(source)
    if code == "gpu" and state["provider"] != "dml":
        code = None
    phases = [] if os.path.exists(cached(message)) else ["finding", "downloading"]
    if message["op"] == "fetch":
        phases.append("decoding")
    elif message["op"] == "refine":
        phases.append("chords")
    else:
        phases += ["separating"] * bool(message["want"]["mute"]) + ["beat", "bars", "chords"]
    for phase in phases:
        steps = conf("steps", 3)
        send(id=number, phase=phase)
        for step in range(steps):
            told = False
            while True:
                held = state["pace"] == "hold" or state["pace"] == "gentle" and phase == "separating"
                if not held and conf("stay") not in ([source, phase], ["*", phase]):
                    break
                if held and not told:
                    told = send(id=number, held=True) is None
                if number in cancelled:
                    raise Cancelled
                time.sleep(0.01)
            if number in cancelled:
                raise Cancelled
            if conf("die") in ([source, phase], ["*", phase]) and not (phase == "separating" and state["provider"] == "cpu"):
                sys.exit(71)
            if conf("hang") == phase:
                time.sleep(30)
            seconds = conf("step", 0.01)
            time.sleep(seconds.get(source, 0.01) if isinstance(seconds, dict) else seconds)
            if phase in ("downloading", "separating", "beat", "chords"):
                send(id=number, phase=phase, percent=round(100 * (step + 1) / steps))
            else:
                send(id=number, phase=phase)
        if code and phase == {"gpu": "separating", "beat": "beat", "failed": "bars"}.get(code, "finding"):
            return send(id=number, error=code)
        if phase == "downloading" and message.get("folder"):
            os.makedirs(message["folder"], exist_ok=True)
            with open(cached(message), "wb") as f:
                f.write(b"sound")
    if message["op"] == "fetch":
        frames = round((conf("seconds", 60) - message["offset"]) * RATE)
        if message.get("out"):
            write(message, frames)
        return send(id=number, ok=dict(recording=recording(message), wav=dict(frames=frames)))
    if message["op"] == "refine":
        made = message["made"]
        bars = round(message["chart"]["beats"] / 4) - 1
        return send(id=number, ok=dict(chart=dict(message["chart"], **{
            k: v for k, v in chart(made, bars, "pro").items() if k in ("tier", "analysis", "chords", "tonic", "mode")})))
    send(id=number, ok=answer(message))


threading.Thread(target=read, daemon=True).start()
time.sleep(conf("start", 0))
while True:
    question = jobs.get()
    if question is None:
        break
    op = question["op"]
    if op == "hello":
        note(op, question["provider"], question["role"], question["threads"])
        state["provider"] = question["provider"]
        send(id=question["id"], ok=dict(protocol=conf("protocol", 3), analysis=4, renderer=2))
        continue
    note(op, question.get("text") or question.get("source"))
    for line in conf("nonsense", []):
        with out:
            print(line.replace("ID", str(question["id"])), flush=True)
    if op == "search":
        time.sleep(conf("search", 0))
        name = question["text"]
        if conf("offline"):
            send(id=question["id"], error="offline")
            continue
        found = conf("entries", {}).get(name)
        if found is None:
            letters = "".join(c for c in name.lower() if c.isascii() and c.isalnum())
            found = [dict(id=(letters + "0" * 11)[:11], title=name.title(), channel="Band", duration=200)]
        send(id=question["id"], ok=found)
    else:
        try:
            work(question)
        except Cancelled:
            send(id=question["id"], error="cancelled")
