"""Rebuild existing Parquet rows for sittings with newly verified official headings."""

import argparse
import runpy
import tempfile
from pathlib import Path

import pandas as pd


def main() -> None:
    directory = Path(__file__).resolve().parent
    parser = runpy.run_path(str(directory / "03_text_parsing.py"))
    updater = runpy.run_path(str(directory / "04_update_latest_protocols.py"))
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("output_dir", type=Path)
    options = args.parse_args()
    options.output_dir.mkdir(parents=True, exist_ok=True)

    filenames = ("speeches.parquet", "interruptions.parquet")
    current = {name: pd.read_parquet(parser["DATA_DIR"] / name) for name in filenames}
    existing_ids = set(current["speeches.parquet"]["protocol_id"].dropna())
    members = parser["load_members"](parser["DEFAULT_MEMBERS"])
    names, parties = parser["roster_by_period"](parser["DEFAULT_MEMBERS_XML"])
    resolvers = {
        period: parser["MemberResolver"](roster, parties[period])
        for period, roster in names.items()
    }

    affected = set()
    with tempfile.TemporaryDirectory(prefix="bundestag-official-rebuild-") as work:
        parsed = Path(work)
        for source in sorted(parser["DEFAULT_PROTOCOLS"].glob("*.json")):
            period, sitting, date = source.stem.split("_", maxsplit=2)
            protocol_id = f"{int(period)}/{int(sitting)}"
            resolver = resolvers.get(int(period))
            if resolver is None or protocol_id not in existing_ids:
                continue
            text = parser["load_text"](source) or ""
            legacy = {match.span() for match in parser["LEGACY_OFFICIAL_SPEAKER_PATTERN"].finditer(text)}
            if not any(
                match.span() not in legacy
                and parser["verify_new_official_heading"](match, resolver, date)[0].startswith("accepted_")
                for match in parser["OFFICIAL_SPEAKER_PATTERN"].finditer(text)
            ):
                continue
            parser["parse_protocol"](source, parsed / source.name, members, resolver)
            affected.add(protocol_id)

        if not affected:
            raise RuntimeError("No existing protocols selected for rebuild")
        interruptions, speeches = (parsed / name for name in reversed(filenames))
        parser["build_parquet_files"](parsed, interruptions, speeches)
        merged = {}
        for name in filenames:
            fresh = pd.read_parquet(parsed / name)
            prior = current[name]
            merged[name] = updater["merge_refresh"](prior, fresh, affected, set())
            print(f"{name}: {len(prior):,} -> {len(merged[name]):,} rows")
        if set(pd.read_parquet(speeches)["protocol_id"]) != affected:
            raise RuntimeError("Some selected protocols have no rebuilt speeches")
        if merged["speeches.parquet"]["speech_id"].duplicated().any():
            raise RuntimeError("Rebuilt speech IDs are not unique")
        for name, frame in merged.items():
            updater["atomic_parquet"](frame, options.output_dir / name)
        print(f"Rebuilt {len(affected):,} existing protocols")


if __name__ == "__main__":
    main()
