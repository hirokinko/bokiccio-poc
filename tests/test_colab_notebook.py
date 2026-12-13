from __future__ import annotations

import json
import unittest
from pathlib import Path


NOTEBOOK_PATH = Path(__file__).resolve().parents[1] / "colab" / "bokiccio_poc.ipynb"


class ColabNotebookTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.notebook = json.loads(NOTEBOOK_PATH.read_text(encoding="utf-8"))
        cls.source = "".join(
            line
            for cell in cls.notebook["cells"]
            for line in cell.get("source", [])
        )

    def test_notebook_shape_and_saved_outputs(self) -> None:
        self.assertEqual(4, self.notebook["nbformat"])
        self.assertEqual(8, len(self.notebook["cells"]))
        for cell in self.notebook["cells"]:
            if cell["cell_type"] == "code":
                self.assertIsNone(cell["execution_count"])
                self.assertEqual([], cell["outputs"])

    def test_references_public_poc_and_supported_modules(self) -> None:
        self.assertIn('REPOSITORY = "hirokinko/bokiccio-poc"', self.source)
        self.assertIn('REF = "main"', self.source)
        self.assertIn('PROCESSING_MODE = "receipt"', self.source)
        self.assertIn("bokiccio_poc.vision_receipt_to_txn", self.source)
        self.assertIn(
            "auth.authenticate_user(project_id=GOOGLE_CLOUD_PROJECT.strip())",
            self.source,
        )
        self.assertIn("bokiccio_poc.jaccs_csv_to_txn", self.source)
        self.assertIn("bokiccio_poc.olive_email_to_txn", self.source)
        self.assertIn("files.download", self.source)

    def test_has_no_private_repository_credentials_or_paths(self) -> None:
        self.assertNotIn("GITHUB_TOKEN", self.source)
        self.assertNotIn("google.colab import userdata", self.source)
        self.assertNotIn("hirokinko/my_accountbook", self.source)
        self.assertNotIn("/content/my_accountbook", self.source)


if __name__ == "__main__":
    unittest.main()
