"""The Models pane offers what the daemon accepts, and opening it costs nothing.

Two defects in one pane.

The protocol menu was a fixed three-entry list in ``app.js`` while the daemon
had accepted five: ``gemini`` and ``openai_responses`` are in
``PROFILE_PROTOCOLS``, are accepted by POST/PATCH, are dispatched by the LLM
layer, and are already served in the ``protocols`` field of the payload the
pane fetches -- and were unreachable from the only screen that creates a
profile. The client ignored a catalogue it was being handed.

And opening the pane ran the loopback endpoint scan itself, on first render and
again after every save, activate and delete, because ``custTab("models")``
re-renders. Readiness is derived from local state precisely so that opening
Customize contacts nobody; a probe that fires on render is the implicit
outbound call that design exists to remove.

These tests run the shipped JavaScript under node instead of reading it. A
string assertion against ``app.js`` would pass on code that computes an option
list and never installs it, and would pass on a scan that was moved rather than
removed.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from openai4s.server.model_profiles import PROFILE_PROTOCOLS

ROOT = Path(__file__).resolve().parents[1]
MODELS_TS = (ROOT / "frontend" / "src" / "features" / "customize" / "models.ts").read_text(
    encoding="utf-8"
)
MODELS_TAB_TSX = (
    ROOT / "frontend" / "src" / "components" / "customize" / "ModelsTab.tsx"
).read_text(encoding="utf-8")
ZH_TS = (ROOT / "frontend" / "src" / "i18n" / "zh.ts").read_text(encoding="utf-8")
EN_TS = (ROOT / "frontend" / "src" / "i18n" / "en.ts").read_text(encoding="utf-8")


def _extract_dict_body(ts_source: str) -> str:
    start = ts_source.index("{\n")
    end = ts_source.index("\n};", start) + 2
    return ts_source[start:end]


def _extract_ts_options_block() -> str:
    start = MODELS_TS.index("const PROTOCOL_LABEL_KEYS:")
    end = MODELS_TS.index("\n}\n", start) + 2
    return (
        MODELS_TS[start:end]
        .replace("export type ProtocolOption = { value: string; label: string };", "")
        .replace(": Record<string, string>", "")
        .replace(": string[]", "")
        .replace("export ", "")
        .replace("(served: unknown): ProtocolOption[]", "(served)")
    )


def _node() -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not available")
    return node


def _run(script: str, *args: str) -> dict:
    # The harnesses inline both I18N dictionaries, so the script grows with
    # every translated string. `node -e` carries it as one argv entry, and
    # Linux caps a single argument at MAX_ARG_STRLEN (128 KiB): crossing that
    # turns every test here into `OSError: [Errno 7] Argument list too long`,
    # which reads as a broken harness rather than "one more phrase was
    # translated". A file has no such ceiling. `-e` still runs the require, so
    # process.argv keeps starting at the first test argument.
    with tempfile.TemporaryDirectory() as directory:
        harness = Path(directory) / "harness.js"
        harness.write_text(script, encoding="utf-8")
        result = subprocess.run(
            [_node(), "-e", f"require({json.dumps(str(harness))})", *args],
            capture_output=True,
            text=True,
            timeout=60,
        )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


# --------------------------------------------------------------------------
# the menu is generated from the served catalogue
# --------------------------------------------------------------------------

_MENU_HARNESS = """
'use strict';
const I18N = { zh: __I18N_ZH__, en: __I18N_EN__ };
const LANG = process.argv[1];
const modelT = (k) => k === "model.ollama" ? (LANG === "zh" ? "Ollama（云端或本地）" : "Ollama (cloud or local)") : k;
const tOptional = (k) => (k ? (I18N[LANG]?.[k] ?? null) : null);
__OPTIONS__
process.stdout.write(JSON.stringify(modelProtocolOptions(JSON.parse(process.argv[2]))));
"""


def _menu(lang: str, served) -> list[dict]:
    script = (
        _MENU_HARNESS.replace("__I18N_ZH__", _extract_dict_body(ZH_TS))
        .replace("__I18N_EN__", _extract_dict_body(EN_TS))
        .replace("__OPTIONS__", _extract_ts_options_block())
    )
    return _run(script, lang, json.dumps(served))


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_every_protocol_the_daemon_accepts_can_be_chosen(lang):
    """The menu offers whatever protocols `PROFILE_PROTOCOLS` lists, in order."""
    options = _menu(lang, list(PROFILE_PROTOCOLS))
    assert [item["value"] for item in options] == list(PROFILE_PROTOCOLS)
    assert {"chatgpt_plan", "chatgpt", "openai_responses"} <= {
        item["value"] for item in options
    }


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_each_offered_protocol_reads_as_prose_in_both_languages(lang):
    """A generated menu makes it possible to ship an option whose label is the
    untranslated dot-key. Every protocol on offer has to have a translation in
    the language being displayed, not only in the one the author speaks."""
    for item in _menu(lang, list(PROFILE_PROTOCOLS)):
        assert item["label"], item
        assert not item["label"].startswith("cust."), item


def test_a_protocol_with_no_translation_yet_is_still_selectable():
    """The point of generating the list: a protocol added server-side must be
    reachable before anyone writes its label. Showing its id is a usable
    option; dropping it would rebuild the defect one release later."""
    options = _menu("en", ["chatgpt", "vertex_experiment"])
    assert options[1] == {"value": "vertex_experiment", "label": "vertex_experiment"}


def test_a_daemon_too_old_to_send_the_catalogue_leaves_the_form_usable():
    """`protocols` has not always been in the payload. An empty menu would make
    the pane unable to create any profile at all."""
    assert [item["value"] for item in _menu("en", [])] == [
        "chatgpt",
        "openai_responses",
        "claude",
        "ollama",
    ]
    assert [item["value"] for item in _menu("en", None)] == [
        "chatgpt",
        "openai_responses",
        "claude",
        "ollama",
    ]


def test_the_menu_ignores_values_that_are_not_protocol_ids():
    """The catalogue is server data rendered into a control, so non-strings and
    repeats are dropped rather than turned into blank menu entries."""
    options = _menu("en", ["claude", None, 7, "", "claude", "  chatgpt  "])
    assert [item["value"] for item in options] == ["claude", "chatgpt"]


# --------------------------------------------------------------------------
# opening the pane does not scan local model servers
# --------------------------------------------------------------------------

def test_opening_the_models_pane_does_not_scan_local_servers():
    """The pane loads account metadata, while local model discovery remains
    an explicit button action instead of probing loopback ports on mount."""
    tab_read_start = MODELS_TAB_TSX.index("useTabRead(")
    tab_read_end = MODELS_TAB_TSX.index("\n  );\n", tab_read_start)
    tab_read = MODELS_TAB_TSX[tab_read_start:tab_read_end]
    assert '"/model-profiles"' in tab_read
    assert "/model-endpoints/discover" not in tab_read
    assert "runLocalScan" not in tab_read
    assert 't("cust.models.local.idle")' in MODELS_TAB_TSX


def test_the_scan_still_happens_when_the_button_is_pressed():
    """Local discovery runs on clicking the Scan button."""
    scan_start = MODELS_TAB_TSX.index("const runLocalScan =")
    scan_end = MODELS_TAB_TSX.index("\n  };\n", scan_start)
    assert '"/model-endpoints/discover"' in MODELS_TAB_TSX[scan_start:scan_end]
    assert "onClick={() => void runLocalScan(true)}" in MODELS_TAB_TSX


def test_the_generated_menu_is_the_control_the_user_sees():
    """`ModelsTab.tsx` feeds `modelProtocolOptions(data.protocols)` into the `<select>`."""
    assert "const protocols: ProtocolOption[] = modelProtocolOptions(data.protocols);" in MODELS_TAB_TSX
    assert "customProtocols.map(" in MODELS_TAB_TSX
