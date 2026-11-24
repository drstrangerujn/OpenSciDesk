"""Bounded molecule contact sheets from inline structure records."""

from __future__ import annotations

import math
import re
from collections import Counter
from pathlib import Path

_MAX_ATOMS = 128
_MAX_BONDS = 256
_MAX_BYTES = 4 * 1024 * 1024
_MASS = dict(
    H=1.008,
    B=10.81,
    C=12.011,
    N=14.007,
    O=15.999,
    F=18.998,
    Si=28.085,
    P=30.974,
    S=32.06,
    Cl=35.45,
    Br=79.904,
    I=126.904,
    Na=22.990,
    K=39.098,
    Li=6.94,
    Mg=24.305,
    Ca=40.078,
    Fe=55.845,
    Zn=65.38,
)
_VALENCE = dict(B=3, C=4, N=3, O=2, F=1, Si=4, P=3, S=2, Cl=1, Br=1, I=1)
_TOKEN = re.compile(r"Cl|Br|[BCNOPSFIbcnops]|\[[^\]\n]{1,40}\]|%\d{2}|[0-9.()=#:/$\\-]")
_BRACKET = re.compile(
    r"\d*(Cl|Br|[A-Z][a-z]?|[bcnops])@{0,2}(H\d?)?([+-]+\d*)?(?::\d+)?"
)
_URL = re.compile(r"(?:\b[a-z][a-z0-9+.-]{0,31}:)?//\S+|\bwww\.\S+", re.I)


def _atom(symbol, x=0.0, y=0.0, hydrogens=None, charge=0):
    if not re.fullmatch(r"[A-Za-z][a-z]?", symbol) or not all(
        math.isfinite(v) and abs(v) <= 1e7 for v in (x, y)
    ):
        raise ValueError("Invalid atom or coordinates")
    return dict(
        element=symbol.capitalize(),
        x=x,
        y=y,
        aromatic=symbol.islower(),
        hydrogens=hydrogens,
        charge=charge,
    )


def _smiles(s):
    if len(s) > 2048:
        raise ValueError("SMILES exceeds preview limit")
    atoms, bonds, branches, rings = [], [], [], {}
    last = order = None
    pos = 0

    def connect(a, b, specified):
        aromatic = atoms[a]["aromatic"] and atoms[b]["aromatic"]
        bonds.append((a, b, specified or (1.5 if aromatic else 1)))

    while pos < len(s):
        match = _TOKEN.match(s, pos)
        if not match:
            raise ValueError("Unsupported SMILES token")
        t = match[0]
        pos = match.end()
        if t == "(":
            if last is None or len(branches) >= 32:
                raise ValueError("Invalid or deeply nested SMILES branch")
            branches.append(last)
        elif t == ")":
            if not branches or order is not None:
                raise ValueError("Invalid SMILES branch")
            last = branches.pop()
        elif t == ".":
            if last is None or order is not None:
                raise ValueError("Invalid fragment separator")
            last = None
        elif t in ("-", "=", "#", ":", "/", "\\", "$"):
            if last is None or order is not None:
                raise ValueError("Invalid SMILES bond")
            order = {"=": 2, "#": 3, ":": 1.5, "$": 4}.get(t, 1)
        elif t[0].isdigit() or t[0] == "%":
            if last is None:
                raise ValueError("Invalid ring closure")
            if t in rings:
                start, first = rings.pop(t)
                if start == last or (first and order and first != order):
                    raise ValueError("Invalid ring bond")
                connect(start, last, order or first)
            else:
                rings[t] = (last, order)
            order = None
        else:
            if len(atoms) >= _MAX_ATOMS:
                raise ValueError("Molecule exceeds preview atom limit")
            if t.startswith("["):
                m = _BRACKET.fullmatch(t[1:-1])
                if not m:
                    raise ValueError("Unsupported bracket atom")
                h = int(m[2][1:] or 1) if m[2] else 0
                q = m[3] or ""
                charge = (int(q[1:]) if q[1:].isdigit() else len(q)) * (
                    -1 if q.startswith("-") else 1
                )
                atom = _atom(m[1], hydrogens=h, charge=charge)
            else:
                atom = _atom(t)
            atoms.append(atom)
            if last is not None:
                connect(last, len(atoms) - 1, order)
            last = len(atoms) - 1
            order = None
    if not atoms or last is None or branches or rings or order is not None:
        raise ValueError("Incomplete SMILES")
    return atoms, bonds


def _mol(block):
    lines = block.splitlines()
    header = next(
        (i for i, line in enumerate(lines[:5]) if re.search(r"V[23]000\s*$", line)),
        None,
    )
    if header is None:
        raise ValueError("Missing molfile counts line")
    counts = lines[header]
    atoms, bonds = [], []
    if "V3000" in counts:
        ids = {}
        section = ""
        expected = None
        for line in lines[header + 1 :]:
            if not line.startswith("M  V30 "):
                continue
            fields = line[7:].split()
            if fields[:1] == ["COUNTS"]:
                expected = (int(fields[1]), int(fields[2]))
                if (
                    not 1 <= expected[0] <= _MAX_ATOMS
                    or not 0 <= expected[1] <= _MAX_BONDS
                ):
                    raise ValueError("Molecule exceeds preview limits")
            elif fields[:1] == ["BEGIN"]:
                section = fields[1]
            elif fields[:1] == ["END"]:
                section = ""
            elif section == "ATOM":
                if len(atoms) >= _MAX_ATOMS or fields[0] in ids:
                    raise ValueError("Invalid V3000 atom table")
                ids[fields[0]] = len(atoms)
                charge = next(
                    (int(item[4:]) for item in fields[6:] if item.startswith("CHG=")), 0
                )
                atoms.append(
                    _atom(fields[1], float(fields[2]), float(fields[3]), charge=charge)
                )
            elif section == "BOND":
                if (
                    len(bonds) >= _MAX_BONDS
                    or fields[2] not in ids
                    or fields[3] not in ids
                ):
                    raise ValueError("Invalid V3000 bond table")
                bonds.append((ids[fields[2]], ids[fields[3]], int(fields[1])))
        if expected != (len(atoms), len(bonds)):
            raise ValueError("Incomplete V3000 connection table")
    else:
        n, b = int(counts[:3]), int(counts[3:6])
        if (
            not 1 <= n <= _MAX_ATOMS
            or not 0 <= b <= _MAX_BONDS
            or len(lines) <= header + n + b
        ):
            raise ValueError("Invalid or oversized molfile counts")
        for line in lines[header + 1 : header + 1 + n]:
            x, y, _, el, *rest = line.split()
            charge = (
                {1: 3, 2: 2, 3: 1, 5: -1, 6: -2, 7: -3}.get(int(rest[1]), 0)
                if len(rest) > 1
                else 0
            )
            atoms.append(_atom(el, float(x), float(y), charge=charge))
        for line in lines[header + 1 + n : header + 1 + n + b]:
            bonds.append((int(line[:3]) - 1, int(line[3:6]) - 1, int(line[6:9])))
        for line in lines[header + 1 + n + b :]:
            if line.startswith("M  CHG"):
                fields = line.split()[3:]
                for i in range(0, len(fields), 2):
                    idx = int(fields[i]) - 1
                    if not 0 <= idx < n:
                        raise ValueError("Invalid charged atom index")
                    atoms[idx]["charge"] = int(fields[i + 1])
            if line.startswith("M  END"):
                break
    return atoms, [(a, b, 1.5 if o == 4 else o) for a, b, o in bonds]


def _graph(atoms, bonds):
    adj = [[] for _ in atoms]
    seen = set()
    if len(bonds) > _MAX_BONDS:
        raise ValueError("Too many bonds")
    for a, b, order in bonds:
        key = tuple(sorted((a, b)))
        if not 0 <= a < len(atoms) or not 0 <= b < len(atoms) or a == b or key in seen:
            raise ValueError("Invalid bond endpoints")
        if order not in (1, 1.5, 2, 3, 4):
            raise ValueError("Unsupported query bond")
        seen.add(key)
        adj[a].append((b, order))
        adj[b].append((a, order))
    # Graph bridges identify single bonds outside rings, including between two rings.
    depths = {}
    bridges = set()
    components = []

    def visit(i, parent, depth):
        depths[i] = low = depth
        components[-1].append(i)
        for j, _ in adj[i]:
            if j == parent:
                continue
            if j in depths:
                low = min(low, depths[j])
                continue
            child = visit(j, i, depth + 1)
            low = min(low, child)
            if child > depth:
                bridges.add(tuple(sorted((i, j))))
        return low

    for i in range(len(atoms)):
        if i not in depths:
            components.append([])
            visit(i, None, 0)
    return adj, bridges, components


def _layout(atoms, adj, bridges, components):
    """Deterministic ring polygons and branched chains, separated by fragment."""
    offset = 0
    for comp in components:
        ring_atoms = [
            i
            for i in comp
            if any(tuple(sorted((i, j))) not in bridges for j, _ in adj[i])
        ]
        pos = {}
        if ring_atoms:
            r = max(1, len(ring_atoms) / (2 * math.pi))
            for k, i in enumerate(ring_atoms):
                angle = 2 * math.pi * k / len(ring_atoms)
                pos[i] = (r * math.cos(angle), r * math.sin(angle), angle)
        else:
            pos[comp[0]] = (0, 0, 0)
        queue = list(pos)
        for i in queue:
            x, y, direction = pos[i]
            children = [j for j, _ in adj[i] if j not in pos]
            for k, j in enumerate(children):
                angle = direction + (
                    (k - (len(children) - 1) / 2) * 1.1
                    if len(children) > 1
                    else (0.45 if i % 2 == 0 else -0.45)
                )
                pos[j] = (x + math.cos(angle), y + math.sin(angle), angle)
                queue.append(j)
        left = min(p[0] for p in pos.values())
        for i, (x, y, _) in pos.items():
            atoms[i].update(x=round(offset + x - left, 4), y=round(y, 4))
        offset += max(p[0] for p in pos.values()) - left + 2


def _estimates(atoms, bonds, adj, bridges, components):
    elements = Counter(a["element"] for a in atoms)
    hbd = hba = 0
    amide_bonds = set()
    for i, atom in enumerate(atoms):
        el, charge = atom["element"], atom["charge"]
        val = _VALENCE.get(el, 0) + (
            charge if el in ("N", "O") else -abs(charge) if el == "C" else 0
        )
        h = atom["hydrogens"]
        if h is None:
            h = max(0, math.floor(val - sum(order for _, order in adj[i])))
        elements["H"] += h
        attached_h = h or any(atoms[j]["element"] == "H" for j, _ in adj[i])
        if el in ("N", "O") and attached_h:
            hbd += 1
        carbonyl = [
            j
            for j, order in adj[i]
            if order == 1
            and atoms[j]["element"] == "C"
            and any(korder == 2 and atoms[k]["element"] == "O" for k, korder in adj[j])
        ]
        if el == "N":
            amide_bonds.update(tuple(sorted((i, j))) for j in carbonyl)
        if charge <= 0 and (
            (el == "O" and not (carbonyl and attached_h))
            or (el == "N" and not carbonyl and not (atom["aromatic"] and attached_h))
        ):
            hba += 1
    order = (["C", "H"] if elements["C"] else []) + sorted(
        el for el in elements if not elements["C"] or el not in ("C", "H")
    )
    formula = "".join(
        el + (str(elements[el]) if elements[el] > 1 else "")
        for el in order
        if elements[el]
    )
    mw = (
        round(sum(_MASS[el] * n for el, n in elements.items()), 3)
        if all(el in _MASS for el in elements)
        else None
    )
    logp = round(
        0.54 * elements["C"]
        + 0.55 * (elements["Cl"] + elements["Br"] + elements["I"])
        - 1.15 * elements["O"]
        - 1.0 * elements["N"],
        2,
    )
    rotatable = bridges - amide_bonds
    rot = sum(
        o == 1
        and len(adj[a]) > 1
        and len(adj[b]) > 1
        and tuple(sorted((a, b))) in rotatable
        for a, b, o in bonds
    )
    return dict(
        formula=formula,
        mw=mw,
        heavy_atoms=sum(a["element"] != "H" for a in atoms),
        rings=len(bonds) - len(atoms) + len(components),
        rotatable_bonds=rot,
        hbd=hbd,
        hba=hba,
        clogp_est=logp,
        tpsa_est=round(17.1 * elements["O"] + 12.9 * elements["N"], 2),
        lipinski_violations=sum((mw > 500, logp > 5, hbd > 5, hba > 10))
        if mw is not None
        else None,
    )


def _rdkit(source, smiles):
    try:
        from rdkit import Chem
        from rdkit.Chem import (
            Crippen,
            Descriptors,
            Lipinski,
            rdDepictor,
            rdMolDescriptors,
        )
    except ImportError:
        return None
    mol = Chem.MolFromSmiles(source) if smiles else Chem.MolFromMolBlock(source)
    if (
        mol is None
        or not 1 <= mol.GetNumAtoms() <= _MAX_ATOMS
        or mol.GetNumBonds() > _MAX_BONDS
    ):
        raise ValueError("Invalid or oversized molecule")
    if not mol.GetNumConformers() or mol.GetConformer().Is3D():
        rdDepictor.Compute2DCoords(mol)
    conf = mol.GetConformer()
    atoms = [
        _atom(
            a.GetSymbol(),
            conf.GetAtomPosition(a.GetIdx()).x,
            conf.GetAtomPosition(a.GetIdx()).y,
            charge=a.GetFormalCharge(),
        )
        for a in mol.GetAtoms()
    ]
    bonds = [
        (b.GetBeginAtomIdx(), b.GetEndAtomIdx(), b.GetBondTypeAsDouble())
        for b in mol.GetBonds()
    ]
    mw, lp, donors, acceptors = (
        Descriptors.MolWt(mol),
        Crippen.MolLogP(mol),
        Lipinski.NumHDonors(mol),
        Lipinski.NumHAcceptors(mol),
    )
    return (
        atoms,
        bonds,
        dict(
            formula=rdMolDescriptors.CalcMolFormula(mol),
            mw=round(mw, 3),
            heavy_atoms=mol.GetNumHeavyAtoms(),
            rings=Lipinski.RingCount(mol),
            rotatable_bonds=Lipinski.NumRotatableBonds(mol),
            hbd=donors,
            hba=acceptors,
            clogp_est=round(lp, 3),
            tpsa_est=round(rdMolDescriptors.CalcTPSA(mol), 3),
            lipinski_violations=sum((mw > 500, lp > 5, donors > 5, acceptors > 10)),
        ),
    )


def _svg(atoms, bonds):
    xmin, xmax = min(a["x"] for a in atoms), max(a["x"] for a in atoms)
    ymin, ymax = min(a["y"] for a in atoms), max(a["y"] for a in atoms)
    scale = min(190 / max(1, xmax - xmin), 110 / max(1, ymax - ymin))
    xy = [
        (
            105 + scale * (a["x"] - (xmin + xmax) / 2),
            65 - scale * (a["y"] - (ymin + ymax) / 2),
        )
        for a in atoms
    ]
    parts = ['<svg viewBox="0 0 210 130" role="img">']
    joined = set()
    for a, b, o in bonds:
        joined.update((a, b))
        x, y = xy[a]
        u, v = xy[b]
        dist = math.hypot(u - x, v - y) or 1
        for k in range(math.ceil(o)):
            d = (k - (math.ceil(o) - 1) / 2) * 3
            dash = ' stroke-dasharray="2 2"' if o == 1.5 and k == 1 else ""
            dx, dy = (y - v) * d / dist, (u - x) * d / dist
            parts.append(
                f'<line x1="{x + dx:.2f}" y1="{y + dy:.2f}" '
                f'x2="{u + dx:.2f}" y2="{v + dy:.2f}" '
                f'stroke="#334155" stroke-width="1.6"{dash}/>'
            )
    for i, ((x, y), a) in enumerate(zip(xy, atoms)):
        if a["element"] != "C" or a["charge"] or i not in joined:
            charge = a["charge"]
            label = a["element"] + (
                (str(abs(charge)) if abs(charge) > 1 else "")
                + ("+" if charge > 0 else "−")
                if charge
                else ""
            )
            parts.append(
                f'<text x="{x:.2f}" y="{y + 4:.2f}" text-anchor="middle" '
                'font-size="12" fill="#111827" stroke="white" stroke-width="3" '
                f'paint-order="stroke">{label}</text>'
            )
    return "".join(parts) + "</svg>"


def inspect_chemistry(path, *, filename=None, page=1, page_size=24, use_rdkit=True):
    suffix = Path(filename or path).suffix.lower()
    if suffix not in {".smi", ".smiles", ".sdf", ".mol"}:
        raise ValueError("Unsupported molecule format")
    smiles = suffix in {".smi", ".smiles"}
    page, page_size = max(1, int(page)), min(24, max(1, int(page_size)))
    with Path(path).open("rb") as handle:
        data = handle.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise ValueError("Chemistry input exceeds preview byte limit")
    content = data.decode("utf-8-sig", "replace").replace("\r\n", "\n")
    sources = (
        (
            s
            for s in content.splitlines()
            if s.strip() and not s.lstrip().startswith("#")
        )
        if smiles
        else (
            s
            for s in re.split(r"^\$\$\$\$[^\S\n]*\n?", content, flags=re.M)
            if s.strip()
        )
    )
    rows = []
    total = 0
    for index, source in enumerate(sources):
        total += 1
        if not (page - 1) * page_size <= index < page * page_size:
            continue
        name = ""
        try:
            if len(source) > 65536:
                raise ValueError("Molecule record exceeds preview limit")
            if smiles:
                parts = source.strip().split(None, 1)
                source, name = parts[0], parts[1] if len(parts) > 1 else ""
                if len(source) > 2048:
                    raise ValueError("SMILES exceeds preview limit")
            else:
                name = source.split("\n", 1)[0]
            result = _rdkit(source, smiles) if use_rdkit else None
            if result:
                atoms, bonds, desc = result
                method = "rdkit"
            else:
                atoms, bonds = _smiles(source) if smiles else _mol(source)
                adj, bridges, comps = _graph(atoms, bonds)
                if smiles or all(
                    a["x"] == atoms[0]["x"] and a["y"] == atoms[0]["y"] for a in atoms
                ):
                    _layout(atoms, adj, bridges, comps)
                desc = _estimates(atoms, bonds, adj, bridges, comps)
                method = "pure_python_estimate"
            desc.update(clogp=desc["clogp_est"], tpsa=desc["tpsa_est"])
            rows.append(
                dict(
                    index=index,
                    name=_URL.sub("", name[:256]),
                    atoms=[{k: a[k] for k in ("element", "x", "y")} for a in atoms],
                    bonds=[dict(source=a, target=b, order=o) for a, b, o in bonds],
                    svg=_svg(atoms, bonds),
                    descriptors=desc,
                    descriptor_method=method,
                )
            )
        except (ValueError, IndexError, OverflowError, RuntimeError) as exc:
            rows.append(dict(index=index, error=_URL.sub("", str(exc)[:160])))
    return dict(
        records=rows,
        page=page,
        page_size=page_size,
        total=total,
        has_more=page * page_size < total,
    )
