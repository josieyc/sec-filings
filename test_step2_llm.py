import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from step2_llm import analyze_policy_candidates


class AnalyzePolicyCandidatesTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
