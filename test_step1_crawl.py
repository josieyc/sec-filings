import unittest

from config import POLICY_BODY_VERB_SIGNAL, POLICY_SIGNAL, TERM_PATTERNS
from step1_crawl import _is_page_furniture, find_policy_paragraphs


class ContinuedParagraphTests(unittest.TestCase):
    def test_joins_mid_sentence_fragments_across_page_furniture(self) -> None:
        html = """
        <h2>Anti-Hedging and Anti-Pledging Policies</h2>
        <p>We prohibit engaging in hedging or pledging transactions with</p>
        <p>45</p>
        <p>Table of Contents</p>
        <p>respect to our common stock.</p>
        """

        paragraphs = find_policy_paragraphs(html)

        self.assertEqual(len(paragraphs), 1)
        self.assertEqual(
            paragraphs[0]["paragraph"],
            "We prohibit engaging in hedging or pledging transactions with "
            "respect to our common stock.",
        )

    def test_joins_uppercase_legal_citation_fragment_and_keeps_later_exception(self) -> None:
        html = """
        <p>Persons subject to Section 16 of the Securities Exchange</p>
        <p>Act of 1934, as amended (the "Exchange Act"), are prohibited from
        holding Ampco securities in margin accounts unless</p>
        <p>the General Counsel grants prior written approval.</p>
        """

        paragraphs = find_policy_paragraphs(html)

        self.assertEqual(len(paragraphs), 1)
        self.assertEqual(
            paragraphs[0]["paragraph"],
            "Persons subject to Section 16 of the Securities Exchange "
            'Act of 1934, as amended (the "Exchange Act"), are prohibited from '
            "holding Ampco securities in margin accounts unless the General "
            "Counsel grants prior written approval.",
        )

    def test_does_not_join_a_list_item_to_an_unfinished_paragraph(self) -> None:
        html = """
        <p>Company policy prohibits hedging with</p>
        <p>(a) transactions approved in advance by the General Counsel.</p>
        """

        paragraphs = find_policy_paragraphs(html)

        self.assertEqual(len(paragraphs), 1)
        self.assertNotIn("(a)", paragraphs[0]["paragraph"])

    def test_does_not_join_a_title_case_heading_to_an_unfinished_paragraph(self) -> None:
        html = """
        <p>Company policy prohibits hedging with</p>
        <p>Restricted Stock Transactions</p>
        """

        paragraphs = find_policy_paragraphs(html)

        self.assertEqual(len(paragraphs), 1)
        self.assertNotIn("Restricted Stock Transactions", paragraphs[0]["paragraph"])

    def test_joins_possessive_split_across_table_rows(self) -> None:
        html = """
        <table>
          <tr><td>557,131 shares are held pursuant to a shareholder's</td></tr>
          <tr><td>agreement among Mr. Hess and a sibling. These shares have
          been pledged by certain trusts.</td></tr>
        </table>
        """

        paragraphs = find_policy_paragraphs(html)

        self.assertEqual(len(paragraphs), 1)
        self.assertIn(
            "pursuant to a shareholder's agreement among Mr. Hess",
            paragraphs[0]["paragraph"],
        )
        self.assertIn("These shares have been pledged", paragraphs[0]["paragraph"])

    def test_preserves_policy_scope_for_html_list_items(self) -> None:
        scope = (
            "Our directors and officers are prohibited from engaging in the "
            "following transactions:"
        )
        html = f"""
        <p>{scope}</p>
        <ul>
          <li>selling short, including short sales against the box;</li>
          <li>buying or selling put or call options; or</li>
          <li>purchasing financial instruments that hedge or offset any
          decrease in the market value of Company securities.</li>
        </ul>
        """

        paragraphs = find_policy_paragraphs(html)

        self.assertEqual(len(paragraphs), 3)
        self.assertTrue(all(item["paragraph"].startswith(scope) for item in paragraphs))

    def test_labels_rows_under_a_single_governance_column_header(self) -> None:
        html = """
        <table>
          <tr><th>What We Don't Do</th></tr>
          <tr><td>Permit hedging or other forms of speculative transactions
          by employees or directors</td></tr>
          <tr><td>Permit pledging by employees or directors</td></tr>
        </table>
        """

        paragraphs = find_policy_paragraphs(html)

        self.assertEqual(len(paragraphs), 2)
        self.assertTrue(
            all(
                item["paragraph"].startswith("What We Don't Do: Permit")
                for item in paragraphs
            )
        )

    def test_attaches_nonstandard_external_header_and_removes_x_icon(self) -> None:
        html = """
        <div>Prohibited Transactions</div>
        <table>
          <tr>
            <td>X</td>
            <td>Allow hedging or pledging of our securities</td>
          </tr>
        </table>
        """

        paragraphs = find_policy_paragraphs(html)

        self.assertEqual(len(paragraphs), 1)
        self.assertEqual(
            paragraphs[0]["paragraph"],
            "What We Don't Do: Allow hedging or pledging of our securities",
        )

    def test_labels_x_marked_permit_text_without_a_recoverable_table_header(self) -> None:
        cases = (
            (
                "<p>X | Allow hedging or pledging of our securities</p>",
                "What We Don't Do: Allow hedging or pledging of our securities",
            ),
            (
                "<p>Review compensation risk; X Option repricing; X Allow "
                "hedging or pledging of our securities; X Provide perquisites</p>",
                "What We Don't Do: Allow hedging or pledging of our securities",
            ),
        )
        for html, expected in cases:
            with self.subTest(html=html):
                paragraphs = find_policy_paragraphs(html)

                self.assertEqual(len(paragraphs), 1)
                self.assertIn(expected, paragraphs[0]["paragraph"])
                self.assertNotRegex(
                    paragraphs[0]["paragraph"], r"\bX\s*(?:\|\s*)?Allow"
                )

    def test_carries_a_restriction_intro_to_each_pseudo_list_table_row(self) -> None:
        scope = (
            "Directors and officers are prohibited from engaging in the "
            "following transactions:"
        )
        item_rows = """
          <tr><td>Trading in puts, calls, covered calls, or other derivative
          products involving Company securities.</td></tr>
          <tr><td>Engaging in any hedging transaction with respect to Company
          securities.</td></tr>
          <tr><td>Holding Company securities in a margin account or pledging
          Company securities as collateral for a loan.</td></tr>
        """
        for html in (
            f"<p>{scope}</p><table>{item_rows}</table>",
            f"<table><tr><td>{scope}</td></tr>{item_rows}</table>",
        ):
            with self.subTest(html=html):
                paragraphs = find_policy_paragraphs(html)

                self.assertEqual(len(paragraphs), 3)
                self.assertTrue(
                    all(item["paragraph"].startswith(scope) for item in paragraphs)
                )

    def test_keeps_a_provided_that_intro_even_without_a_policy_verb(self) -> None:
        scope = "The Committee may grant an exception provided that:"
        paragraphs = find_policy_paragraphs(
            f"<p>{scope}</p><ul><li>pledging is disclosed in advance.</li></ul>"
        )

        self.assertEqual(len(paragraphs), 1)
        self.assertTrue(paragraphs[0]["paragraph"].startswith(scope))

    def test_governance_table_rows_keep_column_labels_and_cell_boundaries(self) -> None:
        html = """
        <table>
          <tr><td><b>What We Do</b></td><td><b>What We Don't Do</b></td></tr>
          <tr>
            <td>Mandate meaningful stock ownership requirements</td>
            <td>Permit directors or officers to hedge or pledge company stock</td>
          </tr>
        </table>
        """

        paragraphs = find_policy_paragraphs(html)

        self.assertEqual(len(paragraphs), 1)
        self.assertEqual(
            paragraphs[0]["paragraph"],
            "What We Do: Mandate meaningful stock ownership requirements | "
            "What We Don't Do: Permit directors or officers to hedge or pledge "
            "company stock",
        )

    def test_governance_table_headers_survive_blank_spacer_cells(self) -> None:
        html = """
        <table>
          <tr><td>What We Do:</td><td></td><td>What We Don't Do:</td></tr>
          <tr>
            <td>Conduct an annual review of our compensation strategy</td>
            <td></td>
            <td>Allow our executives to hedge company shares</td>
          </tr>
        </table>
        """

        paragraphs = find_policy_paragraphs(html)

        self.assertEqual(len(paragraphs), 1)
        self.assertEqual(
            paragraphs[0]["paragraph"],
            "What We Do: Conduct an annual review of our compensation strategy | "
            "What We Don't Do: Allow our executives to hedge company shares",
        )

    def test_governance_headers_align_when_icon_column_changes_cell_count(self) -> None:
        html = """
        <table>
          <tr><td>What We Do</td><td></td><td>What We Don't Do</td></tr>
          <tr>
            <td>✓</td>
            <td>Conduct an annual review of compensation</td>
            <td></td>
            <td>Allow our executives to hedge company shares</td>
          </tr>
        </table>
        """

        paragraphs = find_policy_paragraphs(html)

        self.assertEqual(len(paragraphs), 1)
        self.assertEqual(
            paragraphs[0]["paragraph"],
            "✓ | What We Do: Conduct an annual review of compensation | "
            "What We Don't Do: Allow our executives to hedge company shares",
        )

    def test_governance_headers_follow_colspans_across_icon_columns(self) -> None:
        html = """
        <table>
          <tr>
            <th colspan="2">What We Do:</th>
            <th colspan="2">What We Don’t Do:</th>
          </tr>
          <tr>
            <td>þ</td>
            <td>We have double-trigger equity vesting for NEO awards</td>
            <td>x</td>
            <td>We don’t allow hedging of Company stock</td>
          </tr>
        </table>
        """

        paragraphs = find_policy_paragraphs(html)

        self.assertEqual(len(paragraphs), 1)
        self.assertEqual(
            paragraphs[0]["paragraph"],
            "þ | What We Do: We have double-trigger equity vesting for NEO awards "
            "| x | What We Don’t Do: We don’t allow hedging of Company stock",
        )

    def test_prohibition_text_is_not_labeled_as_what_we_dont_do(self) -> None:
        html = """
        <table>
          <tr><td>What We Do</td><td>What We Don't Do</td></tr>
          <tr>
            <td></td>
            <td>Prohibition on speculative and hedging transactions</td>
          </tr>
        </table>
        """

        paragraphs = find_policy_paragraphs(html)

        self.assertEqual(len(paragraphs), 1)
        self.assertEqual(
            paragraphs[0]["paragraph"],
            "What We Do: Prohibition on speculative and hedging transactions",
        )

    def test_decodes_wingdings_check_and_cross_marks(self) -> None:
        html = """
        <p><font face="Wingdings">ü</font> Do not permit pledging of Company securities.</p>
        <p><span style="font-family: Wingdings">û</span> Allow hedging.</p>
        <div style="font-family: Wingdings">ü</div>
        <p>ü Do not permit pledging of Company securities.</p>
        """

        paragraphs = find_policy_paragraphs(html)
        texts = [paragraph["paragraph"] for paragraph in paragraphs]

        self.assertEqual(len(paragraphs), 3)
        self.assertTrue(any("✓ Do not permit" in text for text in texts))
        self.assertTrue(any("✗ Allow hedging" in text for text in texts))
        self.assertTrue(any("ü Do not permit" in text for text in texts))
        self.assertFalse(any("û" in text for text in texts))

    def test_removes_cross_mark_redundant_with_no_hedging_policy_label(self) -> None:
        html = (
            "<table><tr><td><font face=\"Wingdings\">û</font></td><td></td>"
            "<td>No-hedging policy: We prohibit our directors from hedging "
            "company shares.</td></tr></table>"
        )

        paragraphs = find_policy_paragraphs(html)

        self.assertEqual(len(paragraphs), 1)
        self.assertTrue(paragraphs[0]["paragraph"].startswith("No-hedging policy:"))
        self.assertNotIn("✗", paragraphs[0]["paragraph"])

    def test_labels_unheaded_permit_hedging_or_pledging_entries(self) -> None:
        for text in (
            "Permit directors or officers to hedge or pledge company stock",
            (
                "Permit hedging or other forms of speculative transactions "
                "by employees or directors"
            ),
            "Permit pledging by employees or directors",
            (
                "Permit Hedging Transactions or Short Sales by the Management "
                "Executive Committee or Directors: Our executives and directors "
                "are not permitted to engage in speculative transactions."
            ),
        ):
            with self.subTest(text=text):
                paragraphs = find_policy_paragraphs(f"<p>{text}</p>")

                self.assertEqual(len(paragraphs), 1)
                self.assertTrue(
                    paragraphs[0]["paragraph"].startswith("What We Don't Do: ")
                )

    def test_joins_sentence_fragments_across_page_number_and_contents_header(self) -> None:
        html = """
        <p><b>Anti-Hedging and Anti-Pledging Policies</b></p>
        <p>An important part of the insider trading policy prohibits hedging.
        The Company discourages its directors,</p>
        <p>45</p>
        <p>Table of Contents</p>
        <p>officers and employees from engaging in short-term speculative trading.</p>
        """

        paragraphs = find_policy_paragraphs(html)

        self.assertTrue(
            any(
                "The Company discourages its directors, officers and employees "
                "from engaging in short-term speculative trading."
                in paragraph["paragraph"]
                for paragraph in paragraphs
            )
        )

    def test_joins_continuations_across_table_rows_and_empty_leading_cells(self) -> None:
        cases = (
            (
                "<tr><td>These</td></tr>"
                "<tr><td></td><td>amounts include restricted stock. "
                "The insider trading policy prohibits directors from hedging.</td></tr>",
                "These amounts include restricted stock.",
            ),
            (
                "<tr><td>For accounts of</td></tr>"
                "<tr><td></td><td>individuals, as follows: "
                "the policy prohibits directors from pledging company shares.</td></tr>",
                "For accounts of individuals, as follows:",
            ),
        )

        for rows, expected_start in cases:
            with self.subTest(expected_start=expected_start):
                paragraphs = find_policy_paragraphs(f"<table>{rows}</table>")

                self.assertEqual(len(paragraphs), 1)
                self.assertTrue(
                    paragraphs[0]["paragraph"].startswith(expected_start),
                    paragraphs[0]["paragraph"],
                )
                self.assertNotIn("| ", paragraphs[0]["paragraph"][:5])

    def test_joins_incomplete_policy_sentence_across_table_rows(self) -> None:
        first = (
            "Our insider trading policy prohibits our officers from engaging "
            "in hedging or pledging transactions with"
        )
        second = (
            "respect to our common stock and none of our NEOs has hedged or "
            "pledged shares."
        )
        html = (
            "<table><tr><td>"
            + first
            + "</td></tr><tr><td>"
            + second
            + "</td></tr></table>"
        )

        paragraphs = find_policy_paragraphs(html)

        self.assertEqual(len(paragraphs), 1)
        self.assertEqual(paragraphs[0]["paragraph"], f"{first} {second}")

    def test_coalesces_adjacent_candidate_fragments_when_tags_block_raw_merge(self) -> None:
        first = (
            "Our insider trading policy prohibits our officers from engaging "
            "in hedging or pledging transactions with"
        )
        second = (
            "respect to our common stock and none of our NEOs has hedged or "
            "pledged shares."
        )
        html = f"<dl><dt>{first}</dt><dd>{second}</dd></dl>"

        paragraphs = find_policy_paragraphs(html)

        self.assertEqual(len(paragraphs), 1)
        self.assertEqual(paragraphs[0]["paragraph"], f"{first} {second}")

    def test_joins_bold_fragments_that_are_policy_sentence_continuations(self) -> None:
        html = """
        <p><b>Our insider trading policy prohibits our officers from engaging
        in hedging or pledging transactions with</b></p>
        <p><b>respect to our common stock and none of our NEOs has hedged
        or pledged shares.</b></p>
        """

        paragraphs = find_policy_paragraphs(html)

        self.assertEqual(len(paragraphs), 1)
        self.assertIn(
            "transactions with respect to our common stock",
            paragraphs[0]["paragraph"],
        )

    def test_joins_page_fragments_after_proxy_headers_and_short_page_numbers(self) -> None:
        for header in (
            "Proxy Statement | 31",
            "- 31 -",
            "ACME CORPORATION",
        ):
            with self.subTest(header=header):
                html = (
                    "<p>The Company prohibits hedging with</p>"
                    f"<p>{header}</p>"
                    "<p>Mr. Smith's account.</p>"
                )

                paragraphs = find_policy_paragraphs(html)

                self.assertEqual(len(paragraphs), 1)
                self.assertEqual(
                    paragraphs[0]["paragraph"],
                    "The Company prohibits hedging with Mr. Smith's account.",
                )

    def test_short_toc_lines_ending_in_a_page_number_are_page_furniture(self) -> None:
        for line in (
            "Prohibition on Hedging and Pledging 53",
            "Insider Trading Policy; Prohibition on Hedging and Pledging 73",
            "Policy on Pledging 26",
            "Policy on Hedging and Pledging 92",
        ):
            with self.subTest(line=line):
                self.assertTrue(_is_page_furniture(line))

        self.assertFalse(_is_page_furniture("The Company prohibits hedging. 53"))

    def test_does_not_join_uppercase_continuation_after_complete_word(self) -> None:
        html = """
        <p>The Company prohibits hedging generally</p>
        <p>Proxy Statement | 31</p>
        <p>Mr. Smith receives compensation.</p>
        """

        paragraphs = find_policy_paragraphs(html)

        self.assertEqual(
            [paragraph["paragraph"] for paragraph in paragraphs],
            ["The Company prohibits hedging generally"],
        )

    def test_page_artifacts_still_end_inherited_policy_context(self) -> None:
        html = """
        <h2>Anti-Hedging Policy</h2>
        <p>The Company prohibits hedging.</p>
        <p>45</p>
        <p>Table of Contents</p>
        <p>Our directors receive cash compensation for their service.</p>
        """

        paragraphs = find_policy_paragraphs(html)

        self.assertEqual(
            [paragraph["paragraph"] for paragraph in paragraphs],
            ["The Company prohibits hedging."],
        )

    def test_short_unrelated_question_resets_inherited_policy_context(self) -> None:
        html = """
        <h2>Anti-Hedging Policy</h2>
        <p>The Company prohibits hedging.</p>
        <p>How does the Compensation Committee review awards?</p>
        <p>The committee meets four times each year.</p>
        """

        paragraphs = find_policy_paragraphs(html)

        self.assertEqual(
            [paragraph["paragraph"] for paragraph in paragraphs],
            ["The Company prohibits hedging."],
        )

    def test_excludes_award_transfer_restrictions_but_keeps_insider_policy(self) -> None:
        html = """
        <h2>Equity Incentive Plan</h2>
        <p>(i) Restricted Stock Units may not be sold, transferred, pledged,
        assigned or otherwise alienated or hypothecated.</p>
        <p>(c) No Grantee shall, without the written consent of the Company,
        pledge, encumber, create a security interest in or lien on the Shares.</p>
        <p>Directors and officers are prohibited from pledging company shares.</p>
        """

        paragraphs = find_policy_paragraphs(html)

        self.assertEqual(
            [paragraph["paragraph"] for paragraph in paragraphs],
            ["Directors and officers are prohibited from pledging company shares."],
        )

    def test_ownership_policy_restriction_phrasings_are_candidates(self) -> None:
        examples = (
            "The insider trading policy prohibits pledging company shares.",
            "The stock ownership guideline bans hedging company shares.",
            "The equity ownership guideline forbids pledging company shares.",
            "The insider trading policy does not allow hedging company shares.",
            "The stock ownership guideline does not allow pledging company shares.",
            "The stock ownership guidelines do not allow pledging company shares.",
            "The equity ownership guideline does not allow hedging company shares.",
            "The equity ownership guidelines do not allow hedging company shares.",
            "The stock ownership guideline discourages hedging company shares.",
        )

        for example in examples:
            with self.subTest(example=example):
                paragraphs = find_policy_paragraphs(f"<p>{example}</p>")
                self.assertEqual(len(paragraphs), 1)
                self.assertEqual(paragraphs[0]["paragraph"], example)
                self.assertEqual(
                    paragraphs[0]["policy_signal"],
                    "Possible policy or restriction; manual review required",
                )

    def test_removed_false_positive_terms_and_white_collar_exclusion(self) -> None:
        anti_pledging = TERM_PATTERNS["anti-pledging related term"]
        anti_hedging = TERM_PATTERNS["anti-hedging related term"]

        self.assertIsNone(anti_pledging.search("hypothecating company shares"))
        for text in (
            "short-selling company shares",
            "derivative securities",
            "derivative transactions",
            "derivative instruments",
            "white collar employees",
            "White-Collar adjustment table",
        ):
            with self.subTest(text=text):
                self.assertIsNone(anti_hedging.search(text))
        self.assertIsNotNone(anti_hedging.search("zero-cost collars"))

    def test_excludes_share_pledge_amount_footnotes_without_policy_language(self) -> None:
        footnotes = (
            "(9) | Includes the following total amount of shares pledged as "
            "security: 1,167,088 shares of Class A Common Stock and 41,176 "
            "shares of Class B Common Stock.",
            "Includes 1,144,913 shares of Class A Common Stock pledged as "
            "security.",
        )

        for footnote in footnotes:
            with self.subTest(footnote=footnote):
                self.assertEqual(find_policy_paragraphs(f"<p>{footnote}</p>"), [])

    def test_excludes_non_policy_financial_and_corporate_disclosures(self) -> None:
        noise_paragraphs = (
            "The Finance Committee reviews financial hedging programs and "
            "investment and borrowing programs.",
            "The Committee reviews policies relating to interest rates, "
            "commodity hedging, and currency hedging.",
            "ASC 815, Derivatives and Hedging governs the accounting treatment "
            "of warrants.",
            "Requirements for Stockholder Proposals require disclosure of "
            "ownership or voting interests, including derivatives and hedges.",
            "As to the stockholder giving notice, the beneficial owner reports "
            "transactions that hedge or mitigate the economic effect of "
            "derivative instruments.",
            "All other ownership interests of such stockholder include "
            "derivatives, hedged positions, and other voting interests.",
            "Restricted Share Unit accounts are bookkeeping entries and no "
            "obligation under the Plan is secured by any pledge of corporate "
            "property.",
            "The stock option plan permits shares purchased on exercise to be "
            "pledged as collateral to pay the purchase price.",
            "During the restriction period, the recipient may not sell, "
            "transfer, or pledge Restricted Stock.",
            "Shares of Restricted Stock granted may not be sold, transferred, "
            "pledged, assigned, exchanged, or otherwise alienated.",
            "The Company is not aware of any arrangements, including any "
            "pledge of securities, that may result in a change in control.",
            "No shares have been pledged as security.",
            "The Security Agreement secures redemption obligations with "
            "Rockstar patents serving as collateral.",
            "Credit is extended to customers and, in general, collateral is "
            "not required for accounts receivable.",
        )

        for paragraph in noise_paragraphs:
            with self.subTest(paragraph=paragraph):
                self.assertEqual(
                    find_policy_paragraphs(f"<p>{paragraph}</p>"), []
                )

    def test_keeps_pledge_oversight_discussion_with_equity_award_context(self) -> None:
        paragraph = (
            "The Compensation Committee periodically reviews the pledging of "
            "shares by the Chairman and reports to the Board. He has not sold "
            "shares other than to cover taxes on vested restricted stock units. "
            "His pledging actions are not designed to shift or hedge any "
            "economic risk associated with his ownership of the Company's "
            "shares."
        )

        candidates = find_policy_paragraphs(f"<p>{paragraph}</p>")

        self.assertEqual(len(candidates), 1)
        self.assertEqual(
            candidates[0]["categories"],
            "anti-pledging related term；anti-hedging related term",
        )

    def test_keeps_company_ownership_policy_with_rsu_language(self) -> None:
        paragraph = (
            "Shares used in fulfillment of the stock ownership guidelines may "
            "not be pledged. Vested but mandatorily deferred RSUs may not be "
            "pledged."
        )

        candidates = find_policy_paragraphs(f"<p>{paragraph}</p>")

        self.assertEqual(len(candidates), 1)
        self.assertEqual(
            candidates[0]["categories"],
            "anti-pledging related term",
        )

    def test_keeps_an_adopted_policy_near_corporate_hedging_context(self) -> None:
        paragraph = (
            "The insider trading policy prohibits directors from hedging "
            "Company stock. The Finance Committee reviews interest rate "
            "hedging programs."
        )

        candidates = find_policy_paragraphs(f"<p>{paragraph}</p>")

        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["categories"], "anti-hedging related term")

    def test_labels_quoted_call_option_policy_as_hedging_and_pledging(self) -> None:
        paragraph = (
            "The policy prohibits officers from buying any "
            "\u201cput\u201d or \u201ccall\u201d options on company stock. "
            "Officers may not pledge company stock as collateral for loans."
        )

        candidates = find_policy_paragraphs(f"<p>{paragraph}</p>")

        self.assertEqual(len(candidates), 1)
        self.assertEqual(
            candidates[0]["categories"],
            "anti-pledging related term；anti-hedging related term",
        )

    def test_captures_short_term_options_policy_and_distinct_pledge_rule(self) -> None:
        html = """
        <p>Pursuant to the securities trading policy, directors are prohibited
        from short-term trading and option transactions in Company stock.
        They cannot enter into any “put” or “call” options or buy or sell
        derivatives on Company stock.</p>
        <p>Officers are similarly prohibited from option transactions and
        cannot enter into “put” or “call” options. The policy does not permit
        officers to pledge Company stock as collateral for loans.</p>
        """

        candidates = find_policy_paragraphs(html)

        self.assertEqual(
            [candidate["categories"] for candidate in candidates],
            [
                "anti-hedging related term",
                "anti-pledging related term；anti-hedging related term",
            ],
        )

    def test_recognizes_comma_listed_options_and_sell_shares_short(self) -> None:
        anti_hedging = TERM_PATTERNS["anti-hedging related term"]

        for text in (
            "puts, calls",
            "put, call",
            "puts and calls",
            "put or call",
            '"put" or "call" options',
            "\u201cput\u201d or \u201ccall\u201d options",
            "sell securities short",
            "selling common stock short",
            "selling any of the shares short",
        ):
            with self.subTest(text=text):
                self.assertIsNotNone(anti_hedging.search(text))

        for text in (
            "short-selling company shares",
            "derivative securities under ASC 815",
            "PwC audit fees for derivative transactions",
        ):
            with self.subTest(text=text):
                self.assertIsNone(anti_hedging.search(text))

        for sentence in (
            "The policy prohibits transactions in puts, calls.",
            "The policy prohibits selling shares short.",
        ):
            with self.subTest(sentence=sentence):
                self.assertEqual(len(find_policy_paragraphs(f"<p>{sentence}</p>")), 1)

    def test_policy_signals_include_added_verbs_and_negations(self) -> None:
        for phrase in ("forbids", "discourages", "does not allow", "does not permit"):
            with self.subTest(phrase=phrase):
                self.assertIsNotNone(POLICY_SIGNAL.search(phrase))
                self.assertIsNotNone(POLICY_BODY_VERB_SIGNAL.search(phrase))

    def test_plan_specific_pledge_restrictions_are_excluded(self) -> None:
        for sentence in (
            "Shares may not be pledged under the plan.",
            "The participant has no right under the plan to pledge shares.",
        ):
            with self.subTest(sentence=sentence):
                self.assertEqual(find_policy_paragraphs(f"<p>{sentence}</p>"), [])

    def test_climate_pledge_and_asset_disposition_boilerplate_are_excluded(self) -> None:
        for paragraph in (
            "Act on Climate Pledge for climate change.",
            (
                "Disposition of Assets. Any sale, lease, transfer, exchange, "
                "mortgage, pledge or other disposition of assets."
            ),
        ):
            with self.subTest(paragraph=paragraph):
                self.assertEqual(find_policy_paragraphs(f"<p>{paragraph}</p>"), [])

    def test_excludes_investment_biographies_and_charitable_pledges(self) -> None:
        unrelated_paragraphs = (
            (
                "Ms. Smith was a managing partner at a hedge fund and has "
                "extensive investment management experience."
            ),
            "The company may make charitable contributions or pledges.",
            (
                "The company formed a university partnership and pledged a "
                "donation to support research."
            ),
        )

        for paragraph in unrelated_paragraphs:
            with self.subTest(paragraph=paragraph):
                self.assertEqual(find_policy_paragraphs(f"<p>{paragraph}</p>"), [])

        policy_paragraph = (
            "The company's hedging policy prohibits directors from transactions "
            "that reduce ownership risk; she previously managed a hedge fund."
        )
        self.assertEqual(
            [item["paragraph"] for item in find_policy_paragraphs(
                f"<p>{policy_paragraph}</p>"
            )],
            [policy_paragraph],
        )

    def test_policy_headings_keep_their_classification_for_following_text(self) -> None:
        headings = {
            "Hedging Policy": (
                "Directors and officers may not enter transactions that reduce "
                "the risks of owning company stock.",
                {"anti-hedging related term"},
            ),
            "Policy on Pledging": (
                "Directors and officers may not use company shares as security "
                "for personal loans.",
                {"anti-pledging related term"},
            ),
            "Hedging and Pledging Policy": (
                "Directors and officers may not use company shares as collateral "
                "or enter hedging transactions that reduce ownership risk.",
                set(TERM_PATTERNS),
            ),
            "PROHIBITION ON HEDGING AND PLEDGING": (
                "Directors and officers may not use company shares as collateral "
                "or enter hedging transactions that reduce ownership risk.",
                set(TERM_PATTERNS),
            ),
        }

        for heading, (body, expected_categories) in headings.items():
            with self.subTest(heading=heading):
                for heading_markup in (f"<h2>{heading}</h2>", f"<p><b>{heading}</b></p>"):
                    with self.subTest(heading_markup=heading_markup):
                        html = f"{heading_markup}<p>{body}</p>"
                        paragraphs = find_policy_paragraphs(html)

                        self.assertEqual(
                            [item["paragraph"] for item in paragraphs],
                            [body],
                        )
                        self.assertEqual(
                            set(paragraphs[0]["categories"].split("；")),
                            expected_categories,
                        )

    def test_explicit_paragraph_terms_override_joint_heading_categories(self) -> None:
        html = """
        <h2>Hedging and Pledging Policy</h2>
        <p>The Company prohibits directors from engaging in hedging transactions.</p>
        <p>The Company prohibits directors from pledging company shares.</p>
        <p>The Company prohibits directors from hedging or pledging company shares.</p>
        """

        paragraphs = find_policy_paragraphs(html)

        self.assertEqual(
            [paragraph["categories"] for paragraph in paragraphs],
            [
                "anti-hedging related term",
                "anti-pledging related term",
                "anti-pledging related term；anti-hedging related term",
            ],
        )


if __name__ == "__main__":
    unittest.main()
