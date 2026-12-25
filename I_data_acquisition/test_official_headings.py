import runpy
import unittest
from pathlib import Path


PARSER = runpy.run_path(str(Path(__file__).with_name("03_text_parsing.py")))


class OfficialHeadingTests(unittest.TestCase):
    def setUp(self):
        self.resolver = PARSER["MemberResolver"](["Jürgen Rüttgers"], {})
        self.heading = (
            "\nDr. Jürgen Rüttgers, Bundesminister für Bildung,\n"
            "Wissenschaft, Forschung und Technologie: Lieber Herr Kollege"
        )

    def test_wrapped_portfolio_matches_full_roster_name(self):
        headers = PARSER["find_speech_headers"](self.heading, self.resolver, [])
        self.assertEqual([header.name for header in headers], ["Jürgen Rüttgers"])

    def test_unverified_name_with_wrapped_portfolio_is_skipped(self):
        heading = self.heading.replace("Jürgen Rüttgers", "Unknown Person")
        self.assertEqual(PARSER["find_speech_headers"](heading, self.resolver, []), [])

    def test_legacy_official_heading_still_allows_non_member(self):
        heading = "\nUnknown Person, Bundesminister für Bildung: Guten Tag"
        headers = PARSER["find_speech_headers"](heading, self.resolver, [])
        self.assertEqual([header.name for header in headers], ["Unknown Person"])

    def test_verified_minister_without_bundestag_seat(self):
        heading = "\nKlara Geywitz, Bundesministerin für Wohnen, Stadtentwicklung und Bauwesen: Danke"
        headers = PARSER["find_speech_headers"](heading, self.resolver, [], "2022-01-12")
        self.assertEqual([(header.name, header.party) for header in headers], [("Klara Geywitz", "SPD")])
        self.assertEqual(PARSER["find_speech_headers"](heading, self.resolver, [], "1995-03-16"), [])

    def test_reported_speech_is_rejected_even_with_a_roster_match(self):
        heading = "\nJürgen Rüttgers, Bundesminister für Bildung, hat dazu gesagt: Nein."
        self.assertEqual(PARSER["find_speech_headers"](heading, self.resolver, []), [])

    def test_confirmed_print_errors_are_corrected_only_in_their_sitting(self):
        examples = [
            ("1993-01-22", "Josef Borchert", "Jochen Borchert", "Ernährung, Landwirtschaft und Forsten"),
            ("1993-11-23", "Jürgen Borchert", "Jochen Borchert", "Ernährung, Landwirtschaft und Forsten"),
            ("1995-04-26", "Dr. Jürgen Rütters", "Jürgen Rüttgers", "Bildung, Wissenschaft, Forschung und Technologie"),
        ]
        for sitting, printed, expected, portfolio in examples:
            with self.subTest(sitting=sitting):
                heading = f"\n{printed}, Bundesminister für {portfolio}: Danke."
                headers = PARSER["find_speech_headers"](heading, self.resolver, [], sitting)
                self.assertEqual([(header.name, header.party) for header in headers], [(expected, "CDU/CSU")])
                self.assertEqual(PARSER["find_speech_headers"](heading, self.resolver, [], "1991-01-01"), [])

    def test_kampeter_passage_stays_inside_current_speech(self):
        quote = "\nHerr Kampeter, Staatssekretär im Finanzministerium,\nhat dazu gesagt: Nicht mit uns!"
        headers = PARSER["find_speech_headers"](self.heading + quote, self.resolver, [], "2010-05-21")
        self.assertEqual([header.name for header in headers], ["Jürgen Rüttgers"])


class PresidencyHeadingTests(unittest.TestCase):
    def test_senior_presiding_officers_require_a_speaker_heading(self):
        resolver = PARSER["MemberResolver"]([], {})
        for title in ("Alterspräsident", "Alterspräsidentin"):
            with self.subTest(title=title):
                name = f"{title} Dr. Beispiel"
                text = f"\n{name}\nFortsetzung der Rede.\n{name}: Guten Tag."
                headers = PARSER["find_speech_headers"](text, resolver, [])
                self.assertEqual([(header.name, header.party) for header in headers], [(name, None)])


if __name__ == "__main__":
    unittest.main()
