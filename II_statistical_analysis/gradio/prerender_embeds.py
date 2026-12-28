"""Render the blog's charts without controls to static files for GitHub Pages.

The browser draws them with embeds.js, so they need neither the Space nor an iframe.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl
from urllib.request import urlopen

import plotly.graph_objects as go

import app


# The same Plotly version as in Gradio 5, so static charts look like those in the Space.
PLOTLY_FILE = "plotly-cartesian-3.0.0.min.js"
PLOTLY_SHA256 = "a734ea4d5bbd2bf95d765660b13da95d21a8fecccc08ce56d742d1bb20d5599e"

# Name used by the blog -> the query string of the equivalent Space embed.
FDP_PARTIES = "CDU/CSU,SPD,GRÜNE"
HEATMAP_PAIR = (
    "view=relationships&plot=heatmap&parties=CDU/CSU,SPD,GRÜNE,FDP,AfD"
    "&normalize_sentences=1&show_values=1&color_max=90"
)
PLOTS = {
    "total": "view=timeline&plot=interruptions-total&start_year=1991&end_year=2026",
    "total-per-sentences":
        "view=timeline&plot=interruptions-total&start_year=1991&end_year=2026&normalize=1",
    "parties": "view=timeline&plot=interruptions-by-party&start_year=1991&end_year=2026",
    "parties-per-seat":
        "view=timeline&plot=interruptions-by-party&start_year=1991&end_year=2026&normalize=1",
    "period-parties": "view=relationships&plot=interruptions-by-party&period=21",
    "period-parties-per-seat":
        "view=relationships&plot=interruptions-by-party&period=21&normalize_seats=1",
    "fdp-relations":
        f"view=relationships&plot=relations-over-time&direction=from&focus=FDP&parties={FDP_PARTIES}"
        "&aggregation=week&chart=area&metric=share&start=2024-09-01&end=2024-12-31&events=1",
    "heatmap-before": f"{HEATMAP_PAIR}&start=2024-09-01&end=2024-11-05",
    "heatmap-after": f"{HEATMAP_PAIR}&start=2024-11-07&end=2024-12-31",
    "ranking-period": "view=people&plot=lollipop&period=21",
    "ranking-all": "view=people&plot=lollipop&start=1991-03-12",
}


def render(query_string: str) -> go.Figure:
    """Return the figure that the Space shows for an embed URL."""
    query = {"embed": "1", **dict(parse_qsl(query_string, strict_parsing=True))}
    request = SimpleNamespace(query_params=query)
    # The loaders take the values of the controls, which an embed URL overrides.
    if query["view"] == "timeline":
        outputs = app.load_year_embed(app.MIN_YEAR, app.MAX_YEAR, False, request)
    elif query["view"] == "relationships":
        outputs = app.load_detail_embed(
            False, app.DEFAULT_PERIOD, "", "", False, False, [], False,
            *app.TREND_DEFAULTS.values(), request,
        )
    else:
        outputs = app.load_interruptor_embed(
            "", "", None, app.PEOPLE_LOLLIPOP, False, False, request,
        )
    values = (output.get("value") if isinstance(output, dict) else output for output in outputs)
    figure = next(value for value in values if isinstance(value, go.Figure))
    if not figure.data:
        raise ValueError(f"No data to plot for {query_string}")
    return figure


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="directory for the static files")
    output = parser.parse_args().output
    output.mkdir(parents=True, exist_ok=True)

    plots = {}
    for name, query_string in PLOTS.items():
        query = dict(parse_qsl(query_string))
        plots[name] = {
            "view": query["view"],
            "compact": "color_max" in query,
            "figure": json.loads(render(query_string).to_json()),
        }
    (output / "plots.json").write_text(
        json.dumps({"plotly": PLOTLY_FILE, "plots": plots}, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )

    script = Path(__file__).with_name("embeds.js").read_text(encoding="utf-8")
    placeholder = "/* MOBILE_CHART_LAYOUT_JS */"
    if script.count(placeholder) != 1:
        raise ValueError(f"embeds.js must contain {placeholder} once")
    (output / "embeds.js").write_text(
        script.replace(placeholder, app.MOBILE_CHART_LAYOUT_JS), encoding="utf-8",
    )

    with urlopen(f"https://cdn.plot.ly/{PLOTLY_FILE}", timeout=60) as response:
        plotly_js = response.read()
    if hashlib.sha256(plotly_js).hexdigest() != PLOTLY_SHA256:
        raise ValueError(f"Unexpected content of {PLOTLY_FILE}")
    (output / PLOTLY_FILE).write_bytes(plotly_js)
    print(f"Rendered {len(plots)} charts to {output}")


if __name__ == "__main__":
    main()
