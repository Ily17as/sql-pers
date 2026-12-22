"""Offline boundary tests for the public evidence reader and thesis checks."""

import csv
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from src import evidence
from verify_tables import stages


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.archive = self.root / evidence.NAME
        with ZipFile(self.archive, "w") as archive:
            archive.writestr("evidence/cases.json", "[]")
        self.checksum = self.root / (evidence.NAME + ".sha256")
        self.checksum.write_text(evidence.digest(self.archive))
        self.manifest = self.root / "sources.csv"
        self.manifest.write_text("path,sha256\nevidence/cases.json," + hashlib.sha256(b"[]").hexdigest())

    def test_offline_never_downloads(self):
        with patch.object(evidence, "urlopen") as network:
            with self.assertRaises(FileNotFoundError):
                evidence.prepare(offline=True, root=self.root)
            evidence.prepare(self.archive, offline=True, root=self.root)
            evidence.prepare(offline=True, root=self.root)
            network.assert_not_called()

    def test_wrong_hash_never_unpacks(self):
        self.archive.write_bytes(b"not evidence")
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            evidence.prepare(self.archive, root=self.root)
        self.assertFalse((self.root / "evidence").exists())

    def test_archive_cannot_change_existing_files(self):
        evidence.prepare(self.archive, root=self.root)
        path = self.root / "evidence/cases.json"
        path.write_text("changed")
        with self.assertRaisesRegex(ValueError, "changed evidence"):
            evidence.prepare(self.archive, root=self.root)
        self.assertEqual(path.read_text(), "changed")

    def test_extra_member_rejected(self):
        with ZipFile(self.archive, "a") as archive:
            archive.writestr("../unexpected", "extra")
        self.checksum.write_text(evidence.digest(self.archive))
        with self.assertRaisesRegex(ValueError, "inventory"):
            evidence.prepare(self.archive, root=self.root)
        self.assertFalse((self.root / "evidence").exists())

    def test_wrong_table_detected(self):
        name = "04_extraction.csv"
        with (Path(__file__).parent / "expected" / name).open(encoding="utf-8-sig") as file:
            rows = list(csv.DictReader(file))
        rows[0]["recovered"] = "0"
        with (self.root / name).open("w", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=rows[0].keys())
            writer.writeheader()
            writer.writerows(rows)
        with self.assertRaisesRegex(ValueError, "5.1"):
            stages(self.root, {})


if __name__ == "__main__":
    unittest.main()
