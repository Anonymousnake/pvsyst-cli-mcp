"""Cross-field regressions with short synthetic inputs."""

from dataclasses import replace
import unittest
from unittest.mock import patch

from pvsyst_auto import domain
from pvsyst_auto.intake import Document, inspect_documents
from pvsyst_auto.intake.pdf import PdfPageReport, PositionedCell, page_rows


class ClippingProofTests(unittest.TestCase):
    def test_missing_clipping_proof_precedes_verified_zero_in_either_order(self):
        channels = ("IL_Imax", "IL_Pmax")
        array = domain.IntervalSeries("EArray", "kWh", (0,), (12,))
        for first, second in (channels, channels[::-1]):
            contract = domain.OutputContract("2" * 64, ("EArray", first, second), "gregorian", 0, 3600, 1, False)
            zero = domain.IntervalSeries(first, "kWh", (0,), (0,))
            total = domain.LossObservation(first, 0, 12)
            observed = domain.IntervalReadback(contract.source_sha256, contract.sfi_variables, "gregorian",
                                               (array, zero), (total,))
            with self.assertRaisesRegex(ValueError, "required_channel_missing"):
                contract.validate(observed)
            complete = replace(observed, series=(*observed.series, replace(zero, variable=second)),
                               loss_totals=(total, replace(total, channel=second)))
            contract.validate(complete)
            self.assertTrue(all(loss.observed_zero for loss in complete.loss_totals))


class DocumentRegressionTests(unittest.TestCase):
    """Synthetic patterns only: BLIND-031/056/110/111/113/115/129/130/142, not historical packets."""

    def test_missing_stc_cell_cannot_borrow_a_sibling_or_noct_value(self):
        condition = "Front glass. STC 1000 W/m\u00b2, AM1.5, 25 \u00b0C."
        rows = ((condition, "A STC", "A NOCT", "B STC", "B NOCT"),
                ("Pmax", "", "0.308", "0.465", "0.331"), ("Voc [V]", "46", "38", "49", "41"),
                ("Units: Pmax=kW",))
        cells = tuple(PositionedCell(1, 100 * column, 12 * row, token)
                      for row, line in enumerate(rows, 1) for column, token in enumerate(line) if token)
        page = PdfPageReport(1, tuple(reversed(cells)), len(cells), 0, True)
        header, power, voltage, units = page_rows(page.cells)
        self.assertEqual([(cell.x, cell.value) for cell in power],
                         [(0, "Pmax"), (200, "0.308"), (300, "0.465"), (400, "0.331")])
        self.assertEqual((header[3].value, power[2].locator, units[0].value),
                         ("B STC", "page:1:x:300:y:24", "Units: Pmax=kW"))
        with patch("pvsyst_auto.intake.pdf.extract_pdf_pages", return_value=(page,)):
            inspection = inspect_documents("works", (Document("register.pdf", "pdf", "B", repr(rows).encode()),))
        self.assertFalse(inspection.batch.facts)
        self.assertIn("Pmax\t0.308\t0.465\t0.331", inspection.block_texts.values())
