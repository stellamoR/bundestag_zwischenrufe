import runpy
import unittest
from pathlib import Path

PARSER = runpy.run_path(str(Path(__file__).with_name("03_text_parsing.py")))


class InterruptionAnnotationsTest(unittest.TestCase):
    def setUp(self):
        names = {
            "Lisa Badum": {"GRÜNE"},
            "Michael Kellner": {"GRÜNE"},
            "Fabian Fahl": {"DIE LINKE"},
            "Fritz Güntzler": {"CDU/CSU"},
        }
        self.resolver = PARSER["MemberResolver"](names, names)

    def comments(self, source):
        return [
            (row["commentator"]["name"], row["text"])
            for row in PARSER["comments_from_text"](source, self.resolver)
        ]

    def test_missing_party_bracket_after_applause(self):
        source = "(Beifall bei der SPD – Lisa Badum [GRÜNE: Gute Idee!)"
        self.assertIn(("Lisa Badum", "Gute Idee!"), self.comments(source))

    def test_repair_name_only_annotation_without_counting_it_twice(self):
        source = "(Beifall bei der LINKEN – Zuruf der Abg. Lisa Badum [GRÜNE)"
        self.assertEqual(self.comments(source).count(("Lisa Badum", "")), 1)
        self.assertEqual(
            self.comments("Beifall bei der LINKEN. " + source).count(("Lisa Badum", "")), 1
        )

    def test_unquoted_countercall_in_mixed_annotation(self):
        source = (
            "(Michael Kellner [GRÜNE]: Genau! – Gegenruf der Abg. Lisa Badum [GRÜNE]"
            " – Fabian Fahl [DIE LINKE]: Schon klar!)"
        )
        self.assertCountEqual(
            self.comments(source),
            [("Michael Kellner", "Genau!"), ("Lisa Badum", ""), ("Fabian Fahl", "Schon klar!")],
        )

    def test_chair_direction_does_not_replace_the_caller(self):
        source = "(Lisa Badum [GRÜNE], an den Sitzungsvorstand gewandt: Das geht doch nicht!)"
        self.assertEqual(self.comments(source), [("Lisa Badum", "Das geht doch nicht!")])

    def test_previous_addressee_direction_does_not_hide_the_countercall(self):
        source = (
            "(Fritz Güntzler [CDU/CSU], an die Abg. Lisa Badum [GRÜNE] gewandt: Wunschvorstellung!"
            " – Gegenruf der Abg. Lisa Badum [GRÜNE]: Bei euch genauso!)"
        )
        self.assertEqual(self.comments(source), [("Lisa Badum", "Bei euch genauso!")])

    def test_linke_callers_in_old_and_new_spelling(self):
        for party in ("der LINKEN", "der Linken", "der\nLinken"):
            for source, quote in (
                (f"(Zuruf von {party}: Unglaublich!)", "Unglaublich!"),
                (f"(Zurufe von {party})", ""),
            ):
                rows = PARSER["comments_from_text"](source, self.resolver)
                self.assertEqual(
                    [(row["commentator"]["party"], row["text"]) for row in rows],
                    [("DIE LINKE", quote)],
                    source,
                )

    def test_quotes_about_the_linke_keep_their_wording_and_caller(self):
        source = "(Zuruf von der AfD: Das sagt die Fraktion der Linken!)"
        rows = PARSER["comments_from_text"](source, self.resolver)
        self.assertEqual(
            [(row["commentator"]["party"], row["text"]) for row in rows],
            [("AfD", "Das sagt die Fraktion der Linken!")],
        )

    def test_applause_of_the_linke_in_old_and_new_spelling(self):
        for party in ("der LINKEN", "der Linken", "der\nLinken"):
            applause = PARSER["applause_from_text"](f"(Beifall bei {party} und der SPD)")
            self.assertEqual((applause["DIE LINKE"], applause["SPD"]), (1, 1), party)


if __name__ == "__main__":
    unittest.main()
