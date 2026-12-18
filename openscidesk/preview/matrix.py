"""Read matrix metadata and bounded samples without materializing expression values."""

from __future__ import annotations

import bz2
import gzip
import io
import math
import random
import struct
from collections import Counter
from pathlib import Path

from .budget import PreviewBudgetExceeded, bounded_payload

_MAX_POINTS = 10_000
_MAX_KEYS = 128
_MAX_SUMMARIES = 48


def _check_hdf(root, h5py):
    """Validate every link before any preview dataset is read."""
    pending = [(root, 0)]
    visited = set()
    count = 0
    while pending:
        group, depth = pending.pop()
        ident = h5py.h5o.get_info(group.id).addr
        if ident in visited:
            continue
        visited.add(ident)
        count += len(group)
        if count > 20_000 or depth > 64:
            raise ValueError("HDF5 metadata exceeds the preview budget")
        for key in group:
            link = group.get(key, getlink=True)
            if not isinstance(link, h5py.HardLink):
                raise ValueError("external or indirect HDF5 links are unsupported")
            obj = group[key]
            if isinstance(obj, h5py.Dataset):
                if obj.is_virtual or obj.external:
                    raise ValueError(
                        "external or virtual HDF5 datasets are unsupported"
                    )
            elif isinstance(obj, h5py.Group):
                pending.append((obj, depth + 1))


def _group(handle, key, h5py):
    item = handle.get(key)
    return item if isinstance(item, h5py.Group) else {}


def _stride(n, cap, seed):
    step = max(1, (n + cap - 1) // cap)
    start = random.Random(seed).randrange(min(step, max(1, n)))
    return slice(start, n, step)


def _shape(node, h5py):
    if isinstance(node, h5py.Dataset):
        return tuple(node.shape or ())
    if isinstance(node, h5py.Group) and "shape" in node.attrs:
        attr = node.attrs.get_id("shape")
        if attr.shape == (2,) and attr.dtype.kind in "iu":
            return tuple(int(v) for v in node.attrs["shape"])
    return ()


def _readable(ds):
    # A slice still decompresses each touched chunk in full. Restrict preview
    # reads to ordinary HDF5 filters and bounded, scalar numeric/string types.
    return (
        ds.dtype.kind in "biufSUO"
        and ds.dtype.itemsize <= 1024
        and (not ds.chunks or math.prod(ds.chunks) * ds.dtype.itemsize <= 4 * 1024**2)
        and all(
            k in {"gzip", "lzf", "shuffle", "fletcher32", "scaleoffset", "szip"}
            for k in ds._filters
        )
    )


def _decode_cap(node, cap, budget, h5py):
    """A strided point may touch a whole compressed chunk."""
    if isinstance(node, h5py.Group):  # AnnData categoricals store integer codes.
        node = node.get("codes")
    if not isinstance(node, h5py.Dataset) or not node.chunks:
        return cap
    chunk_bytes = math.prod(node.chunks) * node.dtype.itemsize
    chunks_per_row = 2 if node.ndim == 2 and node.chunks[1] == 1 else 1
    chunk_bytes *= chunks_per_row
    if (
        chunk_bytes == 0
        or math.ceil(node.shape[0] / node.chunks[0]) * chunk_bytes <= budget
    ):
        return cap
    return max(1, min(cap, budget // chunk_bytes))


def _vector(ds, selector, h5py):
    if not isinstance(ds, h5py.Dataset) or ds.ndim != 1 or not _readable(ds):
        return None
    if ds.dtype.kind in "OSU":
        if h5py.check_string_dtype(ds.dtype) is None:
            return None
        # Request fixed-width output directly from HDF5: avoid constructing a
        # Python list of arbitrarily large variable-length strings.
        labels = ds.astype("S129")[selector]
        if any(len(v) > 128 for v in labels):
            # Two labels truncated to a shared prefix would merge categories.
            return None
        return [v.decode("utf-8", "replace") for v in labels]
    return [
        v.item() if ds.dtype.kind != "f" or math.isfinite(v) else None
        for v in ds[selector]
    ]


def _obs_values(node, selector, h5py):
    if isinstance(node, h5py.Group):
        codes, cats = node.get("codes"), node.get("categories")
        if not isinstance(cats, h5py.Dataset) or not isinstance(codes, h5py.Dataset):
            return None, "unsupported"
        if cats.ndim != 1 or len(cats) > 4096 or codes.dtype.kind not in "iu":
            return None, "unsupported"
        labels = _vector(cats, slice(None), h5py)
        indices = _vector(codes, selector, h5py)
        if labels is None or indices is None:
            return None, "unsupported"
        return [
            labels[i] if 0 <= i < len(labels) else None for i in indices
        ], "categorical"
    values = _vector(node, selector, h5py)
    if values is None:
        return None, "unsupported"
    return values, "numeric" if node.dtype.kind in "iuf" else "categorical"


def _summary(values, kind, n):
    if values is None:
        return {"type": "unsupported"}
    valid = [v for v in values if v is not None]
    summary = {
        "type": kind,
        "sample_rows": len(values),
        "sample_scope": "full" if len(values) == n else "sampled",
        "missing": len(values) - len(valid),
    }
    if kind == "numeric":
        summary.update(min=min(valid, default=None), max=max(valid, default=None))
    else:
        counts = Counter(str(v) for v in valid)
        summary.update(counts=dict(counts.most_common(64)), category_count=len(counts))
    return summary


def _hdf(path, fmt, *, embedding, color, seed, cap, format=None):
    try:
        import h5py
    except ImportError as exc:
        raise ValueError("HDF5 preview requires h5py") from exc
    with h5py.File(path, "r") as f:
        _check_hdf(f, h5py)
        loom = fmt == "loom"
        matrix = f.get("matrix" if loom else "X")
        obs = _group(f, "col_attrs" if loom else "obs", h5py)
        var = _group(f, "row_attrs" if loom else "var", h5py)
        obsm = obs if loom else _group(f, "obsm", h5py)
        shape = _shape(matrix, h5py)
        if len(shape) == 2:
            n, m = reversed(shape) if loom else shape
        elif not loom and "_index" in obs and "_index" in var:
            n, m = len(obs["_index"]), len(var["_index"])
        else:
            raise ValueError("matrix dimensions are unavailable")
        if n < 0 or m < 0:
            raise ValueError("invalid matrix dimensions")
        obs_keys = [k for k in obs if k != "_index"][:_MAX_KEYS]
        embedding_keys = [
            k
            for k in obsm
            if isinstance(obsm[k], h5py.Dataset)
            and obsm[k].ndim == 2
            and obsm[k].shape[0] == n
            and obsm[k].shape[1] >= 2
            and obsm[k].dtype.kind in "iuf"
            and obsm[k] != matrix
            and _readable(obsm[k])
        ][:_MAX_KEYS]
        if loom:
            obs_keys = [k for k in obs_keys if k not in embedding_keys]
        if color and color not in obs_keys:
            raise ValueError("unknown observation color column")
        if embedding and embedding not in embedding_keys:
            raise ValueError("unknown or unsupported embedding")
        if not embedding:
            embedding = next(
                (k for k in ("X_umap", "X_pca", "X_tsne") if k in embedding_keys),
                next(iter(embedding_keys), None),
            )
        obs_summary = {}
        selected = obs_keys[:_MAX_SUMMARIES]
        if color and color not in selected:
            selected.append(color)
        for key in selected:
            sample_cap = _decode_cap(obs[key], 1024, 1024**2, h5py)
            vals, kind = _obs_values(obs[key], _stride(n, sample_cap, seed), h5py)
            obs_summary[key] = _summary(vals, kind, n)
        points = []
        columnar = None
        if embedding:
            sample_cap = _decode_cap(obsm[embedding], cap, 16 * 1024**2, h5py)
            if color:
                sample_cap = _decode_cap(obs[color], sample_cap, 8 * 1024**2, h5py)
            selector = _stride(n, sample_cap, seed)
            colors = None
            if color:
                colors, _ = _obs_values(obs[color], selector, h5py)
                if colors is None:
                    raise ValueError("unsupported observation color type")
            coords = obsm[embedding][selector, :2]
            if colors is not None and len(coords) != len(colors):
                raise ValueError("embedding and color column have different lengths")
            for i, (x, y) in enumerate(coords):
                if math.isfinite(x) and math.isfinite(y):
                    point = {"x": float(x), "y": float(y)}
                    if colors is not None:
                        point["color"] = colors[i]
                    points.append(point)
            if str(format or "").strip().lower() == "columnar":
                # Same sampled points, encoded column-wise: one x/y/color
                # array triple instead of a list of per-point objects, which
                # roughly halves the JSON size of a large scatter.
                from openai4s.server.preview_engine import encode_columnar_points

                columnar = encode_columnar_points(
                    [v for v in coords[:, 0]],
                    [v for v in coords[:, 1]],
                    list(colors) if colors is not None else None,
                )
        embedding_payload = None
        if embedding:
            embedding_payload = {
                "key": embedding,
                "color": color or None,
                "seed": seed,
                "sampled": len(points),
                "total": n,
            }
            if columnar is not None:
                embedding_payload["columnar"] = columnar
            else:
                embedding_payload["points"] = points
        return {
            "format": fmt,
            "n_obs": n,
            "n_vars": m,
            "obs": obs_summary,
            "obs_columns": obs_keys,
            "var": list(var)[:_MAX_KEYS],
            "layers": list(_group(f, "layers", h5py))[:_MAX_KEYS],
            "uns": list(_group(f, "attrs" if loom else "uns", h5py))[:_MAX_KEYS],
            "obsm": list(obsm)[:_MAX_KEYS] if not loom else embedding_keys,
            "embedding_keys": embedding_keys,
            "embedding": embedding_payload,
        }


def _array(path, fmt):
    try:
        import numpy as np
    except ImportError as exc:
        raise ValueError("array preview requires numpy") from exc
    arrays = {}
    if fmt == "npy":
        with path.open("rb") as source:
            if source.read(6) != b"\x93NUMPY":
                raise ValueError("expected an NPY header")
        arr = np.load(path, allow_pickle=False, mmap_mode="r")
        if not isinstance(arr, np.ndarray):
            raise ValueError("expected a NumPy array")
        arrays["array"] = {"shape": list(arr.shape), "dtype": str(arr.dtype)}
        shape = arr.shape
    else:
        # Read only bounded .npy headers, even if the whole array is compressed.
        # Do not call NpzFile.__getitem__ for an arbitrary array.
        from .tabular import checked_zip

        with path.open("rb") as source, checked_zip(source, 256) as archive:
            members = archive.infolist()
            if len(members) > 256:
                raise ValueError("array inventory exceeds preview budget")
            for member in members:
                if not member.filename.endswith(".npy"):
                    raise ValueError("unsupported non-array member in NPZ")
                key = member.filename[:-4]
                if key in arrays:
                    raise ValueError("duplicate array name")
                with archive.open(member) as stream:
                    version = np.lib.format.read_magic(stream)
                    if version == (1, 0):
                        shape, _, dtype = np.lib.format.read_array_header_1_0(stream)
                    elif version == (2, 0):
                        shape, _, dtype = np.lib.format.read_array_header_2_0(stream)
                    else:
                        raise ValueError("unsupported array header version")
                    if dtype.hasobject:
                        raise ValueError("object arrays cannot be previewed")
                    if (
                        math.prod(shape) * dtype.itemsize
                        != member.file_size - stream.tell()
                    ):
                        raise ValueError("array size differs from its header")
                arrays[key] = {"shape": list(shape), "dtype": str(dtype)}
            shape = next(
                (v["shape"] for v in arrays.values() if len(v["shape"]) == 2), ()
            )
            if {"shape", "data", "indices", "indptr"} <= arrays.keys():
                item = archive.getinfo("shape.npy")
                if item.file_size <= 8192 and arrays["shape"]["shape"] == [2]:
                    with archive.open(item) as stream:
                        dims = np.load(stream, allow_pickle=False)
                    if dims.dtype.kind in "iu" and all(x >= 0 for x in dims):
                        shape = tuple(int(v) for v in dims)
    return {
        "format": fmt,
        "arrays": arrays,
        "n_obs": shape[0] if len(shape) else None,
        "n_vars": shape[1] if len(shape) > 1 else None,
    }


def _r_dimensions(path, fmt):
    """Read the dim attribute of an ordinary atomic matrix in R XDR v2/v3.

    An R workspace wraps the first named object in a tagged pairlist. More
    complicated SEXP types, ALTREP and indirections stay metadata-only.
    """
    cap = 8 * 1024**2
    size = path.stat().st_size
    result = {
        "format": fmt,
        "bytes": size,
        "metadata_only": True,
        "n_obs": None,
        "n_vars": None,
        "note": "Shape unavailable; export a table or H5AD for inspection.",
    }
    if size > cap:
        return result
    with path.open("rb") as stream:
        magic = stream.read(3)
        stream.seek(0)
        if magic[:2] == b"\x1f\x8b":
            with gzip.GzipFile(fileobj=stream) as packed:
                raw = packed.read(cap + 1)
        elif magic == b"BZh":
            with bz2.BZ2File(stream) as packed:
                raw = packed.read(cap + 1)
        else:
            raw = stream.read(cap + 1)
    if len(raw) > cap:
        return result
    wire = io.BytesIO(raw)

    def integer():
        return struct.unpack(">i", wire.read(4))[0]

    def symbol():
        if integer() != 1 or integer() & 255 != 9:  # SYMSXP / CHARSXP
            raise ValueError("expected an R symbol")
        length = integer()
        if not 0 <= length <= 1024:
            raise ValueError("invalid R symbol")
        return wire.read(length).decode("utf-8", "replace")

    try:
        if fmt == "rda" and wire.read(5) not in (b"RDX2\n", b"RDX3\n"):
            return result
        if wire.read(2) != b"X\n":
            return result
        version = integer()
        if version not in (2, 3):
            return result
        integer()  # Writer version.
        integer()  # Minimum reader version.
        if version == 3:
            length = integer()
            if not 0 <= length <= 128:
                return result
            wire.read(length)
        if fmt == "rda":
            if integer() != 1026:  # Tagged LISTSXP, without attributes.
                return result
            result["object_name"] = symbol()
        flags = integer()
        width = {10: 4, 13: 4, 14: 8, 15: 16, 24: 1}.get(flags & 255)
        if not width or not flags & 512:
            return result
        count = integer()
        if count < 0 or width * count > len(raw) - wire.tell():
            return result
        wire.seek(width * count, 1)
        if integer() != 1026 or symbol() != "dim" or integer() != 13 or integer() != 2:
            return result
        rows, cols = integer(), integer()
        if rows >= 0 and cols >= 0 and rows * cols == count:
            result.update(n_obs=rows, n_vars=cols, serialization_version=version)
            del result["note"]
    except (ValueError, struct.error):
        pass
    return result


def inspect_matrix(path, **kwargs):
    path = Path(path)
    fmt = Path(kwargs.get("filename") or path.name).suffix.lower().lstrip(".")
    wire_format = str(kwargs.get("format") or "").strip().lower()
    if fmt in {"h5ad", "loom"}:
        data = _hdf(
            path,
            fmt,
            embedding=kwargs.get("embedding") or kwargs.get("embedding_key"),
            color=kwargs.get("color") or kwargs.get("color_by"),
            seed=int(kwargs.get("seed", 0)),
            cap=max(1, min(_MAX_POINTS, int(kwargs.get("max_points", _MAX_POINTS)))),
            format=wire_format,
        )
    elif fmt in {"npy", "npz"}:
        data = _array(path, fmt)
    elif fmt in {"rds", "rda"}:
        data = _r_dimensions(path, fmt)
    else:
        raise ValueError("unsupported matrix format")
    # Long color labels can exhaust the wire budget before the point limit.
    # Thin the existing deterministic stride to retain coverage of the dataset.
    while True:
        try:
            return bounded_payload(data)
        except PreviewBudgetExceeded:
            sample = data.get("embedding")
            if not sample:
                raise
            if "points" in sample:
                if len(sample["points"]) < 2:
                    raise
                sample["points"] = sample["points"][::2]
                sample["sampled"] = len(sample["points"])
            elif "columnar" in sample:
                columnar = sample["columnar"]
                if columnar.get("count", 0) < 2:
                    raise
                columnar["x"] = columnar["x"][::2]
                columnar["y"] = columnar["y"][::2]
                for key in ("color_values", "color_codes"):
                    if key in columnar:
                        columnar[key] = columnar[key][::2]
                columnar["count"] = len(columnar["x"])
                sample["sampled"] = columnar["count"]
            else:
                raise
