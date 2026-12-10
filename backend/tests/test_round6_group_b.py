from __future__ import annotations

import json
from pathlib import Path


def test_b1_b5_oauth_signin_failed_locale_and_es2020_no_object_hasown():
    repo_root = Path(__file__).resolve().parents[2]
    en_text = (repo_root / "frontend" / "src" / "i18n" / "locales" / "en.ts").read_text(encoding="utf-8")
    nb_text = (repo_root / "frontend" / "src" / "i18n" / "locales" / "nb.ts").read_text(encoding="utf-8")
    assert "OAUTH_SIGNIN_FAILED:" in en_text
    assert "OAUTH_SIGNIN_FAILED:" in nb_text

    tsconfig = json.loads((repo_root / "frontend" / "tsconfig.json").read_text(encoding="utf-8"))
    assert "ES2020" in tsconfig["compilerOptions"]["lib"]
    assert "ES2022" not in tsconfig["compilerOptions"]["lib"]

    src_root = repo_root / "frontend" / "src"
    for ts_file in list(src_root.rglob("*.ts")) + list(src_root.rglob("*.tsx")):
        content = ts_file.read_text(encoding="utf-8")
        assert "Object.hasOwn" not in content, f"Object.hasOwn found in {ts_file}"
