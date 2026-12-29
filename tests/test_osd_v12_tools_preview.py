"""Offline v1.2 preview, tool and session contracts, before global registration."""

import gzip
import io
import json
import shlex
import subprocess
import tarfile
import zipfile
from base64 import b64decode
from types import SimpleNamespace

import pytest

from openai4s.compute.manager import HARVEST_MAX_FILE_BYTES, _ssh_harvest_script
from openai4s.server import gateway
from openai4s.server.renderers import RendererRegistry
from openai4s.store import Store
from openai4s.tools.delegation import CollectChildrenTool
from openscidesk.aside import routes as aside
from openscidesk.aside.store import AsideStore
from openscidesk.compute.host_runbook import HostRunbookManager, classify_remote_outputs
from openscidesk.documents.handoff_export import export_rocrate_package
from openscidesk.domain_packs.builtin_packs import BUILTIN_PACKS
from openscidesk.domain_packs.skill_importer import SkillImporter
from openscidesk.preview import routes as preview
from openscidesk.preview.budget import MAX_JSON_BYTES, bounded_payload
from openscidesk.review.plan_freeze import freeze_analysis_plan


class Handler:
    def __init__(self):
        self.body = {}

    def _body(self):
        return self.body

    def _json(self, obj, code=200):
        self.code, self.payload = code, obj


@pytest.fixture
def session(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = Store(tmp_path / "openai4s.db")
    fid = store.new_frame(kind="turn", project_id="p")
    cfg = SimpleNamespace(data_dir=tmp_path, artifacts_dir=workspace, team_mode=False)
    try:
        yield store, cfg, fid, "p", workspace
    finally:
        store.close()


def get_preview(session, endpoint, name, **query):
    store, cfg, fid, _, folder = session
    handler = Handler()
    assert preview.handle(
        handler,
        "GET",
        endpoint,
        {"session_id": [fid], "path": [name], **query},
        cfg,
        store,
        SimpleNamespace(active_workspace_for=lambda _: folder),
    )
    return handler.code, handler.payload


def test_workbook_elisa_and_compressed_table(session):
    xl = pytest.importorskip("openpyxl")
    folder = session[-1]
    wb = xl.Workbook()
    wb.active.title = "Notes"
    plate = wb.create_sheet("Assay")
    plate.append(["well", "sample", "concentration", "OD450"])
    for row in [
        ("A1", "blank", 0, 0.1),
        ("A2", "low", 1, 0.8),
        ("A3", "low", 1, 1.0),
        ("P24", "high", 10, 0.5),
    ]:
        plate.append(row)
    wb.save(folder / "assay.xlsx")
    code, meta = get_preview(session, "/table-meta", "assay.xlsx", sheet=["Assay"])
    assert code == 200 and [s["name"] for s in meta["sheets"]] == ["Notes", "Assay"]
    assert (
        meta["row_count"] == 4
        and meta["exact_count"]
        and meta["sample_scope"] == "full"
    )
    code, page = get_preview(session, "/table", "assay.xlsx", sheet_id=["1"])
    assert code == 200 and page["plate"]["plate_size"] == 384
    assert page["plate"]["standard_curve"]["monotonicity"] == "nonmonotonic"
    assert page["plate"]["replicates"][0]["cv_percent"] == pytest.approx(
        15.7135, rel=0.001
    )
    with gzip.open(folder / "small.tsv.gz", "wt") as out:
        out.write("col\tvalue\none\t2\n")
    assert get_preview(session, "/table", "small.tsv.gz")[1]["row_count"] == 1


def test_preview_rejects_escape_and_caps_wire_size(session):
    folder = session[-1]
    (folder.parent / "other.csv").write_text("restricted\n")
    (folder / "alias.csv").symlink_to(folder.parent / "other.csv")
    for name in ["../other.csv", "alias.csv"]:
        code, payload = get_preview(session, "/table", name)
        assert code in (400, 404) and "restricted" not in str(payload)
    assert "https:" not in str(
        bounded_payload({"label": "https://example.invalid/item"})
    )
    with pytest.raises(ValueError):
        bounded_payload({"label": "x" * MAX_JSON_BYTES})


def test_sparse_hdf_shape_embedding_and_indirect_storage(session):
    h5py = pytest.importorskip("h5py")
    np = pytest.importorskip("numpy")
    path = session[-1] / "matrix.h5ad"
    with h5py.File(path, "w") as f:
        f.create_group("X").attrs["shape"] = [30000, 40000]
        obs = f.create_group("obs")
        obs.create_dataset("group", data=np.arange(30000) % 4)
        f.create_group("obsm").create_dataset(
            "X_umap", data=np.arange(60000).reshape(30000, 2)
        )
        f.create_group("layers").create_group("counts")
    code, result = get_preview(
        session, "/matrix", path.name, color=["group"], seed=["7"]
    )
    assert code == 200 and [result["n_obs"], result["n_vars"]] == [30000, 40000]
    points = result["embedding"]["points"]
    assert 0 < len(points) <= 10000 and all(
        p["color"] == p["x"] // 2 % 4 for p in points
    )
    assert (
        result["layers"] == ["counts"]
        and len(json.dumps(result).encode()) <= MAX_JSON_BYTES
    )
    with h5py.File(path, "a") as f:
        f["unrelated"] = h5py.ExternalLink("unused.h5", "/X")
    assert get_preview(session, "/matrix", path.name)[0] == 400
    with h5py.File(path, "a") as f:
        del f["unrelated"]
        f.create_dataset(
            "unrelated", shape=(1,), dtype="i4", external=[("unused.raw", 0, 4)]
        )
    assert get_preview(session, "/matrix", path.name)[0] == 400
    with h5py.File(path, "a") as f:
        del f["unrelated"]
        layout = h5py.VirtualLayout((1,), dtype="i4")
        layout[:] = h5py.VirtualSource("unused.h5", "data", shape=(1,))
        f.create_virtual_dataset("unrelated", layout)
    assert get_preview(session, "/matrix", path.name)[0] == 400


def test_chemistry_fallback_smi_and_sdf(tmp_path):
    from openscidesk.preview.chemistry import inspect_chemistry

    smi = tmp_path / "molecules.smi"
    smi.write_text("CCO ethanol\n" * 26)
    first = inspect_chemistry(smi, page_size=50, use_rdkit=False)
    assert len(first["records"]) == 24
    assert len(inspect_chemistry(smi, page=2, use_rdkit=False)["records"]) == 2
    sdf = tmp_path / "molecules.sdf"
    sdf.write_text(
        "Ethanol\n  OSD\n\n  3  2  0  0  0  0            999 V2000\n"
        "    0.0000    0.0000    0.0000 C   0  0  0  0  0\n"
        "    1.0000    0.0000    0.0000 C   0  0  0  0  0\n"
        "    2.0000    1.0000    0.0000 O   0  0  0  0  0\n"
        "  1  2  1  0\n  2  3  1  0\nM  END\n$$$$\n"
    )
    for mol in (
        first["records"][0],
        inspect_chemistry(sdf, use_rdkit=False)["records"][0],
    ):
        assert mol["svg"].startswith("<svg") and "http" not in mol["svg"]
        assert len(mol["atoms"]) == 3 and len(mol["bonds"]) == 2
        d = mol["descriptors"]
        assert d["formula"] == "C2H6O" and d["mw"] == pytest.approx(46.07, abs=0.05)
        assert d["lipinski_violations"] == 0 and d["hbd"] == d["hba"] == 1


def test_newick_figure_and_bibliographies(session):
    Image = pytest.importorskip("PIL.Image")
    pytest.importorskip("Bio.Phylo")
    folder = session[-1]
    (folder / "example.nwk").write_text("((a:1,b:2)95:0.1,c:2);")
    code, tree = get_preview(session, "/tree", "example.nwk")
    assert (
        code == 200
        and tree["leaf_count"] == 3
        and tree["root"]["children"][0]["confidence"] == 95
    )
    im = Image.new("RGB", (1000, 400), "white")
    im.paste("black", (50, 40, 950, 350))
    im.save(folder / "figure.png")
    code, report = get_preview(session, "/figure-preflight", "figure.png")
    assert code == 200 and report["effective_dpi"]["85mm"]["dpi"] == pytest.approx(
        1000 * 25.4 / 85, abs=0.1
    )
    assert list(report["crop_bbox"]) == [50, 40, 900, 310]
    for filename, text in [
        (
            "refs.bib",
            "@article{key,title={A study},author={Smith, A},year=2020,doi={10.1000/a}}\n"
            "@article{other,title={Duplicate},doi={10.1000/a}}",
        ),
        (
            "refs.ris",
            "TY  - JOUR\nTI  - A study\nAU  - Smith, A\nPY  - 2020\nDO  - 10.1000/a\nER  -\n"
            "TY  - JOUR\nTI  - Duplicate\nDO  - 10.1000/a\nER  -\n",
        ),
    ]:
        (folder / filename).write_text(text)
        code, refs = get_preview(session, "/references", filename)
        assert code == 200 and refs["entries"][0]["doi"] == "10.1000/a"
        assert refs["entries"][0]["title"] == "A study" and "DOI" in str(
            refs["warnings"]
        )


def test_aside_turn_is_scoped_atomic_and_tool_disabled(session, monkeypatch):
    store, cfg, fid, _, _ = session
    h = Handler()
    h.body = {
        "session_id": fid,
        "anchor_key": "a:1",
        "title": "Panel",
        "excerpt": "blue",
    }
    assert aside.handle(h, "POST", "/threads", {}, cfg, store, None)
    thread = h.payload["thread"]
    assert aside.handle(h, "POST", "/threads", {}, cfg, store, None)
    assert h.payload["thread"] == thread
    endpoint = "/threads/" + thread["aside_id"] + "/messages"
    h.body = {"question": "Which color?", "request_id": "first"}

    def complete(messages, *, tools):
        assert not tools and [m["role"] for m in messages] == ["system", "user"]
        assert "blue" in messages[-1]["content"]
        return {"content": "Blue."}

    assert aside.handle(h, "POST", endpoint, {}, cfg, store, None, complete=complete)
    assert h.code == 200 and [m["role"] for m in h.payload["messages"]] == [
        "user",
        "assistant",
    ]
    assert aside.handle(
        h,
        "POST",
        endpoint,
        {},
        cfg,
        store,
        None,
        complete=lambda *args, **kwargs: pytest.fail("duplicate completion"),
    )
    assert len(h.payload["messages"]) == 2
    h.body["request_id"] = "second"
    assert store.message_count(fid) == 0
    assert (
        AsideStore(cfg.data_dir / "osd_aside.db").messages(thread["aside_id"])[1][
            "content"
        ]
        == "Blue."
    )

    def failed(*args, **kwargs):
        raise RuntimeError("unavailable")

    aside.handle(h, "POST", endpoint, {}, cfg, store, None, complete=failed)
    assert (
        h.code == 502
        and len(AsideStore(cfg.data_dir / "osd_aside.db").messages(thread["aside_id"]))
        == 2
    )
    monkeypatch.setattr(aside.team_policy, "may_use_session", lambda *args: False)
    aside.handle(h, "GET", endpoint.removesuffix("/messages"), {}, cfg, store, None)
    assert h.code == 404


def test_runbook_cas_and_harvest_agree(session):
    store, _, _, _, folder = session
    books = HostRunbookManager(store)
    assert (
        books.update_runbook("ssh:lab", expected_revision=0, memory_md="First")[
            "memory_rev"
        ]
        == 1
    )
    with pytest.raises(ValueError, match="conflict"):
        books.update_runbook("ssh:lab", expected_revision=0, memory_md="Stale")
    assert books.read_runbook("ssh:lab")["memory_md"] == "First"
    assert HARVEST_MAX_FILE_BYTES == 100 * 1024 * 1024
    sizes = {"counts.H5AD": 7, "large.csv": HARVEST_MAX_FILE_BYTES + 1, "tiny.csv": 64}
    for name, size in sizes.items():
        with (folder / name).open("wb") as out:
            out.truncate(size)
    expected = classify_remote_outputs(
        [{"path": k, "size_bytes": v} for k, v in sizes.items()]
    )
    assert {d["path"] for d in expected["left_on_remote_files"]} == {
        "counts.H5AD",
        "large.csv",
    }
    assert classify_remote_outputs(
        [{"path": "boundary.csv", "size_bytes": HARVEST_MAX_FILE_BYTES}]
    )["harvest_files"]
    script = _ssh_harvest_script(shlex.quote(str(folder)), HARVEST_MAX_FILE_BYTES)
    proc = subprocess.run(
        ["sh", "-c", script], check=True, text=True, capture_output=True
    )
    assert "STAYED counts.H5AD" in proc.stdout and "SKIPPED large.csv" in proc.stdout
    with tarfile.open(folder / ".openai4s-harvest.tar.gz") as archive:
        assert archive.getnames() == ["./tiny.csv"]


def test_deviations_and_domain_provenance(tmp_path):
    delta = {
        "planned": "parametric",
        "actual": "rank",
        "reason": "skew",
        "impact": "estimand",
    }
    runtime = SimpleNamespace(
        invoke=lambda *a: [{"child_id": "one", "output": {"deviations": [delta]}}]
    )
    assert CollectChildrenTool().execute(runtime, {})[0]["deviations"] == [delta]
    assert all(pack.to_dict()["recommended_skill_ids"] for pack in BUILTIN_PACKS)
    folder = tmp_path / "skill"
    folder.mkdir()
    manifest = folder / "SKILL.md"
    importer = SkillImporter(tmp_path / "store")
    manifest.write_text("---\nname: example\nlicense: Proprietary\n---\n")
    with pytest.raises(ValueError):
        importer.import_directory(folder)
    manifest.write_text(
        "---\nname: example\nlicense: ISC\nsource_repo: study/example\n---\n"
    )
    r = importer.import_directory(folder)[0]
    assert r["license_spdx"] == "ISC" and r["source_repo"] == "study/example"
    (folder / "data.txt").write_text("abc")
    assert (
        r["imported_sha256"] != importer.import_directory(folder)[0]["imported_sha256"]
    )


def test_handoff_includes_durable_scoped_receipts_and_opt_in_aside(session):
    store, cfg, fid, project, folder = session
    plan = freeze_analysis_plan(store, project, fid, {"primary": "RNA"})
    store.set_setting(
        f"osd.review.latest:{fid}",
        json.dumps({"session_id": fid, "status": "reviewed"}),
    )
    side = AsideStore(cfg.data_dir / "osd_aside.db")
    side.get_or_create(fid, "a", excerpt="private-notes")
    args = ({"project_id": project}, {"frame_id": fid}, [], [], None, None)
    out = folder / "bundle.science.zip"
    export_rocrate_package(*args, out, store=store)
    with zipfile.ZipFile(out) as z:
        assert "ASIDE.json" not in z.namelist()
        provenance = json.loads(z.read("PROVENANCE.json"))
        assert provenance["review_receipt"]["status"] == "reviewed"
        assert provenance["frozen_plan"]["plan_hash"] == plan["plan_hash"]
    export_rocrate_package(
        *args,
        out,
        store=store,
        include={
            "aside": True,
            "review_receipt": False,
            "provenance": False,
            "notebook": False,
        },
    )
    with zipfile.ZipFile(out) as z:
        assert set(z.namelist()) == {
            "ASIDE.json",
            "FROZEN_PLAN.json",
            "REPORT.md",
            "ro-crate-metadata.json",
        }
        assert b"private-notes" in z.read("ASIDE.json")


@pytest.mark.parametrize(
    ("kind", "spec"),
    [
        ("contingency", {"counts": [[1, 4], [3, 2]]}),
        (
            "paired_design",
            {
                "rows": [
                    {"subject_id": 1, "group": "a"},
                    {"subject_id": 1, "group": "b"},
                ],
                "analysis": "unpaired",
            },
        ),
        (
            "pseudoreplication",
            {"rows": [{"donor_id": 1}, {"donor_id": 1}], "independent": True},
        ),
        ("complex_survey", {"columns": ["SEQN", "WTMEC2YR"]}),
        ("survival", {"events": 9, "n_predictors": 2}),
        ("elisa_4pl", {"replicates": {"s": [1, 4]}, "standard_signals": [1, 2, 1]}),
        ("multiple_testing", {"p_values": [0.01, 0.03]}),
    ],
)
def test_science_stat_host(session, kind, spec):
    pytest.importorskip("pandas")
    from openai4s.tools.osd_science_suite import execute_science_suite_host

    result = execute_science_suite_host(
        "stat_sanity", {"check_type": kind, "spec": spec}, runtime_context=session
    )
    assert result["assessed"] == [kind] and result["findings"][0]["check_type"] == kind


def test_native_diff_via_host_and_file_confinement(session):
    pytest.importorskip("pandas")
    from openai4s.tools.osd_science_suite import (
        ArtifactSchemaDiffTool,
        execute_science_suite_host,
    )

    folder = session[-1]
    (folder / "a.csv").write_text("v,group,old\n1,x,1\n2,x,0\n")
    (folder / "b.csv").write_text("v,group,new\n1.5,x,1\n2.5,y,1\n3.5,y,1\n")
    runtime = SimpleNamespace(
        invoke=lambda method, args: execute_science_suite_host(
            method, args, runtime_context=session
        )
    )
    diff = ArtifactSchemaDiffTool().execute(
        runtime, {"left": "a.csv", "right": "b.csv"}
    )
    assert diff["row_count_delta"] == 1
    assert diff["added_columns"] == ["new"] and diff["removed_columns"] == ["old"]
    assert (
        "v" in diff["dtype_changes"]
        and diff["numeric_shifts"]["v"]["right"]["mean"] == 2.5
    )
    assert diff["category_changes"]["group"]["delta"] == 1
    refused = ArtifactSchemaDiffTool().execute(
        runtime, {"left": "a.csv", "right": "../other.csv"}
    )
    assert set(refused) == {"error"}


def test_client_selected_annotation_version_and_typed_context(tmp_path, monkeypatch):
    from tests.test_annotation_version_binding import (
        _cfg,
        _runner,
        _Hub,
        _record,
        _png,
        _png_size,
    )
    from openai4s import llm
    from openai4s.server import local_auth

    hub = _Hub()
    cfg = _cfg(tmp_path)
    runner = _runner(tmp_path, hub)
    store = runner.store
    try:
        fid = store.new_frame(kind="turn", project_id="p")
        live = tmp_path / "figure.png"
        first = _record(store, live, _png(64, 18, (8, 9, 10)), frame_id=fid)
        frozen = tmp_path / "first.png"
        frozen.write_bytes(live.read_bytes())
        store.set_version_snapshot(first["version_id"], str(frozen))
        second = _record(store, live, _png(18, 64, (9, 9, 10)), frame_id=fid)
        alien = _record(
            store, tmp_path / "other.png", _png(2, 2, (0, 0, 0)), frame_id=fid
        )

        def post(version_id, **fields):
            h = object.__new__(gateway.make_handler(cfg, hub, runner))
            data = json.dumps(
                {
                    "artifact_id": first["artifact_id"],
                    "body": "check panel",
                    "version_id": version_id,
                    **fields,
                }
            ).encode()
            h.headers = {
                local_auth.TOKEN_HEADER: local_auth.load_or_mint(cfg.data_dir),
                "Content-Length": str(len(data)),
            }
            h.rfile, h.close_connection = io.BytesIO(data), False
            h.path = f"/api/v1/frames/{fid}/annotations"
            responses = []
            h._json = lambda obj, code=200: responses.append((code, obj))
            h._route("POST")
            return responses[-1]

        status, response = post(first["version_id"], checksum=first["checksum"])
        assert status == 201
        old_pin = store.get_annotation(response["annotation"]["annotation_id"])
        assert old_pin["checksum"] == first["checksum"]
        assert (
            post(alien["version_id"])[0] == 404
            and post(second["version_id"], checksum=first["checksum"])[0] == 400
        )
        pins = [old_pin, post(second["version_id"])[1]["annotation"]]
        pins[0].pop("checksum", None)
        monkeypatch.setattr(llm, "supports_vision_for", lambda _: True)
        st = runner._state(fid, "p")
        parts = runner._build_annotated_content(st, "Inspect", pins)
        assert [
            _png_size(b64decode(p["data"])) for p in parts if p["type"] == "image"
        ] == [(64, 18), (18, 64)]
        monkeypatch.setattr(llm, "supports_vision_for", lambda _: False)
        text = runner._build_annotated_content(
            st,
            "Inspect",
            [
                {
                    "kind": "pdf",
                    "locator": '{"page":3,"quote":"blue curve"}',
                    "body": "check",
                }
            ],
        )
        assert "[Pinned Locator Context]" in text and "blue curve" in text
    finally:
        runner.close()


@pytest.mark.parametrize(
    ("filename", "renderer"),
    [
        ("note.docx", "rich-doc"),
        ("x.h5ad", "matrix"),
        ("fit.plotly.json", "chart"),
        ("tree.nex", "tree"),
        ("papers.nbib", "references"),
        ("x.csv.gz", "table"),
    ],
)
def test_extended_renderer_catalog(filename, renderer):
    enabled = RendererRegistry(workbench_enabled=True)
    assert enabled.select({"filename": filename})["renderer"]["renderer_id"] == renderer


def test_workbench_routes_select_sheet_for_page_and_profile(tmp_path):
    from tests.test_artifact_workbench import _setup, _call, _save_snapshot

    xl = pytest.importorskip("openpyxl")
    _, runner, handler, fid = _setup(tmp_path)
    try:
        book = xl.Workbook()
        for sheet, val in [(book.active, 1), (book.create_sheet("Second"), 250)]:
            sheet.append(["value", "sheet"])
            sheet.append([val, "keep"])
            sheet.append([300, "omit"])
        stream = io.BytesIO()
        book.save(stream)
        path = runner.workspace_for_branch(fid, fid) / "values.xlsx"
        record = _save_snapshot(runner, fid, path, stream.getvalue())
        route = f"/artifacts/{record['artifact_id']}/table"
        for sheet, value in [("Second", 250), ("Sheet", 1)]:
            query = {
                "version_id": [record["version_id"]],
                "sheet": [sheet],
                "q_sheet": ["keep"],
            }
            code, page = _call(handler, "GET", route, query=query)
            assert code == 200 and page["rows"] == [[str(value), "keep"]]
            code, profile = _call(handler, "GET", route + "/profile", query=query)
            assert code == 200 and profile["columns"][0]["max"] == value
    finally:
        runner.close()


def test_native_tool_policy_and_scoped_nim_poll(session, monkeypatch):
    from openai4s.tools import osd_science_suite as suite

    registry = [cls() for cls in suite.SCIENCE_TOOL_TYPES]
    assert len({tool.name for tool in registry}) == 21
    assert "switch_specialist" in {tool.name for tool in registry}
    assert "manage_specialist" in {tool.name for tool in registry}
    assert "update_writing_profile" in {tool.name for tool in registry}
    assert "manage_packages" in {tool.name for tool in registry}
    assert {tool.name for tool in registry if tool.requires_approval} == {
        "citation_verify",
        "compute_runbook_update",
        "docx_edit",
        "bionemo_infer",
        "handoff_export",
        "update_writing_profile",
    }
    for tool in registry:
        assert not tool.needs_network or tool.screen_untrusted_output
        assert not tool.writes_files or tool.secret_path_key or tool.derived_write_path
    assert suite.BioNemoPollTool.read_only and not suite.BioNemoPollTool.writes_files

    class Client:
        def invoke(self, model, payload, workspace, *, max_polls):
            assert (
                model == "boltz2" and len(payload["polymers"]) == 1 and max_polls == 0
            )
            return {
                "model": model,
                "status": "pending",
                "request_id": "job-a",
                "artifacts": [],
            }

        def poll(self, model, request_id, workspace, *, max_polls):
            assert model == "boltz2" and request_id == "job-a"
            return {
                "model": model,
                "status": "completed",
                "result": {"score": 0.7},
                "artifacts": [],
            }

    monkeypatch.setattr(suite, "_nim_client", lambda ctx: Client())

    def invoke(method, args):
        return suite.execute_science_suite_host(method, args, runtime_context=session)

    assert len(invoke("bionemo_catalog", {})["models"]) == 10
    pending = invoke(
        "bionemo_infer", {"model": "boltz2", "reference": "human-insulin-b"}
    )
    assert pending["status"] == "pending"
    assert invoke("bionemo_poll", {"request_id": "job-a"})["result"] == {"score": 0.7}
    assert "error" in invoke("bionemo_poll", {"request_id": "foreign-job"})


def test_preview_table_forwards_sort_dir_filters_and_requires_session_id(session):
    store, cfg, fid, _, folder = session
    (folder / "metrics.csv").write_text(
        "gene,score,cohort\nTP53,10,A\nEGFR,50,B\nBRCA1,30,A\n",
        encoding="utf-8",
    )
    code, page = get_preview(
        session,
        "/table",
        "metrics.csv",
        sort=["score"],
        dir=["desc"],
        q_cohort=["A"],
    )
    assert code == 200
    assert [row[0] for row in page["rows"]] == ["BRCA1", "TP53"]
    assert page["sorted_by"] == "score"
    assert page["descending"] is True
    assert page["filters"] == {"cohort": "A"}

    code_json, page_json = get_preview(
        session,
        "/table",
        "metrics.csv",
        sort=["gene"],
        dir=["asc"],
        filters=[json.dumps({"cohort": "B"})],
    )
    assert code_json == 200
    assert page_json["rows"] == [["EGFR", "50", "B"]]

    code_bad, _ = get_preview(session, "/table", "metrics.csv", dir=["sideways"])
    assert code_bad == 400

    handler = Handler()
    assert preview.handle(
        handler,
        "GET",
        "/table",
        {"path": ["metrics.csv"]},
        cfg,
        store,
        SimpleNamespace(active_workspace_for=lambda _: folder),
    )
    assert handler.code == 400
