import unittest
from pathlib import Path

from analyzer.app.main import (
    ArabicRootEngine,
    LexiconRepository,
    RootRequest,
    expand_root_placeholders,
)


class LexiconResolutionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.engine = ArabicRootEngine()
        cls.lexicon = LexiconRepository(Path("lexicon.sqlite"))

    def resolve(self, word: str) -> str | None:
        analysis = self.engine.analyze(RootRequest(word=word))
        return self.lexicon.lookup_analysis(analysis).root

    def test_expands_camel_weak_placeholders(self) -> None:
        self.assertIn("قول", expand_root_placeholders("ق#ل"))
        self.assertIn("بيع", expand_root_placeholders("ب#ع"))
        self.assertIn("دعو", expand_root_placeholders("دع#"))
        self.assertIn("وعد", expand_root_placeholders("#عد"))

    def test_resolves_common_weak_verbs_to_lexicon_roots(self) -> None:
        expected_roots = {
            "قال": "قول",
            "باع": "بيع",
            "سار": "سير",
            "دعا": "دعو",
            "رمى": "رمى",
            "خاف": "خوف",
            "قام": "قوم",
            "كان": "كون",
            "وجد": "وجد",
            "وعد": "وعد",
            "وصل": "وصل",
            "وقى": "وقى",
        }

        for word, expected_root in expected_roots.items():
            with self.subTest(word=word):
                self.assertEqual(self.resolve(word), expected_root)

    def test_placeholder_resolution_also_handles_hamzated_roots(self) -> None:
        self.assertEqual(self.resolve("أكل"), "اكل")
        self.assertEqual(self.resolve("يئس"), "يأس")


if __name__ == "__main__":
    unittest.main()
