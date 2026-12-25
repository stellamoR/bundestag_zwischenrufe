"""Compare legacy and roster-gated official headings in local protocol JSON."""

import argparse
import csv
import re
import runpy
from collections import Counter
from contextlib import ExitStack
from pathlib import Path


def context_around_heading(text: str, start: int, end: int) -> tuple[str, str]:
    # Keep whole source lines and use sentence boundaries where available.
    before_start = max(0, text.rfind("\n", 0, max(0, start - 650)))
    before = " ".join(text[before_start:start].split())
    after_end = text.find("\n", end + 650)
    after = " ".join(text[end:after_end if after_end >= 0 else len(text)].split())
    boundary = r"(?<=[.!?])\s+(?=[A-ZÄÖÜ])"
    return " ".join(re.split(boundary, before)[-2:]), " ".join(re.split(boundary, after)[:2])


def main() -> None:
    parser = runpy.run_path(str(Path(__file__).with_name("03_text_parsing.py")))
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("report_dir", type=Path)
    args.add_argument("--protocol-dir", type=Path, default=parser["DEFAULT_PROTOCOLS"])
    options = args.parse_args()

    names, parties = parser["roster_by_period"](parser["DEFAULT_MEMBERS_XML"])
    resolvers = {
        period: parser["MemberResolver"](roster, parties[period])
        for period, roster in names.items()
    }
    counts = Counter()
    options.report_dir.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        writers = {}
        for category in ("accepted", "review", "false"):
            output = stack.enter_context(
                (options.report_dir / f"official-headings-{category}.csv").open(
                    "x", encoding="utf-8-sig", newline="",
                )
            )
            writers[category] = csv.writer(output)
            writers[category].writerow([
                "protocol", "offset", "status", "verified_name", "reason_or_source",
                "protocol_pdf", "preceding_context", "heading", "following_context",
            ])
        for path in sorted(options.protocol_dir.glob("*.json")):
            text = parser["load_text"](path) or ""
            resolver = resolvers.get(parser["protocol_period"](path))
            counts["protocols"] += 1
            legacy = {m.span() for m in parser["LEGACY_OFFICIAL_SPEAKER_PATTERN"].finditer(text)}
            for match in parser["OFFICIAL_SPEAKER_PATTERN"].finditer(text):
                if match.span() in legacy:
                    continue
                if resolver:
                    status, name, _, reason = parser["verify_new_official_heading"](
                        match, resolver, path.stem[-10:],
                    )
                else:
                    status, name, reason = "review", None, "No term roster"
                counts[status] += 1
                category = "accepted" if status.startswith("accepted_") else status
                before, after = context_around_heading(text, match.start(), match.end())
                period, sitting, _ = path.stem.split("_", maxsplit=2)
                writers[category].writerow([
                    path.stem, match.start(), status, name or "", reason,
                    f"https://dserver.bundestag.de/btp/{period}/{period}{sitting}.pdf",
                    before, " ".join(match.group().split()), after,
                ])
    print(dict(counts))


if __name__ == "__main__":
    main()
