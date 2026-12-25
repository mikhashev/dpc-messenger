"""The peer's side of a music job that runs on another node's engines (ADR-054 S2).

The job, its seed, its takes, its provenance record and its library entry stay on this node (D1);
`compute: {kind: "remote_node", node_id}` says where its model-backed step runs, and
`params.engine` keeps the engine word. `RemoteMusicEngine` makes the typed call through the
coordinator (`request_music_call`) where the runner would call a local engine; in this version it
offers `yue2.synth` only.

What the owner reports is evidence, not a verdict (D8): `remote_job_params` reads the node's kept
capability report to check that the step and the adapters are shared; `remote_take_facts` builds
the record's extra facts from a passport, and the licence is computed by this node's own table
(`provenance.licence_record`, in `build_yue2_record`) from the names the passport carries; what the
owner said of it is kept beside as `asserted_by`.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Mapping, Optional, Tuple

from . import job_schemas as js
from . import provenance as prov
from .peer_calls import YUE2_SYNTH, call_params_of

# The owner's own call bound is its `music.peer_wait_s`; this node waits as long, by the same default.
PEER_WAIT_S_DEFAULT = 1800.0
# yue2.py `INSTRUMENTAL_ADAPTER_SCALE`: the instrumental adapter's README scale, the same on every node.
INSTRUMENTAL_ADAPTER_SCALE = 1.0
_LICENCE_KEY_RE = re.compile(r"^[a-z0-9.+-]{1,96}$")
_SHORT = 128


class RemoteCallFailed(Exception):
    """A music call on another node that ended without an output; `message` is the job's reason.
    `busy`: the node refused it because its card was not free (Amendment 2), so a later try may pass."""

    def __init__(self, message: str, *, busy: bool = False):
        super().__init__(message)
        self.message = message
        self.busy = busy


def _node_words(node_id: str, name: Optional[str] = None) -> str:
    return f"node {name}" if isinstance(name, str) and name.strip() else f"node {node_id[:20]}"


def remote_job_params(params: Mapping[str, Any], report: Optional[Mapping[str, Any]], node_id: str, *,
                      at: str) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]], Optional[str]]:
    """`(params, engine_choice, unsupported reason or None)` of a `generate_from_text` job to run on
    `node_id`, from its kept report (`normalize_peer_report`, with `name`). Raises `ParamsError` for an
    adapter the node does not share. An Instrumental job takes the node's shared instrumental adapter
    by rule; without one it is refused with the reason, never moved silently (D4)."""
    out = dict(params)
    where = _node_words(node_id, (report or {}).get("name"))
    if js.engine_of(out) != js.ENGINE_YUE2:
        return out, None, f"only YuE2 runs on another node in this version (ADR-054 S2), not on {where}"
    if not isinstance(report, Mapping):
        return out, None, f"{where} has not said which music steps it shares (not connected, or not asked yet)"
    step = (report.get("steps") or {}).get(YUE2_SYNTH) or {}
    if step.get("status") != "shared":
        state = step.get("state")
        return out, None, (f"YuE2 on {where} cannot run now ({state})" if step.get("status") == "unavailable"
                           else f"{where} does not share YuE2")
    shared = [a for a in report.get("adapters") or [] if isinstance(a, Mapping) and isinstance(a.get("name"), str)]
    names = {a["name"] for a in shared}
    for a in out.get("adapters") or []:
        if a.get("name") not in names:
            raise js.ParamsError("adapters", f"adapter {a.get('name')!r} is not shared by {where}")
    if out.get("lyrics") is not None:
        return out, None, None
    purpose = next((a["name"] for a in shared if a.get("kind") == "instrumental"), None)
    if purpose is None:
        return out, None, (f"Instrumental on YuE2 on {where} needs its instrumental adapter, which {where} "
                           "does not share")
    adapters = list(out.get("adapters") or [])
    if not any(a.get("name") == purpose for a in adapters):
        if len(adapters) >= js.YUE2_ADAPTERS_MAX:
            raise js.ParamsError("adapters", f"an Instrumental job on YuE2 runs with the instrumental adapter "
                                             f"{purpose}, and {js.YUE2_ADAPTERS_MAX} adapters are already named")
        adapters.append({"name": purpose, "music": INSTRUMENTAL_ADAPTER_SCALE, "sound": INSTRUMENTAL_ADAPTER_SCALE})
    out["adapters"] = adapters
    return out, {"rule": "instrumental", "engine": js.ENGINE_YUE2, "adapters": [purpose], "fallback": None,
                 "at": at, "fell_back": None,
                 "reason": f"Instrumental: YuE2 on {where} with its instrumental adapter {purpose}"}, None


def _short(value: Any, limit: int = _SHORT) -> Optional[str]:
    return value[:limit] if isinstance(value, str) else None


def _local_audiocpp_models(models: Dict[str, Dict[str, Any]], backbone: str, precision: str) -> Dict[str, Dict[str, Any]]:
    """Recompute audio.cpp model licence entries from THIS node's own table (ADR-054 D8), never
    trusting any licence field carried by a peer's passport."""
    from . import audiocpp as ac
    from .capabilities import yue2_audiocpp_model_entry
    out: Dict[str, Dict[str, Any]] = {}
    precs = ac.YUE2_PRECISIONS.get(backbone)
    chosen = precs.get(precision) if isinstance(precs, Mapping) else None
    for role, item in models.items():
        clean = {k: item[k] for k in ("file", "sha256", "bytes", "choice") if k in item}
        clean["size_bytes"] = clean.get("bytes")
        fname = clean.get("file")
        if role == "model" and chosen is not None and fname == chosen.package.name:
            clean.update(yue2_audiocpp_model_entry(backbone, precision, fname))
        elif role == "vae" and chosen is not None and fname == ac.YUE2_STOCK_VAE.name:
            from ..managers import music_model_fetcher as mmf
            pinned = mmf.for_package(ac.YUE2_FAMILY, backbone).COMPANIONS[ac.YUE2_STOCK_VAE.as_posix()]
            clean.update({"name": "YuE2 VAE",
                          "source_url": f"https://huggingface.co/{pinned.repo}/blob/{pinned.revision}/{pinned.name}",
                          "licence_url": ac.package_licence_url(ac.YUE2_FAMILY, backbone),
                          "licence": ac.package_licence(ac.YUE2_FAMILY, backbone)})
        else:
            clean["licence"] = prov.LICENCE_UNKNOWN
        out[role] = clean
    return out


def passport_identity(passport: Mapping[str, Any]) -> Dict[str, Any]:
    """The identity `build_yue2_record` / `build_yue2_audiocpp_record` reads, from a passport's names
    and hashes (never paths)."""
    engine = passport.get("engine") if passport.get("engine") in ("yue2.cpp", "audio.cpp") else "yue2.cpp"
    models: Dict[str, Dict[str, Any]] = {}
    for m in passport.get("models") or []:
        if isinstance(m, Mapping) and isinstance(m.get("role"), str):
            models[m["role"][:32]] = {k: m.get(k) for k in ("file", "sha256", "bytes", "choice") if m.get(k) is not None}
    if engine == "audio.cpp":
        backbone = _short(passport.get("backbone"), 32) or ""
        precision = _short(passport.get("precision"), 32) or ""
        models = _local_audiocpp_models(models, backbone, precision)
    version = passport.get("engine_version")
    commit = passport.get("engine_commit")
    out: Dict[str, Any] = {
        "engine": engine,
        "version": version if isinstance(version, str) and version != prov.NOT_STORED else None,
        "commit": commit if isinstance(commit, str) and commit != prov.NOT_STORED else None,
        "binaries": passport.get("engine_binaries") if isinstance(passport.get("engine_binaries"), list) else None,
        "models": models,
        "adapters": [a for a in passport.get("adapters") or [] if isinstance(a, Mapping)],
    }
    if isinstance(passport.get("build"), Mapping):
        out["build"] = passport["build"]
    if isinstance(passport.get("build_note"), str):
        out["build_note"] = passport["build_note"]
    return out


def _reported_licence(licence: Any) -> Optional[Dict[str, Any]]:
    """What the owner said the licence is, kept as its words: key, non_commercial and the parts."""
    if not isinstance(licence, Mapping):
        return None
    key = licence.get("key")
    nc = licence.get("non_commercial")
    parts = [{"role": _short(p.get("role"), 32), "name": _short(p.get("name")), "licence": _short(p.get("licence"), 96)}
             for p in licence.get("components") or [] if isinstance(p, Mapping)][:16]
    return {"key": key if isinstance(key, str) and _LICENCE_KEY_RE.match(key) else None,
            "non_commercial": nc if isinstance(nc, bool) else None, "components": parts}


def remote_take_facts(node_id: str, passport: Mapping[str, Any]) -> Dict[str, Any]:
    """What a take made on `node_id` adds to its record (D8): `computed_on`, `asserted_by` (the owner's
    licence words beside this node's own), the owner's device, and the backbone the passport names
    (the licence is read from it locally). Raises `RemoteCallFailed` for a passport that is neither
    yue2.cpp nor audio.cpp."""
    engine = passport.get("engine")
    if engine not in ("yue2.cpp", "audio.cpp"):
        raise RemoteCallFailed(f"node {node_id[:20]} returned an output whose passport names "
                               f"{_short(engine, 48)!r}, not yue2.cpp or audio.cpp")
    sent = passport.get("sent")
    if engine == "audio.cpp":
        req = sent.get("request") if isinstance(sent, Mapping) else None
        opts = req.get("options") if isinstance(req, Mapping) else None
        if not (isinstance(sent, Mapping) and isinstance(req, Mapping) and isinstance(opts, Mapping)
                and isinstance(opts.get("style"), str)
                and isinstance(req.get("seed"), int) and not isinstance(req.get("seed"), bool)):
            raise RemoteCallFailed(f"node {node_id[:20]} returned an output whose passport lacks the request it ran")
    else:
        if not (isinstance(sent, Mapping) and isinstance(sent.get("style"), str)
                and all(isinstance(sent.get(k), int) and not isinstance(sent.get(k), bool) for k in ("seed", "lm_seed"))):
            raise RemoteCallFailed(f"node {node_id[:20]} returned an output whose passport lacks the request it ran")
    device = passport.get("device") if isinstance(passport.get("device"), Mapping) else None
    backbone = _short(passport.get("backbone"), 32) or prov.NOT_STORED
    facts: Dict[str, Any] = {
        "engine": engine,
        "computed_on": {"kind": js.COMPUTE_REMOTE_NODE, "node_id": node_id},
        "asserted_by": {"node_id": node_id, "reported_licences": _reported_licence(passport.get("licence"))},
        "device": dict(device) if device else {"gpu": prov.NOT_STORED, "driver": prov.NOT_STORED},
        "backbone": backbone,
        "sent": dict(sent),
        "replay": dict(passport["replay"]) if isinstance(passport.get("replay"), Mapping) else {},
        "latent_sha256": (passport.get("engine_output") or {}).get("latent_sha256")
        if isinstance(passport.get("engine_output"), Mapping) else None,
        "identity": passport_identity(passport),
    }
    if engine == "audio.cpp":
        facts["precision"] = _short(passport.get("precision"), 32) or "q8_0"
    return facts


class RemoteMusicEngine:
    """Another node's music engine, as the runner calls it (ADR-054 D1): one typed call per variant."""

    KEY = js.ENGINE_YUE2

    def __init__(self, coordinator: Any, node_id: str, *, wait_s: float = PEER_WAIT_S_DEFAULT,
                 name: Optional[str] = None):
        self.coordinator = coordinator
        self.node_id = node_id
        self.wait_s = float(wait_s)
        self.name = name

    async def yue2_synth(self, params: Mapping[str, Any], *, seed: int, variant: int, dest: Path,
                         check: Optional[Callable[[], Awaitable[None]]] = None,
                         requested_by: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        """One variant on the node's YuE2 (audio.cpp, or yue2.cpp on an older DPC); `{passport, path, bytes}` or `RemoteCallFailed`."""
        answer = await self.coordinator.request_music_call(
            self.node_id, kind=YUE2_SYNTH, params=call_params_of(params), seed=seed, variant=variant, dest=dest,
            timeout_s=self.wait_s, check=check, requested_by=dict(requested_by) if requested_by else None)
        if answer.get("status") == "success":
            return answer
        where = _node_words(self.node_id, self.name)
        status, error = answer.get("call_status"), str(answer.get("error") or "no answer")
        if status == "busy":
            raise RemoteCallFailed(f"{where}: {error}", busy=True)
        if status == "not_allowed":
            raise RemoteCallFailed(f"{where} does not share music with this node ({answer.get('code') or 'not_allowed'})")
        if status == "failed":
            raise RemoteCallFailed(f"{where}: {error} ({answer.get('class') or 'failed'})")
        raise RemoteCallFailed(error if error.startswith("node ") else f"{where}: {error}")
