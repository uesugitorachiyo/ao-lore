"""Synthetic regressions for verified, bounded document retrieval."""
from __future__ import annotations

import unittest

from ao_lore.benchmark import canonical_digest
from ao_lore.document_evidence_contracts import validate_workspace_document_query_readback
from ao_lore.document_evidence_query import DocumentEvidenceQueryError, query_workspace_documents
from tests.test_ao_lore_evidence_set_port import generation


def workspace(texts, *, restricted=False, stale=False):
    value = generation("placeholder")
    docs = []
    for i, text in enumerate(texts):
        key = f"entry-{i:04d}"
        doc = generation(text)["documents"][0]
        doc["document_id"] = doc["document_ir"]["document_id"] = key
        doc["source_id"] = f"source-{key}"
        doc["document_ir"]["source"]["resource"] = f"inbox/{key}.txt"
        doc["document_ir_digest"] = canonical_digest(doc["document_ir"])
        docs.append(doc)
    if restricted:
        docs[-1]["sensitivity"] = "restricted"
    if stale:
        docs[-1]["freshness_status"] = "stale"
    value["documents"] = docs
    del value["generation_digest"]
    value["generation_digest"] = canonical_digest(value)
    return value


def query(source, prompt, limit=5):
    result = query_workspace_documents(source, "sandbox", prompt, limit=limit)
    return validate_workspace_document_query_readback(result, generation=source, workspace_id="sandbox")


class DocumentRankingTests(unittest.TestCase):
    def test_last_document_is_searchable_up_to_the_generation_limit(self):
        for n in (63, 64, 65, 100, 1024):
            with self.subTest(documents=n):
                texts = ["General notes"] * (n-1) + ["Cobalt relay station opens at noon."]
                result = query(workspace(texts), "Cobalt relay")
                self.assertEqual("answer", result["outcome"])
                self.assertEqual([texts[-1]], [e["render_text"] for e in result["evidence"]])

    def test_invalid_generation_still_rejected(self):
        with self.assertRaises(DocumentEvidenceQueryError):
            query(workspace(["Cobalt relay"] * 1025), "Cobalt")

    def test_late_document_still_enforces_restriction_and_freshness(self):
        texts = ["Cobalt relay"] * 70 + ["Cobalt relay location"]
        hidden = query(workspace(texts, restricted=True), "Cobalt relay", limit=1)
        self.assertEqual(("refuse", []), (hidden["outcome"], hidden["evidence"]))
        old = query(workspace(texts, stale=True), "Cobalt relay", limit=1)
        self.assertEqual("investigate", old["outcome"])

    def test_current_correction_outranks_forward_and_proposal(self):
        texts = [
            "Archived copy for reference only. The radiology shifts begin at noon.",
            "Proposal only. The radiology shifts could begin at eight.",
            "Confirmed change. The radiology shift now begins at nine.",
        ]
        hit = query(workspace(texts), "When do the radiology shifts begin?")
        self.assertEqual(texts[-1], hit["evidence"][0]["render_text"])
        self.assertCountEqual(texts, [e["render_text"] for e in hit["evidence"]])

    def test_original_question_keeps_the_first_record_available(self):
        texts = ["Initial booking for the studio session was Tuesday.",
                 "Correction. The studio session is now Friday."]
        result = query(workspace(texts), "When was the original studio session?", limit=1)
        self.assertEqual(texts[0], result["evidence"][0]["render_text"])

    def test_inflections_do_not_bypass_restriction_or_invent_matches(self):
        result = query(workspace(["Canvas prints", "A private print"], restricted=True), "prints")
        self.assertEqual("restricted_evidence", result["reason_code"])
        result = query(workspace(["Revised today. New deliveries."]), "aqueduct")
        self.assertEqual("no_evidence", result["reason_code"])

    def test_excess_bytes_still_report_partial(self):
        result = query(workspace(["Juniper " + "石" * 7000, "Juniper"]), "Juniper")
        self.assertEqual("partial", result["outcome"])
        self.assertEqual(["Juniper"], [e["render_text"] for e in result["evidence"]])
