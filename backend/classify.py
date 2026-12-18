"""Decide what an uploaded file is, and so where it goes.

Rules, in order:
1. Executables and scripts are refused outright (Windows PE, ELF, Mach-O, shebang).
2. Every handler scores the first 64 KB and the extension. The content decides; the
   extension only breaks ties. A file whose extension disagrees with strong content
   evidence (score 0.9 or more) is accepted under its real format, with a note.
3. A file no handler scores at 0.5 or more is refused as unsupported.
4. Structured formats go to the warehouse, unstructured ones to the lakehouse.
5. When the best structured and best unstructured scores are within 0.15 of each
   other (for example a .txt file that is also consistently delimited), the result is
   marked ambiguous. The upload still proceeds with the best guess (unstructured wins
   a tie, because a raw object loses nothing), and the user is asked to confirm.
"""

from pathlib import Path

from backend import formats
from backend.errors import BadRequest

HEAD_BYTES = 64 * 1024
_EXECUTABLE = (b"MZ", b"\x7fELF", b"\xfe\xed\xfa", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"#!")
ACCEPT = 0.5
AMBIGUOUS_GAP = 0.15


def classify(path: Path, filename: str, forced: str = "") -> dict:
    with open(path, "rb") as handle:
        head = handle.read(HEAD_BYTES)
    if not head:
        raise BadRequest("The file is empty.")
    if head.startswith(_EXECUTABLE):
        raise BadRequest("Programs and scripts cannot be uploaded.")
    extension = Path(filename).suffix.lower()
    scored = []
    for handler in formats.handlers():
        score = handler.sniff(head, extension)
        if score > 0:
            # The extension breaks ties between formats that fit the content equally well.
            scored.append((score + (0.01 if extension in handler.extensions else 0), handler))
    scored.sort(key=lambda item: -item[0])
    if forced:
        match = next(((s, h) for s, h in scored if h.name == forced), None)
        if match is None:
            raise BadRequest(f"The file does not look like {forced}.")
        scored = [match] + [item for item in scored if item[1] is not match[1]]
    if not scored or scored[0][0] < ACCEPT:
        names = ", ".join(formats.supported_extensions())
        raise BadRequest(f"ImportFlow does not recognise this file{f' ({extension})' if extension else ''}. Supported: {names}.")
    score, best = scored[0]
    reasons = [f"Content matches {best.label} (score {min(score, 1):.2f})."]
    if extension and extension not in best.extensions:
        if score < 0.9 and not forced:
            raise BadRequest(f"The file is named {extension} but its content looks like {best.label}. Rename it or choose the format.")
        reasons.append(f"The extension {extension} does not match; the content was trusted.")
    other_kind = next(((s, h) for s, h in scored[1:] if h.kind != best.kind and s >= ACCEPT), None)
    ambiguous = bool(other_kind and score - other_kind[0] <= AMBIGUOUS_GAP and not forced)
    if ambiguous and best.kind == formats.STRUCTURED:
        # Prefer the raw object when unsure: nothing is lost, and the user can load it as a table later.
        score, best, other_kind = other_kind[0], other_kind[1], (score, best)
    if ambiguous:
        reasons.append(f"It could also be {other_kind[1].label} (score {min(other_kind[0], 1):.2f}); you will be asked to confirm.")
    return {
        "format": best.name, "label": best.label, "kind": best.kind, "confidence": round(min(score, 1.0), 3),
        "content_type": best.content_type, "extension": extension, "reasons": reasons, "ambiguous": ambiguous,
        "alternatives": [{"format": h.name, "label": h.label, "kind": h.kind, "confidence": round(min(s, 1.0), 3)} for s, h in scored[1:4]],
    }
