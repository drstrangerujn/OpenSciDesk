"""Exports keep analysis code whole and still hide real credentials."""

from __future__ import annotations

import pytest

from openai4s.server.session_package import _safe_text, _secret_text_bytes

_CODE = (
    'secreted = genes[genes.location == "extracellular"]',
    "secretory_score = 0.71",
    "secretion=1",
    "gamma_secretase = targets.loc[3]",
    "secretome = load('secretome.csv')",
    "max_tokens = 4096",
    "MAX_TOKENS=8192",
    "client.run(max_tokens=512, stop=None)",
    "n_tokens = len(words)",
    "tokens = text.split()",
    "tokens = []",
    "tokenizer = AutoTokenizer.from_pretrained(name)",
    "TOKENIZERS_PARALLELISM=false",
    "tokenized_reads = reads.map(encode)",
    "from huggingface_hub import hf_hub_download",
    "import sk_learn_helpers",
    "HF_DATASETS_CACHE = cache",
)


@pytest.mark.parametrize("line", _CODE)
def test_analysis_code_is_exported_unchanged(line: str) -> None:
    assert _safe_text(line) == line
    assert not _secret_text_bytes(line.encode())


# Built from parts so that no scanner takes this file for a leak.
_BODY = "q7Rk" + "2mVx9Lp4" + "Zt8Wn3"
_SECRETS = (
    f"token = {_BODY}",
    f"API_TOKENS={_BODY}",
    f"tokens = {_BODY}",
    f'tokens = ["{_BODY}"]',
    f"HF_TOKEN={_BODY}",
    f"accessTokenValue={_BODY}",
    f"client_secret = '{_BODY}'",
    f"SECRETS={_BODY}",
    f"SECRET_ID={_BODY}",
    f"secreted_api_key = {_BODY}",
    f"tokenizer_password = {_BODY}",
    f"DB_PASSWORD={_BODY}",
    f"load(hf{'_'}{_BODY}{_BODY})",
    f"load(sk{'_'}live{'_'}{_BODY})",
    f"load(sk-{'abcdefghijklmnop'})",
)


@pytest.mark.parametrize("line", _SECRETS)
def test_a_credential_is_still_hidden(line: str) -> None:
    hidden = _safe_text(line)
    assert _BODY not in hidden and "abcdefghijklmnop" not in hidden
    assert "[REDACTED]" in hidden
    assert _secret_text_bytes(line.encode())


@pytest.mark.parametrize("value", ["4096", "12", "len(words)"])
def test_a_short_password_is_not_taken_for_a_count(value: str) -> None:
    assert _safe_text(f"password={value}") == "password=[REDACTED]"
