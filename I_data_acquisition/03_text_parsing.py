"""Parse Bundestag protocol JSON files and build speech/interruption CSV files."""

from __future__ import annotations

import argparse
import csv
import json
import re
import unicodedata
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

from tqdm import tqdm


DATA_DIR = Path(__file__).resolve().parents[1] / "_data"
DEFAULT_PROTOCOLS = DATA_DIR / "protocols"
DEFAULT_PARSED = DATA_DIR / "parsed_protocols"
DEFAULT_MEMBERS = DATA_DIR / "abgeordnete.csv"
DEFAULT_MEMBERS_XML = DATA_DIR / "MDB_STAMMDATEN.XML"

PARTIES = ["CDU/CSU", "GRÜNE", "SPD", "FDP", "AfD", "DIE LINKE", "BSW", "fraktionslos"]
PARTY_PATTERN = r"(CDU\/CSU|CSU|CDU|GRÜNE|FDP|AfD|SPD|DIE LINKE|BSW|fraktionslos)"
LEGACY_NAME_PATTERN = (
    r"((?:Dr\.\s)?(?:\w+(?:-\w+)?\s)(?:\w+\.\s)?(?:von\s)?\w+(?:-\w+)?)"
)

# These patterns intentionally recognize structure, not names. The text before
# each suffix is resolved against members recorded for the protocol's period.
SPEECH_SUFFIX_PATTERN = re.compile(
    rf"(?P<location>\([^()\r]{{1,60}}\)(?P<location_gap>\s*))?"
    rf"\((?P<party>{PARTY_PATTERN})\)(?P<pre_colon>[ \t\u00a0]*):"
    rf"(?P<post_colon>[ \t\u00a0\r\n]*)",
    flags=re.UNICODE,
)
INTERRUPTION_SUFFIX_PATTERN = re.compile(
    rf"(?P<location>\[[^\]\r]{{1,60}}\](?P<location_gap>\s*))?"
    rf"\[(?P<party>{PARTY_PATTERN})\](?P<pre_colon>[ \t\u00a0]*):"
    rf"(?P<post_colon>[ \t\u00a0\r\n]*)",
    flags=re.UNICODE,
)
# Annotations are separated by a dash, which is not always followed by a space.
ANNOTATION_KEYWORDS = r"Zurufe?|Gegenrufe?|Weitere[rs]?|Beifall|Lachen|Heiterkeit|Widerspruch|Zwischenruf"
INTERRUPTION_END_PATTERN = re.compile(
    rf"[-–—\)]\s|[-–—](?={ANNOTATION_KEYWORDS})|\Z", flags=re.UNICODE)
CALLOUT_PATTERN = re.compile(
    # Scanned protocols break lines inside an annotation, so the gap may span
    # newlines - but never a colon, dash or bracket, which separate annotations.
    r"[-–—\s\(](?:Zurufe?|Gegenrufe?)[^:–—()\[\]]{0,70}?" rf"{PARTY_PATTERN}:\s"
    rf"([\s\S]*?)(?:[-–—\)]\s|[-–—](?={ANNOTATION_KEYWORDS})|\Z)",
    flags=re.UNICODE,
)
# A callout can name several parties at once, e.g.
# ``Zurufe von der SPD, der CDU/CSU, dem GRÜNE und der FDP: Oh!``.
CALLOUT_PARTY_PATTERN = re.compile(PARTY_PATTERN, flags=re.UNICODE)
# Some annotations identify a caller but do not transcribe anything said, for
# example ``(Zuruf der Abg. Sonja Lemke [DIE LINKE])``.  Keep the complete
# parenthetical here; names inside it are resolved against the period roster.
CALLER_ONLY_ZURUF_PATTERN = re.compile(
    r"\([^()\r]{0,500}\bZurufe?\b[^()\r]{0,500}\)",
    flags=re.UNICODE,
)
CALLER_ONLY_PARTY_PATTERN = re.compile(
    rf"\[(?P<bracket_party>{PARTY_PATTERN})\]|(?P<plain_party>{PARTY_PATTERN})",
    flags=re.UNICODE,
)
# Protocols print "der LINKEN" until 2023 and "der Linken" afterwards.
LINKE_GENITIVE = r"\bder\s+L(?:INKEN|inken)\b"
LINKE_CALLER_PATTERN = re.compile(
    rf"(\b(?:Zurufe?|Gegenrufe?)\b[^:()\[\]]{{0,200}}?){LINKE_GENITIVE}"
)
APPLAUSE_PATTERN = re.compile(
    r"[-–—\s\(]Beifall[\s\S]*?[-–—\)]",
    flags=re.UNICODE,
)
OFFICIAL_SPEAKER_PREFIX = (
    r"\n"
    rf"{LEGACY_NAME_PATTERN}, "
    r"((?:Parl\. Staatssekretär|Staatssekretär|Bundeskanzler|Bundesminister))"
)
LEGACY_OFFICIAL_SPEAKER_PATTERN = re.compile(
    OFFICIAL_SPEAKER_PREFIX + r"[\w ]{0,100}\n?[\w ]{0,100}?:"
)
OFFICIAL_SPEAKER_PATTERN = re.compile(
    OFFICIAL_SPEAKER_PREFIX + r"[\w ,]{0,100}\n?[\w ,]{0,100}?:"
)
REPORTED_OFFICIAL_SPEECH = re.compile(r",\s+hat dazu gesagt:$", re.IGNORECASE)
OFFICIAL_HEADING_CORRECTIONS = {
    ("1993-01-22", "Josef Borchert, Bundesminister für Ernährung, Landwirtschaft und Forsten:"): (
        "Jochen Borchert", "CDU/CSU", "https://dserver.bundestag.de/btp/12/12135.pdf#page=3",
    ),
    ("1993-11-23", "Jürgen Borchert, Bundesminister für Ernährung, Landwirtschaft und Forsten:"): (
        "Jochen Borchert", "CDU/CSU", "https://dserver.bundestag.de/btp/12/12191.pdf#page=77",
    ),
    ("1995-04-26", "Dr. Jürgen Rütters, Bundesminister für Bildung, Wissenschaft, Forschung und Technologie:"): (
        "Jürgen Rüttgers", "CDU/CSU", "https://dserver.bundestag.de/btp/13/13033.pdf#page=88",
    ),
}
SPEECH_END_PATTERN = re.compile(r"(\nAnlage)")
# The chair's own turn used to be discarded together with everything up to the
# next speaker, which dropped every interruption made while the chair spoke.
# It is now a speech of its own whose speaker has no party (PRESIDENCY_PARTY).
PRESIDENCY_HEADER_PATTERN = re.compile(
    r"\n(?P<name>(?:Vizepräs|Präsid|Alterspräsident(?:in)?\b)[^\n]{0,99}?):",
    flags=re.UNICODE,
)
PRESIDENCY_PARTY = None


def load_members(path: Path) -> list[tuple[str, str, str]]:
    with path.open("r", encoding="utf-8", newline="") as input_file:
        reader = csv.reader(input_file)
        next(reader)
        return [tuple(row) for row in reader]  # type: ignore[list-item]


def find_party_by_name(name: str, members: Iterable[tuple[str, str, str]]) -> str:
    """Find a speaker's party, preferring the most recent membership record."""
    if name.startswith("Dr."):
        name = name[4:]
    for member_name, party, _period in sorted(
        members, key=lambda item: int(item[2]), reverse=True
    ):
        if name in member_name:
            return "CDU/CSU" if party in {"CDU", "CSU"} else party
    return "<unknown>"


def normalize(value: str) -> str:
    value = (
        unicodedata.normalize("NFKC", value)
        .replace("\u00a0", " ")
        .replace("\u00ad", "")
    )
    return " ".join(value.split()).strip()


def normalize_party(value: str) -> str | None:
    upper = normalize(value).upper()
    if "CHRISTLICH DEMOKRAT" in upper or "CHRISTLICH - SOZIAL" in upper or upper in {"CDU", "CSU", "CDU/CSU"}:
        return "CDU/CSU"
    if "SOZIALDEMOKRAT" in upper or upper == "SPD":
        return "SPD"
    if "BÜNDNIS 90" in upper or "GRÜNEN" in upper or upper == "GRÜNE":
        return "GRÜNE"
    if "FREIE DEMOKRAT" in upper or upper == "FDP":
        return "FDP"
    if "DIE LINKE" in upper or "PDS" in upper:
        return "DIE LINKE"
    if "ALTERNATIVE FÜR DEUTSCHLAND" in upper or upper == "AFD":
        return "AfD"
    if "BSW" in upper or "SAHRA WAGENKNECHT" in upper:
        return "BSW"
    if "FRAKTIONSLOS" in upper:
        return "fraktionslos"
    return None


def xml_name_variants(element: ET.Element) -> set[str]:
    """Build protocol-style names from the XML's separated name components."""
    first = normalize(element.findtext("VORNAME", ""))
    last = normalize(element.findtext("NACHNAME", ""))
    if not first or not last:
        return set()
    prefix = normalize(element.findtext("PRAEFIX", ""))
    nobility = normalize(element.findtext("ADEL", ""))
    nobility_variants = {nobility} if nobility else set()
    # The XML contains both abbreviated and written-out forms, while protocols
    # overwhelmingly spell these titles out.
    nobility_expansions = {"Frhr.": "Freiherr", "Frfr.": "Freifrau"}
    if nobility in nobility_expansions:
        nobility_variants.add(nobility_expansions[nobility])

    first_variants = {first}
    first_word = first.split()[0]
    first_variants.add(first_word)
    if "-" in first_word:
        first_variants.add(first_word.split("-", 1)[0])

    last_variants = {last}
    if "-" in last:
        last_variants.add(last.split("-", 1)[0])

    middle_variants = {""}
    if prefix:
        middle_variants.add(prefix)
    middle_variants.update(nobility_variants)
    for title in nobility_variants:
        if prefix:
            middle_variants.add(f"{title} {prefix}")
    return {
        normalize(" ".join(part for part in (first_name, middle, last_name) if part))
        for first_name in first_variants
        for middle in middle_variants
        for last_name in last_variants
    }


def roster_by_period(
    xml_path: Path,
) -> tuple[dict[int, set[str]], dict[int, dict[str, set[str]]]]:
    """Load name variants and all recorded affiliations for each period."""
    names_by_period: dict[int, set[str]] = defaultdict(set)
    parties_by_period: dict[int, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    owners_by_period: dict[int, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    root = ET.parse(xml_path).getroot()
    for member in root.findall("MDB"):
        member_id = member.findtext("ID", "")
        names = set().union(
            *(xml_name_variants(element) for element in member.findall("./NAMEN/NAME"))
        )
        fallback_party = normalize_party(member.findtext("./BIOGRAFISCHE_ANGABEN/PARTEI_KURZ", ""))
        for period_element in member.findall("./WAHLPERIODEN/WAHLPERIODE"):
            period_text = period_element.findtext("WP")
            if not period_text:
                continue
            period = int(period_text)
            names_by_period[period].update(names)
            period_parties = {
                party
                for institution in period_element.findall("./INSTITUTIONEN/INSTITUTION/INS_LANG")
                if institution.text and (party := normalize_party(institution.text)) is not None
            }
            if not period_parties and fallback_party:
                period_parties.add(fallback_party)
            for name in names:
                owners_by_period[period][name].add(member_id)
                parties_by_period[period][name].update(period_parties)
    # Shortened aliases are safe only when they identify one person in-period.
    unique_names = {
        period: {
            name for name in period_names if len(owners_by_period[period][name]) == 1
        }
        for period, period_names in names_by_period.items()
    }
    return unique_names, parties_by_period


@dataclass(frozen=True)
class Resolution:
    name: str
    start: int
    method: str = "exact"


def ocr_spacing_key(value: str) -> str:
    """Normalize only OCR-variable whitespace and hyphens."""
    return re.sub(r"[\s-]+", "", normalize(value)).casefold()


def accent_spacing_key(value: str) -> str:
    """Fold accents after applying the safe OCR spacing normalization."""
    decomposed = unicodedata.normalize("NFKD", normalize(value))
    without_marks = "".join(character for character in decomposed if not unicodedata.combining(character))
    return re.sub(r"[\s-]+", "", without_marks).casefold()


class MemberResolver:
    """Resolve a broad prefix to a member without encoding name syntax in regex."""

    def __init__(self, names: Iterable[str], parties_by_name: dict[str, set[str]]) -> None:
        self.parties_by_name = parties_by_name
        self.normalized = {normalize(name).casefold(): name for name in names}
        self.max_name_length = max((len(name) for name in names), default=1)
        compact_names: dict[str, set[str]] = defaultdict(set)
        accent_names: dict[str, set[str]] = defaultdict(set)
        for name in names:
            compact_names[ocr_spacing_key(name)].add(name)
            accent_names[accent_spacing_key(name)].add(name)
        self.compact_names = compact_names
        self.accent_names = accent_names
        surnames: dict[str, list[str]] = defaultdict(list)
        for name in names:
            surnames[name.split()[-1].casefold()].append(name)
        self.surnames = surnames

    def resolve(self, raw_value: str, party: str | None = None) -> Resolution | None:
        edge_punctuation = " —–-.,;!?()[]{}"
        first = max(0, len(raw_value) - self.max_name_length - 20)

        # Try every suffix beginning at a punctuation/whitespace boundary.
        # This covers extraction joins such as "Pau.Petra Pau".
        for start in range(first, len(raw_value)):
            if start and raw_value[start - 1].isalnum():
                continue
            candidate = normalize(raw_value[start:]).strip(edge_punctuation)
            candidate = re.sub(r"^(?:(?:Prof\.|Dr\.)\s+)+", "", candidate).strip()
            canonical = self.normalized.get(candidate.casefold())
            if canonical:
                return Resolution(canonical, start, "exact")

            # OCR frequently inserts/removes spaces or hyphens inside names.
            # Accept only a unique roster identity under that equivalence.
            compact_candidates = self.compact_names.get(ocr_spacing_key(candidate), set())
            if len(compact_candidates) == 1:
                return Resolution(next(iter(compact_candidates)), start, "ocr_spacing")
            if len(compact_candidates) > 1 and party:
                compatible = [
                    name
                    for name in compact_candidates
                    if party in self.parties_by_name.get(name, set())
                ]
                if len(compatible) == 1:
                    return Resolution(compatible[0], start, "ocr_spacing_party_tiebreak")

            accent_candidates = self.accent_names.get(accent_spacing_key(candidate), set())
            if len(accent_candidates) == 1:
                return Resolution(next(iter(accent_candidates)), start, "accent_spacing")
            if len(accent_candidates) > 1 and party:
                compatible = [
                    name
                    for name in accent_candidates
                    if party in self.parties_by_name.get(name, set())
                ]
                if len(compatible) == 1:
                    return Resolution(compatible[0], start, "accent_spacing_party_tiebreak")

        # A surname alone is accepted only after a real interruption delimiter.
        delimiter = max(raw_value.rfind(character) for character in "(\n\r—–")
        short = normalize(raw_value[delimiter + 1 :]).strip(edge_punctuation) if delimiter >= 0 else ""
        if len(short.split()) != 1:
            return None
        candidates = self.surnames.get(short.casefold(), [])
        if len(candidates) == 1:
            return Resolution(candidates[0], delimiter + 1, "unique_surname")
        if len(candidates) > 1 and party:
            compatible = [name for name in candidates if party in self.parties_by_name.get(name, set())]
            if len(compatible) == 1:
                return Resolution(compatible[0], delimiter + 1, "surname_party_tiebreak")
        return None


@dataclass(frozen=True)
class SpeechHeader:
    start: int
    end: int
    name: str
    party: str | None
    verified_official: bool = False


def protocol_period(path: Path) -> int | None:
    match = re.match(r"(\d{1,2})_", path.name)
    return int(match.group(1)) if match else None


def load_text(path: Path) -> str | None:
    with path.open("r", encoding="utf-8") as input_file:
        document = json.load(input_file)
    text = document.get("text")
    if text is None:
        return None
    text = re.sub(r"\n-\n", "-", text)
    text = re.sub(
        r"DIE\s*?LINKE|PDS/\s*?Linke\s*?Liste|PDS/LL|PDS|Die\s*?Linke",
        "DIE LINKE",
        text,
    )
    text = re.sub(r"F\.D\.P\.", "FDP", text)
    # The group's full name appears in running text; its members are marked "BSW".
    text = re.sub(
        r"(?:Gruppe\s+)?BSW\s*[-–—]\s*Bündnis\s+Sahra\s+Wagen-?\s*knecht"
        r"(?:\s*[-–—]\s*Vernunft\s+und\s+Gerechtigkeit)?|"
        r"Bündnis\s+Sahra\s+Wagen-?\s*knecht(?:\s*[-–—]\s*Vernunft\s+und\s+Gerechtigkeit)?",
        "BSW",
        text,
    )
    alliance_pattern = re.compile(
        r"(BÜND(-\n?)?NIS((-\n?)?SES)?\s*?90/\s*(DIE\s*?)?GRÜ(-\n?)?NEN?)",
        flags=re.UNICODE | re.IGNORECASE,
    )
    return re.sub(alliance_pattern, "GRÜNE", text)


def resolve_official_name(raw_name: str, resolver: MemberResolver) -> Resolution | None:
    """Require a full printed name for newly recognized official headings."""
    name = re.sub(r"^(?:(?:Prof\.|Dr\.)\s+)+", "", normalize(raw_name))
    for matches in (
        resolver.compact_names.get(ocr_spacing_key(name), set()),
        resolver.accent_names.get(accent_spacing_key(name), set()),
    ):
        if matches:
            return Resolution(next(iter(matches)), 0) if len(matches) == 1 else None
    return None


@lru_cache(maxsize=1)
def official_speaker_roster() -> tuple[dict[str, str], ...]:
    path = Path(__file__).with_name("official_speaker_roster.csv")
    with path.open(encoding="utf-8", newline="") as source:
        return tuple(csv.DictReader(source))


def verify_new_official_heading(
    match: re.Match[str], resolver: MemberResolver, sitting_date: str | None,
) -> tuple[str, str | None, str | None, str]:
    heading = normalize(match.group())
    if REPORTED_OFFICIAL_SPEECH.search(heading):
        return "false", None, None, "Reported speech rather than a speaker turn"
    correction = OFFICIAL_HEADING_CORRECTIONS.get((sitting_date, heading))
    if correction:
        corrected_name, party, source = correction
        return "accepted_correction", corrected_name, party, source
    raw_name = normalize(match.group(1))
    name = re.sub(r"^(?:(?:Prof\.|Dr\.)\s+)+", "", raw_name)
    if sitting_date:
        printed_role = heading.split(",", 1)[1].strip()
        for official in official_speaker_roster():
            if (
                name.casefold() == official["name"].casefold()
                and printed_role.startswith(official["role"] + " ")
                and official["first_verified_sitting"] <= sitting_date <= official["last_verified_sitting"]
            ):
                return "accepted_official", official["name"], official["party"] or "<unknown>", official["source"]
    resolution = resolve_official_name(raw_name, resolver)
    if resolution:
        return "accepted_roster", resolution.name, None, "Full name in the term roster"
    return "review", None, None, "No unique verified identity for the printed heading"


def find_speech_headers(
    text: str,
    resolver: MemberResolver,
    fallback_members: list[tuple[str, str, str]],
    sitting_date: str | None = None,
) -> list[SpeechHeader]:
    headers: list[SpeechHeader] = []
    for match in SPEECH_SUFFIX_PATTERN.finditer(text):
        field_start = max(0, match.start() - 120)
        raw_field = text[field_start : match.start()]
        party = match.group("party")
        party = "CDU/CSU" if party in {"CDU", "CSU"} else party
        resolution = resolver.resolve(raw_field, party)
        if resolution:
            headers.append(
                SpeechHeader(field_start + resolution.start, match.end(), resolution.name, party)
            )

    legacy_matches = list(LEGACY_OFFICIAL_SPEAKER_PATTERN.finditer(text))
    legacy_spans = {match.span() for match in legacy_matches}
    new_matches = [
        match for match in OFFICIAL_SPEAKER_PATTERN.finditer(text)
        if match.span() not in legacy_spans
    ]
    for match in [*legacy_matches, *new_matches]:
        raw_name = match.group(1).replace("\n", " ").strip()
        field_start = match.start(1)
        if match.span() in legacy_spans:
            resolution = resolver.resolve(raw_name)
        else:
            _, name, official_party, _ = verify_new_official_heading(match, resolver, sitting_date)
            if name is None:
                continue
            party = official_party or find_party_by_name(name, fallback_members)
            headers.append(SpeechHeader(field_start, match.end(), name, party, verified_official=True))
            continue
        name = resolution.name if resolution else raw_name
        party = find_party_by_name(name, fallback_members)
        headers.append(SpeechHeader(field_start, match.end(), name, party))

    for match in PRESIDENCY_HEADER_PATTERN.finditer(text):
        headers.append(SpeechHeader(match.start("name"), match.end(),
                                    normalize(match.group("name")), PRESIDENCY_PARTY))

    # Prefer roster-resolved party headers if two alternatives end together.
    unique: dict[tuple[int, int], SpeechHeader] = {}
    for header in sorted(headers, key=lambda item: (item.start, item.end)):
        unique[(header.start, header.end)] = header
    return sorted(unique.values(), key=lambda item: item.start)


CLOSING_BRACKETS = {")": "(", "]": "["}
# ``(X [SPD], an den Abg. Y [AfD]: ...)`` names the addressee, not the speaker.
# The bracket right before the quote is then the wrong person, so the annotation
# is skipped rather than attributed to whoever was addressed.
ADDRESSEE_PATTERN = re.compile(r"an\s+(?:den|die)\s+Abg\.|\bgewandt\b", flags=re.UNICODE)


# Where an annotation ends without its usual separator, the next one begins
# inside the captured text: "... Opfer! Stefan Schmidt [GRÜNE]: Es geht ...".
INNER_ANNOTATION_PATTERN = re.compile(rf"\[(?:{PARTY_PATTERN})\]\s*:", flags=re.UNICODE)
INNER_OPENING_PATTERN = re.compile(
    rf"\(\s*(?:{ANNOTATION_KEYWORDS})", flags=re.UNICODE)
SENTENCE_BREAK_PATTERN = re.compile(r"[!?.;](?=\s)|[-–—](?=\s)", flags=re.UNICODE)


def cut_at_next_annotation(value: str) -> str:
    """Return only the part of `value` that precedes a foreign annotation."""
    end = len(value)
    opening = INNER_OPENING_PATTERN.search(value)
    if opening:
        end = opening.start()
    inner = INNER_ANNOTATION_PATTERN.search(value, 0, end)
    if inner:
        breaks = [b.end() for b in SENTENCE_BREAK_PATTERN.finditer(value, 0, inner.start())]
        # No sentence break before it means the whole capture belongs elsewhere.
        end = breaks[-1] if breaks else 0
    return value[:end].strip()


def trim_comment_text(value: str) -> str:
    """Cut the annotation's own brackets off the quote, keeping balanced ones."""
    value = cut_at_next_annotation(value)
    # Annotations are bracketed; a closing bracket that was never opened inside
    # the quote ends it - even when no space follows ("... doch!)nicht im ...").
    depth = {"]": 0, ")": 0}
    opening = {"[": "]", "(": ")"}
    for position, character in enumerate(value):
        if character in opening:
            depth[opening[character]] += 1
        elif character in depth:
            if depth[character] == 0:
                value = value[:position]
                break
            depth[character] -= 1
    value = value.strip()
    while value and value[-1] in CLOSING_BRACKETS:
        closing = value[-1]
        if value.count(closing) <= value.count(CLOSING_BRACKETS[closing]):
            break
        value = value[:-1].strip()
    return value


def extract_comments(text: str, resolver: MemberResolver) -> list[dict[str, Any]]:
    comments: list[dict[str, Any]] = []
    searchable = text + "\n"
    for match in INTERRUPTION_SUFFIX_PATTERN.finditer(searchable):
        field_start = max(0, match.start() - 120)
        raw_field = searchable[field_start : match.start()]
        party = match.group("party")
        party = "CDU/CSU" if party in {"CDU", "CSU"} else party
        address_field = raw_field[-90:]
        reply = NAMED_COUNTERCALL_PATTERN.search(address_field)
        if reply:
            address_field = reply.group(0)
        if ADDRESSEE_PATTERN.search(address_field):
            continue
        resolution = resolver.resolve(raw_field, party)
        if resolution is None:
            continue
        end_match = INTERRUPTION_END_PATTERN.search(searchable, match.end())
        if end_match is None:
            continue
        raw_quote = searchable[match.end() : end_match.start()]
        quote = trim_comment_text(raw_quote)
        if not quote:
            continue
        comments.append(
            {
                "commentator": {"name": resolution.name, "party": party},
                "text": quote,
                # False when the annotation is unterminated in the source, so the
                # quote may continue into the speaker's own words.
                "quote_complete": bool(end_match.group(0)) or len(quote) < len(raw_quote.strip()),
                "preceding_context": text[: field_start + resolution.start],
            }
        )
    normalized_text = normalize_linke_callers(text)
    for match in CALLOUT_PATTERN.finditer(normalized_text):
        # Attribute the callout to every party it names, never to one of them.
        announced = normalized_text[match.start() : match.end(1)]
        parties = []
        for party_match in CALLOUT_PARTY_PATTERN.finditer(announced):
            party = party_match.group(0)
            party = "CDU/CSU" if party in {"CDU", "CSU"} else party
            if party not in parties:
                parties.append(party)
        raw_quote = match.group(2)
        quote = trim_comment_text(raw_quote)
        complete = match.end() < len(normalized_text) or len(quote) < len(raw_quote.strip())
        for party in (parties or [match.group(1)]) if quote else []:
            comments.append(
                {
                    "commentator": {"name": "<unknown>", "party": party},
                    "text": quote,
                    "quote_complete": complete,
                    "preceding_context": text[: match.start()],
                }
            )
    for match in CALLER_ONLY_ZURUF_PATTERN.finditer(normalized_text):
        annotation = match.group(0)
        zuruf = re.search(r"\bZurufe?\b", annotation)
        if zuruf is None or ":" in annotation[zuruf.end() :]:
            # Spoken callouts are handled by the two extractors above.
            continue

        named_comments = 0
        for party_match in CALLER_ONLY_PARTY_PATTERN.finditer(annotation, zuruf.end()):
            party = party_match.group("bracket_party")
            if party is None:
                continue
            party = "CDU/CSU" if party in {"CDU", "CSU"} else party
            raw_field = annotation[zuruf.end() : party_match.start()]
            resolution = resolver.resolve(raw_field, party)
            if resolution is None:
                continue
            comments.append(
                {
                    "commentator": {"name": resolution.name, "party": party},
                    "text": "",
                    "quote_complete": True,
                    "preceding_context": text[: match.start()],
                }
            )
            named_comments += 1

        if named_comments == 0:
            # Party-only forms such as ``(Zurufe von der AfD)`` have no
            # individual to resolve.  They still represent a caller-only
            # interruption, just like generic spoken callouts do.
            party_match = CALLER_ONLY_PARTY_PATTERN.search(annotation, zuruf.end())
            if party_match:
                party = party_match.group("bracket_party") or party_match.group("plain_party")
                party = "CDU/CSU" if party in {"CDU", "CSU"} else party
                comments.append(
                    {
                        "commentator": {"name": "<unknown>", "party": party},
                        "text": "",
                        "preceding_context": text[: match.start()],
                    }
                )
    return comments


# Allow repair only at a recognised annotation boundary with a rostered caller.
ANNOTATION_BOUNDARY = r"(?:\(|[–—]|(?<=\s)-)\s*"
CALLER_FIELD = r"(?P<caller>[^()\[\]:;–—]{1,100}?)\s*"
ANNOTATION_PARTY = rf"\[(?P<party>{PARTY_PATTERN})"
MISSING_PARTY_BRACKET = re.compile(
    ANNOTATION_BOUNDARY + CALLER_FIELD + ANNOTATION_PARTY + r"(?P<gap>[ \t\u00a0\n]*)(?=[:)])"
)
CHAIR_DIRECTION = re.compile(
    ANNOTATION_BOUNDARY + CALLER_FIELD + ANNOTATION_PARTY
    + r"\]\s*,\s*an den Sitzungsvorstand gewandt\s*(?=:)"
)
NAMED_BARE_CALLOUT = re.compile(
    r"(?:^|[–—]|(?<=\s)-)\s*(?:Zuruf|Gegenruf)e?\s+d(?:er|es)\s+Abg\.\s+"
    + CALLER_FIELD + ANNOTATION_PARTY + r"\](?=\s*(?:[–—]|\s-\s|$))"
)
NAMED_COUNTERCALL_PATTERN = re.compile(
    r"[–—]\s*Gegenruf\s+d(?:er|es)\s+Abg\.\s+[^:;()\[\]–—]+$"
)
CALLER_PREFIX_PATTERN = re.compile(
    r"\s*(?:(?:Zuruf|Gegenruf)e?\s+d(?:er|es)\s+Abg\.\s*)?(?:Dr\.\s*)?$"
)
ANNOTATION_BLOCK = re.compile(r"\([^()\r]{0,1000}\)")


def annotation_caller(
    match: re.Match[str], resolver: MemberResolver,
) -> tuple[str, str] | None:
    raw_name = match["caller"]
    party = normalize_party(match["party"])
    if party is None:
        return None
    member = resolver.resolve(raw_name, party)
    if member is None or not CALLER_PREFIX_PATTERN.fullmatch(raw_name[:member.start]):
        return None
    return member.name, party


def comments_from_text(text: str, resolver: MemberResolver) -> list[dict[str, Any]]:
    def supply_bracket(match: re.Match[str]) -> str:
        if not annotation_caller(match, resolver):
            return match.group()
        gap = match["gap"]
        return match.group().removesuffix(gap) + "]" + gap

    def remove_chair_direction(match: re.Match[str]) -> str:
        if not annotation_caller(match, resolver):
            return match.group()
        return match.group().split("]", 1)[0] + "]"

    updated = CHAIR_DIRECTION.sub(remove_chair_direction, MISSING_PARTY_BRACKET.sub(supply_bracket, text))
    comments = extract_comments(updated, resolver)
    # The legacy extractor uses this spelling normalisation for name-only notices.
    # Scan those same offsets so a repaired annotation already counted is not added twice.
    normalized = normalize_linke_callers(updated)
    existing = Counter(
        (len(row["preceding_context"]), row["commentator"]["name"], row["commentator"]["party"])
        for row in comments if not row["text"]
    )
    for block in ANNOTATION_BLOCK.finditer(normalized):
        for annotation in NAMED_BARE_CALLOUT.finditer(block.group()[1:-1]):
            identity = annotation_caller(annotation, resolver)
            if identity is None:
                continue
            key = (block.start(), *identity)
            if existing[key]:
                existing[key] -= 1
                continue
            name, party = identity
            comments.append({
                "commentator": {"name": name, "party": party},
                "text": "",
                "quote_complete": True,
                "preceding_context": updated[:block.start()],
            })
    return comments


def normalize_linke_callers(text: str) -> str:
    """Write the Linke as a caller the way PARTY_PATTERN expects it.

    The mixed-case spelling is only replaced before the colon, so quotes that
    mention "der Linken" keep their wording.
    """
    text = text.replace("der LINKEN", "DIE LINKE")
    return LINKE_CALLER_PATTERN.sub(r"\1DIE LINKE", text)


def applause_from_text(text: str) -> dict[str, int]:
    applause = "".join(APPLAUSE_PATTERN.findall(text))
    applause = re.sub(LINKE_GENITIVE, "DIE LINKE", applause)
    return {party: applause.count(f" {party}") for party in PARTIES}


def parse_protocol(
    source: Path,
    destination: Path,
    members: list[tuple[str, str, str]],
    resolver: MemberResolver,
) -> tuple[int, int, list[tuple[str, str, str]]]:
    """Parse one protocol and write its speech records as JSON."""
    text = load_text(source)
    if text is None:
        print(f"Processed protocol {source.name}. NO TEXT FOUND")
        return 0, 0, []

    headers = find_speech_headers(text, resolver, members, source.stem[-10:])
    speeches: list[dict[str, Any]] = []
    missing_speakers: list[tuple[str, str, str]] = []
    concatenated = 0

    for index, header in enumerate(headers):
        next_start = headers[index + 1].start if index + 1 < len(headers) else len(text)
        name = header.name
        party = header.party
        speech_text = SPEECH_END_PATTERN.split(text[header.end : next_start])[0].strip()
        speech = {
            "speaker": {"name": name, "party": party},
            "text": speech_text,
            "comments": comments_from_text(speech_text, resolver),
            "applause": applause_from_text(speech_text),
        }
        if party is not PRESIDENCY_PARTY and party not in PARTIES:
            missing_speakers.append((source.name, name, party))
            if not header.verified_official:
                continue

        if speeches and speeches[-1]["speaker"] == speech["speaker"]:
            previous = speeches[-1]
            previous["text"] += "\n" + speech["text"]
            previous["comments"].extend(speech["comments"])
            previous["applause"] = {
                party_name: previous["applause"][party_name] + speech["applause"][party_name]
                for party_name in PARTIES
            }
            concatenated += 1
        else:
            speeches.append(speech)

    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("w", encoding="utf-8") as output_file:
        json.dump(speeches, output_file, ensure_ascii=False, indent=4)
    print(
        f"Processed protocol {source.name}. #speeches = {len(speeches)} "
        f"#speeches_concatenated = {concatenated}"
    )
    return len(speeches), concatenated, missing_speakers


def parse_all_protocols(
    protocol_dir: Path,
    parsed_dir: Path,
    members_path: Path,
    members_xml_path: Path,
    start_from: str | None = None,
) -> list[tuple[str, str, str]]:
    members = load_members(members_path)
    names_by_period, parties_by_period = roster_by_period(members_xml_path)
    sources = sorted(protocol_dir.glob("*.json"))
    if start_from:
        start_name = start_from if start_from.endswith(".json") else f"{start_from}.json"
        matching_sources = [source for source in sources if source.name == start_name]
        if not matching_sources:
            raise ValueError(f"--start-from protocol not found: {start_name}")
        sources = sources[sources.index(matching_sources[0]) :]
    missing_speakers: list[tuple[str, str, str]] = []
    for source in tqdm(sources, desc="Parsing protocols"):
        period = protocol_period(source)
        if period is None or period not in names_by_period:
            print(f"Skipping {source.name}: no Bundestag period roster")
            continue
        resolver = MemberResolver(names_by_period[period], parties_by_period[period])
        _, _, missing = parse_protocol(source, parsed_dir / source.name, members, resolver)
        missing_speakers.extend(missing)
    return missing_speakers


def clean_whitespace(value: str) -> str:
    return " ".join(value.split()).strip()


def build_parquet_files(
    parsed_dir: Path,
    interruptions_path: Path,
    speeches_path: Path,
) -> tuple[int, int]:
    """Flatten parsed protocol files into the two analysis Parquet datasets."""
    import pandas as pd
    from spacy.lang.de import German

    nlp = German()
    nlp.add_pipe("sentencizer")
    comment_rows: list[list[Any]] = []
    speech_rows: list[list[Any]] = []
    for protocol_path in tqdm(sorted(parsed_dir.glob("*.json")), desc="Building Parquet files"):
        with protocol_path.open("r", encoding="utf-8") as input_file:
            protocol = json.load(input_file)
        date = protocol_path.stem[7:]
        period, number, _date = protocol_path.stem.split("_", maxsplit=2)
        protocol_id = f"{int(period)}/{int(number)}"
        for speech_position, speech in enumerate(protocol, start=1):
            speech_id = f"{protocol_id}:{speech_position:04d}"
            speaker = speech["speaker"]
            sentence_count = sum(1 for _ in nlp(speech["text"]).sents)
            if speaker["party"] is not None:
                speech_rows.append(
                    [speaker["party"], speaker["name"], speech["applause"], sentence_count,
                     date, protocol_id, speech_id]
                )
            for comment in speech.get("comments", []):
                commentator = comment["commentator"]
                comment_rows.append(
                    [
                        comment["text"], commentator["party"], commentator["name"],
                        speaker["party"], speaker["name"], date, sentence_count,
                        protocol_id, speech_id, comment.get("quote_complete", True),
                    ]
                )

    interruption_columns = [
        "comment_text", "comment_party", "comment_name", "interrupted_speaker_party",
        "interrupted_speaker", "date", "speech_len_sents", "protocol_id", "speech_id",
        "quote_complete",
    ]
    speech_columns = [
        "speaker_party", "speaker", "applause", "speech_len_sents", "date",
        "protocol_id", "speech_id",
    ]
    interruptions = pd.DataFrame(comment_rows, columns=interruption_columns)
    speeches = pd.DataFrame(speech_rows, columns=speech_columns)

    for column in ("comment_text", "comment_name", "interrupted_speaker"):
        interruptions[column] = interruptions[column].str.replace("\n", " ").apply(clean_whitespace)
    interruptions.loc[interruptions["comment_party"].isin(["CDU", "CSU"]), "comment_party"] = "CDU/CSU"
    interruptions.loc[
        interruptions["interrupted_speaker_party"].isin(["CDU", "CSU"]),
        "interrupted_speaker_party",
    ] = "CDU/CSU"
    speeches["speaker"] = speeches["speaker"].str.replace("\n", " ").apply(clean_whitespace)
    speeches["applause"] = speeches["applause"].apply(json.dumps)

    interruptions_path.parent.mkdir(parents=True, exist_ok=True)
    speeches_path.parent.mkdir(parents=True, exist_ok=True)
    interruptions.to_parquet(interruptions_path, index=False)
    speeches.to_parquet(speeches_path, index=False)
    print(f"Wrote {len(interruptions)} interruptions to {interruptions_path}")
    print(f"Wrote {len(speeches)} speeches to {speeches_path}")
    return len(interruptions), len(speeches)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--protocol-dir", type=Path, default=DEFAULT_PROTOCOLS)
    parser.add_argument("--parsed-dir", type=Path, default=DEFAULT_PARSED)
    parser.add_argument("--members", type=Path, default=DEFAULT_MEMBERS)
    parser.add_argument("--members-xml", type=Path, default=DEFAULT_MEMBERS_XML)
    parser.add_argument(
        "--start-from",
        help="Start parsing inclusively at this protocol stem or filename",
    )
    parser.add_argument("--interruptions", type=Path, default=DATA_DIR / "interruptions.parquet")
    parser.add_argument("--speeches", type=Path, default=DATA_DIR / "speeches.parquet")
    parser.add_argument(
        "--skip-parsing", action="store_true",
        help="Only rebuild Parquet files from parsed JSON",
    )
    return parser.parse_args()


if __name__ == "__main__":
    arguments = parse_args()
    if not arguments.skip_parsing:
        parse_all_protocols(
            arguments.protocol_dir,
            arguments.parsed_dir,
            arguments.members,
            arguments.members_xml,
            arguments.start_from,
        )
    build_parquet_files(arguments.parsed_dir, arguments.interruptions, arguments.speeches)
