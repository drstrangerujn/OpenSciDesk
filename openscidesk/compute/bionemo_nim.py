"""Hosted NVIDIA BioNeMo NIM requests and content-addressed outputs."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from openscidesk.osd.biosecurity import looks_biosecurity_relevant
from openscidesk.osd.egress_sync import EgressBlocked, check_url

_BASE = "https://health.api.nvidia.com/v1/biology"
_POLL = "https://api.nvcf.nvidia.com/v2/nvcf/pexec/status/"
_MAX_RESPONSE_BYTES = 64 * 1024 * 1024
_REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_PDB = re.compile(r"^(?:ATOM  |HETATM)", re.MULTILINE)
_CIF = re.compile(r"^(?:data_|_atom_site\.)", re.MULTILINE)
_SMILES = re.compile(r"[A-Za-z0-9@+\-\[\]{}().=#$%*:/\\~]+", re.ASCII)
_ALPHABETS = {
    "protein": "ACDEFGHIKLMNPQRSTVWYX",
    "dna": "ACGT",
    "rna": "ACGU",
}


def _sequence_schema(kind: str) -> dict:
    return {"type": "string", "pattern": f"^[{_ALPHABETS[kind]}]+$"}


def _object(required: list[str], properties: dict) -> dict:
    return {"type": "object", "required": required, "properties": properties}


def _array(items: dict, maximum: int | None = None) -> dict:
    schema = {"type": "array", "items": items, "minItems": 1}
    if maximum is not None:
        schema["maxItems"] = maximum
    return schema


_STRING = {"type": "string"}
_POLYMER = {
    "type": "object",
    "required": ["sequence"],
    "properties": {
        "sequence": _STRING,
        "polymer_type": {"enum": list(_ALPHABETS)},
        "chain_id": {"type": "string"},
    },
}
_MOLECULE = _object(
    ["type"],
    {
        "type": {"enum": [*_ALPHABETS, "ligand"]},
        "sequence": _STRING,
        "smiles": _STRING,
        "ccd_codes": _STRING,
    },
)
_MODELS = {
    "boltz2": (
        "mit/boltz2/predict",
        _object(
            ["polymers"],
            {
                "polymers": _array(_POLYMER, 12),
                "ligands": {"type": ["array", "null"], "items": {"type": "object"}},
            },
        ),
    ),
    "diffdock": (
        "mit/diffdock",
        _object(
            ["protein", "ligand"],
            {
                "protein": _STRING,
                "ligand": _STRING,
                "ligand_file_type": {"enum": ["sdf", "mol2", "pdb", "smiles"]},
            },
        ),
    ),
    "evo2": (
        "arc/evo2-40b/generate",
        _object(
            ["sequence"],
            {
                "sequence": _sequence_schema("dna"),
            },
        ),
    ),
    "genmol": (
        "nvidia/genmol/generate",
        _object(
            [],
            {
                "smiles": {"type": ["string", "null"]},
            },
        ),
    ),
    "molmim": ("nvidia/molmim/generate", _object(["smi"], {"smi": _STRING})),
    "msa-search": (
        "colabfold/msa-search/predict",
        _object(
            ["sequence"],
            {
                "sequence": _sequence_schema("protein"),
            },
        ),
    ),
    "openfold2": (
        "openfold/openfold2/predict-structure-from-msa-and-template",
        _object(
            ["sequence"],
            {"sequence": _sequence_schema("protein")},
        ),
    ),
    "openfold3": (
        "openfold/openfold3/predict",
        _object(
            ["inputs"],
            {
                "inputs": _array(
                    _object(["molecules"], {"molecules": _array(_MOLECULE)}), 1
                ),
            },
        ),
    ),
    "proteinmpnn": (
        "ipd/proteinmpnn/predict",
        _object(["input_pdb"], {"input_pdb": _STRING}),
    ),
    "rfdiffusion": (
        "ipd/rfdiffusion/generate",
        _object(
            ["contigs"],
            {
                "contigs": {"type": "string", "minLength": 1},
                "input_pdb": {"type": ["string", "null"]},
            },
        ),
    ),
}

Transport = Callable[[str, str, dict[str, str], dict | None], tuple[int, Any, Any]]


class NimError(RuntimeError):
    """A sanitized NVIDIA request failure."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def catalog() -> list[dict]:
    return [
        {"id": name, "endpoint": f"{_BASE}/{endpoint}", "schema": deepcopy(schema)}
        for name, (endpoint, schema) in _MODELS.items()
    ]


def _model(name: str) -> tuple[str, dict]:
    if not isinstance(name, str) or name not in _MODELS:
        raise ValueError("unknown BioNeMo NIM capability")
    return _MODELS[name]


def _objects(data: Any, field: str, maximum: int | None = None) -> list[dict]:
    if (
        not isinstance(data, list)
        or not data
        or not all(isinstance(item, dict) for item in data)
    ):
        raise ValueError(f"{field} must be a nonempty list of objects")
    if maximum is not None and len(data) > maximum:
        raise ValueError(f"{field} accepts at most {maximum} entries")
    return data


def _check_sequence(seq: Any, kind: Any) -> None:
    if not isinstance(kind, str) or kind not in _ALPHABETS:
        raise ValueError("polymer type must be protein, dna, or rna")
    if not isinstance(seq, str) or not re.fullmatch(
        _sequence_schema(kind)["pattern"], seq
    ):
        raise ValueError(f"sequence must be a nonempty {kind} sequence")


def _check_smiles(value: Any, field: str, *, template: bool = False) -> None:
    if template and value in (None, ""):
        return
    if (
        not isinstance(value, str)
        or not _SMILES.fullmatch(value)
        or not re.search(r"[A-Za-z*]", value)
    ):
        raise ValueError(f"{field} must contain inline SMILES text")


def _check_ligand(ligand: dict) -> None:
    if ligand.get("smiles") is not None:
        _check_smiles(ligand["smiles"], "smiles")
        return
    code = ligand.get("ccd_codes", ligand.get("ccd", ligand.get("ccd_code")))
    if not isinstance(code, str) or not re.fullmatch(
        r"[A-Za-z0-9]+(?:[_ ,][A-Za-z0-9]+)*", code
    ):
        raise ValueError("ligand must include SMILES or a CCD code")


def _check_pdb(value: Any, field: str) -> None:
    if not isinstance(value, str) or not _PDB.search(value):
        raise ValueError(f"{field} must contain inline PDB atom records")


def _validate(name: str, payload: dict) -> str:
    endpoint, schema = _model(name)
    if not isinstance(payload, dict):
        raise ValueError("NIM payload must be an object")
    for field in schema["required"]:
        if field not in payload:
            raise ValueError(f"{field} is required for {name}")
    if name == "boltz2":
        for polymer in _objects(payload["polymers"], "polymers", 12):
            _check_sequence(
                polymer.get("sequence"),
                polymer.get("polymer_type", polymer.get("type", "protein")),
            )
        ligands = payload.get("ligands")
        if ligands is not None and ligands != []:
            for ligand in _objects(ligands, "ligands"):
                _check_ligand(ligand)
    elif name == "openfold3":
        for entry in _objects(payload["inputs"], "inputs", 1):
            for molecule in _objects(entry.get("molecules"), "molecules"):
                if molecule.get("type") == "ligand":
                    _check_ligand(molecule)
                else:
                    _check_sequence(molecule.get("sequence"), molecule.get("type"))
    elif name in {"evo2", "msa-search", "openfold2"}:
        _check_sequence(payload["sequence"], "dna" if name == "evo2" else "protein")
    elif name == "diffdock":
        _check_pdb(payload["protein"], "protein")
        ligand, kind = payload["ligand"], payload.get("ligand_file_type", "sdf")
        if kind == "smiles":
            _check_smiles(ligand, "ligand")
        elif kind == "pdb":
            _check_pdb(ligand, "ligand")
        elif kind == "sdf":
            if not isinstance(ligand, str) or not re.search(r"M  END|\$\$\$\$", ligand):
                raise ValueError("ligand must contain inline SDF text")
        elif kind == "mol2":
            if not isinstance(ligand, str) or "@<TRIPOS>MOLECULE" not in ligand:
                raise ValueError("ligand must contain inline MOL2 text")
        else:
            raise ValueError("unsupported ligand_file_type")
    elif name == "genmol":
        _check_smiles(payload.get("smiles"), "smiles", template=True)
    elif name == "molmim":
        _check_smiles(payload["smi"], "smi")
    elif name == "proteinmpnn":
        _check_pdb(payload["input_pdb"], "input_pdb")
    elif name == "rfdiffusion":
        if not isinstance(payload["contigs"], str) or not payload["contigs"].strip():
            raise ValueError("contigs must be a nonempty string")
        if payload.get("input_pdb") is not None and not payload.get("input_pdb_asset"):
            _check_pdb(payload["input_pdb"], "input_pdb")
    return f"{_BASE}/{endpoint}"


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Keep the Bearer key on the initial, fixed NVIDIA origin.
        return None


def _http(
    method: str, url: str, headers: dict, payload: dict | None
) -> tuple[int, Any, Any]:
    check_url(url)
    data = (
        json.dumps(payload, allow_nan=False).encode() if payload is not None else None
    )
    request = Request(url, data=data, headers=headers, method=method)
    try:
        response = build_opener(_NoRedirect()).open(request, timeout=25)
    except HTTPError as error:
        with error:
            return error.code, {}, None
    with response:
        raw = response.read(_MAX_RESPONSE_BYTES + 1)
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise NimError("NVIDIA response exceeds the size limit")
        if not raw:
            body = None
        else:
            try:
                body = json.loads(raw)
            except (UnicodeError, ValueError):
                if response.status == 202:
                    body = None
                else:
                    raise NimError("NVIDIA returned invalid JSON") from None
        return response.status, response.headers, body


def _structure_suffix(text: str) -> str:
    stripped = text.lstrip()
    if stripped.startswith("# STOCKHOLM"):
        return ".sto"
    if stripped.startswith(">"):
        return ".fasta"
    if _CIF.search(stripped):
        return ".cif"
    if _PDB.search(stripped):
        return ".pdb"
    if re.search(r"^\$\$\$\$\s*$", text, re.MULTILINE):
        return ".sdf"
    return ""


def _structures(value: Any):
    if isinstance(value, dict):
        for child in value.values():
            yield from _structures(child)
    elif isinstance(value, list):
        for child in value:
            yield from _structures(child)
    elif isinstance(value, str):
        suffix = _structure_suffix(value)
        if suffix:
            yield value, suffix


def _save_artifacts(model: str, body: Any, workspace: Path) -> list[dict]:
    artifacts = {}
    root = workspace.resolve()
    for content, suffix in _structures(body):
        data = content.encode("utf-8")
        digest = hashlib.sha256(data).hexdigest()
        if digest in artifacts:
            continue
        relative = Path("bionemo") / model / (digest + suffix)
        target = root / relative
        if target.resolve() != target or not target.is_relative_to(root):
            raise OSError("BioNeMo artifact destination contains a symlink")
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as out:
            temporary = Path(out.name)
            try:
                out.write(data)
                out.close()
                os.replace(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)
        artifacts[digest] = {
            "path": relative.as_posix(),
            "sha256": digest,
            "size_bytes": len(data),
            "format": suffix[1:],
        }
    return list(artifacts.values())


def _id_from(headers: Any, body: Any) -> str | None:
    for key, value in headers.items():
        if key.lower() in {"nvcf-reqid", "nvcf-request-id"}:
            return value
    if isinstance(body, dict):
        return body.get("requestId", body.get("request_id"))
    return None


class BioNemoNimClient:
    """Send validated requests using a replaceable, four-argument transport."""

    def __init__(
        self,
        api_key: str,
        *,
        transport: Transport | None = None,
        poll_interval: float = 1,
    ) -> None:
        if not isinstance(api_key, str) or not re.fullmatch(r"[!-~]+", api_key):
            raise ValueError("NVIDIA_API_KEY is missing or invalid")
        self._key = api_key
        self._transport = transport or _http
        self._poll_interval = poll_interval

    def _send(
        self, method: str, url: str, payload: dict | None
    ) -> tuple[int, Any, Any]:
        headers = {
            "Authorization": f"Bearer {self._key}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        try:
            status, response_headers, body = self._transport(
                method, url, headers, payload
            )
        except EgressBlocked:
            raise EgressBlocked(
                "NVIDIA endpoint is blocked by the egress policy"
            ) from None
        except NimError as error:
            raise NimError(self._redact(str(error)), error.status) from None
        except (OSError, ValueError, RuntimeError):
            raise NimError("NVIDIA request failed or timed out") from None
        if type(status) is not int or not 100 <= status <= 599:
            raise NimError("NVIDIA returned an invalid HTTP status")
        if status not in (200, 202):
            raise NimError(f"NVIDIA returned HTTP {status}", status)
        return status, response_headers, body

    def _redact(self, value: Any) -> Any:
        if isinstance(value, str):
            return value.replace(self._key, "[redacted]")
        if isinstance(value, list):
            return [self._redact(item) for item in value]
        if isinstance(value, dict):
            return {
                self._redact(key): self._redact(item) for key, item in value.items()
            }
        return value

    def _request_id(self, value: Any) -> str:
        if (
            not isinstance(value, str)
            or not _REQUEST_ID.fullmatch(value)
            or self._key in value
        ):
            raise ValueError("invalid NVIDIA request ID")
        return value

    def _complete(self, model: str, body: Any, workspace: Path) -> dict:
        result = self._redact(body)
        return {
            "status": "completed",
            "model": model,
            "result": result,
            "artifacts": _save_artifacts(model, result, Path(workspace)),
        }

    @staticmethod
    def _validate_poll_count(max_polls: int) -> None:
        if type(max_polls) is not int or not 0 <= max_polls <= 10:
            raise ValueError("max_polls must be an integer from 0 to 10")

    def invoke(
        self,
        model: str,
        payload: dict,
        workspace: Path,
        *,
        max_polls: int = 3,
    ) -> dict:
        self._validate_poll_count(max_polls)
        url = _validate(model, payload)
        if looks_biosecurity_relevant(json.dumps(payload, ensure_ascii=False)):
            raise ValueError("This payload was flagged by the biosecurity precheck")
        status, headers, body = self._send("POST", url, payload)
        if status == 200:
            return self._complete(model, body, workspace)
        try:
            request_id = self._request_id(_id_from(headers, body))
        except ValueError:
            raise NimError(
                "NVIDIA accepted the request without a valid polling ID"
            ) from None
        return self.poll(model, request_id, workspace, max_polls=max_polls)

    def poll(
        self,
        model: str,
        request_id: str,
        workspace: Path,
        *,
        max_polls: int = 3,
    ) -> dict:
        _model(model)
        self._validate_poll_count(max_polls)
        request_id = self._request_id(request_id)
        for attempt in range(max_polls):
            if attempt:
                time.sleep(self._poll_interval)
            status, _, body = self._send("GET", _POLL + request_id, None)
            if status == 200:
                return self._complete(model, body, workspace)
        return {
            "status": "pending",
            "model": model,
            "request_id": request_id,
            "artifacts": [],
        }
