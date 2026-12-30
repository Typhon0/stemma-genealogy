"""Offline HTML export & idempotent import for the Human Desk (Lot 3).

Pure stdlib.  Two operations:

- :func:`export_offline_html` writes a self-contained HTML answer sheet:
  open desk items, active HITL pauses and open arbitrations, with **crop-only**
  data-URI images (full-page ``image_path`` scans are NEVER read or embedded),
  a dedicated CSP pinning the single inline script by exact SHA-256 hash, and
  an advisory living-person scan that records masked matches only.
- :func:`import_offline_answers` re-applies a downloaded ``reponses.json``
  through the *exact same* validation functions as the live API, guarded by
  per-row idempotency keys persisted in ``desk.db`` (schema v2
  ``imported_keys`` table) so re-importing the same file never double-applies.

Security contract (shared with the rest of the desk):

- every symlink component is refused before ``.resolve()``; file reads use
  ``O_NOFOLLOW`` and verify ``S_ISREG``;
- crops are capped at :data:`MAX_CROP_BYTES` and must carry raster magic bytes
  (PNG/JPEG/WebP) per :func:`stemma.source_integrity.detect_mime_magic`;
- the offline page emits zero network capability (``default-src 'none'``,
  ``connect-src 'none'``) and its inline JS builds DOM exclusively via
  ``createElement``/``textContent`` — zero ``innerHTML``;
- output is written atomically (``O_NOFOLLOW`` temp file + ``os.replace``).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .desk_store import DeskError
from .source_integrity import detect_mime_magic
from .state_io import now_iso

__all__ = [
    "MAX_CROP_BYTES",
    "MAX_IMPORT_ROWS",
    "export_offline_html",
    "import_offline_answers",
]

MAX_CROP_BYTES = 500 * 1024
MAX_IMPORT_ROWS = 500

_RASTER_MIMES = frozenset({"image/png", "image/jpeg", "image/webp"})
_ACTIONS = ("answer", "choose", "sent", "park", "unpark", "say", "resolve-hitl", "resolve-arb")
_VERDICTS = ("found", "not-found", "blocked", "skipped")

# ---------------------------------------------------------------------------
# Inline assets for the offline page
# ---------------------------------------------------------------------------

_EXPORT_CSS = """body{font-family:Georgia,serif;margin:0;background:#f6f4ef;color:#2b2620}
header{padding:16px 20px;background:#fff;border-bottom:1px solid #ddd6cc}
main{max-width:720px;margin:0 auto;padding:16px}
.card{background:#fff;border:1px solid #ddd6cc;border-radius:10px;padding:16px;margin-bottom:16px}
.card h2{font-size:16px;margin:0 0 6px}
.subtitle{color:#6b6257;font-size:13px}
.note{color:#9a6a00;font-size:12px}
.field{display:block;margin:8px 0;font-size:13px}
.field-label{display:block;font-weight:600;color:#6b6257;margin-bottom:2px}
.field input[type=text],.field textarea,.field select{
width:100%;padding:6px 8px;border:1px solid #ddd6cc;border-radius:6px;font:inherit;box-sizing:border-box}
.card img{max-width:100%;border:1px solid #ddd6cc;border-radius:6px;margin:6px 0}
.submit{margin-top:8px;padding:8px 16px;background:#8b5a2b;color:#fff;border:none;
border-radius:6px;font:inherit;font-weight:600;cursor:pointer}
.submit:disabled{opacity:.45;cursor:default}
.status{margin-left:8px;color:#2e6b3e;font-weight:700}
.banner{background:#faf0d7;color:#9a6a00;padding:10px 16px;border-bottom:1px solid #9a6a00;font-size:13px}
#download{padding:8px 16px;background:#8b5a2b;color:#fff;border:none;border-radius:6px;
font:inherit;font-weight:600;cursor:pointer}
code{font-family:monospace;background:#edeae3;padding:1px 4px;border-radius:4px}"""

# The single inline script of the offline page.  Its exact UTF-8 bytes are
# SHA-256-hashed into the CSP ``script-src 'sha256-...'`` directive, so any
# modification invalidates the page under its own CSP.  DOM is built only via
# createElement/textContent only — no HTML sinks, zero network (connect-src 'none').
_INLINE_JS = """(function () {
  "use strict";
  var data = JSON.parse(document.getElementById("desk-data").textContent);
  var rows = [];
  var app = document.getElementById("app");

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) { node.className = className; }
    if (text !== undefined && text !== null) { node.textContent = String(text); }
    return node;
  }

  function fieldNode(field) {
    var wrap = el("label", "field");
    wrap.appendChild(el("span", "field-label", field.label));
    var input;
    if (field.type === "select") {
      input = document.createElement("select");
      (field.options || []).forEach(function (opt) {
        var option = document.createElement("option");
        option.value = opt;
        option.textContent = opt;
        input.appendChild(option);
      });
    } else if (field.type === "textarea") {
      input = document.createElement("textarea");
      input.rows = 3;
    } else if (field.type === "checkbox") {
      input = document.createElement("input");
      input.type = "checkbox";
    } else {
      input = document.createElement("input");
      input.type = "text";
    }
    input.setAttribute("data-field", field.name);
    wrap.appendChild(input);
    return wrap;
  }

  function updateCount() {
    document.getElementById("count").textContent = String(rows.length);
  }

  function cardNode(card) {
    var node = el("section", "card");
    node.appendChild(el("h2", null, card.title));
    if (card.subtitle) { node.appendChild(el("p", "subtitle", card.subtitle)); }
    (card.images || []).forEach(function (image) {
      var img = document.createElement("img");
      img.src = image.src;
      img.alt = image.alt || "";
      node.appendChild(img);
    });
    (card.notes || []).forEach(function (note) {
      node.appendChild(el("p", "note", note));
    });
    var inputs = [];
    (card.fields || []).forEach(function (field) {
      var wrap = fieldNode(field);
      inputs.push(wrap.querySelector("[data-field]"));
      node.appendChild(wrap);
    });
    var submit = card.submit || {};
    var button = el("button", "submit", submit.label || "OK");
    button.type = "button";
    var status = el("span", "status");
    button.addEventListener("click", function () {
      var row = { key: submit.key, action: submit.action };
      row[submit.target_field] = submit.target_id;
      inputs.forEach(function (input) {
        var name = input.getAttribute("data-field");
        row[name] = input.type === "checkbox" ? input.checked : input.value;
      });
      rows.push(row);
      button.disabled = true;
      status.textContent = "OK";
      updateCount();
    });
    node.appendChild(button);
    node.appendChild(status);
    return node;
  }

  (data.cards || []).forEach(function (card) {
    app.appendChild(cardNode(card));
  });

  document.getElementById("download").addEventListener("click", function () {
    var blob = new Blob([JSON.stringify({ desk_answers: rows }, null, 2)], { type: "application/json" });
    var url = URL.createObjectURL(blob);
    var link = document.createElement("a");
    link.href = url;
    link.download = "reponses.json";
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    URL.revokeObjectURL(url);
  });
})();"""


# ---------------------------------------------------------------------------
# Safe file reads (crops) and atomic writes (export output)
# ---------------------------------------------------------------------------


def _read_crop_bytes(path: Path) -> tuple[bytes | None, str | None]:
    """Read one crop file; return ``(data, None)`` or ``(None, reason)``.

    Every symlink component is refused before any resolution, the file is
    opened with ``O_NOFOLLOW`` + ``O_NONBLOCK``, verified ``S_ISREG`` and
    capped at :data:`MAX_CROP_BYTES`.
    """

    raw = path.expanduser()
    current = raw if raw.is_absolute() else Path.cwd() / raw
    walk = current
    while True:
        if walk.is_symlink():
            return None, f"symlink component refused: {walk.name}"
        parent = walk.parent
        if parent == walk:
            break
        walk = parent
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(current, flags)
    except OSError as exc:
        return None, f"unreadable: {exc.strerror or exc}"
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None, "not a regular file"
        if info.st_size > MAX_CROP_BYTES:
            return None, f"exceeds the {MAX_CROP_BYTES} byte cap"
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(1024 * 1024, MAX_CROP_BYTES + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_CROP_BYTES:
                return None, f"exceeds the {MAX_CROP_BYTES} byte cap"
            chunks.append(chunk)
        return b"".join(chunks), None
    finally:
        os.close(fd)


def _atomic_write(path: Path, data: bytes) -> None:
    """Write *data* to *path* atomically: O_NOFOLLOW temp file + os.replace."""

    destination = path.expanduser()
    if destination.is_symlink():
        raise DeskError(f"Refusing to write through a symlink: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.parent / f".{destination.name}.{os.getpid()}.{secrets.token_hex(4)}.part"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(temporary, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    finally:
        if os.path.lexists(temporary):
            temporary.unlink()


# ---------------------------------------------------------------------------
# Export payload construction
# ---------------------------------------------------------------------------


def _card(
    key: str,
    title: str,
    subtitle: str,
    action: str,
    target_field: str,
    target_id: str,
    fields: list[dict[str, Any]],
    submit_label: str,
    *,
    images: list[dict[str, str]] | None = None,
    notes: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "title": title,
        "subtitle": subtitle,
        "images": images or [],
        "notes": notes or [],
        "fields": fields,
        "submit": {
            "key": key,
            "action": action,
            "target_field": target_field,
            "target_id": target_id,
            "label": submit_label,
        },
    }


def _note_field(label: str = "Note") -> dict[str, Any]:
    return {"name": "note", "label": label, "type": "text"}


def _say_card(key: str, title: str, subtitle: str, item_id: str) -> dict[str, Any]:
    fields = [{"name": "text", "label": "Réponse / Answer", "type": "textarea"}]
    return _card(key, title, subtitle, "say", "item_id", item_id, fields, "Répondre / Reply")


def _item_cards(item: Mapping[str, Any], nonce: str, scan_texts: list[tuple[str, str]]) -> list[dict[str, Any]]:
    """Build the offline answer cards for one desk.db item."""

    item_id = str(item.get("id", ""))
    kind = str(item.get("kind", ""))
    status = str(item.get("status", ""))
    title = str(item.get("title", "") or item_id)
    why = str(item.get("why", "") or "")
    scan_texts.append((f"item:{item_id}:title", title))
    if why:
        scan_texts.append((f"item:{item_id}:why", why))
    for message in item.get("messages") or []:
        if isinstance(message, Mapping):
            body = str(message.get("body", "") or "")
            if body:
                scan_texts.append((f"item:{item_id}:message", body))
    subtitle = " · ".join(part for part in (kind, status, why) if part)
    heading = f"{item_id} — {title}"

    def key(action: str) -> str:
        return f"{nonce}:{item_id}:{action}"

    if status == "parked":
        return [
            _card(key("unpark"), heading, subtitle, "unpark", "item_id", item_id, [], "Réactiver / Unpark"),
            _say_card(key("say"), heading, subtitle, item_id),
        ]
    if status != "open":
        return [_say_card(key("say"), heading, subtitle, item_id)]
    cards: list[dict[str, Any]] = []
    if kind in ("search", "outreach"):
        verdict_fields = [
            {"name": "verdict", "label": "Verdict", "type": "select", "options": list(_VERDICTS)},
            {"name": "control", "label": "Contrôle positif / Positive control", "type": "text"},
            _note_field(),
        ]
        cards.append(
            _card(key("answer"), heading, subtitle, "answer", "item_id", item_id, verdict_fields, "Verdict / Verdict")
        )
        if kind == "outreach" and item.get("task") == "letter":
            cards.append(
                _card(
                    key("sent"), heading, subtitle, "sent", "item_id", item_id,
                    [_note_field()], "Marquer envoyée / Mark sent",
                )
            )
    elif kind == "decision":
        choose_fields = [
            {"name": "choice", "label": "Choix / Choice", "type": "text"},
            _note_field(),
        ]
        cards.append(
            _card(key("choose"), heading, subtitle, "choose", "item_id", item_id, choose_fields, "Choisir / Choose")
        )
    park_fields = [{"name": "reason", "label": "Raison / Reason", "type": "text"}]
    cards.append(
        _card(key("park"), heading, subtitle, "park", "item_id", item_id, park_fields, "Mettre en attente / Park")
    )
    cards.append(_say_card(key("say"), heading, subtitle, item_id))
    return cards


def _hitl_card(pause: Mapping[str, Any], nonce: str, scan_texts: list[tuple[str, str]]) -> dict[str, Any]:
    pause_id = str(pause.get("pause_id", ""))
    portal = str(pause.get("portal", "") or "")
    reason = str(pause.get("reason", "") or "")
    message = str(pause.get("message", "") or reason)
    scan_texts.append((f"hitl:{pause_id}:message", message))
    if reason:
        scan_texts.append((f"hitl:{pause_id}:reason", reason))
    fields = [
        {"name": "allowed_continuation", "label": "Suite autorisée / Allowed continuation", "type": "textarea"},
        _note_field(),
    ]
    subtitle = " · ".join(part for part in (portal, reason) if part)
    heading = f"HITL {pause_id[:8]} — {message}"
    return _card(
        f"{nonce}:{pause_id}:resolve-hitl",
        heading,
        subtitle,
        "resolve-hitl",
        "pause_id",
        pause_id,
        fields,
        "Résoudre la pause / Resolve pause",
    )


def _arb_card(
    entry: Mapping[str, Any],
    nonce: str,
    scan_texts: list[tuple[str, str]],
) -> tuple[dict[str, Any], int, list[dict[str, str]]]:
    """Build the resolve-arb card; embed safe crops; return (card, embedded, omitted)."""

    entry_id = str(entry.get("id") or entry.get("entry_id") or "")
    question = str(entry.get("question", "") or entry.get("field", "") or "")
    field = str(entry.get("field", "") or "")
    line_text = str(entry.get("line_text", "") or "")
    readings = entry.get("readings") if isinstance(entry.get("readings"), list) else []
    for label, text in (("question", question), ("field", field), ("line_text", line_text)):
        if text:
            scan_texts.append((f"arb:{entry_id}:{label}", text))
    reading_labels: list[str] = []
    for reading in readings:
        text = reading if isinstance(reading, str) else json.dumps(reading, ensure_ascii=False, sort_keys=True)
        reading_labels.append(text)
        scan_texts.append((f"arb:{entry_id}:reading", text))

    images: list[dict[str, str]] = []
    notes: list[str] = []
    omitted: list[dict[str, str]] = []
    embedded = 0
    crop_paths = entry.get("crop_paths") if isinstance(entry.get("crop_paths"), list) else []
    for index, crop_path in enumerate(crop_paths):
        name = Path(str(crop_path)).name
        data, error = _read_crop_bytes(Path(str(crop_path)))
        if error is not None:
            omitted.append({"entry_id": entry_id, "crop": name, "reason": error})
            notes.append(f"Extrait {index + 1} omis / crop omitted: {error}")
            continue
        mime = detect_mime_magic(data or b"")
        if mime not in _RASTER_MIMES:
            reason = f"non-raster magic bytes: {mime}"
            omitted.append({"entry_id": entry_id, "crop": name, "reason": reason})
            notes.append(f"Extrait {index + 1} omis / crop omitted: {reason}")
            continue
        encoded = base64.b64encode(data or b"").decode("ascii")
        images.append({"alt": f"{entry_id} crop {index + 1}", "src": f"data:{mime};base64,{encoded}"})
        embedded += 1
    if reading_labels:
        notes.append("Lectures concurrentes / Competing readings: " + " | ".join(reading_labels))

    fields = [
        {"name": "decision", "label": "Décision / Decision", "type": "text"},
        {"name": "reference", "label": "Référence / Reference (obligatoire / required)", "type": "text"},
        _note_field(),
        {"name": "image_changed_ok", "label": "Image changée acceptée / Image changed OK", "type": "checkbox"},
    ]
    subtitle = " · ".join(part for part in (str(entry.get("kind", "reading")), field, line_text) if part)
    card = _card(
        f"{nonce}:{entry_id}:resolve-arb",
        f"{entry_id} — {question}",
        subtitle,
        "resolve-arb",
        "entry_id",
        entry_id,
        fields,
        "Résoudre / Resolve",
        images=images,
        notes=notes,
    )
    return card, embedded, omitted


# ---------------------------------------------------------------------------
# Living-person advisory scan (masked output only)
# ---------------------------------------------------------------------------


def _living_warnings(
    scan_texts: list[tuple[str, str]],
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> list[dict[str, str]]:
    """Scan exported text payloads for living people; record masked matches only.

    Gracefully skipped when no ``living_people.json`` registry exists, is
    empty, or cannot be loaded.  Plaintext names are NEVER exposed: only
    ``masked_match`` + ``snippet_hash`` (the ``show=False`` default of
    :func:`stemma.living.scan_text_for_living`).
    """

    try:
        from . import living

        entries = living.load_living_list(config=config, state_dir=state_dir)
    except Exception:
        return []
    if not entries:
        return []
    warnings: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for where, text in scan_texts:
        if not text:
            continue
        try:
            matches = living.scan_text_for_living(text, entries)
        except Exception:
            continue
        for match in matches:
            masked = str(match.get("masked_match", ""))
            digest = str(match.get("snippet_hash", ""))
            dedupe = (where, masked, digest)
            if dedupe in seen:
                continue
            seen.add(dedupe)
            warnings.append({"where": where, "masked_match": masked, "snippet_hash": digest})
    return warnings


# ---------------------------------------------------------------------------
# HTML assembly
# ---------------------------------------------------------------------------


def _embed_json(payload: Mapping[str, Any]) -> str:
    r"""Serialize *payload* for safe embedding inside a script data block.

    ``</` becomes ``<\/`` (valid JSON escape, prevents ``</script>`` breakout)
    and literal U+2028/U+2029 become ``\\u2028``/``\\u2029`` escapes.
    """

    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return text.replace("</", "<\\/").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def _build_html(payload_json: str, digest: str, living_count: int) -> str:
    csp = (
        "default-src 'none'; connect-src 'none'; img-src data:; "
        f"style-src 'unsafe-inline'; script-src 'sha256-{digest}'"
    )
    banner = ""
    if living_count:
        banner = (
            '<div class="banner" role="alert">'
            "Attention : des noms de personnes potentiellement vivantes ont été détectés dans cet export "
            f"({living_count} correspondance(s) masquée(s)). Vérifiez manuellement avant tout partage. / "
            "Warning: potential living-person names were detected in this export "
            f"({living_count} masked match(es)). Review manually before sharing."
            "</div>\n"
        )
    return (
        "<!DOCTYPE html>\n<html lang=\"fr\">\n<head>\n<meta charset=\"utf-8\">\n"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
        f"<meta http-equiv=\"Content-Security-Policy\" content=\"{csp}\">\n"
        "<title>Stemma Desk — hors ligne / offline</title>\n"
        f"<style>{_EXPORT_CSS}</style>\n</head>\n<body>\n"
        f"{banner}"
        "<header><h1>Stemma Desk — réponses hors ligne / offline answers</h1>\n"
        "<p>Remplissez les cartes, puis téléchargez <code>reponses.json</code> et réimportez-le avec "
        "<code>stemma desk import reponses.json</code>. / Fill the cards, download "
        "<code>reponses.json</code>, then re-import with <code>stemma desk import reponses.json</code>.</p>\n"
        "<p><span id=\"count\">0</span> réponse(s) prête(s) / answer(s) ready — "
        "<button id=\"download\" type=\"button\">Télécharger reponses.json / Download reponses.json</button></p>\n"
        "</header>\n<main id=\"app\"></main>\n"
        f"<script type=\"application/json\" id=\"desk-data\">{payload_json}</script>\n"
        f"<script>{_INLINE_JS}</script>\n"
        "</body>\n</html>\n"
    )


# ---------------------------------------------------------------------------
# Public API: export
# ---------------------------------------------------------------------------


def export_offline_html(
    out_path: str | Path,
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Write a self-contained offline HTML answer sheet; return a summary dict.

    Only files listed in arbitration ``crop_paths`` are ever read (never
    full-page ``image_path`` scans); each crop must be a symlink-free regular
    file with raster magic bytes and at most :data:`MAX_CROP_BYTES` — anything
    else is omitted cleanly and listed in ``omitted_crops``.
    """

    from . import desk_store

    destination = Path(out_path)
    snapshot = desk_store.get_board_snapshot(config=config, state_dir=state_dir)
    items = [item for item in snapshot.get("items", []) if item.get("status") != "closed"]
    pauses = list(snapshot.get("hitl_pauses", []))
    arbitrations = [entry for entry in snapshot.get("arbitrations", []) if entry.get("status") != "resolved"]

    nonce = secrets.token_hex(8)
    scan_texts: list[tuple[str, str]] = []
    cards: list[dict[str, Any]] = []
    omitted_crops: list[dict[str, str]] = []
    embedded_crops = 0
    for item in items:
        cards.extend(_item_cards(item, nonce, scan_texts))
    for pause in pauses:
        cards.append(_hitl_card(pause, nonce, scan_texts))
    for entry in arbitrations:
        card, embedded, omitted = _arb_card(entry, nonce, scan_texts)
        cards.append(card)
        embedded_crops += embedded
        omitted_crops.extend(omitted)

    living_warnings = _living_warnings(scan_texts, config=config, state_dir=state_dir)
    payload = {
        "exported_at": now_iso(),
        "generator": "stemma-desk-export",
        "nonce": nonce,
        "cards": cards,
    }
    digest = base64.b64encode(hashlib.sha256(_INLINE_JS.encode("utf-8")).digest()).decode("ascii")
    html_doc = _build_html(_embed_json(payload), digest, len(living_warnings))
    _atomic_write(destination, html_doc.encode("utf-8"))
    return {
        "out": str(destination),
        "items": len(items),
        "hitl_pauses": len(pauses),
        "arbitrations": len(arbitrations),
        "embedded_crops": embedded_crops,
        "omitted_crops": omitted_crops,
        "living_warnings": living_warnings,
        "csp_sha256": digest,
    }


# ---------------------------------------------------------------------------
# Public API: import
# ---------------------------------------------------------------------------


def _coerce_payload(source: Any) -> Mapping[str, Any]:
    """Accept a dict payload, a JSON file path (Path/str), or a raw JSON string."""

    if isinstance(source, Mapping):
        return source
    if isinstance(source, Path):
        text = source.expanduser().read_text(encoding="utf-8")
    elif isinstance(source, str):
        stripped = source.strip()
        if stripped.startswith("{"):
            text = stripped
        else:
            candidate = Path(source).expanduser()
            if not candidate.is_file():
                raise DeskError(f"import source is neither JSON nor an existing file: {source!r}")
            text = candidate.read_text(encoding="utf-8")
    else:
        raise DeskError(f"unsupported import source type: {type(source).__name__}")
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise DeskError(f"invalid JSON import payload: {exc}") from exc
    if not isinstance(value, Mapping):
        raise DeskError("import payload must be a JSON object")
    return value


def _req_str(row: Mapping[str, Any], field: str) -> str:
    value = row.get(field)
    if not isinstance(value, str) or not value.strip():
        raise DeskError(f"row requires a non-empty string {field!r}")
    return value.strip()


def _opt_str(row: Mapping[str, Any], field: str) -> str:
    value = row.get(field)
    return str(value).strip() if isinstance(value, str) else ""


def _apply_row(row: Mapping[str, Any], *, config: Any, state_dir: Any) -> str:
    """Apply one row through the live-API validation functions; return target id."""

    from . import arbitration, desk_store, hitl

    action = _req_str(row, "action")
    if action == "answer":
        item_id = _req_str(row, "item_id")
        desk_store.answer_search(
            item_id,
            _req_str(row, "verdict"),
            note=_opt_str(row, "note"),
            control=_opt_str(row, "control"),
            config=config,
            state_dir=state_dir,
        )
        return item_id
    if action == "choose":
        item_id = _req_str(row, "item_id")
        desk_store.choose_decision(
            item_id, _req_str(row, "choice"), note=_opt_str(row, "note"), config=config, state_dir=state_dir
        )
        return item_id
    if action == "sent":
        item_id = _req_str(row, "item_id")
        desk_store.mark_sent(item_id, note=_opt_str(row, "note"), config=config, state_dir=state_dir)
        return item_id
    if action == "park":
        item_id = _req_str(row, "item_id")
        desk_store.park_item(
            item_id,
            reason=_opt_str(row, "reason"),
            until=_opt_str(row, "until") or None,
            config=config,
            state_dir=state_dir,
        )
        return item_id
    if action == "unpark":
        item_id = _req_str(row, "item_id")
        desk_store.unpark_item(item_id, config=config, state_dir=state_dir)
        return item_id
    if action == "say":
        item_id = _req_str(row, "item_id")
        desk_store.reply_item(
            item_id, _req_str(row, "text"), "human", role="human", config=config, state_dir=state_dir
        )
        return item_id
    if action == "resolve-hitl":
        pause_id = _req_str(row, "pause_id")
        hitl.resolve_pause(
            pause_id,
            _req_str(row, "allowed_continuation"),
            _opt_str(row, "note"),
            config=config,
            state_dir=state_dir,
        )
        return pause_id
    if action == "resolve-arb":
        entry_id = _req_str(row, "entry_id")
        arbitration.resolve_entry(
            entry_id,
            _req_str(row, "decision"),
            _req_str(row, "reference"),
            note=_opt_str(row, "note"),
            image_changed_ok=bool(row.get("image_changed_ok", False)),
            config=config,
            state_dir=state_dir,
        )
        return entry_id
    raise DeskError(f"unknown action {action!r}; expected one of {_ACTIONS}")


def import_offline_answers(
    source: Any,
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Re-apply a downloaded ``reponses.json`` idempotently.

    Each row needs a non-empty string ``key``; already-recorded keys are
    skipped (``skipped_duplicates``), rows failing the live-API validation
    land in ``refused`` without aborting valid rows, and keys are recorded
    only on success — so a corrected file can be re-imported safely.
    """

    from . import desk_store

    payload = _coerce_payload(source)
    rows = payload.get("desk_answers")
    if not isinstance(rows, list):
        raise DeskError('top-level "desk_answers" must be a list')
    if len(rows) > MAX_IMPORT_ROWS:
        raise DeskError(f'"desk_answers" exceeds the {MAX_IMPORT_ROWS} row cap ({len(rows)} rows)')
    imported = 0
    skipped_duplicates = 0
    refused: list[dict[str, str]] = []
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            refused.append({"index": str(index), "key": "", "error": "row must be a JSON object"})
            continue
        key = row.get("key")
        if not isinstance(key, str) or not key.strip():
            refused.append({"index": str(index), "key": "", "error": "row requires a non-empty string 'key'"})
            continue
        key_text = key.strip()
        action = row.get("action")
        if not isinstance(action, str) or action.strip() not in _ACTIONS:
            refused.append({"index": str(index), "key": key_text, "error": f"unknown action {action!r}"})
            continue
        if desk_store.has_imported_key(key_text, config=config, state_dir=state_dir):
            skipped_duplicates += 1
            continue
        try:
            target_id = _apply_row(row, config=config, state_dir=state_dir)
        except (ValueError, OSError) as exc:
            refused.append({"index": str(index), "key": key_text, "error": str(exc)})
            continue
        desk_store.record_imported_key(key_text, target_id, config=config, state_dir=state_dir)
        imported += 1
    return {"imported": imported, "skipped_duplicates": skipped_duplicates, "refused": refused}
