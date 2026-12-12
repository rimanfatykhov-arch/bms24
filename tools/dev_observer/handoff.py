"""Render a verified handoff record as a standalone, read-only operator card."""
import argparse
import json
import os
import re
from datetime import datetime
from html import escape
from pathlib import Path
from string import Template
from urllib.parse import urlsplit


def field(record, key):
    value = record[key]
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Missing text: {key}")
    return escape(value.strip())


HOST_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
HOST = re.compile(rf"{HOST_LABEL}(?:\.{HOST_LABEL})*")


def evidence(item):
    url = item["url"]
    if not isinstance(url, str) or not url or len(url) > 2048:
        raise ValueError("Evidence must be an HTTPS URL")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise ValueError("Evidence must be an HTTPS URL")
    try:
        target = urlsplit(url)
        port = target.port  # raises ValueError for a malformed port
    except ValueError:
        raise ValueError("Evidence must be an HTTPS URL") from None
    host = target.hostname or ""
    if (target.scheme != "https" or "@" in target.netloc or not HOST.fullmatch(host)
            or (port is not None and not 1 <= port <= 65535)):
        raise ValueError("Evidence must be an HTTPS URL")
    return f'<a href="{escape(url, quote=True)}">{field(item, "label")}</a>'


def render(record):
    head = record["head"]
    if not re.fullmatch(r"[a-f0-9]{40}", head):
        raise ValueError("Invalid commit SHA")
    observed = datetime.fromisoformat(record["observed_at"])
    if observed.utcoffset() is None:
        raise ValueError("Observation time must include a timezone")
    prior = record.get("prior_acceptance")
    previous = "Ожидает проверки"
    if prior and prior["head"] == head:
        previous = evidence(prior)
    steps = []
    statuses = []
    seen_pairs = {}
    for key, label in (("assignment", "Поручение опубликовано"), ("ack", "Получено исполнителем"), ("result", "Результат передан")):
        event = record[key]
        if event is None and key == "assignment":
            raise ValueError("Assignment requires a source")
        if event is not None:
            if event["head"] != head or event["handoff_id"] != record["handoff_id"]:
                raise ValueError(f"Evidence belongs to another handoff or commit: {key}")
            status = evidence(event)
            # Compare displayed pairs (URL and trimmed label) with every earlier event; other JSON fields are ignored.
            pair = (event["url"], event["label"].strip())
            if pair in seen_pairs:
                raise ValueError(f"Receipt repeats {seen_pairs[pair]} instead of confirming it: {key}")
            seen_pairs[pair] = key
        else:
            status = "Подтверждение ожидается"
        statuses.append(event is not None)
        steps.append(f'<li><span>{label}</span><strong>{status}</strong></li>')
    phase = "Результат передан" if statuses[2] else ("В работе" if statuses[1] else "Ожидаем подтверждение")
    inputs = {k: field(record, k) for k in ("title", "executor", "branch", "handoff_id", "next_action", "owner_decision")}
    template = Template(Path(__file__).with_name("handoff.html").read_text(encoding="utf-8"))
    return template.substitute(**inputs, phase=phase, steps="".join(steps), head=head,
                               observed=observed.strftime("%d.%m.%Y %H:%M %z"),
                               previous=previous)


def check_output(record_path, output):
    # Never write over an input or a source of this tool: the record, the card template and the script.
    # Identity is checked by file (same file, hard link or symbolic link), not by path text.
    if output.is_symlink():
        raise ValueError("Output must not be a symbolic link")
    if not output.exists():
        return
    protected = (
        (record_path, "the input record"),
        (Path(__file__).with_name("handoff.html"), "the card template"),
        (Path(__file__), "the handoff script"),
    )
    for source, label in protected:
        if os.path.samefile(source, output):
            raise ValueError(f"Output would overwrite {label}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("record", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        html = render(json.loads(args.record.read_text(encoding="utf-8-sig")))
        check_output(args.record, args.output)
        args.output.write_text(html, encoding="utf-8")
    except (OSError, KeyError, TypeError, ValueError) as error:
        parser.exit(2, f"Handoff error: {error}\n")


if __name__ == "__main__":
    main()
