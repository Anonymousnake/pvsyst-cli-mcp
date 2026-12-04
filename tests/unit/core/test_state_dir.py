"""Unit tests for PVSYST_STATE_DIR external state isolation and legacy compatibility."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pvsyst_auto.components.single_diode import synthesize_pan_from_datasheet
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.project import paths
from pvsyst_auto.project.synthesize import synthesize_project_and_variant
from pvsyst_auto.project.variants import VariantStore
from tests._fixtures import init_workspace, write_utf8_crlf


class StateDirIsolationTests(unittest.TestCase):
    def _write_sample_pan(self, ws: Path, name: str = "Sample_450W.PAN") -> None:
        txt, _ = synthesize_pan_from_datasheet(
            manufacturer="StateLab",
            model="Mod450",
            pnom_w=450.0,
            isc_a=11.4,
            voc_v=49.5,
            imp_a=10.8,
            vmp_v=41.7,
            width_m=1.05,
            height_m=2.10,
            vmax_iec_v=1500.0,
        )
        write_utf8_crlf(ws / "ComposPV" / "PVmodules" / name, txt)

    def test_unset_state_dir_preserves_legacy_in_workspace_hidden_files(self):
        with tempfile.TemporaryDirectory() as td:
            ws = init_workspace(Path(td) / "PVsyst8.1_Data")
            self._write_sample_pan(ws)
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("PVSYST_STATE_DIR", None)
                self.assertIsNone(paths.workspace_state_dir(ws))
                cstore = ComponentStore(ws)
                listed = cstore.list("PAN", persist_index=True)
                self.assertEqual(listed["total"], 1)
                self.assertTrue((ws / "ComposPV" / ".mcp-component-index.json").is_file())

    def test_set_state_dir_isolates_index_and_backups_outside_workspace_and_list_is_readonly(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws1 = init_workspace(root / "ws1" / "PVsyst8.1_Data")
            ws2 = init_workspace(root / "ws2" / "PVsyst8.1_Data")
            state_root = root / "external_state"
            self._write_sample_pan(ws1)
            self._write_sample_pan(ws2)

            with patch.dict(os.environ, {"PVSYST_STATE_DIR": str(state_root)}):
                c1 = ComponentStore(ws1)
                v1 = VariantStore(ws1, c1)

                # 1. Read-only list(persist_index=False) creates nothing in workspace OR state_root.
                listed_ro = c1.list("PAN", persist_index=False)
                self.assertEqual(listed_ro["total"], 1)
                self.assertFalse(state_root.exists())
                self.assertEqual(list(ws1.rglob(".mcp-*")), [])

                # 2. Index persistence writes exclusively to external state_dir.
                c1.list("PAN", persist_index=True)
                sdir1 = paths.workspace_state_dir(ws1)
                self.assertIsNotNone(sdir1)
                idx_file = sdir1 / "component-index.json"
                self.assertTrue(idx_file.is_file())
                self.assertEqual(json.loads(idx_file.read_text(encoding="utf-8"))["PAN"][0]["name"], "Sample_450W.PAN")

                # 3. Component backup redirects outside workspace.
                bak = c1.backup("PAN", "Sample_450W.PAN")
                self.assertTrue((sdir1 / "component-backups" / "PAN" / bak["backup_name"]).is_file())

                # 4. Variant backup redirects outside workspace.
                synth = synthesize_project_and_variant(
                    None,
                    project_comment="State Test",
                    variant_comment="VC0",
                    pan_name="Sample_450W.PAN",
                    ond_name="Inv.OND",
                    n_mod_serie=20,
                    n_string_ch=6,
                    n_inverter=1,
                    n_inv_mppt=1,
                )
                write_utf8_crlf(ws1 / "Projects" / "StateProj.PRJ", synth["prj_text"])
                write_utf8_crlf(ws1 / "Projects" / "StateProj.VC0", synth["vc0_text"])
                v1._backup(ws1 / "Projects" / "StateProj.VC0", synth["vc0_text"].encode("utf-8"))
                self.assertEqual(len(list((sdir1 / "variant-backups").glob("*.bak"))), 1)

                # 4b. Pending synthetic bootstrap markers also redirect outside workspace.
                paths.mark_pending_synthetic_bootstrap(
                    ws1, "StateProj.PRJ", site_name="City.SIT", bootstrap_met="Geneva_MN90_SYN.MET"
                )
                self.assertTrue((sdir1 / "synthetic-pending" / "stateproj.pending.json").is_file())
                self.assertEqual(paths.read_pending_synthetic_bootstrap(ws1, "StateProj.PRJ")["site"], "City.SIT")
                paths.clear_pending_synthetic_bootstrap(ws1, "StateProj.PRJ")
                self.assertIsNone(paths.read_pending_synthetic_bootstrap(ws1, "StateProj.PRJ"))

                # 5. Zero hidden .mcp-* artifacts inside ws1 or ws2.
                self.assertEqual(list(ws1.rglob(".mcp-*")), [])
                self.assertEqual(list(ws2.rglob(".mcp-*")), [])

                # 6. Distinct workspaces get distinct deterministic hashed state subdirs.
                sdir2 = paths.workspace_state_dir(ws2)
                self.assertIsNotNone(sdir2)
                self.assertNotEqual(sdir1, sdir2)
                self.assertEqual(sdir1.parent, state_root.resolve())
                self.assertEqual(sdir2.parent, state_root.resolve())

    def test_state_dir_inside_workspace_is_rejected_and_ordinal_unicode_distinct(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = init_workspace(root / "PVsyst8.1_Data")
            with patch.dict(os.environ, {"PVSYST_STATE_DIR": str(ws / "Projects")}):
                with self.assertRaisesRegex(ValueError, "outside the PVsyst workspace"):
                    paths.workspace_state_dir(ws)

            if os.name == "nt":
                ws_sharp = root / "Straße" / "PVsyst8.1_Data"
                ws_double = root / "Strasse" / "PVsyst8.1_Data"
                state_root = root / "state_out"
                with patch.dict(os.environ, {"PVSYST_STATE_DIR": str(state_root)}):
                    self.assertNotEqual(
                        paths.workspace_state_dir(ws_sharp),
                        paths.workspace_state_dir(ws_double),
                    )

    def test_reparse_point_detection_blocks_state_dir_and_backups(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = init_workspace(root / "PVsyst8.1_Data")
            self._write_sample_pan(ws)
            self.assertFalse(paths.is_reparse_point(root))

            reparse_stat = type("FakeStat", (), {"st_file_attributes": 0x0400})()
            with patch.object(paths.os, "lstat", return_value=reparse_stat):
                self.assertTrue(paths.is_reparse_point(root))

            cstore = ComponentStore(ws)
            with patch.dict(os.environ, {"PVSYST_STATE_DIR": str(root / "ext_state")}):
                with patch("pvsyst_auto.components.store.is_reparse_point", side_effect=lambda p: Path(p).name == "component-backups"):
                    with self.assertRaisesRegex(ValueError, "symlink or junction"):
                        cstore.backup("PAN", "Sample_450W.PAN")


if __name__ == "__main__":
    unittest.main()
