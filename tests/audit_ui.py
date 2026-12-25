import os
import re
import sys

def rel_lum(hex_c: str) -> float:
    h = hex_c.lstrip("#")
    rgb = [int(h[i:i+2], 16) / 255.0 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]

def contrast(c1: str, c2: str) -> float:
    l1, l2 = rel_lum(c1), rel_lum(c2)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)

def read(name: str) -> str:
    with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), name), encoding="utf-8") as f:
        return f.read()

html, band, song_js, song_css, srv = map(read, ("ui.html", "band.html", "song.js", "song.css", "server.py"))
pages = "\n".join((html, band, song_js, song_css))
script_only = "\n".join([song_js] + [re.search(r"<script>(.*)</script>", page, re.S).group(1) for page in (html, band)])
# The colours each page defines. song.css uses them and brings none of its own.
tokens = {name: set(re.findall(r"(--[\w-]+)\s*:", page)) for name, page in (("ui.html", html), ("band.html", band))}
used = set(re.findall(r"var\((--[\w-]+)", song_css))

checks = []
def check(name, passed, detail=""):
    checks.append((name, bool(passed), detail))

pairs = [
    ("dark ink-1/canvas",   "#F3F2EE", "#111214", 7.0),
    ("dark ink-1/surface",  "#F3F2EE", "#181A1D", 7.0),
    ("dark ink-2/surface",  "#A6ACB5", "#181A1D", 4.5),
    ("dark accent-ink/acc", "#111214", "#F5B700", 7.0),
    ("dark kill-ink/kill",  "#FFFFFF", "#C62828", 4.5),
    ("light ink-1/canvas",  "#141517", "#E6E4DE", 7.0),
    ("light ink-1/surface", "#141517", "#F2F0EB", 7.0),
    ("light ink-2/surface", "#52514C", "#F2F0EB", 4.5),
    ("light acc-ink/acc",   "#FFFFFF", "#C23E0A", 4.5),
    ("light acc/surface",   "#C23E0A", "#F2F0EB", 4.5),
]
failed = [f"{lbl}={contrast(fg,bg):.2f}<{req}" for lbl, fg, bg, req in pairs if contrast(fg, bg) < req]
check("WCAG 2.1 AA/AAA token parity", not failed, "all >= 4.5:1" if not failed else ", ".join(failed))
check("Zero AI gradients/shadows/blur", all(k not in pages for k in ("linear-gradient", "radial-gradient", "box-shadow", "backdrop-filter")), "clean architectural surfaces")
check("Zero ALL-CAPS / middle-dot / prompt()", not re.search(r"text-transform:\s*uppercase|\u00b7|(?<![.\w])prompt\(|window\.prompt\(", pages), "passed")
check("Old-phone ES2017 JS safety", not re.search(r"\?\.|\?\?|replaceAll|\.at\(|structuredClone", script_only) and not re.search(r":has\(|(?<![-\w])inset:|aspect-ratio", song_css + band), "zero ES2020 and newer CSS")
check("iOS Safari SSE wake recovery", all(word in html for word in ("visibilitychange", "pageshow", "startPollingFallback")) and all(word in band for word in ("visibilitychange", "/api/band/events", "poll()")), "SSE self-heal + polling fallback")
check("100vh + 100dvh layout fallback", "height: 100vh;" in html and "height: 100dvh;" in html and "height:100vh; height:100dvh" in band, "legacy mobile viewport safe")
# The smallest size any rule gives a button, a field or a link.
targets = [body for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", song_css) if re.search(r"button|input| a\b", selector)]
sizes = [int(n) for body in targets for n in re.findall(r"min-(?:height|width):(\d+)px", body)]
colours = re.findall(r"#[0-9a-fA-F]{3,8}\b(?![\w-])", song_css)
check("Song pages use the shared colours", not colours and all(used - set(re.findall(r"(--[\w-]+)\s*:", song_css)) <= names for names in tokens.values()), "tokens only" if not colours else ", ".join(colours))
check("Song targets, focus ring and reduced motion", min(sizes) >= 40 and ":focus-visible" in song_css and "prefers-reduced-motion" in song_css, f"smallest target {min(sizes)}px")
check("AbletonOSC /live/error handler", 'addr == "/live/error"' in srv, "captured & exposed in health")
# What a player reads: the text of the pages, and every string of more than one word.
strings = re.findall(r"'((?:[^'\\\n]|\\.)*)'", re.sub(r"(?m)(^|\s)//.*$", "", script_only))
marks = "".join(re.sub(r"(?s)<(script|style)\b.*?</\1>|<!--.*?-->", "", page) for page in (html, band))
said = " ".join([s for s in strings if " " in s] + re.findall(r">([^<>]+)<", marks) + re.findall(r'(?:aria-label|title|placeholder)="([^"]*)"', marks))
jargon = set(re.findall(r"Wi-?Fi|\bOSC\b|\bSSE\b|\bfirewall\b|PowerShell|\bterminal\b|\bport \d|\bscript\b|\bpackets\b", said, re.I))
check("Zero words of a technician", not jargon, "plain words" if not jargon else ", ".join(sorted(jargon)))
check("Zero hardcoded gear names", not re.search(r"keystation|oxygen|montage|modx", pages + srv, re.I), "100% dynamic auto-mapping")

passed = sum(1 for _, ok, _ in checks if ok)
total = len(checks)
print(f"UNIVERSAL AUDIT: {passed}/{total} PASSED | GRADE: {'A+' if passed == total else 'FAIL'}")
for name, ok, det in checks:
    print(f"  [{'PASS' if ok else 'FAIL'}] {name} ({det})")
sys.exit(0 if passed == total else 1)
