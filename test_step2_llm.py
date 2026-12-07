import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from step2_llm import analyze_policy_candidates


class AnalyzePolicyCandidatesTests(unittest.TestCase):
    def test_excludes_non_policy_investment_biography_before_llm_analysis(self) -> None:
        response = {
            "anti_pledging": {
                "prohibition_status": 0,
                "scope_object_score": 0,
                "wording_rigor_score": 0,
                "evidence": "",
                "citation_paragraphs": "",
            },
            "anti_hedging": {
                "prohibition_status": 0,
                "scope_object_score": 0,
                "wording_rigor_score": 0,
                "evidence": "",
                "citation_paragraphs": "",
            },
        }
        client = Mock()
        client.chat.completions.create.return_value = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content=json.dumps(response))
                )
            ],
            usage=None,
        )
        biography = (
            "Managing partner at a hedge fund with extensive investment "
            "management experience."
        )

        analyze_policy_candidates(
            [{"categories": "anti-hedging related term", "paragraph": biography}],
            client,
            "fake-model",
        )

        messages = client.chat.completions.create.call_args.kwargs["messages"]
        self.assertNotIn(biography, messages[1]["content"])

    def test_rebuilds_invalid_model_evidence_from_cited_source(self) -> None:
        source = (
            "Directors and officers are prohibited from entering into or engaging "
            "in any financial transaction that is designed to reduce the financial "
            "risk associated with owning Abbott stock. These financial transactions "
            "include short sales and hedging transactions."
        )
        response = {
            "anti_pledging": {
                "prohibition_status": 0,
                "scope_object_score": 0,
                "wording_rigor_score": 0,
                "evidence": "",
                "citation_paragraphs": "",
            },
            "anti_hedging": {
                "prohibition_status": 2,
                "scope_object_score": 2,
                "wording_rigor_score": 2,
                "evidence": "A paraphrase that is not in the filing.",
                "citation_paragraphs": "1",
            },
        }
        client = Mock()
        client.chat.completions.create.return_value = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content=json.dumps(response))
                )
            ],
            usage=None,
        )

        result = analyze_policy_candidates(
            [{"categories": "anti-hedging related term", "paragraph": source}],
            client,
            "fake-model",
        )

        client.chat.completions.create.assert_called_once()
        self.assertEqual(result["anti_hedging"]["evidence"], source)
        self.assertEqual(result["anti_hedging"]["citation_paragraphs"], "1")

    def test_completes_open_exception_clause_from_later_policy_paragraph(self) -> None:
        response = {
            "anti_pledging": {
                "prohibition_status": 2,
                "scope_object_score": 2,
                "wording_rigor_score": 2,
                "evidence": (
                    "Directors and officers are prohibited from holding Abbott "
                    "stock in a margin account, pledging Abbott stock, or otherwise "
                    "securing any of their obligations by assigning Abbott stock "
                    "as collateral. The Compensation Committee, or its delegate, "
                    "may grant an exception provided that:"
                ),
                "citation_paragraphs": "1",
            },
            "anti_hedging": {
                "prohibition_status": 0,
                "scope_object_score": 0,
                "wording_rigor_score": 0,
                "evidence": "",
                "citation_paragraphs": "",
            },
        }
        paragraphs = [
            {
                "categories": "anti-pledging related term",
                "paragraph": (
                    "Directors and officers are prohibited from holding Abbott "
                    "stock in a margin account, pledging Abbott stock, or otherwise "
                    "securing any of their obligations by assigning Abbott stock "
                    "as collateral. The Compensation Committee, or its delegate, "
                    "may grant an exception provided that:"
                ),
            },
            {
                "categories": "anti-hedging related term",
                "paragraph": (
                    "Abbott's hedging policy prohibits directors and officers "
                    "from entering into financial transactions designed to reduce "
                    "the financial risk associated with owning Abbott stock."
                ),
            },
            {
                "categories": "anti-pledging related term",
                "paragraph": (
                    "Abbott's pledging policy prohibits directors and officers "
                    "from holding Abbott shares in a margin account, pledging "
                    "Abbott shares, or securing obligations by assigning Abbott "
                    "shares as collateral unless granted an exception by the "
                    "Compensation Committee."
                ),
            },
        ]
        client = Mock()
        client.chat.completions.create.return_value = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content=json.dumps(response))
                )
            ],
            usage=None,
        )

        result = analyze_policy_candidates(paragraphs, client, "fake-model")

        self.assertEqual(result["anti_pledging"]["citation_paragraphs"], "1, 3")
        self.assertEqual(result["anti_pledging"]["prohibition_status"], 2)
        self.assertNotIn("provided that:", result["anti_pledging"]["evidence"])
        self.assertIn(
            "unless granted an exception by the Compensation Committee.",
            result["anti_pledging"]["evidence"],
        )


if __name__ == "__main__":
    unittest.main()
