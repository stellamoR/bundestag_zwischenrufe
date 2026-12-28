"""Interactive dashboard for the Bundestag speech and interruption data."""

from __future__ import annotations

import json
import inspect
import html
import re
from urllib.parse import quote
import warnings
from collections import deque
from dataclasses import dataclass
from math import sqrt
from pathlib import Path

import gradio as gr
import numpy as np
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics.pairwise import cosine_similarity


APP_DIR = Path(__file__).resolve().parent
REPO_ROOT = APP_DIR.parents[1]
DATA_DIR = REPO_ROOT / "_data"
LABELED_INTERRUPTION_PATH = DATA_DIR / "interruptions_labeled.parquet"

PARTIES = ["CDU/CSU", "SPD", "GRÜNE", "FDP", "AfD", "DIE LINKE", "BSW", "fraktionslos"]
PARTY_COLORS = {
    "CDU/CSU": "#232323", "SPD": "#e3000f", "GRÜNE": "#46962b",
    "FDP": "#ffed00", "AfD": "#009ee0", "DIE LINKE": "#be3075",
    "BSW": "#7d254f", "fraktionslos": "#7a7a7a",
}
COALITION_PARTY_ORDER = [
    "CDU/CSU", "SPD", "FDP", "GRÜNE", "DIE LINKE", "AfD", "BSW",
    "fraktionslos",
]
PLOT_TEMPLATE = "plotly_white"
HEATMAP = "Beziehungen zwischen Parteien"
RELATION_TREND = "Beziehungen im Zeitverlauf"
# The preferred grid size determines the figure height. Plotly keeps the cells
# square while autosizing the width to narrow embeds.
HEATMAP_GRID_PX = 470
HEATMAP_MARGIN = {"l": 110, "r": 120, "t": 140, "b": 30}
HEATMAP_WIDTH_PX = HEATMAP_MARGIN["l"] + HEATMAP_GRID_PX + HEATMAP_MARGIN["r"]

# Gradio 5.50 warns that these options are moving to launch(), although its
# launch() method does not accept them yet. Support both the 5.x and 6.x APIs.
LAUNCH_ACCEPTS_PAGE_ASSETS = "css" in inspect.signature(gr.Blocks.launch).parameters


@dataclass(frozen=True)
class DashboardData:
    speeches: pd.DataFrame
    interruptions: pd.DataFrame
    periods: dict[str, dict]
    min_date: pd.Timestamp
    max_date: pd.Timestamp


def seat_weights(
    frame: pd.DataFrame, periods: dict[str, dict], party_column: str,
) -> pd.Series:
    """Return 1 / party seats for each row on the date of that Bundestag sitting.

    Parties without seats get NaN and are left out of normalized aggregates.
    """
    ordered = sorted(periods, key=lambda period: periods[period]["start_date"])
    starts = pd.to_datetime([periods[period]["start_date"] for period in ordered])
    # Each day belongs to the most recent period that had started by then.
    positions = starts.searchsorted(frame["date"], side="right") - 1
    seats = pd.DataFrame(
        {period: pd.Series(periods[period]["num_seats"], dtype="float64") for period in ordered}
    ).replace(0, np.nan)
    weights = pd.Series(np.nan, index=frame.index)
    for position, period in enumerate(ordered):
        in_period = positions == position
        weights[in_period] = 1 / frame.loc[in_period, party_column].map(seats[period])
    return weights


def load_data() -> DashboardData:
    """Load generated files independently of the current working directory."""
    speeches = pd.read_parquet(DATA_DIR / "speeches.parquet")
    interruptions = pd.read_parquet(DATA_DIR / "interruptions.parquet")
    speeches["date"] = pd.to_datetime(speeches["date"], errors="coerce")
    interruptions["date"] = pd.to_datetime(interruptions["date"], errors="coerce")
    speeches = speeches.dropna(subset=["date"])
    interruptions = interruptions.dropna(subset=["date"])
    speeches["year"] = speeches["date"].dt.year
    interruptions["year"] = interruptions["date"].dt.year

    with (DATA_DIR / "bt_period_data.json").open("r", encoding="utf-8") as input_file:
        periods = json.load(input_file)
    interruptions["seat_weight"] = seat_weights(interruptions, periods, "comment_party")
    speeches["seat_weight"] = seat_weights(speeches, periods, "speaker_party")
    speeches["sentences_per_seat"] = speeches["speech_len_sents"] * speeches["seat_weight"]
    return DashboardData(
        speeches=speeches,
        interruptions=interruptions,
        periods=periods,
        min_date=min(speeches["date"].min(), interruptions["date"].min()),
        max_date=max(speeches["date"].max(), interruptions["date"].max()),
    )


DATA = load_data()
MIN_YEAR = int(DATA.min_date.year)
MAX_YEAR = int(DATA.max_date.year)
PERIOD_CHOICES = [
    (f"{DATA.periods[period]['start_date'][:4]}–{DATA.periods[period]['end_date'][:4]} "
     f"({period}. Bundestag)", period)
    for period in sorted(DATA.periods, key=int, reverse=True)
]
DEFAULT_PERIOD = PERIOD_CHOICES[0][1]


def train_negative_sentiment_model() -> tuple[TfidfVectorizer, LogisticRegression]:
    """Train a small CPU-only classifier from the project's manual labels."""
    labeled = pd.read_parquet(LABELED_INTERRUPTION_PATH)
    labeled = labeled.dropna(subset=["comment_text", "sentiment"])
    texts = labeled["comment_text"].astype(str)
    negative = labeled["sentiment"].astype(int).eq(1).astype(int)
    vectorizer = TfidfVectorizer(
        analyzer="char_wb", ngram_range=(3, 5), min_df=2,
        max_features=30_000, sublinear_tf=True,
    )
    features = vectorizer.fit_transform(texts)
    model = LogisticRegression(
        class_weight="balanced", max_iter=1_000, random_state=42,
    )
    model.fit(features, negative)
    return vectorizer, model


SENTIMENT_VECTORIZER, NEGATIVE_SENTIMENT_MODEL = train_negative_sentiment_model()


def empty_figure(message: str) -> go.Figure:
    figure = go.Figure()
    figure.add_annotation(text=message, showarrow=False, font={"size": 17})
    figure.update_layout(template=PLOT_TEMPLATE, height=560, margin={"t": 55})
    return figure


def finish_figure(figure: go.Figure, y_title: str | None = None) -> go.Figure:
    figure.update_layout(
        template=PLOT_TEMPLATE, height=560, hovermode="x unified",
        legend_title_text="Partei", margin={"l": 55, "r": 25, "t": 75, "b": 55},
        # Plotly reverses legends of stacked charts by default; keep PARTIES order.
        legend_traceorder="normal",
    )
    if y_title:
        figure.update_yaxes(title=y_title, rangemode="tozero")
    return figure


def fractional_year(value: str) -> float:
    date = pd.Timestamp(value)
    return date.year + (date.dayofyear - 1) / (366 if date.is_leap_year else 365)


def add_coalition_band(
    figure: go.Figure, start_year: int, end_year: int,
) -> go.Figure:
    """Add a hoverable, fixed-height coalition strip below a numeric year axis."""
    visible_start = start_year - 0.25
    visible_end = end_year + 0.25
    coalition_phases = []
    for period in DATA.periods.values():
        for coalition in period.get("coalitions", []):
            left = max(fractional_year(coalition["start_date"]), visible_start)
            right = min(fractional_year(coalition["end_date"]), visible_end)
            parties = sorted(
                coalition.get("parties", []),
                key=lambda party: COALITION_PARTY_ORDER.index(party),
            )
            if right <= left or not parties:
                continue
            coalition_phases.append((left, right, coalition, parties))
            party_height = 1 / len(parties)
            hover = (
                "<b>Koalition</b><br>"
                + " · ".join(parties)
                + f"<br>{pd.Timestamp(coalition['start_date']):%d.%m.%Y}–"
                + f"{pd.Timestamp(coalition['end_date']):%d.%m.%Y}"
            )
            for index, party in enumerate(parties):
                figure.add_trace(go.Bar(
                    x=[(left + right) / 2], y=[party_height],
                    width=[right - left], base=[1 - (index + 1) * party_height],
                    yaxis="y2", marker={
                        "color": PARTY_COLORS.get(party, "#7a7a7a"),
                        "line": {"width": 0},
                    },
                    opacity=0.9, showlegend=False,
                    customdata=[[hover]],
                    hovertemplate="%{customdata[0]}<extra></extra>",
                ))

    # Coalition changes get a vertical separator; parties within one coalition
    # deliberately have no horizontal white separators.
    boundaries = sorted({right for _left, right, _coalition, _parties in coalition_phases})
    for boundary in boundaries[:-1]:
        if visible_start < boundary < visible_end:
            figure.add_shape(
                type="line", xref="x", yref="paper", x0=boundary, x1=boundary,
                y0=0, y1=0.055, line={"color": "white", "width": 1.2},
            )
    figure.add_annotation(
        xref="paper", yref="paper", x=0, y=0.0275,
        text="KOALITION", showarrow=False, xanchor="right", yanchor="middle",
        xshift=-8, font={"size": 9, "color": "#6b7280"},
    )
    figure.update_layout(
        margin={"l": 75, "r": 25, "t": 75, "b": 55},
        yaxis={"domain": [0.16, 1]},
        yaxis2={
            "domain": [0, 0.055], "range": [0, 1], "fixedrange": True,
            "visible": False, "anchor": "x",
        },
        barmode="overlay",
        hovermode="closest",
    )
    figure.update_xaxes(
        range=[visible_start, visible_end], title_standoff=10, automargin=True,
    )
    return figure


def finish_party_year_figure(
    figure: go.Figure, y_title: str, start_year: int, end_year: int,
) -> go.Figure:
    return add_coalition_band(
        finish_figure(figure, y_title), start_year, end_year,
    )


SENTENCES_TOTAL = "Gesprochene Sätze insgesamt"
SENTENCES_BY_PARTY = "Gesprochene Sätze nach Partei"
INTERRUPTIONS_TOTAL = "Zwischenrufe insgesamt"
INTERRUPTIONS_BY_PARTY = "Zwischenrufe nach Partei"
INTERRUPTIONS_STACKED = "Zwischenrufe nach Partei, gestapelt"
INTERRUPTIONS_SHARE = "Parteianteile an den Zwischenrufen"
YEAR_PLOT_CHOICES = [
    SENTENCES_TOTAL, SENTENCES_BY_PARTY,
    INTERRUPTIONS_TOTAL, INTERRUPTIONS_BY_PARTY,
    INTERRUPTIONS_STACKED, INTERRUPTIONS_SHARE,
]
SEAT_NORMALIZABLE_YEAR_PLOTS = {
    SENTENCES_BY_PARTY,
    INTERRUPTIONS_BY_PARTY,
    INTERRUPTIONS_STACKED,
    INTERRUPTIONS_SHARE,
}

CUSTOM_YEAR_RANGE = "Benutzerdefiniert"
ALL_YEAR_RANGE = "Gesamter Zeitraum"
LAST_TEN_YEARS = "Letzte 10 Jahre"
YEAR_RANGE_PRESETS = {
    ALL_YEAR_RANGE: (MIN_YEAR, MAX_YEAR),
    LAST_TEN_YEARS: (max(MIN_YEAR, MAX_YEAR - 9), MAX_YEAR),
}
for period in sorted(DATA.periods, key=int, reverse=True):
    configured = DATA.periods[period]
    start = max(MIN_YEAR, int(configured["start_date"][:4]))
    end = min(MAX_YEAR, int(configured["end_date"][:4]))
    if start <= end:
        YEAR_RANGE_PRESETS[f"{period}. Bundestag ({start}–{end})"] = (start, end)


def apply_year_preset(preset: str, start_year: int, end_year: int) -> tuple[int, int]:
    if preset == CUSTOM_YEAR_RANGE:
        return int(start_year), int(end_year)
    return YEAR_RANGE_PRESETS.get(preset, (MIN_YEAR, MAX_YEAR))


def mark_custom_year_range(_start: int, _end: int):
    return gr.update(value=CUSTOM_YEAR_RANGE)


def update_year_normalization(plot_type: str, enabled: bool = False):
    if plot_type == INTERRUPTIONS_TOTAL:
        return gr.update(
            visible=True, value=enabled,
            label="Nach gesprochenen Sätzen normalisieren",
            info="Zwischenrufe je 1.000 insgesamt gesprochene Sätze im jeweiligen Jahr.",
        )
    supported = plot_type in SEAT_NORMALIZABLE_YEAR_PLOTS
    return gr.update(
        visible=supported, value=enabled if supported else False,
        label="Nach Sitzen der jeweiligen Partei normalisieren",
        info="Gleicht unterschiedlich große Fraktionen aus.",
    )


def interruptions_per_party_year(
    start_year: int, end_year: int, normalize_seats: bool,
) -> pd.DataFrame:
    """Aggregate interruptions per year/party, with explicit zeros for area charts."""
    selected = DATA.interruptions.loc[
        DATA.interruptions["year"].between(start_year, end_year)
    ]
    if normalize_seats:
        counts = selected.groupby(["year", "comment_party"])["seat_weight"].sum(min_count=1)
    else:
        counts = selected.groupby(["year", "comment_party"]).size()
    parties = [party for party in PARTIES if party in counts.index.get_level_values("comment_party")]
    years = sorted(counts.index.get_level_values("year").unique())
    full_index = pd.MultiIndex.from_product([years, parties], names=["year", "comment_party"])
    return counts.reindex(full_index, fill_value=0).rename("interruptions").reset_index()


def render_year_plot(
    plot_type: str, start_year: int, end_year: int, normalize: bool,
) -> go.Figure:
    normalize_seats = normalize and plot_type in SEAT_NORMALIZABLE_YEAR_PLOTS
    start_year, end_year = int(start_year), int(end_year)
    if start_year > end_year:
        return empty_figure("Das Startjahr muss vor dem Endjahr liegen.")
    if plot_type == SENTENCES_TOTAL:
        frame = (DATA.speeches.loc[DATA.speeches["year"].between(start_year, end_year)]
                 .groupby("year", as_index=False)["speech_len_sents"].sum())
        figure = px.line(frame, x="year", y="speech_len_sents", markers=True,
                         title="Gesprochene Sätze pro Jahr",
                         labels={"year": "Jahr", "speech_len_sents": "Sätze"})
        return finish_figure(figure, "Sätze")
    if plot_type == SENTENCES_BY_PARTY:
        value_column = "sentences_per_seat" if normalize_seats else "speech_len_sents"
        frame = (
            DATA.speeches.loc[DATA.speeches["year"].between(start_year, end_year)]
            .groupby(["year", "speaker_party"], as_index=False)[value_column]
            .sum(min_count=1)
        )
        unit = "Sätze je Sitz" if normalize_seats else "Sätze"
        title = ("Gesprochene Sätze je Sitz nach Partei und Jahr"
                 if normalize_seats else "Gesprochene Sätze nach Partei und Jahr")
        figure = px.line(
            frame, x="year", y=value_column, color="speaker_party", markers=True,
            category_orders={"speaker_party": PARTIES}, color_discrete_map=PARTY_COLORS,
            title=title,
            labels={"year": "Jahr", value_column: unit, "speaker_party": "Partei"},
        )
        figure.update_traces(
            hovertemplate=("%{y:,.1f} Sätze je Sitz" if normalize_seats
                           else "%{y:,.0f} Sätze") + "<extra>%{fullData.name}</extra>"
        )
        return finish_party_year_figure(figure, unit, start_year, end_year)
    if plot_type == INTERRUPTIONS_TOTAL:
        if normalize:
            sentences = (DATA.speeches.loc[DATA.speeches["year"].between(start_year, end_year)]
                         .groupby("year")["speech_len_sents"].sum())
            counts = DATA.interruptions.groupby("year").size()
            counts = counts.reindex(sentences.index, fill_value=0)
            unit = "Zwischenrufe je 1.000 gesprochene Sätze"
            rates = counts.div(sentences.where(sentences.gt(0))).mul(1000)
            figure = px.line(
                rates.rename("rate").reset_index(), x="year", y="rate", markers=True,
                title=f"{unit} pro Jahr", labels={"year": "Jahr", "rate": unit},
            )
            return finish_figure(figure, unit)
        frame = (DATA.interruptions.loc[DATA.interruptions["year"].between(start_year, end_year)]
                 .groupby("year").size().rename("interruptions").reset_index())
        figure = px.line(frame, x="year", y="interruptions", markers=True,
                         title="Zwischenrufe pro Jahr",
                         labels={"year": "Jahr", "interruptions": "Zwischenrufe"})
        return finish_figure(figure, "Zwischenrufe")

    frame = interruptions_per_party_year(start_year, end_year, normalize_seats)
    if frame.empty:
        return empty_figure("Für diesen Zeitraum liegen keine Zwischenrufe vor.")
    unit = "Zwischenrufe je Sitz" if normalize_seats else "Zwischenrufe"
    labels = {"year": "Jahr", "interruptions": unit, "comment_party": "Partei"}
    plot_style = {"x": "year", "y": "interruptions", "color": "comment_party", "labels": labels,
                  "category_orders": {"comment_party": PARTIES},
                  "color_discrete_map": PARTY_COLORS}
    if plot_type == INTERRUPTIONS_STACKED:
        title = "Zwischenrufe nach Partei und Jahr (gestapelt)"
        if normalize_seats:
            title = "Zwischenrufe je Sitz nach Partei und Jahr (gestapelt)"
        figure = px.area(frame, title=title, **plot_style)
        figure.update_traces(
            hovertemplate=("%{y:.3f} Zwischenrufe je Sitz" if normalize_seats
                           else "%{y:,.0f} Zwischenrufe") + "<extra>%{fullData.name}</extra>"
        )
        return finish_party_year_figure(figure, unit, start_year, end_year)
    if plot_type == INTERRUPTIONS_SHARE:
        title = "Anteil der Parteien an allen Zwischenrufen pro Jahr"
        if normalize_seats:
            title = "Anteil der Parteien an den sitznormalisierten Zwischenrufraten"
        figure = px.area(frame, groupnorm="percent",
                         title=title, **plot_style)
        figure.update_traces(hovertemplate="%{y:.1f} %<extra>%{fullData.name}</extra>")
        share_unit = ("Anteil der sitznormalisierten Zwischenrufraten (%)"
                      if normalize_seats else "Anteil der Zwischenrufe (%)")
        figure = finish_party_year_figure(
            figure, share_unit, start_year, end_year)
        # Only the main percentage axis uses 0–100. Applying this through
        # update_yaxes() would also squash the coalition strip's 0–1 axis.
        figure.update_layout(
            yaxis={"range": [0, 100], "ticksuffix": " %"},
            hovermode="x unified",
        )
        figure.update_xaxes(
            showspikes=True, spikemode="across", spikesnap="cursor",
            spikedash="dot", spikecolor="#5f6570", spikethickness=1,
        )
        return figure

    title = ("Zwischenrufe je Sitz nach Partei und Jahr"
             if normalize_seats else "Zwischenrufe nach Partei und Jahr")
    figure = px.line(frame, markers=True, title=title, **plot_style)
    figure.update_traces(
        hovertemplate=("%{y:.3f} Zwischenrufe je Sitz" if normalize_seats
                       else "%{y:,.0f} Zwischenrufe") + "<extra>%{fullData.name}</extra>"
    )
    return finish_party_year_figure(figure, unit, start_year, end_year)


def normalized_callout(value: str) -> str:
    """Normalize a callout for exact-duplicate detection without changing its display."""
    return re.sub(r"\W+", " ", value.casefold(), flags=re.UNICODE).strip()


def rank_mixed_unique_callouts(frame: pd.DataFrame, limit: int) -> pd.DataFrame:
    """Select a diverse mix of roughly 80% negative and 20% positive callouts."""
    candidates = frame.copy()
    candidates["comment_text"] = candidates["comment_text"].fillna("").astype(str).str.strip()
    candidates = candidates.loc[candidates["comment_text"].str.len().ge(4)].copy()
    if "quote_complete" in candidates.columns:
        # Skip quotes whose end is missing in the source protocol text.
        candidates = candidates.loc[candidates["quote_complete"].fillna(True).astype(bool)].copy()
    candidates = candidates.loc[
        candidates["comment_name"].fillna("").astype(str).str.strip().ne("<unknown>")
    ].copy()
    candidates["normalized_text"] = candidates["comment_text"].map(normalized_callout)
    candidates = candidates.drop_duplicates("normalized_text", keep="last")
    if candidates.empty:
        return candidates

    sentiment_features = SENTIMENT_VECTORIZER.transform(candidates["comment_text"])
    candidates["negative_probability"] = NEGATIVE_SENTIMENT_MODEL.predict_proba(
        sentiment_features
    )[:, 1]

    # Character n-grams handle German compounds, spelling variants, and the
    # occasional OCR artifact better than word-level token matching.
    uniqueness_vectorizer = TfidfVectorizer(
        analyzer="char_wb", ngram_range=(3, 5), min_df=1,
        max_features=30_000, sublinear_tf=True,
    )
    uniqueness_features = uniqueness_vectorizer.fit_transform(candidates["comment_text"])
    similarities = cosine_similarity(uniqueness_features, dense_output=False)
    similarities.setdiag(0)
    candidates["uniqueness"] = 1 - similarities.max(axis=1).toarray().ravel()

    diversity = 0.35 + 0.65 * candidates["uniqueness"]
    candidates["negative_score"] = candidates["negative_probability"] * diversity
    candidates["positive_score"] = (1 - candidates["negative_probability"]) * diversity

    positive_count = min(max(1, round(limit * 0.2)), limit)
    negative_count = limit - positive_count
    negative = candidates.loc[candidates["negative_probability"].ge(0.5)].nlargest(
        negative_count, "negative_score")
    positive = candidates.loc[candidates["negative_probability"].lt(0.5)].nlargest(
        positive_count, "positive_score")

    # Put a positive example roughly after every four negative ones rather than
    # collecting both groups in visibly separate blocks.
    selected_rows = []
    negative_rows = list(negative.iterrows())
    positive_rows = list(positive.iterrows())
    while negative_rows or positive_rows:
        selected_rows.extend(negative_rows[:4])
        negative_rows = negative_rows[4:]
        if positive_rows:
            selected_rows.append(positive_rows.pop(0))
    selected = candidates.loc[[index for index, _row in selected_rows]]
    if len(selected) < limit:
        remaining = candidates.drop(index=selected.index)
        fallback_score = remaining[["negative_score", "positive_score"]].max(axis=1)
        selected = pd.concat([selected, remaining.loc[fallback_score.nlargest(limit - len(selected)).index]])
    return selected.head(limit)


def latest_window() -> tuple[pd.Timestamp, pd.Timestamp, pd.DataFrame]:
    """Return the latest protocol day and the 30 preceding calendar days."""
    end = DATA.max_date.normalize()
    start = end - pd.Timedelta(days=30)
    frame = DATA.interruptions.loc[DATA.interruptions["date"].between(start, end)].copy()
    return start, end, frame


def latest_party_pie(frame: pd.DataFrame) -> go.Figure:
    counts = (
        frame.groupby("comment_party").size().rename("interruptions").reset_index()
    )
    counts["party_order"] = counts["comment_party"].map(
        {party: index for index, party in enumerate(PARTIES)}
    )
    counts = counts.sort_values("party_order")
    figure = px.pie(
        counts,
        names="comment_party",
        values="interruptions",
        color="comment_party",
        color_discrete_map=PARTY_COLORS,
        category_orders={"comment_party": PARTIES},
        title="Anteil der Zwischenrufe nach Partei",
        hole=0.35,
    )
    figure.update_traces(
        textposition="inside",
        textinfo="percent+label",
        hovertemplate="%{label}<br>%{value:,} Zwischenrufe<br>%{percent}<extra></extra>",
    )
    figure.update_layout(
        template=PLOT_TEMPLATE,
        height=400,
        autosize=True,
        legend_title_text="Partei der Zwischenrufenden",
        margin={"l": 25, "r": 25, "t": 75, "b": 25},
    )
    return figure


LATEST_PARTY_SHARE = "Parteianteile"
LATEST_DAILY_STACK = "Tagesverlauf"
LATEST_VIEW_CHOICES = [LATEST_DAILY_STACK, LATEST_PARTY_SHARE]
INITIAL_CALLOUT_COUNT = 8
CALLOUT_PAGE_SIZE = 5


def latest_daily_stacked_bars(
    frame: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp,
) -> go.Figure:
    counts = (
        frame.groupby(["date", "comment_party"])
        .size()
        .rename("interruptions")
        .reset_index()
    )
    figure = px.bar(
        counts,
        x="date",
        y="interruptions",
        color="comment_party",
        category_orders={"comment_party": PARTIES},
        color_discrete_map=PARTY_COLORS,
        labels={
            "date": "Datum",
            "interruptions": "Zwischenrufe",
            "comment_party": "Partei",
        },
        title="Zwischenrufe pro Protokolltag und Partei",
    )
    figure.update_traces(
        hovertemplate=(
            "%{x|%d.%m.%Y}<br>%{y:,.0f} Zwischenrufe"
            "<extra>%{fullData.name}</extra>"
        )
    )
    figure.update_layout(
        template=PLOT_TEMPLATE,
        height=400,
        barmode="stack",
        hovermode="x unified",
        legend_title_text="Partei der Zwischenrufenden",
        margin={"l": 55, "r": 25, "t": 75, "b": 55},
    )
    # A continuous date axis preserves gaps between sittings. Limit labels to
    # roughly weekly ticks; the exact date remains available in the hover.
    figure.update_xaxes(
        range=[start - pd.Timedelta(days=1), end + pd.Timedelta(days=1)],
        tickformat="%d.%m.",
        dtick=7 * 24 * 60 * 60 * 1_000,
        tickangle=0,
    )
    figure.update_yaxes(title="Zwischenrufe", rangemode="tozero")

    # Mark a parliamentary summer recess when two consecutive protocol days
    # leave a substantial gap that overlaps July or August.
    protocol_dates = DATA.speeches["date"].drop_duplicates().sort_values().tolist()
    for previous, following in zip(protocol_dates, protocol_dates[1:]):
        gap_days = (following - previous).days - 1
        gap_start = previous + pd.Timedelta(days=1)
        gap_end = following - pd.Timedelta(days=1)
        overlaps_window = gap_start <= end and gap_end >= start
        summer_overlap = any(
            month in {7, 8}
            for month in pd.date_range(gap_start, gap_end).month
        )
        if gap_days >= 14 and overlaps_window and summer_overlap:
            figure.add_vrect(
                x0=max(gap_start, start),
                x1=min(gap_end, end),
                fillcolor="#8b95a5",
                opacity=0.12,
                line_width=0,
                annotation_text="Sommerpause",
                annotation_position="top",
            )
    return figure


def latest_figure(
    frame: pd.DataFrame, view: str, start: pd.Timestamp, end: pd.Timestamp,
) -> go.Figure:
    if view == LATEST_DAILY_STACK:
        return latest_daily_stacked_bars(frame, start, end)
    return latest_party_pie(frame)


def callouts_markdown(callouts: pd.DataFrame) -> str:
    if callouts.empty:
        return "*Keine geeigneten Zwischenrufe gefunden.*"
    entries = []
    for _, row in callouts.iterrows():
        text = html.escape(row["comment_text"])
        caller = html.escape(str(row["comment_name"]))
        party = html.escape(str(row["comment_party"]))
        interrupted = html.escape(str(row["interrupted_speaker"]))
        # Interruptions during a chair turn have no interrupted party.
        interrupted_party = (f" ({html.escape(str(row['interrupted_speaker_party']))})"
                             if pd.notna(row["interrupted_speaker_party"]) else "")
        date = row["date"].date().strftime("%d.%m.%Y")
        if "protocol_id" in row and pd.notna(row["protocol_id"]):
            period, sitting = str(row["protocol_id"]).split("/", maxsplit=1)
            source_label = f"BT-PlPr. {int(period)}/{int(sitting)}"
            source_url = (
                f"https://dserver.bundestag.de/btp/{int(period)}/"
                f"{int(period):02d}{int(sitting):03d}.pdf"
            )
        else:
            source_label = "Quelle: Deutscher Bundestag"
            source_url = "https://www.bundestag.de/services/opendata"
        entries.append(
            f"> **„{text}“**\n>\n"
            f"> {date} · **{caller} ({party})** während der Rede von "
            f"**{interrupted}**{interrupted_party} · "
            f"[{source_label}]({source_url})"
        )
    return "\n\n".join(entries)


def render_latest_board(view: str, callout_count: int) -> tuple[str, go.Figure, str]:
    start, end, frame = latest_window()
    if frame.empty:
        return "Keine Daten im jüngsten Zeitraum.", empty_figure("Keine Daten."), ""
    callouts = rank_mixed_unique_callouts(frame, int(callout_count))
    summary = (
        f"### Die letzten 30 Tage im Bundestag\n"
        f"Neuester verfügbarer Protokolltag: **{end:%d.%m.%Y}** · "
        f"Zeitraum: **{start:%d.%m.%Y}–{end:%d.%m.%Y}** · "
        f"**{len(frame):,}** Zwischenrufe"
    ).replace(",", ".")
    return summary, latest_figure(frame, view, start, end), callouts_markdown(callouts)


def load_more_latest_callouts(callout_count: int) -> tuple[int, str]:
    new_count = int(callout_count) + CALLOUT_PAGE_SIZE
    _, _, frame = latest_window()
    callouts = rank_mixed_unique_callouts(frame, new_count)
    return new_count, callouts_markdown(callouts)


def correction_issue_link(category: str, reference: str, description: str) -> str:
    if not description or not description.strip():
        raise gr.Error("Bitte die vorgeschlagene Korrektur kurz beschreiben.")
    title = f"Datenkorrektur: {category}"
    body = (
        "## Art der Korrektur\n"
        f"{category}\n\n"
        "## Fundstelle\n"
        f"{reference.strip() or 'Nicht angegeben'}\n\n"
        "## Beschreibung\n"
        f"{description.strip()}\n\n"
        "---\n"
        "Diese Meldung wurde über das Korrekturformular des Dashboards erstellt."
    )
    url = (
        "https://github.com/stellamoR/bundestag_zwischenrufe/issues/new"
        f"?title={quote(title)}&body={quote(body)}&labels=data-correction"
    )
    return (
        "Die Angaben wurden noch nicht versendet. Bitte den vorausgefüllten Eintrag prüfen und "
        f"anschließend **[Korrektur auf GitHub absenden]({url})**."
    )


def parse_date_range(start_value: str, end_value: str) -> tuple[pd.Timestamp, pd.Timestamp]:
    try:
        start = pd.Timestamp(start_value).normalize()
        end = pd.Timestamp(end_value).normalize()
    except (TypeError, ValueError) as error:
        raise gr.Error("Bitte Daten im Format JJJJ-MM-TT eingeben.") from error
    if start > end:
        raise gr.Error("Das Startdatum muss vor dem Enddatum liegen.")
    return start, end


GERMAN_STOP_WORDS = {
    "aber", "alle", "als", "also", "am", "an", "auch", "auf", "aus", "bei",
    "bin", "bis", "da", "das", "dass", "dem", "den", "der", "des", "die",
    "doch", "du", "ein", "eine", "einem", "einen", "einer", "es", "für",
    "hat", "haben", "hier", "ich", "im", "in", "ist", "ja", "man", "mit",
    "nein", "nicht", "noch", "nun", "nur", "oder", "sich", "sie", "sind",
    "so", "und", "uns", "von", "war", "was", "wenn", "wie", "wir", "zu",
    "zum", "zur",
}


def representative_interruptions(frame: pd.DataFrame, person: str, limit: int = 6) -> str:
    candidates = frame.loc[
        frame["comment_name"].eq(person) & frame["comment_text"].fillna("").str.strip().ne("")
    ].copy()
    candidates = candidates.loc[~candidates["comment_text"].map(normalized_callout).duplicated()]
    if candidates.empty:
        return "*Keine transkribierten Beispielzurufe vorhanden.*"
    vectorizer = TfidfVectorizer(
        lowercase=True, stop_words=sorted(GERMAN_STOP_WORDS),
        ngram_range=(1, 2), sublinear_tf=True,
    )
    try:
        features = vectorizer.fit_transform(candidates["comment_text"].astype(str))
    except ValueError:
        selected = candidates.head(limit)
    else:
        # Favor concrete remarks and penalize repetition across the selection.
        word_counts = np.asarray((features > 0).sum(axis=1)).ravel()
        scores = np.minimum(word_counts / 12, 1.0)
        similarity = np.zeros(len(candidates))
        chosen = []
        for _ in range(min(limit, len(candidates))):
            index = int(np.argmax(scores - similarity))
            chosen.append(index)
            scores[index] = -np.inf
            similarity = np.maximum(similarity, (features @ features[index].T).toarray().ravel())
        selected = candidates.iloc[chosen]
    entries = []
    for _, row in selected.iterrows():
        text = html.escape(str(row["comment_text"]))
        party = html.escape(str(row["comment_party"]))
        speaker = html.escape(str(row["interrupted_speaker"]))
        # Interruptions during a chair turn have no interrupted party.
        speaker_party = (f" ({html.escape(str(row['interrupted_speaker_party']))})"
                         if pd.notna(row["interrupted_speaker_party"]) else "")
        if "protocol_id" in row and pd.notna(row["protocol_id"]):
            period, sitting = str(row["protocol_id"]).split("/", maxsplit=1)
            protocol_label = f"BT-PlPr. {int(period)}/{int(sitting)}"
            protocol_url = (
                f"https://dserver.bundestag.de/btp/{int(period)}/"
                f"{int(period):02d}{int(sitting):03d}.pdf"
            )
        else:
            protocol_label = "Quelle: Deutscher Bundestag"
            protocol_url = "https://www.bundestag.de/services/opendata"
        entries.append(
            f"> **„{text}“**\n>\n"
            f"> {row['date']:%d.%m.%Y} · **{html.escape(person)} ({party})** "
            f"während der Rede von **{speaker}{speaker_party}** · "
            f"[{protocol_label}]({protocol_url})"
        )
    return "\n\n".join(entries)


def date_range_presets() -> dict[str, tuple[str, str]]:
    """Return the year presets of the first tab as exact dates."""
    first, last = DATA.min_date.date(), DATA.max_date.date()
    presets = {
        ALL_YEAR_RANGE: (str(first), str(last)),
        LAST_TEN_YEARS: (f"{YEAR_RANGE_PRESETS[LAST_TEN_YEARS][0]}-01-01", str(last)),
    }
    for label in YEAR_RANGE_PRESETS:
        period = label.split(".")[0]
        if period in DATA.periods:
            configured = DATA.periods[period]
            # The current Bundestag is configured with its expected end.
            presets[label] = (configured["start_date"], min(configured["end_date"], str(last)))
    return presets


DATE_RANGE_PRESETS = date_range_presets()


def period_preset(period: str) -> str:
    """Return the preset for a Bundestag number, "all" or "last10"."""
    named = {"all": ALL_YEAR_RANGE, "last10": LAST_TEN_YEARS}
    return named.get(period) or next(
        (label for label in DATE_RANGE_PRESETS if label.startswith(f"{period}. ")),
        period_preset(DEFAULT_PERIOD) if period != DEFAULT_PERIOD else ALL_YEAR_RANGE,
    )


DEFAULT_DATE_PRESET = period_preset(DEFAULT_PERIOD)


def apply_date_preset(preset: str, start: str, end: str) -> tuple[str, str]:
    return DATE_RANGE_PRESETS.get(preset, (start, end))


def matching_date_preset(start: str, end: str) -> str:
    return next(
        (label for label, dates in DATE_RANGE_PRESETS.items() if dates == (start, end)),
        CUSTOM_YEAR_RANGE,
    )


PEOPLE_LOLLIPOP = "Lollipop"
PEOPLE_SWARM = "Beeswarm nach Partei"


def load_interruptor_embed(
    start: str, end: str, person: str | None, chart: str, show_boxplots: bool, log_scale: bool,
    request: gr.Request,
):
    query = request.query_params
    if query.get("embed") == "1" and query.get("view") == "people":
        if any(key in query for key in ("start", "end", "start_date", "end_date")):
            start = query.get("start") or query.get("start_date") or str(DATA.min_date.date())
            end = query.get("end") or query.get("end_date") or str(DATA.max_date.date())
        else:
            start, end = DATE_RANGE_PRESETS[period_preset(query.get("period", DEFAULT_PERIOD))]
        person = query.get("person") or person
    return (
        matching_date_preset(start, end), start, end,
        *render_interruptors(start, end, person, chart, show_boxplots, log_scale),
    )


def render_interruptors(
    start_value: str, end_value: str, selected_person: str | None,
    chart: str = PEOPLE_LOLLIPOP, show_boxplots: bool = False, log_scale: bool = False,
) -> tuple[str, go.Figure, dict, str]:
    start, end = parse_date_range(start_value, end_value)
    frame = DATA.interruptions.loc[DATA.interruptions["date"].between(start, end)].copy()
    named = frame.loc[
        frame["comment_name"].notna()
        & frame["comment_name"].ne("<unknown>")
        & frame["comment_name"].astype(str).str.strip().ne("")
    ]
    if named.empty:
        empty = empty_figure("Keine namentlich zugeordneten Zwischenrufe im Zeitraum.")
        return "Keine Daten im gewählten Zeitraum.", empty, gr.update(choices=[], value=None), ""

    ranking = (
        named.groupby(["comment_name", "comment_party"]).size()
        .rename("interruptions").reset_index()
        .sort_values("interruptions", ascending=False)
    )
    totals = ranking.groupby("comment_name")["interruptions"].sum().sort_values(ascending=False)
    people = totals.index.tolist()
    person = selected_person if selected_person in people else people[0]
    primary_parties = (
        ranking.sort_values("interruptions", ascending=False)
        .drop_duplicates("comment_name").set_index("comment_name")["comment_party"]
    )
    if chart == PEOPLE_SWARM:
        figure = interruptor_swarm(totals, primary_parties, show_boxplots, log_scale)
    else:
        figure = interruptor_lollipop(totals, primary_parties)
    summary = (
        f"**{start:%d.%m.%Y}–{end:%d.%m.%Y}** · "
        f"**{len(named):,}** namentlich zugeordnete Zwischenrufe · "
        f"**{len(people):,}** Personen"
    ).replace(",", ".")
    return (
        summary, figure, gr.update(choices=people, value=person),
        representative_interruptions(named, person),
    )


def interruptor_lollipop(totals: pd.Series, primary_parties: pd.Series) -> go.Figure:
    top = totals.head(20).sort_values()
    parties = primary_parties.reindex(top.index)
    colors = [PARTY_COLORS.get(party, "#7a7a7a") for party in parties]
    stems = {}
    for (name, count), color in zip(top.items(), colors):
        stem_x, stem_y = stems.setdefault(color, ([], []))
        stem_x.extend([0, count, None])
        stem_y.extend([name, name, None])
    # Plotly only shows tooltips at data points, so put invisible ones along the stems.
    step = top.max() / 100
    hover_points = [
        (x, name, party, count, color)
        for (name, count), party, color in zip(top.items(), parties, colors)
        for x in np.arange(0, count, step)
    ]
    hover_x, hover_names, hover_parties, hover_counts, hover_colors = zip(*hover_points)

    figure = go.Figure([
        *[
            go.Scatter(
                x=stem_x, y=stem_y, mode="lines", line={"color": color, "width": 2},
                hoverinfo="skip",
            )
            for color, (stem_x, stem_y) in stems.items()
        ],
        go.Scatter(
            x=hover_x, y=hover_names, mode="markers",
            marker={"color": hover_colors, "size": 12, "opacity": 0},
            customdata=list(zip(hover_parties, hover_counts)),
            hovertemplate="%{y}<br>%{customdata[0]}<br>%{customdata[1]:,} Zwischenrufe<extra></extra>",
        ),
        go.Scatter(
            x=top.values, y=top.index, mode="markers",
            marker={
                "color": colors,
                "size": 12,
                "line": {"color": "white", "width": 1},
            },
            customdata=parties,
            hovertemplate="%{y}<br>%{customdata}<br>%{x:,} Zwischenrufe<extra></extra>",
        ),
    ])
    figure.update_layout(
        template=PLOT_TEMPLATE, height=620,
        title="<b>Abgeordnete mit den meisten Zwischenrufen</b>",
        xaxis={"title": "Zwischenrufe", "range": [0, top.max() * 1.07]},
        yaxis={
            "categoryorder": "array", "categoryarray": top.index.tolist(),
            "ticklabelstandoff": 8, "automargin": True,
        },
        showlegend=False, margin={"l": 175, "r": 25, "t": 75, "b": 55},
    )
    return figure


def swarm_offsets(positions: np.ndarray, spacing: float) -> list[float]:
    """Pack dots on either side of the group center at fixed horizontal positions."""
    previous = deque()
    offsets = []
    for x in positions:
        while previous and x - previous[0][0] >= spacing:
            previous.popleft()
        blocked = []
        for prior_x, prior_y in previous:
            distance = sqrt(spacing**2 - (x - prior_x)**2)
            blocked.append((prior_y - distance, prior_y + distance))
        # Join overlapping intervals before finding the nearest free position to zero.
        joined = []
        for low, high in sorted(blocked):
            if joined and low < joined[-1][1]:
                joined[-1] = (joined[-1][0], max(high, joined[-1][1]))
            else:
                joined.append((low, high))
        offset = 0.0
        for low, high in joined:
            if low < 0 < high:
                offset = low if -low <= high else high
                break
        offsets.append(offset)
        previous.append((x, offset))
    return offsets


def local_density(positions: np.ndarray, bandwidth: float) -> np.ndarray:
    """Return roughly how many dots lie around each position, including itself."""
    distances = (positions[:, None] - positions[None, :]) / bandwidth
    return np.exp(-distances**2 / 2).sum(axis=1)


def interruptor_swarm(
    totals: pd.Series, primary_parties: pd.Series, show_boxplots: bool, log_scale: bool = False,
) -> go.Figure:
    people = totals.rename("count").to_frame()
    people["party"] = primary_parties.reindex(people.index)
    people = people.sort_index().sort_values("count", kind="stable")
    parties = [party for party in PARTIES if people["party"].eq(party).any()]
    parties += sorted(set(people["party"]) - set(parties))
    if log_scale:
        axis_min, axis_max = -0.08, max(0.25, np.log10(totals.max())) + 0.08
        xaxis = {"type": "log", "title": "Zwischenrufe (logarithmisch)"}
    else:
        axis_max = totals.max() * 1.03
        axis_min = -0.03 * totals.max()
        xaxis = {"type": "linear", "title": "Zwischenrufe", "zeroline": False}
    swarms = {}
    for party in parties:
        members = people.loc[people["party"].eq(party), "count"]
        values = np.log10(members.to_numpy()) if log_scale else members.to_numpy()
        swarms[party] = members, (values - axis_min) / (axis_max - axis_min)
    if log_scale:
        # Pack for a narrow chart. On wider screens the same dots have more horizontal room.
        offsets_by_party = {
            party: np.array(swarm_offsets(positions * 215, spacing=6))
            for party, (_, positions) in swarms.items()
        }
    else:
        # Most people sit close to zero here, where packed dots would stack up to columns
        # thousands of pixels tall. Scatter them instead, wider where there are more people.
        rng = np.random.default_rng(0)
        densities = {
            party: local_density(positions, bandwidth=0.015)
            for party, (_, positions) in swarms.items()
        }
        densest = max(density.max() for density in densities.values())
        offsets_by_party = {
            party: rng.uniform(-1, 1, len(density)) * (4 + 46 * np.sqrt(density / densest))
            for party, density in densities.items()
        }

    figure = go.Figure()
    centers = []
    row_end = 0.0
    for party, (members, _) in swarms.items():
        offsets = offsets_by_party[party]
        center = row_end + max(20, 12 - offsets.min())
        row_end = center + max(20, 12 + offsets.max())
        centers.append(center)
        color = PARTY_COLORS.get(party, "#7a7a7a")
        figure.add_trace(go.Scatter(
            x=members.to_numpy(), y=center + offsets, mode="markers",
            marker={"color": color, "size": 5, "opacity": 1 if log_scale else 0.55},
            name=party, customdata=members.index.to_list(),
            hovertemplate="%{customdata}<br>%{x:d} Zwischenrufe<extra>%{fullData.name}</extra>",
        ))
        if show_boxplots:
            rgb = [int(color[i:i + 2], 16) for i in (1, 3, 5)]
            figure.add_trace(go.Box(
                x=members.to_numpy(), y=np.full(len(members), center), orientation="h",
                width=18, boxpoints=False, line={"color": color, "width": 1.5},
                fillcolor=f"rgba({rgb[0]},{rgb[1]},{rgb[2]},0.22)", hoverinfo="skip",
            ))

    figure.update_layout(
        template=PLOT_TEMPLATE, title="Zwischenrufe pro Person und Partei",
        height=max(430, int(np.ceil(row_end)) + 105), showlegend=False, hovermode="closest",
        xaxis={**xaxis, "range": [axis_min, axis_max]},
        yaxis={
            "range": [row_end, 0], "tickvals": centers, "ticktext": parties,
            "automargin": True, "ticklabelstandoff": 8, "showgrid": False, "zeroline": False,
        },
        margin={"l": 88, "r": 18, "t": 55, "b": 50},
    )
    return figure


def selected_range(use_period: bool, period: str, start_value: str,
                   end_value: str) -> tuple[pd.Timestamp, pd.Timestamp]:
    if use_period:
        configured = DATA.periods[str(period)]
        return parse_date_range(configured["start_date"], configured["end_date"])
    return parse_date_range(start_value, end_value)


def seat_counts(period: str) -> pd.Series:
    return pd.Series(DATA.periods[str(period)]["num_seats"], dtype="float64").reindex(PARTIES)


def default_parties(period: str) -> list[str]:
    """Select represented parliamentary groups, but not independents."""
    seats = seat_counts(period)
    return [party for party in PARTIES if party != "fraktionslos" and seats.get(party, 0) > 0]


def party_bar(frame: pd.DataFrame, normalize_seats: bool,
              selected_parties: list[str]) -> go.Figure:
    counts = frame.groupby("comment_party").size().reindex(selected_parties, fill_value=0).astype(float)
    title, y_title = "Zwischenrufe nach Partei", "Zwischenrufe"
    if normalize_seats:
        counts = (frame.groupby("comment_party")["seat_weight"].sum(min_count=1)
                  .reindex(selected_parties))
        title, y_title = "Zwischenrufe pro Sitz", "Zwischenrufe pro Sitz"
    visible = counts.dropna()
    figure = go.Figure(go.Bar(
        x=visible.index, y=visible.values,
        marker_color=[PARTY_COLORS[party] for party in visible.index],
        hovertemplate="%{x}<br>%{y:,.2f}<extra></extra>",
    ))
    figure.update_layout(title=title, xaxis_title="Partei", showlegend=False)
    return finish_figure(figure, y_title)


def coalition_cards(
    start: pd.Timestamp, end: pd.Timestamp, exclude_carryover: bool,
) -> str:
    """Render equal-size coalition cards for phases intersecting a date range."""
    phases = []
    for period in DATA.periods.values():
        for coalition in period.get("coalitions", []):
            phase_start = pd.Timestamp(coalition["start_date"])
            phase_end = pd.Timestamp(coalition["end_date"])
            if phase_end >= start and phase_start <= end:
                parties = sorted(
                    coalition.get("parties", []),
                    key=lambda party: COALITION_PARTY_ORDER.index(party),
                )
                if parties:
                    phases.append((phase_start, phase_end, parties))

    # At the beginning of a new Bundestag, the previous cabinet may remain in
    # office in a caretaker capacity. If a new coalition starts in the selected
    # parliamentary period, show that political formation rather than the
    # carryover from the preceding Bundestag.
    if exclude_carryover and any(start <= phase_start <= end for phase_start, _, _ in phases):
        phases = [phase for phase in phases if phase[0] >= start]

    if not phases:
        return '<div class="coalition-empty">Keine Koalitionsdaten im gewählten Zeitraum.</div>'

    latest_period = max(DATA.periods, key=int)
    provisional_end = pd.Timestamp(DATA.periods[latest_period]["end_date"])
    cards = []
    for phase_start, phase_end, parties in phases:
        swatches = "".join(
            f'<span style="background:{PARTY_COLORS.get(party, "#7a7a7a")}"></span>'
            for party in parties
        )
        end_label = f"{phase_end:%d.%m.%Y}"
        end_caption = "Bis"
        if phase_end == provisional_end:
            end_caption = "Bis · Voraussichtlich"
        cards.append(
            '<div class="coalition-card">'
            f'<div class="coalition-swatches">{swatches}</div>'
            '<div class="coalition-dates">'
            f'<span><small>Von</small>{phase_start:%d.%m.%Y}</span>'
            f'<span><small>{end_caption}</small>{end_label}</span>'
            '</div></div>'
        )
    return '<div class="coalition-card-list">' + "".join(cards) + "</div>"


def interruption_matrix(frame: pd.DataFrame, normalize_seats: bool,
                        normalize_sentences: bool,
                        selected_parties: list[str], show_values: bool,
                        color_max: float | None = None) -> go.Figure:
    if normalize_seats:
        matrix = frame.pivot_table(index="comment_party", columns="interrupted_speaker_party",
                                   values="seat_weight", aggfunc="sum")
        matrix = matrix.reindex(index=selected_parties, columns=selected_parties)
    else:
        matrix = pd.crosstab(frame["comment_party"], frame["interrupted_speaker_party"])
        matrix = matrix.reindex(index=selected_parties, columns=selected_parties, fill_value=0).astype(float)
    if normalize_sentences:
        sentence_counts = (frame.drop_duplicates("speech_id")
                           .groupby("interrupted_speaker_party")["speech_len_sents"].sum()
                           .reindex(selected_parties).replace(0, np.nan))
        matrix = matrix.div(sentence_counts, axis="columns") * 1_000

    active_rows = matrix.notna().any(axis=1) & matrix.fillna(0).ne(0).any(axis=1)
    active_columns = matrix.notna().any(axis=0) & matrix.fillna(0).ne(0).any(axis=0)
    matrix = matrix.loc[active_rows, active_columns]
    if matrix.empty:
        return empty_figure("Für diesen Zeitraum liegen keine Zwischenrufe vor.")
    units = "Zwischenrufe"
    if normalize_seats and normalize_sentences:
        units = "Zwischenrufe je Sitz und 1.000 Sätze"
    elif normalize_seats:
        units = "Zwischenrufe je Sitz"
    elif normalize_sentences:
        units = "Zwischenrufe je 1.000 Sätze"
    value_format = ".2f" if normalize_seats or normalize_sentences else ".0f"
    figure = px.imshow(
        matrix, color_continuous_scale="Blues", aspect="equal",
        text_auto=value_format if show_values else False,
        title=f"Wer unterbricht wen? - {units}",
        labels={"x": "Rede von …", "y": "Zwischenruf von …", "color": units},
    )
    # The x-axis sits on top, so its title needs room below the figure title.
    figure.update_layout(
        template=PLOT_TEMPLATE, autosize=True,
        height=HEATMAP_MARGIN["t"] + HEATMAP_GRID_PX + HEATMAP_MARGIN["b"],
        title={"y": 1, "yanchor": "top", "pad": {"t": 38}}, margin=HEATMAP_MARGIN,
        coloraxis_colorbar={"x": 1, "xanchor": "left", "xpad": 14, "thickness": 18,
                            "title": {"side": "right"}},
    )
    if color_max:
        # A fixed scale makes the colors of separate heatmaps comparable. These are
        # shown side by side, so drop the title and fit the grid to a narrow embed.
        figure.update_coloraxes(cmin=0, cmax=color_max)
        figure.update_layout(
            title=None, height=360, margin={"l": 85, "r": 70, "t": 85, "b": 15})
    # Keep square cells, but center the resulting domain when the responsive
    # embed is narrower than the figure's preferred width.
    figure.update_xaxes(side="top", constrain="domain", constraintoward="center")
    figure.update_yaxes(constrain="domain", constraintoward="top", ticklabelstandoff=8)
    figure.update_xaxes(ticklabelstandoff=4)
    return figure


TREND_FROM_FOCUS = "Wen unterbricht die Fokuspartei?"
TREND_TO_FOCUS = "Wer unterbricht die Fokuspartei?"
TREND_WEEK, TREND_MONTH, TREND_QUARTER, TREND_YEAR = "Sitzungswoche", "Monat", "Quartal", "Jahr"
TREND_FREQUENCIES = {TREND_WEEK: "W", TREND_MONTH: "M", TREND_QUARTER: "Q", TREND_YEAR: "Y"}
TREND_AREA, TREND_BARS = "Gestapelte Flächen", "Gruppierte Balken"
TREND_ABSOLUTE = "Absolut"
TREND_SHARE = "Anteil"
TREND_PER_SENTENCES = "Pro 1.000 gesprochene Sätze"
TREND_PARTY_PHRASES = {
    "CDU/CSU": ("ruft die CDU/CSU", "der CDU/CSU"), "SPD": ("ruft die SPD", "der SPD"),
    "GRÜNE": ("rufen die Grünen", "den Grünen"), "FDP": ("ruft die FDP", "der FDP"),
    "AfD": ("ruft die AfD", "der AfD"), "DIE LINKE": ("ruft Die Linke", "der Linken"),
    "BSW": ("ruft das BSW", "dem BSW"), "fraktionslos": ("rufen Fraktionslose", "Fraktionslosen"),
}
# The defaults show how the FDP's interruptions shifted when its coalition broke.
TREND_DEFAULTS = {
    "direction": TREND_FROM_FOCUS, "focus": "FDP", "parties": ["CDU/CSU", "SPD", "GRÜNE"],
    "aggregation": TREND_WEEK, "chart": TREND_AREA, "metric": TREND_ABSOLUTE,
    "events": True, "start": "2024-01-01", "end": DATA.periods["20"]["end_date"],
}


def government_changes() -> list[tuple[pd.Timestamp, str]]:
    """Return the first day and a label of each new party constellation in government."""
    coalitions = sorted(
        (coalition for period in DATA.periods.values()
         for coalition in period.get("coalitions", [])),
        key=lambda coalition: coalition["start_date"],
    )
    changes = []
    for previous, current in zip(coalitions, coalitions[1:]):
        if set(previous["parties"]) == set(current["parties"]):
            continue
        parties = sorted(current["parties"], key=COALITION_PARTY_ORDER.index)
        date = pd.Timestamp(current["start_date"])
        label = f"Regierung {'/'.join(parties)} ab {date:%d.%m.%Y}"
        if current["start_date"] == "2024-11-07":
            label = "Bruch der Ampelkoalition (06.11.2024)"
        changes.append((date, label))
    return changes


GOVERNMENT_CHANGES = government_changes()


def relation_trend_data(
    from_focus: bool, focus: str, parties: list[str], aggregation: str,
    start: pd.Timestamp, end: pd.Timestamp,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.Series]:
    """Return sitting buckets with interruptions and spoken sentences per compared party.

    The last value counts all interruptions by (or of) the focus party, including
    those that involve parties not selected for comparison or no party at all.
    Sentences come from all speeches, including those without any interruption.
    """
    speeches = DATA.speeches.loc[DATA.speeches["date"].between(start, end)]
    interruptions = DATA.interruptions.loc[DATA.interruptions["date"].between(start, end)]
    dates = pd.Series(
        pd.concat([speeches["date"], interruptions["date"]]).drop_duplicates().sort_values().to_numpy()
    )
    buckets = pd.DataFrame({
        "date": dates,
        "bucket": dates.dt.to_period(TREND_FREQUENCIES[aggregation]).dt.start_time,
        "phase": 0,
    })
    if aggregation == TREND_WEEK:
        # A government can change mid-week; do not mix sittings before and after.
        change_dates = pd.DatetimeIndex([date for date, _label in GOVERNMENT_CHANGES])
        buckets["phase"] = change_dates.searchsorted(dates, side="right")
    buckets["position"] = buckets.groupby(["bucket", "phase"]).ngroup()
    position = buckets.set_index("date")["position"]
    spans = buckets.groupby("position")["date"].agg(["min", "max"])

    focus_column, other_column = "comment_party", "interrupted_speaker_party"
    if not from_focus:
        focus_column, other_column = other_column, focus_column
    focused = interruptions.loc[interruptions[focus_column].eq(focus)]
    totals = focused.groupby(focused["date"].map(position)).size().reindex(spans.index, fill_value=0)
    selected = focused.loc[focused[other_column].isin(parties)]
    counts = (
        pd.crosstab(selected["date"].map(position), selected[other_column])
        .reindex(index=spans.index, columns=parties, fill_value=0)
    )
    spoken = (
        speeches.groupby([speeches["date"].map(position), "speaker_party"])["speech_len_sents"]
        .sum().unstack(fill_value=0)
        .reindex(index=spans.index, columns=PARTIES, fill_value=0).fillna(0)
    )
    # The rate always refers to the party holding the speech.
    sentences = pd.DataFrame({
        party: spoken[party if from_focus else focus] for party in parties
    })
    return spans, counts, sentences, totals


def relation_trend_figure(
    direction: str, focus: str, parties: list[str], aggregation: str, chart: str,
    metric: str, show_events: bool, start: pd.Timestamp, end: pd.Timestamp,
) -> tuple[go.Figure, int]:
    from_focus = direction == TREND_FROM_FOCUS
    parties = [party for party in PARTIES if party in (parties or []) and party != focus]
    if not parties:
        return empty_figure("Bitte mindestens eine andere Partei zum Vergleich auswählen."), 0
    if chart == TREND_AREA and metric == TREND_PER_SENTENCES and from_focus:
        # These rates have different denominators, so their sum means nothing.
        return empty_figure(
            "Raten mit unterschiedlichen Redeanteilen lassen sich nicht stapeln.<br>"
            "Bitte gruppierte Balken oder eine andere Normalisierung wählen."
        ), 0
    spans, counts, sentences, totals = relation_trend_data(
        from_focus, focus, parties, aggregation, start, end)
    total = int(counts.to_numpy().sum())
    if not total:
        return empty_figure("Für diese Auswahl liegen keine Zwischenrufe vor."), 0

    values, unit = counts.astype(float), "Zwischenrufe"
    hover = "<b>%{y:,.0f}</b> Zwischenrufe"
    if metric == TREND_SHARE:
        # Unselected parties stay in the denominator, so shares need not add up to 100 %.
        values = counts.div(totals.where(totals.gt(0)), axis="index") * 100
        relation = "von" if from_focus else "bei Reden von"
        unit = f"Anteil an allen Zwischenrufen {relation} {TREND_PARTY_PHRASES[focus][1]} (%)"
        hover = "<b>%{y:.1f} %</b> (%{customdata[0]} Zwischenrufe)"
    elif metric == TREND_PER_SENTENCES:
        values = counts / sentences.where(sentences.gt(0)) * 1_000
        unit = "Zwischenrufe je 1.000 gesprochene Sätze"
        hover = "<b>%{y:,.1f}</b> (%{customdata[0]} Zwischenrufe, %{customdata[1]} Sätze)"

    is_bar = chart == TREND_BARS
    if is_bar:
        # Sitting weeks are irregular, so bars use equally spaced slots instead of dates.
        x = [
            f"{first:%d.%m.%y}" if aggregation == TREND_WEEK else
            f"{first:%m/%Y}" if aggregation == TREND_MONTH else
            f"Q{first.quarter} {first.year}" if aggregation == TREND_QUARTER else str(first.year)
            for first in spans["min"]
        ]
    elif aggregation == TREND_WEEK:
        # Use noon of each group's first sitting day. This keeps groups after
        # a government change to the right of the event line.
        x = spans["min"] + pd.Timedelta(hours=12)
    else:
        x = spans["min"] + (spans["max"] - spans["min"]) / 2
    figure = go.Figure()
    for party in parties:
        name = f"{focus} → {party}" if from_focus else f"{party} → {focus}"
        style = {
            "x": x, "y": values[party], "name": name,
            "customdata": np.column_stack([counts[party], sentences[party]]),
            "hovertemplate": f"{name}: {hover}<extra></extra>",
        }
        color = PARTY_COLORS[party]
        if is_bar:
            figure.add_trace(go.Bar(marker_color=color, **style))
        else:
            # A single sitting has no area to fill, so mark its values instead.
            figure.add_trace(go.Scatter(
                mode="lines" if len(spans) > 1 else "markers", stackgroup="parties",
                line={"color": color, "width": 1}, **style))

    subject, recipient = TREND_PARTY_PHRASES[focus]
    question = f"Wem {subject} dazwischen?" if from_focus else f"Wer ruft {recipient} dazwischen?"
    title = question
    if aggregation != TREND_WEEK:
        title += f"<br><sup>Zusammengefasst nach {aggregation}</sup>"
    finish_figure(figure, unit)
    figure.update_layout(
        title=title,
        # One vertical line shows all parties of the nearest sittings, also across long breaks.
        hovermode="x unified", hoverdistance=-1, spikedistance=-1,
        barmode="group", legend_title_text="",
        legend={"orientation": "h", "x": 0, "y": -0.1, "yanchor": "top"},
        margin={"l": 55, "r": 25, "t": 85, "b": 55},
    )
    if metric == TREND_SHARE:
        figure.update_yaxes(range=[0, 100], ticksuffix=" %")
    figure.update_xaxes(
        showspikes=True, spikemode="across", spikesnap="hovered data",
        spikedash="dot", spikecolor="#5f6570", spikethickness=1,
    )
    if is_bar:
        figure.update_xaxes(type="category", nticks=12)
    else:
        figure.update_xaxes(
            tickformat="%m/%Y" if (end - start).days < 1_500 else "%Y",
            hoverformat={
                TREND_WEEK: "Sitzungen ab %d.%m.%Y", TREND_MONTH: "%m/%Y",
                TREND_QUARTER: "Q%q %Y", TREND_YEAR: "%Y",
            }[aggregation],
        )
        if (end - start).days < 200:
            # Automatic ticks would repeat the same month in short ranges.
            figure.update_xaxes(dtick="M1")
    if show_events:
        for date, label in GOVERNMENT_CHANGES:
            if not spans["min"].iloc[0] < date <= spans["max"].iloc[-1]:
                continue
            marker = date
            if is_bar:
                before = int(spans["max"].lt(date).sum())
                # Between two slots, or through the slot that contains the change.
                marker = before if spans["min"].iloc[before] < date else before - 0.5
            figure.add_shape(
                type="line", xref="x", yref="paper", x0=marker, x1=marker, y0=0, y1=1,
                line={"color": "#5f6570", "width": 1.5, "dash": "dash"},
            )
            figure.add_annotation(
                x=marker, xref="x", y=1, yref="paper", text=label, showarrow=False,
                textangle=-90, xanchor="right", yanchor="top",
                font={"size": 11, "color": "#5f6570"}, bgcolor="rgba(255,255,255,0.7)",
            )
    return figure, total


def render_relation_trend(
    direction: str, focus: str, parties: list[str], aggregation: str, chart: str,
    metric: str, show_events: bool, start_value: str, end_value: str,
) -> tuple[go.Figure, str, str]:
    start, end = parse_date_range(start_value, end_value)
    figure, total = relation_trend_figure(
        direction, focus, parties, aggregation, chart, metric, show_events, start, end)
    summary = f"**{start:%d.%m.%Y}–{end:%d.%m.%Y}** · **{total:,}** Zwischenrufe".replace(",", ".")
    return figure, summary, coalition_cards(start, end, exclude_carryover=False)


def render_detail_plot(plot_type: str, custom_dates: bool, period: str,
                       start_value: str, end_value: str, normalize_seats: bool,
                       normalize_sentences: bool, selected_parties: list[str],
                       show_values: bool, color_max: float | None,
                       *trend_values) -> tuple[go.Figure, str, str]:
    if plot_type == RELATION_TREND:
        return render_relation_trend(*trend_values)
    start, end = selected_range(not custom_dates, period, start_value, end_value)
    coalition_list = coalition_cards(start, end, exclude_carryover=not custom_dates)
    frame = DATA.interruptions.loc[DATA.interruptions["date"].between(start, end)].copy()
    selected_parties = [party for party in PARTIES if party in (selected_parties or [])]
    if not selected_parties:
        return (empty_figure("Bitte mindestens eine Partei auswählen."),
                "Keine Partei ausgewählt.", coalition_list)
    if plot_type == "Zwischenrufe nach Partei":
        frame = frame.loc[frame["comment_party"].isin(selected_parties)]
    else:
        frame = frame.loc[
            frame["comment_party"].isin(selected_parties)
            & frame["interrupted_speaker_party"].isin(selected_parties)
        ]
    if frame.empty:
        return (empty_figure("Für diesen Zeitraum liegen keine Zwischenrufe vor."),
                "Keine Daten im gewählten Zeitraum.", coalition_list)
    figure = (party_bar(frame, normalize_seats, selected_parties)
              if plot_type == "Zwischenrufe nach Partei"
              else interruption_matrix(
                  frame, normalize_seats, normalize_sentences,
                  selected_parties, show_values, color_max,
              ))
    date_range = f"{start:%d.%m.%Y}" if start == end else f"{start:%d.%m.%Y} - {end:%d.%m.%Y}"
    range_label = date_range if custom_dates else f"{period}. Bundestag"
    if figure.layout.title.text:
        figure.update_layout(title_text=f"{figure.layout.title.text}<br><sup>{range_label}</sup>")
    summary = (
        f"**{start.date():%d.%m.%Y}–{end.date():%d.%m.%Y}** · "
        f"**{len(frame):,}** Zwischenrufe"
    ).replace(",", ".")
    return figure, summary, coalition_list


def update_period_info(period: str) -> str:
    configured = DATA.periods[str(period)]
    return f"{period}. Bundestag · {configured['start_date']} bis {configured['end_date']}"


def update_period(period: str):
    return update_period_info(period), gr.update(value=default_parties(period))


SEAT_WEIGHTING_INFO = (
    "Bei Normalisierung nach Sitzen über mehrere Bundestagsperioden hinweg werden die "
    "Zwischenrufe einzeln gewichtet: Jeder Zwischenruf zählt 1 / Sitzzahl seiner Partei "
    "in dem Bundestag, der an diesem Tag getagt hat."
)


def update_detail_controls(plot_type: str, custom_dates: bool):
    return (
        gr.update(visible=not custom_dates),
        gr.update(visible=not custom_dates),
        gr.update(info=SEAT_WEIGHTING_INFO if custom_dates else ""),
        gr.update(visible=custom_dates),
        gr.update(visible=custom_dates),
        gr.update(visible=plot_type == HEATMAP),
        gr.update(visible=plot_type == HEATMAP),
        gr.update(elem_classes=["heatmap-plot"] if plot_type == HEATMAP else []),
        gr.update(visible=plot_type != RELATION_TREND),
        gr.update(visible=plot_type == RELATION_TREND),
    )


# Attribution and change notice required by the Bundestag's terms of use (DIP).
SOURCE_NOTICE = (
    "Datenquelle: Plenarprotokolle und Stammdaten des Deutschen Bundestages "
    "([DIP](https://dip.bundestag.de), [Open Data](https://www.bundestag.de/services/opendata)). "
    "Die Protokolle wurden für dieses Dashboard maschinell aufbereitet und verändert "
    "(Extraktion von Reden und Zwischenrufen, Zuordnung zu Parteien, Aggregation); "
    "maßgeblich sind die Originalprotokolle. "
    "Auswertung und Visualisierungen lizenziert unter "
    "[CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/deed.de)."
)

INFO_CONTENT = f"""
## Über dieses Dashboard

Das Dashboard wertet **{len(DATA.speeches)} Reden** und
**{len(DATA.interruptions)} Zwischenrufe** aus veröffentlichten
Plenarprotokollen des Deutschen Bundestages aus. Der derzeitige Datenstand reicht
vom **{DATA.min_date.date():%d.%m.%Y}** bis zum **{DATA.max_date.date():%d.%m.%Y}**.

### Herkunft und Aktualisierung

Grundlage sind die amtlichen Plenarprotokolle und Abgeordneten-Stammdaten aus dem
[DIP](https://dip.bundestag.de) und dem
[Open-Data-Angebot des Bundestages](https://www.bundestag.de/services/opendata).
Ein automatischer Prozess sucht einmal täglich nach neuen oder korrigierten
Protokollen. Das Dashboard ist deshalb nicht live: Eine Sitzung erscheint erst,
nachdem das Protokoll veröffentlicht und die Verarbeitung
erfolgreich abgeschlossen ist.

### Aufbereitung und mögliche Fehler

Reden, Zwischenrufe, Personen und Parteien werden maschinell aus den
Protokolltexten extrahiert. Die Extraktion erfolgt durch Text-Matching und nicht durch XML-parsing, da die Protokolle erst seit der 19. BT-Periode mit dem \<kommentar\>-Feld veröffentlicht werden. Dies ermöglicht eine Auswertung von älteren Protokollen. Historische Schreibweisen, Protokoll- oder OCR-Fehler, uneindeutige
Namensnennungen und Änderungen der Protokollstruktur können zu Fehlzuordnungen
oder fehlenden Treffern führen. Maßgeblich bleibt immer das amtliche
Originalprotokoll.

### So sind die Kennzahlen zu lesen

- **Je Sitz:** Jeder Zwischenruf wird mit `1 / Sitzzahl der zwischenrufenden
  Partei` im zum Datum gehörenden Bundestag gewichtet.
- **Je 1.000 Sätze:** Zwischenrufe werden durch die Zahl der gesprochenen Sätze
  der unterbrochenen Partei geteilt und auf 1.000 Sätze hochgerechnet.
- **Heatmap:** Die Zeile „Zwischenruf von …“ bezeichnet die unterbrechende
  Partei; die Spalte „Rede von …“ bezeichnet die Partei der redenden Person.
- **Letzte 30 Tage:** Der Zeitraum endet am neuesten verfügbaren Protokolltag,
  nicht am heutigen Datum, und umfasst die 30 davorliegenden Kalendertage.

### Interessante Zurufe

Die Auswahl verwendet kein großes Sprachmodell. Ein klassisches
TF-IDF-/Logistic-Regression-Modell wurde mit **4.500 manuell annotierten
Zwischenrufen** trainiert. Die Liste enthält ungefähr **80 % negativ und 20 %
positiv** eingeordnete Zurufe. Ähnliche Texte im 30-Tage-Fenster werden per
TF-IDF-Cosinus-Ähnlichkeit erkannt, damit sich Formulierungen möglichst wenig
wiederholen. Die Modellwerte werden nicht angezeigt. Ironie, Zitate und
fehlender Kontext können zu falschen Einstufungen führen.

### Lizenz

Die maschinell aufbereiteten Daten, Auswertungen und Visualisierungen dieses
Projekts stehen unter [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/deed.de).
Für die amtlichen Ausgangsdokumente gelten die Hinweise des Deutschen
Bundestages.
"""

# Phone layout of the charts. prerender_embeds.py also puts it into the script for the
# static charts, so it may only use its arguments, requestedView and compactPair.
MOBILE_CHART_LAYOUT_JS = """
    const mobileChartLayout = (chart, width, original) => {
        const heatmap = chart.data.some((trace) => trace.type === "heatmap");
        const ranking = requestedView === "people";
        const layout = {
            dragmode: false,
            autosize: false,
            width,
            height: ranking ? 600 : Math.min(width, 420),
            "margin.r": 12,
            "margin.t": 42,
            "margin.b": 42,
            "title.x": 0.02,
            "title.font.size": 15,
            "xaxis.tickfont.size": 11,
            "yaxis.tickfont.size": 11,
            "xaxis.automargin": true,
            "yaxis.automargin": true,
            // Plotly can handle one touch tap as a double-click and reset the ranges.
            "xaxis.fixedrange": true,
            "yaxis.fixedrange": true,
        };
        if (heatmap) {
            const left = 91;
            const title = original.title?.text;
            const rangeStart = title?.indexOf("<br>") ?? -1;
            const range = rangeStart >= 0 ? title.slice(rangeStart) : "";
            const top = compactPair ? 81 : 105 + (range ? 20 : 0);
            const bottom = 70;
            return {
                ...layout,
                height: width - left - 12 + top + bottom,
                "margin.l": left,
                "margin.t": top,
                "margin.b": bottom,
                "margin.autoexpand": false,
                "title.text": title ? "Wer unterbricht wen?" + range : null,
                "title.pad.t": 22,
                "xaxis.tickangle": 35,
                "xaxis.title.standoff": 8,
                "xaxis.domain": [0, 1],
                "yaxis.domain": [0, 1],
                "coloraxis.colorbar.orientation": "h",
                "coloraxis.colorbar.x": 0.5,
                "coloraxis.colorbar.xanchor": "center",
                "coloraxis.colorbar.xpad": 0,
                "coloraxis.colorbar.yref": "paper",
                "coloraxis.colorbar.y": -0.035,
                "coloraxis.colorbar.yanchor": "top",
                "coloraxis.colorbar.len": 0.98,
                "coloraxis.colorbar.thickness": 10,
                "coloraxis.colorbar.nticks": 5,
                "coloraxis.colorbar.tickfont.size": 10,
                "coloraxis.colorbar.title.side": "bottom",
                "coloraxis.colorbar.title.font.size": 11,
            };
        }
        if (ranking) {
            if (original.title?.text) {
                layout["title.text"] = original.title.text.replace("meisten Zwischenrufen", "meisten<br>Zwischenrufen");
                layout["margin.t"] = 54;
            }
            layout["margin.l"] = 48;
        } else {
            const title = original.title?.text;
            if (title?.startsWith("Zwischenrufe je 1.000 gesprochene Sätze")) {
                layout["title.text"] = "Zwischenrufe je 1.000 Sätze pro Jahr";
                layout["yaxis.title.text"] = "Je 1.000 gesprochene Sätze";
            } else if (title?.startsWith("Zwischenrufe je Sitz nach Partei und Jahr")) {
                layout["title.text"] = "Zwischenrufe je Sitz nach Partei";
            } else if (title?.startsWith("Zwischenrufe pro Protokolltag")) {
                layout["title.text"] = "Zwischenrufe pro Protokolltag";
            }
            if (original.yaxis?.title?.text?.startsWith("Anteil an allen Zwischenrufen")) {
                layout["yaxis.title.text"] = "Anteil der Zwischenrufe (%)";
            }
            if (original.yaxis2) {
                layout["margin.l"] = 65;
                layout["xaxis.title.text"] = "";
            }
            if (requestedView === "relationships" && original.showlegend === false) {
                if (title?.includes("<br>")) {
                    layout["margin.t"] = 54;
                }
                layout["xaxis.tickangle"] = -25;
            }
            if (original.showlegend !== false &&
                chart.data.filter((trace) => trace.showlegend !== false).length > 1) {
                Object.assign(layout, {
                    "legend.orientation": "h",
                    "legend.xref": "container",
                    "legend.x": 0.02,
                    "legend.xanchor": "left",
                    "legend.yref": "container",
                    "legend.y": 0.01,
                    "legend.yanchor": "bottom",
                    "margin.b": requestedView === "relationships" ? 65 : 93,
                    "legend.font.size": 11,
                    "legend.title.text": "",
                });
            }
        }
        return layout;
    };
"""

# Gradio follows the system's dark mode unless the URL asks for the light theme.
FORCE_LIGHT_MODE_JS = """
() => {
    const url = new URL(window.location.href);
    const embedMode = url.searchParams.get("embed") === "1";
    document.documentElement.classList.toggle("embed-mode", embedMode);

    if (url.searchParams.get("__theme") !== "light") {
        url.searchParams.set("__theme", "light");
        window.location.replace(url.href);
        return;
    }

    const requestedView = embedMode ? url.searchParams.get("view") : null;
    let controlsMode = url.searchParams.get("controls") || "open";
    const showControlsToggle = url.searchParams.get("toggle") !== "0";
    if (embedMode && url.searchParams.has("options")) {
        const availableOptions = {
            timeline: ["period", "dates", "normalize"],
            relationships: ["values", "period", "dates", "parties", "normalize", "seats", "sentences"],
            people: ["period", "dates", "person"],
            trend: ["direction", "focus", "parties", "dates", "aggregation", "chart", "normalize", "events"],
        }[url.searchParams.get("plot") === "relations-over-time" && requestedView === "relationships"
            ? "trend" : requestedView] || [];
        const options = url.searchParams.get("options").toLowerCase().split(",")
            .map((option) => option.trim())
            .filter((option) => availableOptions.includes(option));
        document.documentElement.classList.add("embed-limit-options");
        options.forEach((option) => document.documentElement.classList.add(`embed-show-${option}`));
        if (!options.length) {
            controlsMode = "hidden";
        }
    }
    const tabLabels = {
        people: "Wer ruft dazwischen?",
        timeline: "Entwicklung über Zeit",
        relationships: "Wer unterbricht wen?",
        current: "Die letzten 30 Tage im Bundestag",
    };
    const requestedLabel = tabLabels[requestedView];
    if (!requestedLabel) {
        return;
    }

    if (requestedView === "people") {
        const plot = url.searchParams.get("plot");
        document.documentElement.dataset.peoplePlot =
            ["word-cloud", "examples"].includes(plot) ? "examples" : "ranking";
    }

    document.documentElement.classList.toggle("embed-compact", url.searchParams.has("color_max"));

    const showLatestExamples = requestedView === "current" && url.searchParams.get("examples") === "1";
    document.documentElement.classList.toggle("embed-latest-examples", showLatestExamples);

    const narrowViewport = window.matchMedia("(max-width: 600px)");
    const compactPair = url.searchParams.has("color_max");
    // The blog also puts its two comparison heatmaps in narrow desktop columns.
    const touchScreen = window.matchMedia("(any-pointer: coarse)");
    const chartLayouts = new WeakMap();

""" + MOBILE_CHART_LAYOUT_JS + """
    let chartFrame;
    const scheduleChartLayout = () => {
        if (chartFrame !== undefined) return;
        chartFrame = window.requestAnimationFrame(() => {
            chartFrame = undefined;
            const mobile = narrowViewport.matches && (!compactPair || touchScreen.matches);
            document.documentElement.classList.toggle("embed-mobile-plots", mobile);
            document.querySelectorAll(".plot-panel .js-plotly-plot").forEach((chart) => {
                if (!chart.layout || !chart.data || !chart.on || !window.Plotly ||
                    !chart.getClientRects().length) return;
                let state = chartLayouts.get(chart);
                if (!state) {
                    state = {};
                    chartLayouts.set(chart, state);
                    chart.on("plotly_afterplot", scheduleChartLayout);
                }
                // Gradio replaces the layout when controls return a new figure.
                if (state.layout !== chart.layout) {
                    state.layout = chart.layout;
                    state.original = structuredClone(chart.layout);
                    state.mobile = false;
                    state.width = null;
                }
                const width = Math.round(chart.getBoundingClientRect().width);
                if (!width || (state.mobile === mobile && (!mobile || state.width === width))) return;
                state.mobile = mobile;
                state.width = width;
                const layout = structuredClone(state.original);
                if (mobile) {
                    for (const [key, value] of Object.entries(mobileChartLayout(chart, width, state.original))) {
                        const path = key.split(".");
                        const name = path.pop();
                        const target = path.reduce((object, part) => object[part] ??= {}, layout);
                        target[name] = value;
                    }
                }
                const previousScale = chart.layout.coloraxis?.colorbar?.orientation ?? "v";
                const nextScale = layout.coloraxis?.colorbar?.orientation ?? "v";
                if (previousScale !== nextScale) {
                    // Plotly 3.0 leaves the previous orientation's SVG ticks behind.
                    chart.querySelectorAll(".colorbar").forEach((scale) => scale.remove());
                }
                window.Plotly.react(chart, chart.data, layout);
                state.layout = chart.layout;
            });
        });
    };
    new MutationObserver(scheduleChartLayout).observe(document.documentElement, {
        childList: true, subtree: true,
    });
    narrowViewport.addEventListener("change", scheduleChartLayout);
    touchScreen.addEventListener("change", scheduleChartLayout);
    window.addEventListener("resize", scheduleChartLayout);
    scheduleChartLayout();

    const notifyParent = (element) => {
        const height = Math.ceil(element.getBoundingClientRect().bottom + 2);
        window.parent.postMessage({type: "bundestag-embed-height", height}, "*");
    };

    const observeEmbedHeight = (element) => {
        if (!element.dataset.embedResizeObserver) {
            element.dataset.embedResizeObserver = "1";
            new ResizeObserver(() => notifyParent(element)).observe(element);
        }
        window.requestAnimationFrame(() => notifyParent(element));
    };

    const applyEmbedLayout = () => {
        if (showLatestExamples) {
            const latestTab = document.querySelector(".latest-tab");
            if (latestTab?.offsetParent) {
                observeEmbedHeight(latestTab);
            }
        }

        document.querySelectorAll(".control-panel").forEach((panel) => {
            if (panel.offsetParent === null) {
                return;
            }
            panel.style.setProperty("flex", "1 1 auto", "important");
            panel.style.setProperty("width", "100%", "important");
            panel.style.setProperty("max-width", "none", "important");
            panel.style.setProperty("align-self", "stretch", "important");
            if (panel.classList.contains("latest-controls")) {
                return;
            }

            const row = panel.parentElement;
            if (requestedView === "people" && panel.classList.contains("people-controls")) {
                const person = row.parentElement.querySelector(".person-control");
                if (person && person.parentElement !== panel) {
                    panel.append(person);
                }
                const plot = document.documentElement.dataset.peoplePlot;
                const output = row.parentElement.querySelector(
                    {ranking: ".people-ranking", examples: ".people-examples"}[plot]
                );
                if (output && output.parentElement !== row) {
                    row.prepend(output);
                    return applyEmbedLayout();
                }
            }
            let toggle = row.querySelector(".embed-controls-toggle");
            if (!toggle && controlsMode !== "hidden" && showControlsToggle) {
                toggle = document.createElement("button");
                toggle.type = "button";
                toggle.className = "embed-controls-toggle";
                toggle.addEventListener("click", () => {
                    const collapsed = panel.style.display === "none";
                    panel.style.setProperty("display", collapsed ? "flex" : "none", "important");
                    toggle.textContent = collapsed ? "Optionen ausblenden" : "Optionen anzeigen";
                    toggle.setAttribute("aria-expanded", String(collapsed));
                    window.requestAnimationFrame(() => notifyParent(row));
                });
                row.appendChild(toggle);
            }

            const collapsed = controlsMode === "closed" || controlsMode === "hidden";
            panel.style.setProperty("display", collapsed ? "none" : "flex", "important");
            if (toggle) {
                toggle.textContent = collapsed ? "Optionen anzeigen" : "Optionen ausblenden";
                toggle.setAttribute("aria-expanded", String(!collapsed));
            }

            observeEmbedHeight(row);
        });
    };

    const selectRequestedTab = () => {
        applyEmbedLayout();
        const tab = [...document.querySelectorAll('button[role="tab"]')]
            .find((button) => button.textContent.trim() === requestedLabel);
        if (!tab) {
            return false;
        }
        tab.click();
        window.requestAnimationFrame(applyEmbedLayout);
        return true;
    };

    if (!selectRequestedTab()) {
        const observer = new MutationObserver(() => {
            if (selectRequestedTab()) {
                observer.disconnect();
            }
        });
        observer.observe(document.documentElement, {childList: true, subtree: true});
        window.setTimeout(() => observer.disconnect(), 10000);
    }
}
"""

YEAR_PLOT_QUERY_VALUES = {
    "sentences-total": SENTENCES_TOTAL,
    "sentences-by-party": SENTENCES_BY_PARTY,
    "interruptions-total": INTERRUPTIONS_TOTAL,
    "interruptions-by-party": INTERRUPTIONS_BY_PARTY,
    "interruptions-stacked": INTERRUPTIONS_STACKED,
    "interruptions-share": INTERRUPTIONS_SHARE,
}
DETAIL_PLOT_QUERY_VALUES = {
    "heatmap": HEATMAP,
    "interruptions-by-party": INTERRUPTIONS_BY_PARTY,
    "relations-over-time": RELATION_TREND,
}
TREND_QUERY_VALUES = {
    "direction": {"from": TREND_FROM_FOCUS, "to": TREND_TO_FOCUS},
    "aggregation": {"week": TREND_WEEK, "month": TREND_MONTH,
                    "quarter": TREND_QUARTER, "year": TREND_YEAR},
    "chart": {"area": TREND_AREA, "bars": TREND_BARS},
    "metric": {"absolute": TREND_ABSOLUTE, "share": TREND_SHARE,
               "per-sentences": TREND_PER_SENTENCES},
}
LATEST_PLOT_QUERY_VALUES = {
    "daily": LATEST_DAILY_STACK,
    "party-share": LATEST_PARTY_SHARE,
}


def requested_plot_type(request: gr.Request, choices: dict[str, str], default: str) -> str:
    """Read an embed-only plot selection without changing the regular dashboard."""
    query = request.query_params
    if query.get("embed") != "1":
        return default
    return choices.get(query.get("plot", ""), default)


def query_bool(query, name: str, default: bool = False) -> bool:
    value = query.get(name)
    if value is None:
        return default
    return str(value).lower() in {"1", "true", "yes", "on"}


def query_int(query, name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        return min(max(int(query.get(name, default)), minimum), maximum)
    except (TypeError, ValueError):
        return default


def query_positive_float(query, name: str) -> float | None:
    try:
        value = float(query.get(name, ""))
    except ValueError:
        return None
    return value if 0 < value < float("inf") else None


def load_year_embed(
    start_value: int, end_value: int, normalize: bool, request: gr.Request,
) -> tuple[str, str, int, int, dict, go.Figure]:
    plot_type = requested_plot_type(request, YEAR_PLOT_QUERY_VALUES, INTERRUPTIONS_BY_PARTY)
    query = request.query_params
    if query.get("embed") == "1":
        start_value = query_int(query, "start_year", MIN_YEAR, MIN_YEAR, MAX_YEAR)
        end_value = query_int(query, "end_year", MAX_YEAR, MIN_YEAR, MAX_YEAR)
        normalize = query_bool(query, "normalize", False)
    if start_value > end_value:
        start_value, end_value = end_value, start_value
    preset = next(
        (name for name, years in YEAR_RANGE_PRESETS.items()
         if years == (start_value, end_value)),
        CUSTOM_YEAR_RANGE,
    )
    plot = render_year_plot(plot_type, start_value, end_value, normalize)
    return plot_type, preset, start_value, end_value, update_year_normalization(plot_type, normalize), plot


def requested_parties(query, default: list[str]) -> list[str]:
    if "parties" not in query:
        return default
    requested = [party.strip() for party in query["parties"].split(",")]
    return [party for party in PARTIES if party in requested]


def requested_trend_values(query) -> list:
    """Read the trend controls from an embed URL, in the order of TREND_DEFAULTS."""
    values = dict(TREND_DEFAULTS)
    for name, choices in TREND_QUERY_VALUES.items():
        values[name] = choices.get(query.get(name, ""), values[name])
    if query.get("focus") in PARTIES:
        values["focus"] = query["focus"]
    values["parties"] = requested_parties(query, values["parties"])
    values["events"] = query_bool(query, "events", values["events"])
    values["start"] = query.get("start", values["start"])
    values["end"] = query.get("end", values["end"])
    return list(values.values())


def load_detail_embed(
    custom_dates: bool, period_value: str, start_value: str, end_value: str,
    normalize_seats: bool, normalize_sentences: bool, parties: list[str],
    show_values_value: bool, trend_direction: str, trend_focus: str,
    trend_parties: list[str], trend_aggregation: str, trend_chart: str,
    trend_metric: str, trend_events: bool, trend_start: str, trend_end: str,
    request: gr.Request,
) -> tuple:
    trend_values = [
        trend_direction, trend_focus, trend_parties, trend_aggregation, trend_chart,
        trend_metric, trend_events, trend_start, trend_end,
    ]
    plot_type = requested_plot_type(request, DETAIL_PLOT_QUERY_VALUES, HEATMAP)
    query = request.query_params
    color_max = None
    if query.get("embed") == "1":
        color_max = query_positive_float(query, "color_max")
        requested_period = str(query.get("period", period_value))
        period_value = requested_period if requested_period in DATA.periods else DEFAULT_PERIOD
        custom_dates = "start" in query or "end" in query
        start_value = str(query.get("start", DATA.min_date.date()))
        end_value = str(query.get("end", DATA.max_date.date()))
        normalize_seats = query_bool(query, "normalize_seats", False)
        normalize_sentences = query_bool(query, "normalize_sentences", False)
        show_values_value = query_bool(query, "show_values", False)
        parties = requested_parties(query, default_parties(period_value))
        if plot_type == RELATION_TREND:
            trend_values = requested_trend_values(query)
    plot, summary, coalitions = render_detail_plot(
        plot_type, custom_dates, period_value, start_value, end_value,
        normalize_seats, normalize_sentences, parties, show_values_value, color_max,
        *trend_values,
    )
    is_heatmap = plot_type == HEATMAP
    return (
        plot_type, gr.update(value=custom_dates, info=SEAT_WEIGHTING_INFO if custom_dates else ""),
        gr.update(value=period_value, visible=not custom_dates),
        gr.update(value=start_value, visible=custom_dates),
        gr.update(value=end_value, visible=custom_dates),
        normalize_seats, gr.update(value=normalize_sentences, visible=is_heatmap), parties,
        gr.update(value=show_values_value, visible=is_heatmap), color_max,
        *trend_values, gr.update(value=plot, elem_classes=["heatmap-plot"] if is_heatmap else []),
        summary, coalitions,
        gr.update(visible=plot_type != RELATION_TREND),
        gr.update(visible=plot_type == RELATION_TREND),
    )


def load_latest_embed(
    callout_count: int, request: gr.Request,
) -> tuple[str, str, go.Figure, str]:
    plot_type = requested_plot_type(request, LATEST_PLOT_QUERY_VALUES, LATEST_DAILY_STACK)
    summary, plot, callouts = render_latest_board(plot_type, callout_count)
    return plot_type, summary, plot, callouts

CSS = f"""
/* Keep only the PNG download in the chart toolbars. */
.modebar-btn:not([data-title^="Download plot"]) {{display: none !important;}}
.gradio-container {{width: calc(100% - 48px) !important; max-width: 1680px !important; min-width: 0 !important; margin: 0 auto !important;}}
.title-row {{align-items: center !important;}}
.dashboard-title {{margin-bottom: 0 !important;}}
.dashboard-subtitle {{color: #5f6570; margin-top: 0 !important;}}
.info-button {{
  margin-left: auto !important;
  max-width: 110px !important;
  background: #ffffff !important;
  color: #202124 !important;
  border: 1px solid #c9ced6 !important;
  box-shadow: none !important;
}}
.info-button:hover {{background: #f7f8fa !important; border-color: #9ca3ad !important;}}
.info-panel {{border: 1px solid #d9dde3; border-radius: 14px; padding: 18px 22px; margin: 8px 0 18px !important; background: #f8f9fb;}}
.source-notice {{color: #5f6570; font-size: 0.85em; margin-top: 12px !important;}}
.control-section {{margin: 8px 0 -4px !important; overflow: visible !important;}}
.control-section h3 {{font-size: 0.9rem !important; letter-spacing: 0.02em; color: #5f6570;}}
.year-input-row {{flex-wrap: nowrap !important;}}
.year-input-row > * {{min-width: 0 !important;}}
.tab-nav {{overflow-x: auto !important; flex-wrap: nowrap !important; scrollbar-width: thin;}}
.tab-nav button {{flex: 0 0 auto !important; white-space: nowrap !important;}}
.desktop-row {{display: flex !important; flex-wrap: nowrap !important; gap: 24px !important; align-items: flex-start !important;}}
.control-panel {{flex: 0 0 350px !important; min-width: 350px !important; max-width: 350px !important; border: 1px solid #e4e7eb; border-radius: 14px; padding: 16px;}}
.plot-panel {{flex: 1 1 auto !important; min-width: 680px !important;}}
.plot-panel .plot-container {{min-height: 600px !important;}}
.latest-plot .plot-container {{min-height: 400px !important;}}
.heatmap-plot {{max-width: {HEATMAP_WIDTH_PX}px !important; margin-left: auto !important; margin-right: auto !important; overflow-x: auto !important;}}
.heatmap-plot .plot-container {{min-height: 0 !important;}}
.coalition-card-list {{display: flex; flex-wrap: wrap; gap: 10px; margin: 2px 0 8px;}}
.coalition-card {{flex: 0 0 220px; height: 82px; overflow: hidden; background: #f4f5f7; border: 1px solid #dfe3e8; border-radius: 12px; box-shadow: 0 1px 2px rgba(20, 30, 45, 0.05);}}
.coalition-swatches {{display: flex; width: 100%; height: 9px;}}
.coalition-swatches span {{flex: 1 1 0;}}
.coalition-dates {{display: grid; grid-template-columns: 1fr 1fr; gap: 12px; padding: 11px 13px; color: #202124; font-size: 0.86rem;}}
.coalition-dates span {{display: flex; flex-direction: column; white-space: nowrap;}}
.coalition-dates small {{color: #707782; font-size: 0.68rem; line-height: 1.2; margin-bottom: 3px; text-transform: uppercase; letter-spacing: 0.04em;}}
.coalition-empty {{padding: 14px 16px; background: #f4f5f7; border: 1px solid #dfe3e8; border-radius: 12px; color: #707782;}}
.people-examples, .callout-list {{min-width: 0 !important; max-width: 100%;}}
.people-row {{gap: 16px !important;}}
html:not(.embed-mode) .people-row > .people-ranking {{
  flex: 3 1 0 !important;
  min-width: 0 !important;
}}
html:not(.embed-mode) .people-row > .people-examples {{
  flex: 2 1 0 !important;
}}
@media (max-width: 1100px) {{
  html:not(.embed-mode) .people-row {{flex-direction: column !important;}}
  html:not(.embed-mode) .people-row > .people-ranking,
  html:not(.embed-mode) .people-row > .people-examples {{
    flex: 0 1 auto !important;
    width: 100% !important;
  }}
}}
.embed-mode .people-examples {{order: 1; width: 100%;}}
.callout-list blockquote {{border-left: 4px solid #c9ced6; margin: 14px 0; padding: 10px 14px; background: #f7f8fa;}}
.callout-list blockquote, .callout-list blockquote p, .callout-list blockquote a {{
  white-space: normal !important;
  overflow-wrap: anywhere;
}}
@media (max-width: 900px) {{
  .gradio-container {{width: calc(100% - 24px) !important;}}
  .desktop-row {{flex-direction: column !important; gap: 12px !important;}}
  .control-panel {{flex: 1 1 auto !important; min-width: 0 !important; max-width: none !important; width: 100% !important; box-sizing: border-box;}}
  .plot-panel {{min-width: 0 !important; width: 100% !important;}}
  .plot-panel .plot-container {{min-height: 420px !important;}}
  .latest-plot .plot-container {{min-height: 400px !important;}}
  .heatmap-plot {{max-width: 100% !important; width: 100% !important;}}
  .heatmap-plot .plot-container {{min-height: 0 !important;}}
  html:not(.embed-mode) .heatmap-plot .plot-container {{min-width: {HEATMAP_WIDTH_PX}px !important;}}
  .title-row {{flex-wrap: nowrap !important;}}
  .dashboard-title {{min-width: 0 !important;}}
  .dashboard-title h1 {{font-size: 1.65rem !important;}}
  .info-button {{flex: 0 0 auto !important;}}
}}
@media (max-width: 600px) {{
  .gradio-container {{width: calc(100% - 16px) !important;}}
  .control-panel {{padding: 12px;}}
  .plot-panel .plot-container {{min-height: 360px !important;}}
  .latest-plot .plot-container {{min-height: 350px !important;}}
  .coalition-card {{flex-basis: min(220px, 100%);}}
  .info-panel {{padding: 14px 16px;}}
  .dashboard-title h1 {{font-size: 1.35rem !important; line-height: 1.2 !important;}}
}}
"""


EMBED_ONLY_CSS = """
/* options=period,normalize,... in an embed URL limits which controls are offered. */
.embed-limit-options:not(.embed-show-values) .option-values,
.embed-limit-options:not(.embed-show-period) .option-period,
.embed-limit-options:not(.embed-show-dates) .option-dates,
.embed-limit-options:not(.embed-show-period):not(.embed-show-dates) .option-range,
.embed-limit-options:not(.embed-show-direction) .option-direction,
.embed-limit-options:not(.embed-show-focus) .option-focus,
.embed-limit-options:not(.embed-show-aggregation) .option-aggregation,
.embed-limit-options:not(.embed-show-chart) .option-chart,
.embed-limit-options:not(.embed-show-events) .option-events,
.embed-limit-options:not(.embed-show-parties) .option-parties,
.embed-limit-options:not(.embed-show-person) .option-person,
.embed-limit-options:not(.embed-show-normalize):not(.embed-show-seats) .option-seats,
.embed-limit-options:not(.embed-show-normalize):not(.embed-show-sentences) .option-sentences,
.embed-limit-options:not(.embed-show-normalize):not(.embed-show-seats):not(.embed-show-sentences) .option-normalize {
  display: none !important;
}
/* Gradio draws a border around each control group, even once its controls are hidden. */
.embed-limit-options .control-panel .form {
  border: 0 !important;
  background: none !important;
  box-shadow: none !important;
}
.embed-mode .people-summary,
.embed-mode[data-people-plot]:not([data-people-plot="ranking"]) .people-ranking,
.embed-mode[data-people-plot]:not([data-people-plot="examples"]) .people-examples,
.embed-mode:not(.embed-latest-examples) .latest-examples {
  display: none !important;
}
.embed-mode .gradio-container {
  width: 100% !important;
  max-width: none !important;
  padding: 0 !important;
}
.embed-mode .title-row,
.embed-mode .dashboard-subtitle:not(.latest-examples .dashboard-subtitle),
.embed-mode .info-panel,
.embed-mode .tab-nav,
.embed-mode .embed-hide,
.embed-mode .embed-exclude,
.embed-mode .source-notice {
  display: none !important;
}
.embed-mode .desktop-row {
  margin-top: 0 !important;
  flex-direction: column !important;
  gap: 8px !important;
}
.embed-mode .dashboard-tabs,
.embed-mode .dashboard-tabs > div,
.embed-mode .dashboard-tabs .tabitem {
  margin-top: 0 !important;
  padding-top: 0 !important;
}
.embed-mode main {
  padding: 0 !important;
}
.embed-mode .dashboard-tabs > .tab-wrapper {
  display: none !important;
}
.embed-mode .plot-panel {
  order: 1 !important;
  width: 100% !important;
  min-width: 0 !important;
}
.embed-mode .plot-panel .plot-container {
  min-height: 520px !important;
}
.embed-mode.embed-compact .plot-panel .plot-container {
  min-height: 0 !important;
}
.embed-mode.embed-mobile-plots .plot-panel .plot-container {
  min-height: 0 !important;
}
.embed-mode.embed-mobile-plots .plot-panel .modebar-container {
  display: none;
}
.embed-mode.embed-mobile-plots .plot-panel .main-svg,
.embed-mode.embed-mobile-plots .plot-panel .draglayer,
.embed-mode.embed-mobile-plots .plot-panel .drag {
  touch-action: manipulation;
}

.embed-mode .heatmap-plot .plot-container {
  min-width: 0 !important;
}
.embed-mode .desktop-row > .control-panel {
  order: 2 !important;
  display: flex !important;
  flex-direction: column !important;
  flex: 1 1 auto !important;
  align-self: stretch !important;
  gap: 4px !important;
  width: 100% !important;
  min-width: 0 !important;
  max-width: none !important;
  padding: 8px !important;
  border-radius: 10px !important;
}
.embed-mode .control-section {
  margin: 0 !important;
  overflow: visible !important;
}
.embed-mode .control-section h3 {
  margin: 0 !important;
}
.embed-mode .embed-plot-type,
.embed-mode .embed-refresh {
  display: none !important;
}
.embed-mode [role="tablist"],
.embed-mode .tab-nav,
.embed-mode .dashboard-tabs > button,
.embed-mode .dashboard-tabs .overflow-menu {
  display: none !important;
}
.embed-mode .desktop-row > .latest-controls {
  display: none !important;
}
.embed-mode .embed-controls-toggle {
  order: 3;
  align-self: center;
  width: auto;
  min-width: 150px;
  margin: 2px auto 0;
  padding: 5px 12px;
  border: 1px solid #d5d9df;
  border-radius: 999px;
  background: #fff;
  color: #555;
  font: inherit;
  font-size: 0.82rem;
  cursor: pointer;
}
.embed-mode footer,
.embed-mode .footer {
  display: none !important;
}
"""


def build_app() -> gr.Blocks:
    active_css = CSS + EMBED_ONLY_CSS
    blocks_kwargs = {
        "title": "Bundestag · Reden und Zwischenrufe",
        "fill_width": True,
        "css": active_css,
        "js": FORCE_LIGHT_MODE_JS,
    }

    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message="The '(css|js)' parameter in the Blocks constructor will be removed",
            category=DeprecationWarning,
        )
        dashboard = gr.Blocks(**blocks_kwargs)

    with dashboard:
        info_open = gr.State(value=False)
        with gr.Row(elem_classes="title-row"):
            gr.Markdown("# Bundestag: Reden und Zwischenrufe", elem_classes="dashboard-title")
            info_button = gr.Button("ⓘ Info", min_width=100, elem_classes="info-button")
        gr.Markdown(
            f"Interaktive Auswertung der Plenarprotokolle von **{DATA.min_date.date():%d.%m.%Y}** "
            f"bis **{DATA.max_date.date():%d.%m.%Y}**.", elem_classes="dashboard-subtitle",
        )
        with gr.Group(visible=False, elem_classes="info-panel") as info_panel:
            gr.Markdown(INFO_CONTENT)
            close_info = gr.Button("Info schließen", min_width=130)
        with gr.Tabs(elem_classes="dashboard-tabs"):
            with gr.Tab("Entwicklung über Zeit"):
                with gr.Row(elem_classes="desktop-row"):
                    with gr.Column(
                        scale=1, elem_classes=["control-panel", "timeline-controls"],
                    ):
                        gr.Markdown(
                            "### Darstellung",
                            elem_classes=["control-section", "embed-plot-type"],
                        )
                        year_plot_type = gr.Dropdown(
                            YEAR_PLOT_CHOICES, value=INTERRUPTIONS_BY_PARTY,
                            show_label=False, allow_custom_value=False, filterable=False,
                            elem_classes="embed-plot-type",
                        )
                        gr.Markdown("### Zeitraum", elem_classes=["control-section", "option-range"])
                        year_range_preset = gr.Dropdown(
                            choices=[CUSTOM_YEAR_RANGE, *YEAR_RANGE_PRESETS],
                            value=ALL_YEAR_RANGE, show_label=False,
                            allow_custom_value=False, filterable=False,
                            elem_classes="option-period",
                        )
                        with gr.Row(elem_classes=["year-input-row", "option-dates"]):
                            start_year = gr.Number(
                                value=MIN_YEAR, label="Von", precision=0, step=1,
                                minimum=MIN_YEAR, maximum=MAX_YEAR, min_width=0,
                            )
                            end_year = gr.Number(
                                value=MAX_YEAR, label="Bis", precision=0, step=1,
                                minimum=MIN_YEAR, maximum=MAX_YEAR, min_width=0,
                            )
                        gr.Markdown("### Normalisierung", elem_classes=["control-section", "option-normalize"])
                        year_normalize_seats = gr.Checkbox(
                            value=False,
                            label="Nach Sitzen der jeweiligen Partei normalisieren",
                            info="Gleicht unterschiedlich große Fraktionen aus.",
                            elem_classes="option-normalize",
                        )
                        refresh_year = gr.Button(
                            "Diagramm aktualisieren", variant="primary",
                            elem_classes="embed-refresh",
                        )
                    with gr.Column(elem_classes="plot-panel"):
                        year_plot = gr.Plot(show_label=False)
            with gr.Tab("Wer unterbricht wen?"):
                with gr.Row(elem_classes="desktop-row"):
                    with gr.Column(
                        scale=1, elem_classes=["control-panel", "detail-controls"],
                    ):
                        gr.Markdown(
                            "### Darstellung",
                            elem_classes=["control-section", "embed-plot-type"],
                        )
                        detail_plot_type = gr.Dropdown(
                            [HEATMAP, RELATION_TREND, "Zwischenrufe nach Partei"],
                            value=HEATMAP, show_label=False,
                            allow_custom_value=False, filterable=False,
                            elem_classes="embed-plot-type")
                        with gr.Column() as matrix_controls:
                            show_values = gr.Checkbox(value=False, label="Werte in der Heatmap anzeigen",
                                                      elem_classes="option-values")
                            gr.Markdown("### Zeitraum", elem_classes=["control-section", "option-range"])
                            period = gr.Dropdown(
                                PERIOD_CHOICES, value=DEFAULT_PERIOD, show_label=False,
                                allow_custom_value=False, filterable=False,
                                elem_classes="option-period")
                            custom_dates = gr.Checkbox(
                                value=False, label="Benutzerdefiniertes Start- und Enddatum",
                                elem_classes="option-dates")
                            start_date = gr.Textbox(value=str(DATA.min_date.date()), label="Startdatum",
                                                    info="JJJJ-MM-TT", visible="hidden",
                                                    elem_classes="option-dates")
                            end_date = gr.Textbox(value=str(DATA.max_date.date()), label="Enddatum",
                                                  info="JJJJ-MM-TT", visible="hidden",
                                                  elem_classes="option-dates")
                            period_info = gr.Markdown(
                                update_period_info(DEFAULT_PERIOD), visible=False)
                            gr.Markdown("### Parteien", elem_classes=["control-section", "option-parties"])
                            selected_parties = gr.Dropdown(
                                choices=PARTIES,
                                value=default_parties(DEFAULT_PERIOD),
                                show_label=False,
                                multiselect=True,
                                filterable=False,
                                info="Standard: Parteien mit Sitzen; fraktionslos abgewählt",
                                elem_classes="option-parties",
                            )
                            gr.Markdown("### Normalisierung", elem_classes=["control-section", "option-normalize"])
                            normalize_seats = gr.Checkbox(value=False, label="Nach Sitzen der unterbrechenden Partei normalisieren",
                                                          elem_classes="option-seats")
                            normalize_sentences = gr.Checkbox(value=False, label="Nach gesprochenen Sätzen der unterbrochenen Partei normalisieren",
                                                              elem_classes="option-sentences")
                        with gr.Column(visible=False) as trend_controls:
                            gr.Markdown("### Blickrichtung", elem_classes=["control-section", "option-direction"])
                            # A Radio is not rendered when an embed opens this initially hidden column.
                            trend_direction = gr.Dropdown(
                                [TREND_FROM_FOCUS, TREND_TO_FOCUS], value=TREND_DEFAULTS["direction"],
                                show_label=False, allow_custom_value=False, filterable=False,
                                elem_classes="option-direction")
                            trend_focus = gr.Dropdown(
                                PARTIES, value=TREND_DEFAULTS["focus"], label="Fokuspartei",
                                allow_custom_value=False, filterable=False,
                                elem_classes="option-focus")
                            trend_parties = gr.Dropdown(
                                PARTIES, value=TREND_DEFAULTS["parties"], label="Vergleichsparteien",
                                info="Die Fokuspartei selbst wird nicht dargestellt.",
                                multiselect=True, filterable=False, elem_classes="option-parties")
                            gr.Markdown("### Zeitraum", elem_classes=["control-section", "option-dates"])
                            with gr.Row(elem_classes=["year-input-row", "option-dates"]):
                                trend_start = gr.Textbox(
                                    value=TREND_DEFAULTS["start"], label="Startdatum",
                                    info="JJJJ-MM-TT", min_width=0)
                                trend_end = gr.Textbox(
                                    value=TREND_DEFAULTS["end"], label="Enddatum",
                                    info="JJJJ-MM-TT", min_width=0)
                            trend_aggregation = gr.Dropdown(
                                list(TREND_FREQUENCIES), value=TREND_DEFAULTS["aggregation"],
                                label="Zusammenfassen nach",
                                info="Sitzungswochen mit Regierungswechsel werden am Wechsel geteilt.",
                                allow_custom_value=False, filterable=False,
                                elem_classes="option-aggregation")
                            trend_chart = gr.Dropdown(
                                [TREND_AREA, TREND_BARS], value=TREND_DEFAULTS["chart"],
                                label="Diagrammtyp", allow_custom_value=False, filterable=False,
                                elem_classes="option-chart")
                            trend_metric = gr.Dropdown(
                                [TREND_ABSOLUTE, TREND_SHARE, TREND_PER_SENTENCES],
                                value=TREND_DEFAULTS["metric"], label="Normalisierung",
                                info="Gezählt werden alle Sätze der unterbrochenen Partei, "
                                     "auch aus Reden ohne Zwischenrufe.",
                                allow_custom_value=False, filterable=False,
                                elem_classes="option-normalize")
                            trend_events = gr.Checkbox(
                                value=TREND_DEFAULTS["events"], label="Regierungswechsel markieren",
                                elem_classes="option-events")
                        refresh_detail = gr.Button(
                            "Diagramm aktualisieren", variant="primary",
                            elem_classes="embed-refresh",
                        )
                    with gr.Column(elem_classes="plot-panel"):
                        detail_summary = gr.Markdown(elem_classes="embed-exclude")
                        detail_plot = gr.Plot(show_label=False, elem_classes=["heatmap-plot"])
                        gr.Markdown(
                            "### Regierungskoalitionen",
                            elem_classes=["control-section", "embed-exclude"],
                        )
                        detail_coalitions = gr.HTML(elem_classes="embed-exclude")
            with gr.Tab("Wer ruft dazwischen?"):
                interruptor_summary = gr.Markdown(elem_classes="people-summary")
                with gr.Row(elem_classes=["desktop-row", "people-row"]):
                    with gr.Column(scale=1, elem_classes=["control-panel", "people-controls"]):
                        gr.Markdown(
                            "### Darstellung",
                            elem_classes=["control-section", "embed-plot-type"],
                        )
                        interruptor_chart = gr.Dropdown(
                            [PEOPLE_LOLLIPOP, PEOPLE_SWARM], value=PEOPLE_LOLLIPOP,
                            show_label=False, allow_custom_value=False, filterable=False,
                            elem_classes="embed-plot-type",
                        )
                        interruptor_log = gr.Checkbox(
                            label="Logarithmische Skala", visible=False, elem_classes="embed-plot-type",
                        )
                        interruptor_boxplots = gr.Checkbox(
                            label="Boxplots überlagern", visible=False, elem_classes="embed-plot-type",
                        )
                        gr.Markdown("### Zeitraum", elem_classes=["control-section", "option-range"])
                        interruptor_preset = gr.Dropdown(
                            choices=[CUSTOM_YEAR_RANGE, *DATE_RANGE_PRESETS],
                            value=DEFAULT_DATE_PRESET, show_label=False,
                            allow_custom_value=False, filterable=False,
                            elem_classes="option-period",
                        )
                        with gr.Row(elem_classes=["year-input-row", "option-dates"]):
                            interruptor_start = gr.Textbox(
                                value=DATE_RANGE_PRESETS[DEFAULT_DATE_PRESET][0], label="Startdatum",
                                info="JJJJ-MM-TT", min_width=0,
                            )
                            interruptor_end = gr.Textbox(
                                value=DATE_RANGE_PRESETS[DEFAULT_DATE_PRESET][1], label="Enddatum",
                                info="JJJJ-MM-TT", min_width=0,
                            )
                        refresh_interruptors = gr.Button(
                            "Auswertung aktualisieren", variant="primary",
                            elem_classes="embed-refresh",
                        )
                    with gr.Column(scale=2, elem_classes=["plot-panel", "people-ranking"]):
                        interruptor_ranking = gr.Plot(show_label=False)
                    with gr.Column(scale=1, min_width=0, elem_classes="people-examples"):
                        gr.Markdown("## Interessante Zwischenrufe")
                        gr.Markdown(
                            "Automatisch ausgewählt: konkretere Formulierungen und möglichst unterschiedliche Zurufe.",
                            elem_classes="dashboard-subtitle",
                        )
                        # Only affects the examples. Embeds move it to the control panel.
                        with gr.Column(elem_classes="person-control"):
                            gr.Markdown("### Person", elem_classes=["control-section", "option-person"])
                            interruptor_person = gr.Dropdown(
                                choices=[], value=None, show_label=False,
                                info="Steuert die Auswahl der Zwischenrufe.",
                                elem_classes="option-person",
                            )
                        interruptor_examples = gr.Markdown(elem_classes="callout-list")
                gr.Markdown(
                    "**Hinweis:** Namen und Parteien werden automatisiert aus amtlichen "
                    "Plenarprotokollen zugeordnet. Fehler sind möglich; maßgeblich ist das "
                    "jeweils verlinkte Originalprotokoll.",
                    elem_classes="source-notice",
                )

            with gr.Tab("Die letzten 30 Tage im Bundestag", elem_classes="latest-tab"):
                latest_callout_count = gr.State(value=INITIAL_CALLOUT_COUNT)
                latest_summary = gr.Markdown(elem_classes="embed-exclude")
                with gr.Row(elem_classes="desktop-row"):
                    with gr.Column(
                        scale=1, elem_classes=["control-panel", "latest-controls"],
                    ):
                        gr.Markdown(
                            "### Darstellung",
                            elem_classes=["control-section", "embed-plot-type"],
                        )
                        latest_view = gr.Radio(
                            choices=LATEST_VIEW_CHOICES,
                            value=LATEST_DAILY_STACK,
                            show_label=False,
                            elem_classes="embed-plot-type",
                        )
                        gr.Markdown("### Zeitraum", elem_classes="control-section")
                        gr.Markdown(
                            "Die Auswahl endet am neuesten verfügbaren Protokolltag und umfasst "
                            "die 30 vorhergehenden Kalendertage."
                        )
                        refresh_latest = gr.Button(
                            "Ansicht aktualisieren", variant="primary",
                            elem_classes="embed-refresh",
                        )
                    with gr.Column(scale=2, elem_classes="plot-panel"):
                        latest_plot = gr.Plot(show_label=False, elem_classes="latest-plot")
                with gr.Column(elem_classes="latest-examples"):
                    gr.Markdown("## Interessante Zurufe")
                    gr.Markdown(
                        "Automatisch ausgewählt: ungefähr 80 % negativ und 20 % positiv "
                        "eingeordnete, möglichst unterschiedliche Zurufe. Ironie oder fehlender "
                        "Kontext können übersehen werden.",
                        elem_classes="dashboard-subtitle",
                    )
                    latest_callouts = gr.Markdown(elem_classes="callout-list")
                    load_more_callouts = gr.Button("Mehr Zwischenrufe laden")

        with gr.Accordion(
            "Fehler melden oder Korrektur vorschlagen",
            open=False,
            elem_classes="embed-hide",
        ):
            gr.Markdown(
                "Bitte möglichst Datum, Person und – falls vorhanden – das Originalprotokoll "
                "angeben. Die Meldung kann vor dem Absenden auf GitHub geprüft werden."
            )
            correction_category = gr.Dropdown(
                choices=[
                    "Falsche Person", "Falsche Partei", "Falscher Wortlaut",
                    "Fehlender Zwischenruf", "Doppelter Eintrag", "Sonstiges",
                ],
                value="Falsche Person",
                label="Art der Korrektur",
                allow_custom_value=False,
                filterable=False,
            )
            correction_reference = gr.Textbox(
                label="Fundstelle",
                placeholder="z. B. 14.06.2024, Name, BT-PlPr. 20/176 oder URL",
            )
            correction_description = gr.Textbox(
                label="Beschreibung",
                placeholder="Was ist falsch und wie sollte der Eintrag lauten?",
                lines=4,
            )
            correction_submit = gr.Button("Korrektur vorbereiten", variant="primary")
            correction_result = gr.Markdown()

        gr.Markdown(SOURCE_NOTICE, elem_classes="source-notice")

        year_inputs = [year_plot_type, start_year, end_year, year_normalize_seats]
        # Same order as TREND_DEFAULTS.
        trend_inputs = [trend_direction, trend_focus, trend_parties, trend_aggregation,
                        trend_chart, trend_metric, trend_events, trend_start, trend_end]
        detail_color_max = gr.State(value=None)
        detail_inputs = [detail_plot_type, custom_dates, period, start_date, end_date,
                         normalize_seats, normalize_sentences, selected_parties, show_values,
                         detail_color_max, *trend_inputs]
        latest_inputs = [latest_view, latest_callout_count]
        latest_outputs = [latest_summary, latest_plot, latest_callouts]
        interruptor_inputs = [
            interruptor_start, interruptor_end, interruptor_person, interruptor_chart, interruptor_boxplots,
            interruptor_log,
        ]
        interruptor_outputs = [
            interruptor_summary, interruptor_ranking, interruptor_person,
            interruptor_examples,
        ]
        info_button.click(
            lambda is_open: (gr.update(visible=not is_open), not is_open),
            inputs=info_open,
            outputs=[info_panel, info_open],
        )
        close_info.click(
            lambda: (gr.update(visible=False), False),
            outputs=[info_panel, info_open],
        )
        correction_submit.click(
            correction_issue_link,
            inputs=[correction_category, correction_reference, correction_description],
            outputs=correction_result,
        )
        refresh_latest.click(
            render_latest_board,
            inputs=latest_inputs,
            outputs=latest_outputs,
        )
        latest_view.input(
            render_latest_board,
            inputs=latest_inputs,
            outputs=latest_outputs,
        )
        load_more_callouts.click(
            load_more_latest_callouts,
            inputs=latest_callout_count,
            outputs=[latest_callout_count, latest_callouts],
        )
        refresh_interruptors.click(
            render_interruptors,
            inputs=interruptor_inputs,
            outputs=interruptor_outputs,
        )
        interruptor_preset.input(
            apply_date_preset,
            inputs=[interruptor_preset, interruptor_start, interruptor_end],
            outputs=[interruptor_start, interruptor_end],
        ).then(render_interruptors, inputs=interruptor_inputs, outputs=interruptor_outputs)
        # Typed dates are applied once complete, not on every keystroke.
        gr.on(
            [event for box in (interruptor_start, interruptor_end)
             for event in (box.submit, box.blur)],
            matching_date_preset,
            inputs=[interruptor_start, interruptor_end],
            outputs=interruptor_preset,
        ).then(render_interruptors, inputs=interruptor_inputs, outputs=interruptor_outputs)
        interruptor_chart.input(
            lambda chart: [gr.update(visible=chart == PEOPLE_SWARM)] * 2,
            inputs=interruptor_chart, outputs=[interruptor_log, interruptor_boxplots],
        ).then(render_interruptors, inputs=interruptor_inputs, outputs=interruptor_outputs)
        gr.on(
            [interruptor_person.input, interruptor_log.input, interruptor_boxplots.input],
            render_interruptors, inputs=interruptor_inputs, outputs=interruptor_outputs,
        )
        refresh_year.click(render_year_plot, inputs=year_inputs, outputs=year_plot)
        refresh_detail.click(
            render_detail_plot, inputs=detail_inputs,
            outputs=[detail_plot, detail_summary, detail_coalitions],
        )
        # One load event for all tabs: an embed computes its own view only, while the
        # dashboard fills one tab after the other.
        tab_loaders = [
            ("timeline", load_year_embed, [start_year, end_year, year_normalize_seats],
             [year_plot_type, year_range_preset, start_year, end_year,
              year_normalize_seats, year_plot]),
            ("relationships", load_detail_embed,
             [custom_dates, period, start_date, end_date, normalize_seats,
              normalize_sentences, selected_parties, show_values, *trend_inputs],
             [detail_plot_type, custom_dates, period, start_date, end_date,
              normalize_seats, normalize_sentences, selected_parties, show_values,
              detail_color_max, *trend_inputs, detail_plot, detail_summary, detail_coalitions,
              matrix_controls, trend_controls]),
            ("current", load_latest_embed, [latest_callout_count],
             [latest_view, latest_summary, latest_plot, latest_callouts]),
            ("people", load_interruptor_embed, interruptor_inputs,
             [interruptor_preset, interruptor_start, interruptor_end, *interruptor_outputs]),
        ]
        load_outputs = [output for *_, outputs in tab_loaders for output in outputs]

        def load_tabs(request: gr.Request, *values):
            query = request.query_params
            requested = query.get("view") if query.get("embed") == "1" else None
            if requested not in {view for view, *_ in tab_loaders}:
                requested = None
            values = iter(values)
            offset = 0
            for view, loader, inputs, outputs in tab_loaders:
                arguments = [next(values) for _ in inputs]
                if requested in (None, view):
                    updates = [gr.skip() for _ in load_outputs]
                    updates[offset:offset + len(outputs)] = loader(*arguments, request)
                    yield tuple(updates)
                offset += len(outputs)

        dashboard.load(
            load_tabs,
            inputs=[value for _, _, inputs, _ in tab_loaders for value in inputs],
            outputs=load_outputs,
        )

        # .input, not .change, for all controls: values set by the load event or by another
        # handler must not trigger further renders or reset an embed's settings.
        year_plot_type.input(
            update_year_normalization,
            inputs=year_plot_type,
            outputs=year_normalize_seats,
        ).then(
            render_year_plot,
            inputs=year_inputs,
            outputs=year_plot,
        )
        year_range_preset.input(
            apply_year_preset,
            inputs=[year_range_preset, start_year, end_year],
            outputs=[start_year, end_year],
        ).then(
            render_year_plot,
            inputs=year_inputs,
            outputs=year_plot,
        )
        for year_input in [start_year, end_year]:
            year_input.input(
                mark_custom_year_range,
                inputs=[start_year, end_year],
                outputs=year_range_preset,
            ).then(
                render_year_plot,
                inputs=year_inputs,
                outputs=year_plot,
            )
        year_normalize_seats.input(render_year_plot, inputs=year_inputs, outputs=year_plot)

        for control in [detail_plot_type, custom_dates]:
            control.input(
                update_detail_controls,
                inputs=[detail_plot_type, custom_dates],
                outputs=[period, period_info, custom_dates, start_date, end_date, normalize_sentences, show_values, detail_plot,
                         matrix_controls, trend_controls],
            ).then(
                render_detail_plot,
                inputs=detail_inputs,
                outputs=[detail_plot, detail_summary, detail_coalitions],
            )
        period.input(
            update_period,
            inputs=period,
            outputs=[period_info, selected_parties],
        ).then(
            render_detail_plot,
            inputs=detail_inputs,
            outputs=[detail_plot, detail_summary, detail_coalitions],
        )
        for control in [
            normalize_seats,
            start_date,
            end_date,
            normalize_sentences,
            selected_parties,
            show_values,
        ]:
            control.input(
                render_detail_plot,
                inputs=detail_inputs,
                outputs=[detail_plot, detail_summary, detail_coalitions],
            )
        # Typed dates are applied once complete, not on every keystroke.
        gr.on(
            [control.input for control in trend_inputs[:-2]]
            + [event for box in (trend_start, trend_end) for event in (box.submit, box.blur)],
            render_detail_plot,
            inputs=detail_inputs,
            outputs=[detail_plot, detail_summary, detail_coalitions],
        )
    return dashboard


ACTIVE_CSS = CSS + EMBED_ONLY_CSS
demo = build_app()

if __name__ == "__main__":
    launch_kwargs = {}
    if LAUNCH_ACCEPTS_PAGE_ASSETS:
        launch_kwargs.update(css=ACTIVE_CSS, js=FORCE_LIGHT_MODE_JS)
    demo.launch(**launch_kwargs)
