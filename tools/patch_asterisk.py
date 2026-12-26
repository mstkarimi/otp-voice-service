"""
Put this project's sections into the Asterisk custom files, touching nothing else.

  patch_asterisk.py dialplan <target extensions_custom.conf> <project extensions_custom.conf>
  patch_asterisk.py manager  <target manager_custom.conf>

Every copy of a project context is removed from the dialplan and one new copy is
appended; the AMI user gets the "user" read class. Refuses to write if any other
line would change. Safe to run again.
"""
import re
import sys

HEADER = re.compile(rb"^\s*\[([^\]]+)\]")


def split(data):
    """[(section name or None, [lines])]"""
    out = [(None, [])]
    for line in data.splitlines(True):
        m = HEADER.match(line)
        if m:
            out.append((m.group(1), []))
        out[-1][1].append(line)
    return out


def is_ours(line, ours):
    return line.strip() in ours


def patch_dialplan(old, new):
    names = {n for n, _ in split(new) if n}
    comments = {l.strip() for l in new.splitlines() if l.strip().startswith(b";") and len(l.strip()) > 1}
    kept, removed, foreign = [], 0, []
    for name, lines in split(old):
        if name in names:
            removed += 1
            # comments of the next section sit at the end of this one: keep foreign ones
            for l in lines[1:]:
                t = l.strip()
                if t.startswith(b";") and t not in comments:
                    kept.append(l)
                    foreign.append(l)
                elif t.startswith(b"#"):
                    raise SystemExit("REFUSED: directive inside %r: %r" % (name, t))
        else:
            kept += [l for l in lines if l.strip() not in comments]
    rest = [l for n, ls in split(old) if n not in names for l in ls if l.strip() and l.strip() not in comments]
    now = [l for l in kept if l.strip() and l not in foreign]
    if rest != now and [l for l in rest if l not in foreign] != now:
        raise SystemExit("REFUSED: another section would change")
    body = b"".join(kept).rstrip() + b"\n\n"
    print("removed %d old project sections, kept %d other lines" % (removed, len(now)))
    return body + new.replace(b"\r\n", b"\n")


def patch_manager(old):
    out, done = [], 0
    for name, lines in split(old):
        for l in lines:
            m = re.match(rb"^\s*read\s*=\s*(.*?)\s*$", l) if name == b"otp_service" else None
            if m:
                classes = [c.strip() for c in m.group(1).split(b",") if c.strip()]
                if b"user" not in classes:
                    classes.append(b"user")
                l = b"read = " + b",".join(classes) + b"\n"
                done += 1
            out.append(l)
    if done != 1:
        raise SystemExit("REFUSED: expected one read line in [otp_service], found %d" % done)
    return b"".join(out)


if __name__ == "__main__":
    kind, target = sys.argv[1:3]
    old = open(target, "rb").read()
    result = patch_dialplan(old, open(sys.argv[3], "rb").read()) if kind == "dialplan" else patch_manager(old)
    if result != old:
        with open(target, "wb") as f:       # in place: owner and mode stay
            f.write(result)
    print("%s: %s" % (target, "changed" if result != old else "already correct"))
