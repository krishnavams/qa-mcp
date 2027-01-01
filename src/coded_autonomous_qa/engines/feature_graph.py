"""Feature Taxonomy & Incremental Knowledge Graph Engine.

Builds and incrementally maintains a versioned graph per application under ``<data_dir>/graph/`` (``.qa-mcp/graph/``):

    app ──▶ module ──▶ feature ──▶ screen ──▶ component (full definition + locator + POM + acquisition path)
                                    │
                                    └── shortest BFS paths from Home (never invented; unreachable stays marked)

Incremental update contract:
* Calling ``build`` or ``upsert_feature`` merges into the existing graph rather than replacing it.
* **Untouched** modules, features, screens, components, and paths are preserved verbatim.
* **Updated** items get refreshed definitions and are listed in ``diff.updated``; items no longer present in the latest
  observation are marked ``status = "stale"`` instead of being silently deleted so history and regressions stay visible.
* Every changed build increments ``version`` and appends a revision snapshot under ``graph/history/``.
"""

from __future__ import annotations

import json
import re
from collections import Counter, deque
from fnmatch import fnmatch
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from coded_autonomous_qa.engines.context import EngineContext, normalise_path, result
from coded_autonomous_qa.engines.feature_file import load_feature_file, page_matches
from coded_autonomous_qa.knowledge.models import (
    Application,
    Component,
    ExecutionState,
    NavigationEdge,
    PomReference,
    Screen,
    StepResult,
    StepStatus,
    TestRun,
    stable_hash,
    utcnow,
)
from coded_autonomous_qa.safety.guards import SafetyError, data_path
from coded_autonomous_qa.safety.masking import mask_text, mask_value

GRAPH_SCHEMA = "coded-qa-feature-graph/1"
HISTORY_KEEP = 50


def _slug(text: str, limit: int = 48) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:limit] or "item"


def _module_of(url: str) -> str:
    parts = [p for p in urlsplit(url).path.strip("/").split("/") if p]
    return parts[0].lower() if parts else "root"


def _mermaid_label(text: str, limit: int = 42) -> str:
    cleaned = re.sub(r"[\r\n\t]+", " ", text or "")
    cleaned = "".join(" " if ch in ";:" else ch for ch in cleaned if ch not in '"|[]{}<>`')
    return " ".join(cleaned.split())[:limit]


def _pick_home_screen(screens: list[Screen], explicit_id: str | None) -> Screen | None:
    if not screens:
        return None
    if explicit_id:
        match = next((s for s in screens if s.id == explicit_id or s.name.lower() == explicit_id.lower()), None)
        if match is not None:
            return match
    # Prefer URL path "/", "/home", "/dashboard", "/index"; otherwise shallowest path then earliest seen.
    preferred = {"", "/", "/home", "/dashboard", "/index", "/index.html"}

    def rank(s: Screen) -> tuple[int, int, str]:
        path = urlsplit(s.url).path.rstrip("/").lower() or "/"
        is_pref = 0 if path in preferred or "home" in s.name.lower() else 1
        depth = len([p for p in path.strip("/").split("/") if p])
        return (is_pref, depth, s.first_seen)

    return sorted(screens, key=rank)[0]


def _bfs_paths(home_id: str | None, edges: list[NavigationEdge]) -> dict[str, list[dict[str, Any]]]:
    """Shortest observed navigation path from ``home_id`` to every reachable screen id."""
    if not home_id:
        return {}
    adj: dict[str, list[NavigationEdge]] = {}
    for e in edges:
        adj.setdefault(e.from_screen_id, []).append(e)
    paths: dict[str, list[dict[str, Any]]] = {home_id: []}
    q: deque[str] = deque([home_id])
    while q:
        cur = q.popleft()
        for e in adj.get(cur, []):
            if e.to_screen_id not in paths:
                paths[e.to_screen_id] = [
                    *paths[cur],
                    {
                        "edge_id": e.id,
                        "from_screen_id": e.from_screen_id,
                        "to_screen_id": e.to_screen_id,
                        "action": e.action,
                    },
                ]
                q.append(e.to_screen_id)
    return paths


def _pick_entry_screen(sids: list[str], paths: dict[str, list[dict[str, Any]]]) -> str | None:
    """Pick the screen reachable from Home in the fewest observed steps (tie-break by id)."""
    reachable = [s for s in sids if s in paths]
    if reachable:
        return min(reachable, key=lambda sid: (len(paths[sid]), sid))
    return sids[0] if sids else None


def _unique_fid(base_slug: str, taken: dict[str, Any], suffix_seed: str) -> str:
    fid = f"feat:{base_slug}"
    if fid not in taken:
        return fid
    return f"feat:{base_slug[:40]}-{_slug(suffix_seed, 7)}"


def _md_cell(value: Any) -> str:
    cleaned = re.sub(r"[\r\n\t]+", " ", "" if value is None else str(value))
    return cleaned.replace("|", "\\|").strip()


def _superseded_screens(screens: list[Screen]) -> dict[str, str]:
    """Older versions of a page, mapped to the version observed most recently.

    A screen's identity includes its field names, so adding one field records a second screen. Same path, same name
    and at least half the fields in common means it is the same page changed; disjoint field sets (wizard steps on
    one URL) stay separate.
    """
    current: dict[tuple[str, str], list[Screen]] = {}
    alias: dict[str, str] = {}
    for sc in sorted(screens, key=lambda s: s.last_seen, reverse=True):
        names = {f.name.lower() for f in sc.last_observation.fields}
        peers = current.setdefault((normalise_path(sc.url), sc.name.lower()), [])
        for peer in peers:
            other = {f.name.lower() for f in peer.last_observation.fields}
            if names and other and len(names & other) / len(names | other) >= 0.5:
                alias[sc.id] = peer.id
                break
        else:
            peers.append(sc)
    return alias


def _remap_edges(edges: list[NavigationEdge], alias: dict[str, str]) -> list[NavigationEdge]:
    out: dict[tuple[str, str, str], NavigationEdge] = {}
    for e in edges:
        src, dst = alias.get(e.from_screen_id, e.from_screen_id), alias.get(e.to_screen_id, e.to_screen_id)
        if src != dst:
            out[(src, dst, e.action)] = e.model_copy(update={"from_screen_id": src, "to_screen_id": dst})
    return list(out.values())


_EXTRA_KINDS = {"table": "Tables", "dialog": "Dialogs", "message": "Messages"}
_NAV_KINDS = {"link", "tab", "menu_item"}
_CHROME_REGIONS = {"header", "nav", "footer"}


def _extra_components(screen: Screen) -> dict[str, dict[str, Any]]:
    """Tables, dialogs and messages of a page. Graph-only: the test engines act on fields and controls."""
    obs = screen.last_observation
    found: list[tuple[str, str, str | None, dict[str, Any]]]
    found = [("table", t.name, t.selector, {"columns": t.columns}) for t in obs.tables]
    found += [("dialog", d.title, d.selector, {}) for d in obs.dialogs]
    found += [("message", m, None, {"text": m}) for m in obs.messages if m.strip()]
    out: dict[str, dict[str, Any]] = {}
    for kind, name, selector, extra in found:
        cid = f"{kind}_{stable_hash([screen.id, kind, name])[:12]}"
        locators = [{"strategy": "css", "value": selector}] if selector else []
        out[cid] = mask_value(
            {
                "id": cid,
                "kind": kind,
                "name": name[:200],
                "screen_id": screen.id,
                "screen_name": screen.name,
                "definition": {"type": kind, "label": name[:200], "constraints": {}, **extra},
                "how_to_get": {
                    "page_url": screen.url,
                    "selector": selector,
                    "locators": [*locators, {"strategy": "text", "value": name[:200]}],
                    "pom_refs": [],
                },
                "status": "active",
            }
        )
    return out


def _mark_shared(components: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Separate page furniture from a feature's own components, and define each shared one once.

    Shared means it sits in a header, nav or footer, or it is a link, tab or menu item with the same label and
    target on more than one page. A repeated button such as "Submit" stays with its own feature.
    """
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for comp in components.values():
        if comp["kind"] in _EXTRA_KINDS:
            continue
        defn = comp["definition"]
        groups.setdefault((comp["kind"], str(defn.get("label")).lower(), str(defn.get("href") or "")), []).append(comp)
    shared: dict[str, dict[str, Any]] = {}
    for key, members in sorted(groups.items()):
        screen_ids = sorted({m["screen_id"] for m in members})
        in_chrome = any(m["definition"].get("region") in _CHROME_REGIONS for m in members)
        repeated_nav = len(screen_ids) > 1 and members[0]["definition"].get("type") in _NAV_KINDS
        if not (in_chrome or repeated_nav):
            continue
        first = min(members, key=lambda m: m["screen_id"])
        shared_id = f"shared:{_slug(key[1], 40)}-{stable_hash(list(key))[:6]}"
        how = first["how_to_get"]
        shared[shared_id] = {
            "id": shared_id,
            "kind": first["kind"],
            "name": first["name"],
            "definition": first["definition"],
            "how_to_get": {
                k: how.get(k) for k in ("page_url", "selector", "locators", "pom_refs", "vision_description")
            },
            "screen_ids": screen_ids,
            "component_ids": sorted(m["id"] for m in members),
            "status": "active",
        }
        for m in members:
            m["shared_id"] = shared_id
    return shared


def _result_messages(
    feat: dict[str, Any],
    own: list[str],
    screens: dict[str, dict[str, Any]],
    components: dict[str, dict[str, Any]],
    edges: list[dict[str, Any]],
) -> list[str]:
    """Messages on pages reached by a recorded click on one of the feature's own buttons."""
    labels = {
        str(c["definition"].get("label", "")).lower()
        for cid in own
        if (c := components.get(cid)) and c["kind"] == "control" and c["definition"].get("type") not in _NAV_KINDS
    }
    found: set[str] = set()
    for edge in edges:
        if edge["from_screen_id"] not in feat.get("screen_ids", []) or edge["to_screen_id"] in feat["screen_ids"]:
            continue
        action = edge["action"].lower()
        if any(f"'{label}'" in action or f'"{label}"' in action for label in labels if label):
            page = screens.get(edge["to_screen_id"], {}).get("component_ids", [])
            found.update(c for c in page if components.get(c, {}).get("kind") == "message")
    return sorted(found)


def _split_shared(
    feat: dict[str, Any],
    screens: dict[str, dict[str, Any]],
    components: dict[str, dict[str, Any]],
    edges: list[dict[str, Any]],
) -> dict[str, Any]:
    """Move shared components out of a feature's own list, unless a person or a process step chose them."""
    on_pages = [c for sid in feat.get("screen_ids", []) for c in screens.get(sid, {}).get("component_ids", [])]
    shared = sorted({components[c]["shared_id"] for c in on_pages if "shared_id" in components.get(c, {})})
    own = feat.get("component_ids", [])
    if feat.get("origin") == "business_process":
        extras = {c for c in on_pages if components.get(c, {}).get("kind") in _EXTRA_KINDS}
        own = sorted({*own, *extras})
    elif not feat.get("pinned_component_ids"):
        own = [c for c in own if "shared_id" not in components.get(c, {})]
    return {
        **feat,
        "component_ids": own,
        "shared_component_ids": shared,
        "result_component_ids": _result_messages(feat, own, screens, components, edges),
    }


def _group_components(comps: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Component ids under the form that holds them; tables, dialogs and messages under their own headings."""
    groups: dict[str, list[str]] = {}
    for c in comps:
        form = c.get("definition", {}).get("group")
        name = _EXTRA_KINDS.get(c["kind"]) or (f"Form: {form}" if form else "Other")
        if c.get("is_result"):
            name = "Results"
        groups.setdefault(name, []).append(c["id"])
    last = {*_EXTRA_KINDS.values(), "Results"}
    return dict(sorted(groups.items(), key=lambda kv: (kv[0] in last, kv[0])))


def _locators(data: dict[str, Any], kind: str) -> list[dict[str, str]]:
    """Every observed way to find a component, most stable first."""
    found = [
        ("css", data.get("selector")),
        ("name", f'[name="{data["name"]}"]' if kind == "field" and data.get("name") else None),
        ("label", data.get("label") if kind == "field" else None),
        ("text", data.get("label") if kind == "control" else None),
        ("vision", data.get("vision_description")),
    ]
    return [{"strategy": s, "value": str(v)} for s, v in found if v]


def _component_definition(
    comp: Component,
    screen: Screen,
    home_path: list[dict[str, Any]] | None,
    poms_by_screen: dict[str, list[PomReference]],
    source_tool: str,
) -> dict[str, Any]:
    d = dict(comp.data or {})
    pom_refs = []
    cand_names = {
        re.sub(r"[^a-z0-9]+", "_", str(v).lower()).strip("_")
        for v in (d.get("name"), d.get("label"), d.get("test_id"), comp.name)
        if v
    }
    sel = str(d.get("selector") or "").strip()
    for pom in poms_by_screen.get(screen.id, []):
        for key, loc in pom.locators.items():
            key_norm = re.sub(r"[^a-z0-9]+", "_", key.lower()).strip("_")
            loc_str = str(loc)
            name_hit = key_norm in cand_names or any(key_norm.startswith(f"{n}_") for n in cand_names if len(n) >= 3)
            sel_hit = bool(sel) and (sel == loc_str or sel in loc_str)
            if name_hit or sel_hit:
                pom_refs.append(
                    {"pom_class": pom.class_name, "file_path": pom.file_path, "locator_key": key, "value": loc}
                )
    constraints = {
        k: d[k]
        for k in ("required", "required_marker", "min_length", "max_length", "min", "max", "pattern", "options")
        if d.get(k) not in (None, [], "")
    }
    selector = d.get("selector") or (f'[name="{d["name"]}"]' if d.get("name") else None)
    return mask_value(
        {
            "id": comp.id,
            "kind": comp.kind,
            "name": comp.name,
            "screen_id": screen.id,
            "screen_name": screen.name,
            "definition": {
                "type": d.get("type") or d.get("kind") or comp.kind,
                "label": d.get("label") or comp.name,
                "placeholder": d.get("placeholder"),
                "hint": d.get("hint"),
                "enabled": d.get("enabled", True),
                "visible": d.get("visible", True),
                "href": d.get("href"),
                "group": d.get("form"),
                "region": d.get("region"),
                "constraints": constraints,
                "validation_messages": d.get("validation_messages") or [],
            },
            "how_to_get": {
                "page_url": screen.url,
                "locators": _locators(d, comp.kind),
                "selector": selector,
                "vision_description": d.get("vision_description"),
                "pom_refs": pom_refs,
                "source_tool": source_tool,
                "reachable_from_home": home_path is not None,
                "navigation_path_from_home": home_path or [],
            },
            "status": "active",
        }
    )


def _merge_bucket(
    old: dict[str, dict[str, Any]],
    fresh: dict[str, dict[str, Any]],
    *,
    label: str,
    now: str,
    preserve_unseen_as_active: bool = False,
) -> tuple[dict[str, dict[str, Any]], dict[str, list[str]]]:
    """Merge ``fresh`` into ``old`` while keeping untouched items verbatim and flagging removed ones ``stale``."""
    merged: dict[str, dict[str, Any]] = {}
    added: list[str] = []
    updated: list[str] = []
    unchanged: list[str] = []
    staled: list[str] = []

    for key, item in fresh.items():
        digest = stable_hash(item)
        if key not in old:
            merged[key] = {**item, "content_hash": digest, "updated_at": now}
            added.append(key)
        elif old[key].get("content_hash") != digest or old[key].get("status") == "stale":
            merged[key] = {**item, "content_hash": digest, "updated_at": now}
            updated.append(key)
        else:
            # Untouched item: keep its stored object and original updated_at untouched
            merged[key] = old[key]
            unchanged.append(key)

    for key, prev in old.items():
        if key in merged:
            continue
        if preserve_unseen_as_active:
            merged[key] = prev
            unchanged.append(key)
        elif prev.get("status") != "stale":
            merged[key] = {**prev, "status": "stale", "stale_since": now}
            staled.append(key)
        else:
            merged[key] = prev

    return merged, {
        f"{label}_added": sorted(added),
        f"{label}_updated": sorted(updated),
        f"{label}_unchanged": sorted(unchanged),
        f"{label}_staled": sorted(staled),
    }


class FeatureGraphEngine:
    """Builds, incrementally merges, queries and renders the feature taxonomy & Home->Feature graph."""

    def __init__(self, ctx: EngineContext) -> None:
        self.ctx = ctx

    def _graph_path(self, app_id: str) -> Path:
        return data_path(self.ctx.settings, "graph", f"feature-graph-{app_id}.json")

    def _history_dir(self, app_id: str) -> Path:
        return data_path(self.ctx.settings, "graph", "history", f"graph-{app_id}")

    def _load(self, app_id: str) -> dict[str, Any] | None:
        path = self._graph_path(app_id)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def _save(self, app: Application, graph: dict[str, Any]) -> dict[str, Path]:
        path = self._graph_path(app.id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(graph, indent=2, default=str), encoding="utf-8")

        md_path = path.with_suffix(".md")
        md_path.write_text(render_feature_graph_markdown(graph), encoding="utf-8")

        mmd_path = path.with_suffix(".mermaid")
        mmd_path.write_text(render_feature_graph_mermaid(graph), encoding="utf-8")

        hist = self._history_dir(app.id)
        hist.mkdir(parents=True, exist_ok=True)
        snap_path = hist / f"v{graph['version']:06d}.json"
        snap_path.write_text(json.dumps(graph, indent=2, default=str), encoding="utf-8")
        for old in sorted(hist.glob("v*.json"))[:-HISTORY_KEEP]:
            old.unlink(missing_ok=True)
        return {"json_path": path, "markdown_path": md_path, "mermaid_path": mmd_path, "snapshot_path": snap_path}

    def _current(self, app_id: str) -> dict[str, Any]:
        """The graph brought up to date with the latest knowledge (a no-op merge when nothing changed)."""
        self.build(app_id)
        graph = self._load(app_id)
        assert graph is not None
        return graph

    def record_run(self, run: TestRun, results: list[StepResult]) -> list[str]:
        """Note a finished run on every feature whose screen or business process its test cases exercised."""
        if not run.app_id:
            return []
        app = self.ctx.repo.get_application(run.app_id)
        graph = self._current(app.id)
        by_case: dict[str, list[StepResult]] = {}
        for r in results:
            by_case.setdefault(r.test_case_id, []).append(r)
        hits: dict[str, dict[str, set[Any]]] = {}
        for case_id, steps in by_case.items():
            case = self.ctx.repo.get_test_case(case_id)
            planned = case.context.get("screen_id")
            screen_ids = {graph.get("screen_aliases", {}).get(planned, planned)} - {None}
            if not screen_ids and case.start_url:
                path = urlsplit(case.start_url).path.rstrip("/")
                screen_ids = {
                    sid for sid, sc in graph["screens"].items() if urlsplit(sc["url"]).path.rstrip("/") == path
                }
            process_id = case.context.get("process_id")
            for fid, feat in graph["features"].items():
                if feat.get("status") == "stale":
                    continue
                if screen_ids & set(feat.get("screen_ids", [])) or (
                    process_id and feat.get("process_id") == process_id
                ):
                    hit = hits.setdefault(fid, {"cases": set(), "statuses": set()})
                    hit["cases"].add(case_id)
                    hit["statuses"].update(r.status for r in steps)
        for fid, hit in hits.items():
            if StepStatus.FAILED in hit["statuses"]:
                outcome = "failed"
            elif hit["statuses"] & {StepStatus.BLOCKED, StepStatus.SKIPPED}:
                outcome = "incomplete"
            else:
                outcome = "passed"
            graph.setdefault("last_tests", {})[fid] = {
                "run_id": run.id,
                "outcome": outcome,
                "verification": run.summary.get("pass_basis"),
                "at": run.finished_at,
                "test_case_ids": sorted(hit["cases"]),
            }
        if hits:
            self._save(app, graph)
        return sorted(graph["features"][fid]["name"] for fid in hits)

    def _test_links(self, graph: dict[str, Any]) -> dict[str, list[dict[str, str]]]:
        """Tests per feature: listed in features.yaml, or inferred from the page objects a test file uses."""
        repo = self.ctx.repo
        history = {h.test_id: h.last_status or "never run" for h in repo.list_test_history()}
        pom_screens: dict[str, set[str]] = {}
        for d in repo.list_dependencies(relation="covers_screen"):
            pom_screens.setdefault(d.source, set()).add(graph.get("screen_aliases", {}).get(d.target, d.target))
        file_screens: dict[str, set[str]] = {}
        for d in repo.list_dependencies(relation="uses_pom"):
            file_screens.setdefault(d.source, set()).update(pom_screens.get(d.target, set()))
        out: dict[str, list[dict[str, str]]] = {}
        for fid, feat in graph["features"].items():
            if feat.get("status") == "stale":
                continue
            links: dict[str, str] = {}
            for file, screen_ids in file_screens.items():
                if screen_ids & set(feat.get("screen_ids", [])):
                    stem = file.removesuffix(".py")
                    ran = [t for t in history if t.startswith((f"{file}::", f"{stem}/"))]
                    links.update(dict.fromkeys(ran or [file], "inferred from page object"))
            for pattern in feat.get("test_patterns", []):
                ran = [t for t in history if fnmatch(t, pattern) or t.startswith(f"{pattern}::")]
                links.update(dict.fromkeys(ran or [pattern], "declared"))
            if links:
                out[fid] = [
                    {"test": t, "status": history.get(t, "never run"), "basis": basis}
                    for t, basis in sorted(links.items())
                ]
        return out

    def _export_feature(self, app_id: str, graph: dict[str, Any], feat: dict[str, Any]) -> dict[str, str]:
        """Write one feature's Home->Feature->component graph as JSON, Markdown and Mermaid."""
        base = data_path(self.ctx.settings, "graph", "features", f"graph-{app_id}", _slug(feat["id"][5:], 60))
        base.parent.mkdir(parents=True, exist_ok=True)
        comps = _feature_components(graph, feat)
        last = graph.get("last_tests", {}).get(feat["id"])
        mermaid = render_feature_tree_mermaid(graph, feat, comps)
        shared = _shared_of(graph, feat)
        tests = graph.get("test_links", {}).get(feat["id"], [])
        detail = {
            "feature": feat,
            "components": comps,
            "shared_components": shared,
            "tests": tests,
            "last_test": last,
        }
        outputs = {
            "json": json.dumps(detail, indent=2, default=str),
            "markdown": render_feature_markdown(graph, feat, comps, last, mermaid),
            "mermaid": mermaid,
        }
        files: dict[str, str] = {}
        for key, suffix in (("json", ".json"), ("markdown", ".md"), ("mermaid", ".mermaid")):
            path = base.parent / f"{base.name}{suffix}"
            path.write_text(outputs[key], encoding="utf-8")
            files[key] = str(path)
        return files

    def build(
        self,
        app_id: str,
        *,
        home_screen_id: str | None = None,
        feature_hints: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Build or incrementally update the taxonomy & Home->Feature graph from current knowledge."""
        repo = self.ctx.repo
        app = repo.get_application(app_id)
        declared = load_feature_file(self.ctx.settings.data_dir)
        renamed = {k.lower(): v.strip().lower() for k, v in declared.modules.items()}
        existing = self._load(app.id)
        now = utcnow()

        screens = repo.list_screens(app.id)
        components = repo.list_components(app.id)
        edges = repo.list_edges(app.id)
        rules = repo.list_rules(app.id)
        processes = repo.list_processes(app.id)
        workflows = repo.list_workflows(app.id)
        poms_by_screen: dict[str, list[PomReference]] = {}
        for pom in repo.list_poms():
            if pom.screen_id:
                poms_by_screen.setdefault(pom.screen_id, []).append(pom)

        effective_home = home_screen_id or (existing or {}).get("home_screen_id")
        home = _pick_home_screen(screens, effective_home)
        alias = _superseded_screens(screens)
        comp_key = {c.id: (alias.get(c.screen_id, c.screen_id), c.kind, c.name.lower()) for c in components}
        live_components = {comp_key[c.id]: c.id for c in components if c.screen_id not in alias}
        cid_alias = {cid: live_components.get(key, cid) for cid, key in comp_key.items()}
        screens = [s for s in screens if s.id not in alias]
        components = [c for c in components if c.screen_id not in alias]
        edges = _remap_edges(edges, alias)
        home = None if home is None else next(s for s in screens if s.id == alias.get(home.id, home.id))
        paths = _bfs_paths(home.id if home else None, edges)
        screen_by_id = {s.id: s for s in screens}
        comp_by_screen: dict[str, list[Component]] = {}
        for c in components:
            comp_by_screen.setdefault(c.screen_id, []).append(c)
        rules = [r.model_copy(update={"screen_id": alias.get(r.screen_id or "", r.screen_id)}) for r in rules]
        for old_sid, new_sid in alias.items():
            poms_by_screen.setdefault(new_sid, []).extend(poms_by_screen.pop(old_sid, []))

        fresh_screens: dict[str, dict[str, Any]] = {}
        fresh_components: dict[str, dict[str, Any]] = {}
        fresh_modules: dict[str, dict[str, Any]] = {}
        fresh_features: dict[str, dict[str, Any]] = {}

        for sc in screens:
            mod = _module_of(sc.url)
            fresh_modules.setdefault(
                mod, {"id": f"mod:{mod}", "name": mod, "screen_ids": [], "feature_ids": [], "status": "active"}
            )
            fresh_modules[mod]["screen_ids"].append(sc.id)
            hp = paths.get(sc.id)
            sc_comps = comp_by_screen.get(sc.id, [])
            fresh_screens[sc.id] = {
                "id": sc.id,
                "name": sc.name,
                "url": sc.url,
                "module": mod,
                "title": sc.title,
                "reachable_from_home": hp is not None,
                "home_path": hp or [],
                "home_path_readable": self._readable_path(home, hp, screen_by_id),
                "component_ids": sorted(c.id for c in sc_comps),
                "rule_ids": sorted(r.id for r in rules if r.screen_id == sc.id),
                "pom_classes": sorted(p.class_name for p in poms_by_screen.get(sc.id, [])),
                "status": "active",
            }
            for c in sc_comps:
                fresh_components[c.id] = _component_definition(
                    c, sc, hp, poms_by_screen, sc.last_observation.source_tool
                )

        for sc in screens:
            extras = _extra_components(sc)
            fresh_components.update(extras)
            fresh_screens[sc.id]["component_ids"] = sorted([*fresh_screens[sc.id]["component_ids"], *extras])
        shared_components = _mark_shared(fresh_components)

        # Derive features from BusinessProcesses first (richest semantics)
        for p in processes:
            fid = _unique_fid(_slug(p.name), fresh_features, p.id)
            mod = p.modules[0].lower() if p.modules else "general"
            sids = sorted({alias.get(st.screen_id, st.screen_id) for st in p.steps if st.screen_id})
            cids = sorted({cid_alias.get(cid, cid) for st in p.steps for cid in st.component_ids})
            rids = sorted({rid for st in p.steps for rid in st.rule_ids})
            target_screen = _pick_entry_screen(sids, paths)
            fresh_features[fid] = {
                "id": fid,
                "name": p.name,
                "module": mod,
                "origin": "business_process",
                "process_id": p.id,
                "process_version": p.version,
                "description": mask_text(p.objective)[:500],
                "screen_ids": sids,
                "component_ids": cids,
                "rule_ids": rids,
                "entry_screen_id": target_screen,
                "reachable_from_home": bool(target_screen and target_screen in paths),
                "home_path": paths.get(target_screen or "", []),
                "home_path_readable": self._readable_path(home, paths.get(target_screen or ""), screen_by_id),
                "verification_status": p.status.value,
                "status": "active",
            }

        # Derive additional features from discovered workflows not already covered by a process
        covered_screens = {sid for f in fresh_features.values() for sid in f["screen_ids"]}
        for wf in workflows:
            base_fid = f"feat:{_slug(wf.name)}"
            if base_fid in fresh_features and fresh_features[base_fid].get("origin") == "business_process":
                continue
            fid = _unique_fid(_slug(wf.name), fresh_features, wf.id)
            sids = list(dict.fromkeys(a for sid in wf.screen_ids if (a := alias.get(sid, sid)) in screen_by_id))
            mod = _module_of(screen_by_id[sids[0]].url) if sids else "general"
            target_screen = _pick_entry_screen(sids, paths)
            fresh_features[fid] = {
                "id": fid,
                "name": wf.name,
                "module": mod,
                "origin": "workflow",
                "workflow_id": wf.id,
                "description": f"Derived from discovered workflow '{wf.name}'.",
                "screen_ids": sids,
                "component_ids": sorted(cid for sid in sids for cid in fresh_screens[sid]["component_ids"]),
                "rule_ids": sorted(rid for sid in sids for rid in fresh_screens[sid]["rule_ids"]),
                "entry_screen_id": target_screen,
                "reachable_from_home": bool(target_screen and target_screen in paths),
                "home_path": paths.get(target_screen or "", []),
                "home_path_readable": self._readable_path(home, paths.get(target_screen or ""), screen_by_id),
                "verification_status": wf.status,
                "status": "active",
            }
            covered_screens.update(sids)

        # Ensure every remaining observed screen maps to at least one screen-level feature node
        for sc in screens:
            if sc.id in covered_screens:
                continue
            fid = _unique_fid(_slug(sc.name), fresh_features, sc.id)
            mod = _module_of(sc.url)
            fresh_features[fid] = {
                "id": fid,
                "name": sc.name,
                "module": mod,
                "origin": "screen",
                "description": f"Observed screen feature '{sc.name}' ({sc.url}).",
                "screen_ids": [sc.id],
                "component_ids": fresh_screens[sc.id]["component_ids"],
                "rule_ids": fresh_screens[sc.id]["rule_ids"],
                "entry_screen_id": sc.id,
                "reachable_from_home": sc.id in paths,
                "home_path": paths.get(sc.id, []),
                "home_path_readable": fresh_screens[sc.id]["home_path_readable"],
                "verification_status": "observed",
                "status": "active",
            }

        # Names from features.yaml win over derived ones; a declared feature takes the place of its pages' own nodes
        warnings: list[str] = []
        replaced: dict[str, str] = {}
        for entry in declared.features:
            fid = f"feat:{_slug(entry.name)}"
            sids = sorted(sc.id for sc in screens if page_matches(sc.url, entry.pages))
            if not sids:
                warnings.append(f"features.yaml: '{entry.name}' matches no observed page ({', '.join(entry.pages)}).")
            for other, feat in list(fresh_features.items()):
                if other != fid and feat["origin"] == "screen" and set(feat["screen_ids"]) <= set(sids):
                    del fresh_features[other]
                    replaced[other] = fid
            target_screen = _pick_entry_screen(sids, paths)
            module = (entry.module or (_module_of(screen_by_id[sids[0]].url) if sids else "general")).strip().lower()
            fresh_features[fid] = {
                "id": fid,
                "name": entry.name,
                "module": module,
                "origin": "declared_file",
                "description": mask_text(entry.description)[:500],
                "screen_ids": sids,
                "component_ids": sorted(cid for sid in sids for cid in fresh_screens[sid]["component_ids"]),
                "rule_ids": sorted(rid for sid in sids for rid in fresh_screens[sid]["rule_ids"]),
                "test_patterns": list(entry.tests),
                "entry_screen_id": target_screen,
                "reachable_from_home": bool(target_screen and target_screen in paths),
                "home_path": paths.get(target_screen or "", []),
                "home_path_readable": self._readable_path(home, paths.get(target_screen or ""), screen_by_id),
                "verification_status": "declared",
                "status": "active",
            }
        for node in [*fresh_screens.values(), *fresh_features.values()]:
            node["module"] = renamed.get(node["module"], node["module"])
        renamed_modules: dict[str, dict[str, Any]] = {}
        for name, entry_mod in fresh_modules.items():
            name = renamed.get(name, name)
            slot = renamed_modules.setdefault(
                name, {"id": f"mod:{name}", "name": name, "screen_ids": [], "feature_ids": [], "status": "active"}
            )
            slot["screen_ids"] += entry_mod["screen_ids"]
        # a module whose pages all moved to another name is gone, not merely stale
        for name, entry_mod in list(renamed_modules.items()):
            entry_mod["screen_ids"] = [s for s in entry_mod["screen_ids"] if fresh_screens[s]["module"] == name]
            if not entry_mod["screen_ids"]:
                del renamed_modules[name]
        fresh_modules = renamed_modules

        # Preserve manual upsert_feature enrichments (module, description, tags, pinned screens/components)
        old = existing or {"modules": {}, "features": {}, "screens": {}, "components": {}, "version": 0}
        old_features = {
            fid: {
                **f,
                **(
                    {
                        key: sorted({mapping.get(i, i) for i in f[key]})
                        for key, mapping in (
                            ("screen_ids", alias),
                            ("component_ids", cid_alias),
                            ("pinned_component_ids", cid_alias),
                        )
                        if key in f
                    }
                    if f.get("origin") == "user_declared"
                    else {}
                ),
            }
            for fid, f in (old.get("features") or {}).items()
            if fid not in replaced
        }
        for fid, derived in list(fresh_features.items()):
            prev = old_features.get(fid)
            if not prev or prev.get("origin") != "user_declared":
                continue
            merged_sids = sorted(
                {*derived["screen_ids"], *(sid for sid in (prev.get("screen_ids") or []) if sid in screen_by_id)}
            )
            pinned = [cid for cid in prev.get("pinned_component_ids") or [] if cid in fresh_components]
            merged_cids = sorted(
                pinned
                or {
                    *derived["component_ids"],
                    *(cid for cid in (prev.get("component_ids") or []) if cid in fresh_components),
                }
            )
            merged_rids = sorted(
                {*derived["rule_ids"], *(rid for sid in merged_sids for rid in fresh_screens[sid]["rule_ids"])}
            )
            target_screen = _pick_entry_screen(merged_sids, paths)
            updated_node = {
                **derived,
                "name": prev.get("name") or derived["name"],
                "module": prev.get("module") or derived["module"],
                "origin": "user_declared",
                "description": prev.get("description") or derived["description"],
                "screen_ids": merged_sids,
                "component_ids": merged_cids,
                "rule_ids": merged_rids,
                "entry_screen_id": target_screen,
                "reachable_from_home": bool(target_screen and target_screen in paths),
                "home_path": paths.get(target_screen or "", []),
                "home_path_readable": self._readable_path(home, paths.get(target_screen or ""), screen_by_id),
            }
            for key in ("tags", "pinned_component_ids"):
                if key in prev:
                    updated_node[key] = list(prev[key])
            fresh_features[fid] = updated_node

        # Optional explicit feature hints from the caller
        for hint in feature_hints or []:
            fname = str(hint.get("name") or "").strip()
            if not fname:
                continue
            fid = f"feat:{_slug(fname)}"
            mod = str(hint.get("module") or "general").strip().lower()
            sids = [a for sid in (hint.get("screen_ids") or []) if (a := alias.get(sid, sid)) in screen_by_id]
            cids = [cid_alias.get(c, c) for c in hint.get("component_ids") or []]
            pinned = sorted(set(cids))
            if not cids and sids:
                cids = sorted(cid for sid in sids for cid in fresh_screens[sid]["component_ids"])
            target_screen = _pick_entry_screen(sids, paths)
            hint_node: dict[str, Any] = {
                "id": fid,
                "name": fname,
                "module": mod,
                "origin": "user_declared",
                "description": mask_text(str(hint.get("description") or ""))[:500],
                "screen_ids": sids,
                "component_ids": sorted(set(cids)),
                "rule_ids": sorted(rid for sid in sids for rid in fresh_screens[sid]["rule_ids"]),
                "entry_screen_id": target_screen,
                "reachable_from_home": bool(target_screen and target_screen in paths),
                "home_path": paths.get(target_screen or "", []),
                "home_path_readable": self._readable_path(home, paths.get(target_screen or ""), screen_by_id),
                "verification_status": "inferred",
                "status": "active",
            }
            if pinned:
                hint_node["pinned_component_ids"] = pinned
            if hint.get("tags"):
                hint_node["tags"] = sorted({str(t) for t in hint["tags"]})
            fresh_features[fid] = hint_node

        # Hand-declared features outlive the build and are refreshed from the latest observations. Derived ones
        # whose process, workflow or screen is gone fall through to the merge and are marked stale.
        for fid, prev in old_features.items():
            if fid in fresh_features or prev.get("origin") != "user_declared":
                continue
            node = {k: v for k, v in prev.items() if k not in ("content_hash", "updated_at", "stale_since")}
            sids = [sid for sid in node.get("screen_ids") or [] if sid in screen_by_id]
            pinned = [cid for cid in node.get("pinned_component_ids") or [] if cid in fresh_components]
            if sids:
                node["component_ids"] = pinned or sorted(
                    cid for sid in sids for cid in fresh_screens[sid]["component_ids"]
                )
                node["rule_ids"] = sorted({rid for sid in sids for rid in fresh_screens[sid]["rule_ids"]})
            target_screen = _pick_entry_screen(sids, paths)
            node.update(
                screen_ids=sids,
                entry_screen_id=target_screen,
                reachable_from_home=bool(target_screen and target_screen in paths),
                home_path=paths.get(target_screen or "", []),
                home_path_readable=self._readable_path(home, paths.get(target_screen or ""), screen_by_id),
                status="active",
            )
            fresh_features[fid] = node
        edge_rows = [
            {"id": e.id, "from_screen_id": e.from_screen_id, "to_screen_id": e.to_screen_id, "action": e.action}
            for e in edges
        ]
        fresh_features = {
            fid: _split_shared(feat, fresh_screens, fresh_components, edge_rows) for fid, feat in fresh_features.items()
        }
        merged_features, f_diff = _merge_bucket(old_features, fresh_features, label="features", now=now)
        for feat in merged_features.values():
            if feat.get("status") == "stale":
                continue
            mod = feat["module"]
            mod_entry = fresh_modules.setdefault(
                mod, {"id": f"mod:{mod}", "name": mod, "screen_ids": [], "feature_ids": [], "status": "active"}
            )
            mod_entry["feature_ids"].append(feat["id"])
            mod_entry["screen_ids"].extend(sid for sid in feat.get("screen_ids", []) if sid in fresh_screens)

        # Normalize module lists for deterministic hashing
        for m in fresh_modules.values():
            m["screen_ids"] = sorted(set(m["screen_ids"]))
            m["feature_ids"] = sorted(set(m["feature_ids"]))

        gone = {*renamed, *(f["module"] for fid, f in (old.get("features") or {}).items() if fid in replaced)}
        old_modules = {k: v for k, v in (old.get("modules") or {}).items() if k in fresh_modules or k not in gone}
        merged_modules, m_diff = _merge_bucket(old_modules, fresh_modules, label="modules", now=now)
        merged_screens, s_diff = _merge_bucket(old.get("screens") or {}, fresh_screens, label="screens", now=now)
        merged_components, c_diff = _merge_bucket(
            old.get("components") or {}, fresh_components, label="components", now=now
        )

        diff = {**m_diff, **f_diff, **s_diff, **c_diff}
        changed = any(diff[k] for k in diff if k.endswith(("_added", "_updated", "_staled")))
        version = old["version"] + (1 if (changed or existing is None) else 0)
        summary = {
            "modules": len(merged_modules),
            "features": len(merged_features),
            "screens": len(merged_screens),
            "components": len(merged_components),
            "components_active": sum(1 for c in merged_components.values() if c.get("status") == "active"),
            "components_stale": sum(1 for c in merged_components.values() if c.get("status") == "stale"),
            "features_reachable_from_home": sum(1 for f in merged_features.values() if f.get("reachable_from_home")),
            "edges": len(edges),
        }
        change_log = list(old.get("change_log") or [])
        if changed or existing is None:
            change_log.append(
                {
                    "version": version,
                    "at": now,
                    "event": "build",
                    "counts": {k: len(v) for k, v in diff.items() if v},
                }
            )
            change_log = change_log[-HISTORY_KEEP:]

        graph = mask_value(
            {
                "schema": GRAPH_SCHEMA,
                "app_id": app.id,
                "app_name": app.name,
                "base_url": app.base_url,
                "version": version,
                "updated_at": now if (changed or existing is None) else old.get("updated_at", now),
                "home_screen_id": home.id if home else None,
                "home_screen_name": home.name if home else None,
                "modules": merged_modules,
                "features": merged_features,
                "screens": merged_screens,
                "components": merged_components,
                "shared_components": shared_components,
                "edges": edge_rows,
                "summary": summary,
                "last_diff": diff,
                "change_log": change_log,
                "last_tests": {replaced.get(k, k): v for k, v in (old.get("last_tests") or {}).items()},
                "warnings": warnings,
                "screen_aliases": alias,
            }
        )
        graph["test_links"] = self._test_links(graph)
        graph["coverage"] = _coverage(graph)
        saved = self._save(app, graph)
        return result(
            ExecutionState.RECORDED,
            (
                f"Feature graph v{version} for '{app.name}': {summary['modules']} module(s), "
                f"{summary['features']} feature(s) ({summary['features_reachable_from_home']} reachable from Home), "
                f"{summary['components_active']} active / {summary['components_stale']} stale component(s)."
            ),
            app_id=app.id,
            version=version,
            changed=changed,
            home_screen_id=graph["home_screen_id"],
            summary=summary,
            diff=diff,
            warnings=warnings,
            coverage=graph["coverage"],
            json_path=str(saved["json_path"]),
            markdown_path=str(saved["markdown_path"]),
            mermaid_path=str(saved["mermaid_path"]),
        )

    def upsert_feature(
        self,
        app_id: str,
        feature_name: str,
        *,
        module: str | None = None,
        screen_ids: list[str] | None = None,
        component_ids: list[str] | None = None,
        description: str = "",
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Add or update a single feature node without altering any untouched feature, screen, or component."""
        repo = self.ctx.repo
        app = repo.get_application(app_id)
        graph = self._current(app.id)
        now = utcnow()
        alias = graph.get("screen_aliases") or {}
        screens = repo.list_screens(app.id)
        screen_by_id = {s.id: s for s in screens}
        edges = _remap_edges(repo.list_edges(app.id), alias)
        home = _pick_home_screen([s for s in screens if s.id not in alias], graph.get("home_screen_id"))
        paths = _bfs_paths(home.id if home else None, edges)

        unknown_screens = [sid for sid in (screen_ids or []) if sid not in screen_by_id]
        if unknown_screens:
            raise SafetyError(
                f"Unknown screen_ids for this application: {', '.join(unknown_screens)}.",
                code="invalid_reference",
            )
        sids = list(dict.fromkeys(alias.get(s, s) for s in screen_ids or []))
        if component_ids:
            valid_cids = {c.id for c in repo.list_components(app.id)} | set(graph["components"])
            unknown_comps = [cid for cid in component_ids if cid not in valid_cids]
            if unknown_comps:
                raise SafetyError(
                    f"Unknown component_ids for this application: {', '.join(unknown_comps)}.",
                    code="invalid_reference",
                )

        fid = f"feat:{_slug(feature_name)}"
        prev = graph["features"].get(fid)
        mod = (
            module or (prev or {}).get("module") or (_module_of(screen_by_id[sids[0]].url) if sids else "general")
        ).lower()
        merged_sids = sorted(set(sids or (prev or {}).get("screen_ids") or []))
        screens_changed = bool(sids) and sorted(sids) != (prev or {}).get("screen_ids")
        pinned = sorted(
            set(component_ids or ([] if screens_changed else (prev or {}).get("pinned_component_ids") or []))
        )
        merged_cids = sorted(
            set(
                pinned
                or [cid for sid in merged_sids for cid in graph["screens"].get(sid, {}).get("component_ids", [])]
                or (prev or {}).get("component_ids")
                or []
            )
        )
        target_screen = _pick_entry_screen(merged_sids, paths)
        node = mask_value(
            {
                "id": fid,
                "name": feature_name.strip(),
                "module": mod,
                "origin": "user_declared",
                "description": mask_text(description or (prev or {}).get("description", ""))[:500],
                "tags": sorted(set(tags or (prev or {}).get("tags") or [])),
                "screen_ids": merged_sids,
                "component_ids": merged_cids,
                "rule_ids": sorted(
                    {rid for sid in merged_sids for rid in graph["screens"].get(sid, {}).get("rule_ids", [])}
                ),
                "entry_screen_id": target_screen,
                "reachable_from_home": bool(target_screen and target_screen in paths),
                "home_path": paths.get(target_screen or "", []),
                "home_path_readable": self._readable_path(home, paths.get(target_screen or ""), screen_by_id),
                "verification_status": (prev or {}).get("verification_status", "inferred"),
                "status": "active",
            }
        )
        if pinned:
            node["pinned_component_ids"] = pinned
        node = _split_shared(node, graph["screens"], graph["components"], graph["edges"])
        digest = stable_hash(node)
        unchanged = prev is not None and prev.get("content_hash") == digest
        if not unchanged:
            graph["features"][fid] = {**node, "content_hash": digest, "updated_at": now}
            for other_key, other_mod in graph["modules"].items():
                if other_key != mod and fid in (other_mod.get("feature_ids") or []):
                    other_mod["feature_ids"] = [x for x in other_mod["feature_ids"] if x != fid]
            mod_entry = graph["modules"].setdefault(
                mod, {"id": f"mod:{mod}", "name": mod, "screen_ids": [], "feature_ids": [], "status": "active"}
            )
            mod_entry["status"] = "active"
            mod_entry.pop("stale_since", None)
            mod_entry["feature_ids"] = sorted({*mod_entry.get("feature_ids", []), fid})
            mod_entry["screen_ids"] = sorted({*mod_entry.get("screen_ids", []), *merged_sids})
            # re-hash the modules touched here, or the next build reports them as changed again
            for entry in graph["modules"].values():
                body = {k: v for k, v in entry.items() if k not in ("content_hash", "updated_at")}
                entry["content_hash"] = stable_hash(body)
            graph["version"] += 1
            graph["updated_at"] = now
            graph["summary"]["features"] = len(graph["features"])
            graph["summary"]["modules"] = len(graph["modules"])
            graph["summary"]["features_reachable_from_home"] = sum(
                1 for f in graph["features"].values() if f.get("reachable_from_home")
            )
            graph["change_log"] = [
                *graph.get("change_log", []),
                {"version": graph["version"], "at": now, "event": "upsert_feature", "feature_id": fid},
            ][-HISTORY_KEEP:]
            self._save(app, graph)
        return result(
            ExecutionState.RECORDED,
            (
                f"Feature '{feature_name}' is unchanged in graph v{graph['version']}."
                if unchanged
                else f"Feature '{feature_name}' merged into graph v{graph['version']}; untouched items preserved."
            ),
            app_id=app.id,
            version=graph["version"],
            feature=graph["features"][fid],
            unchanged=unchanged,
        )

    def get_feature_path(self, app_id: str, feature_query: str) -> dict[str, Any]:
        """Return taxonomy breadcrumb, Home->Feature path, and full component definitions + where to get each."""
        app = self.ctx.repo.get_application(app_id)
        graph = self._current(app.id)
        q = feature_query.strip().lower()
        matches = [
            f
            for f in graph["features"].values()
            if q == f["id"].lower() or q == f["name"].lower() or q in f["name"].lower() or q in f["id"].lower()
        ]
        if not matches:
            return result(
                ExecutionState.ANALYZED,
                f"No feature matching '{feature_query}' in graph v{graph['version']}.",
                app_id=app.id,
                matches=[],
                available_features=sorted(f["name"] for f in graph["features"].values()),
            )

        def _match_rank(f: dict[str, Any]) -> tuple[int, int, str]:
            fid_l = f["id"].lower()
            name_l = f["name"].lower()
            stale_rank = 1 if f.get("status") == "stale" else 0
            if q in (fid_l, name_l):
                tier = 0
            elif name_l.startswith(q) or fid_l.startswith(q):
                tier = 1
            else:
                tier = 2
            return (stale_rank, tier, name_l)

        matches.sort(key=_match_rank)
        feat = matches[0]
        comps = _feature_components(graph, feat)
        screens = [graph["screens"][sid] for sid in feat.get("screen_ids", []) if sid in graph["screens"]]
        return result(
            ExecutionState.ANALYZED,
            (
                f"Feature '{feat['name']}': "
                + (
                    f"reachable from Home ({len(feat.get('home_path', []))} step(s))"
                    if feat.get("reachable_from_home")
                    else "not yet reachable from Home via observed edges"
                )
                + f", {len(comps)} component(s)."
            ),
            app_id=app.id,
            graph_version=graph["version"],
            taxonomy=[graph["app_name"], feat["module"], feat["name"]],
            home_screen_id=graph.get("home_screen_id"),
            home_screen_name=graph.get("home_screen_name"),
            feature=feat,
            screens=screens,
            components=comps,
            groups=_group_components(comps),
            shared_components=_shared_of(graph, feat),
            tests=graph.get("test_links", {}).get(feat["id"], []),
            stale_components=[c for c in comps if c.get("status") == "stale"],
            other_matches=[f["name"] for f in matches[1:10]],
            last_test=graph.get("last_tests", {}).get(feat["id"]),
            files=self._export_feature(app.id, graph, feat),
        )

    def markdown(self, app_id: str) -> str:
        return render_feature_graph_markdown(self._current(app_id))

    @staticmethod
    def _readable_path(home: Screen | None, path: list[dict[str, Any]] | None, screen_by_id: dict[str, Screen]) -> str:
        if home is None:
            return "home screen unknown"
        if path is None:
            return "unreachable from Home (no observed navigation path)"
        if not path:
            return home.name
        parts = [home.name]
        for step in path:
            dest = screen_by_id.get(step["to_screen_id"])
            parts.append(f"--[{step['action']}]--> {dest.name if dest else step['to_screen_id']}")
        return " ".join(parts)


def render_feature_graph_mermaid(graph: dict[str, Any]) -> str:
    lines = ["flowchart TD"]
    app_node = "APP"
    lines.append(f'  {app_node}["{_mermaid_label(graph["app_name"])} (v{graph["version"]})"]')
    for m_key, mod in sorted(graph["modules"].items()):
        m_node = f"M_{_slug(m_key).replace('-', '_')}"
        lines.append(f'  {m_node}["Module: {_mermaid_label(mod["name"])}"]')
        lines.append(f"  {app_node} --> {m_node}")
        for fid in mod.get("feature_ids", []):
            feat = graph["features"].get(fid)
            if not feat:
                continue
            f_node = f"F_{_slug(fid).replace('-', '_')}"
            lines.append(f'  {f_node}["Feature: {_mermaid_label(feat["name"])}"]')
            lines.append(f"  {m_node} --> {f_node}")
    for e in graph.get("edges", []):
        src = f"S_{_slug(e['from_screen_id']).replace('-', '_')}"
        dst = f"S_{_slug(e['to_screen_id']).replace('-', '_')}"
        s_src = graph["screens"].get(e["from_screen_id"], {})
        s_dst = graph["screens"].get(e["to_screen_id"], {})
        if s_src:
            lines.append(f'  {src}["{_mermaid_label(s_src.get("name", src))}"]')
        if s_dst:
            lines.append(f'  {dst}["{_mermaid_label(s_dst.get("name", dst))}"]')
        lines.append(f'  {src} -->|"{_mermaid_label(e["action"], 28)}"| {dst}')
    return "\n".join(lines) + "\n"


def _feature_components(graph: dict[str, Any], feat: dict[str, Any]) -> list[dict[str, Any]]:
    """The feature's own components, then the result messages its buttons lead to."""
    known = graph["components"]
    own = [known[c] for c in feat.get("component_ids", []) if c in known]
    results = [{**known[c], "is_result": True} for c in feat.get("result_component_ids", []) if c in known]
    return [*own, *results]


def _test_summary(tests: list[dict[str, str]]) -> str:
    counts = Counter(t["status"] for t in tests)
    return ", ".join(f"{n} {status}" for status, n in sorted(counts.items())) or "none linked"


def _coverage(graph: dict[str, Any]) -> dict[str, list[str]]:
    """Features nothing tests, and features whose latest result is a failure."""
    untested: list[str] = []
    failing: list[str] = []
    for fid, feat in graph["features"].items():
        if feat.get("status") == "stale":
            continue
        links = graph.get("test_links", {}).get(fid, [])
        last = graph.get("last_tests", {}).get(fid)
        if last is None and all(t["status"] == "never run" for t in links):
            untested.append(feat["name"])
        if (last or {}).get("outcome") == "failed" or any(t["status"] in ("failed", "error") for t in links):
            failing.append(feat["name"])
    return {"untested": sorted(untested), "failing": sorted(failing)}


def _shared_of(graph: dict[str, Any], feat: dict[str, Any]) -> list[dict[str, Any]]:
    defined = graph.get("shared_components", {})
    return [defined[i] for i in feat.get("shared_component_ids", []) if i in defined]


def render_feature_tree_mermaid(graph: dict[str, Any], feat: dict[str, Any], comps: list[dict[str, Any]]) -> str:
    """Home -> observed steps -> feature -> screens -> forms -> components, with shared ones collapsed."""
    screens = graph["screens"]
    ids: dict[str, str] = {}
    lines = ["flowchart TD"]

    def node(key: str, label: str) -> str:
        if key not in ids:
            ids[key] = f"n{len(ids)}"
            lines.append(f'  {ids[key]}["{_mermaid_label(label, 70)}"]')
        return ids[key]

    def screen(sid: str) -> str:
        return node(sid, screens.get(sid, {}).get("name", sid))

    if home := graph.get("home_screen_id"):
        screen(home)
    for step in feat.get("home_path", []):
        src, dst = screen(step["from_screen_id"]), screen(step["to_screen_id"])
        lines.append(f'  {src} -->|"{_mermaid_label(step["action"], 40)}"| {dst}')
    root = node(feat["id"], f"Feature {feat['name']}")
    if entry := feat.get("entry_screen_id"):
        lines.append(f"  {screen(entry)} --> {root}")
    for sid in feat.get("screen_ids", []):
        page = node(f"page:{sid}", f"Screen {screens.get(sid, {}).get('name', sid)}")
        lines.append(f"  {root} --> {page}")
        on_page = {c["id"]: c for c in comps if c["screen_id"] == sid and not c.get("is_result")}
        for title, members in _group_components(list(on_page.values())).items():
            parent = page if title == "Other" else node(f"{sid}:{title}", title)
            if parent != page:
                lines.append(f"  {page} --> {parent}")
            for comp in (on_page[i] for i in members):
                defn = comp.get("definition", {})
                required = " required" if defn.get("constraints", {}).get("required") else ""
                leaf = node(comp["id"], f"{comp['kind']} {defn.get('label')} ({defn.get('type')}{required})")
                lines.append(f"  {parent} --> {leaf}")
    for comp in (c for c in comps if c.get("is_result")):
        leaf = node(comp["id"], f"Result {comp['name']}")
        lines.append(f"  {root} ==> {leaf}")
    if tests := graph.get("test_links", {}).get(feat["id"]):
        lines.append(f"  {root} -.-> {node('tests', 'Tests ' + _test_summary(tests))}")
    if shared := _shared_of(graph, feat):
        leaf = node("shared", "Shared " + ", ".join(c["name"] for c in shared))
        lines.append(f"  {root} -.-> {leaf}")
    return "\n".join(lines) + "\n"


def _component_table(items: list[dict[str, Any]]) -> list[str]:
    lines = [
        "| Component | Kind | Type | Page | How to locate (most stable first) | Details | POM |",
        "|-----------|------|------|------|-----------------------------------|---------|-----|",
    ]
    for c in items:
        defn, how = c.get("definition", {}), c.get("how_to_get", {})
        locators = "; ".join(f"{loc['strategy']}: {loc['value']}" for loc in how.get("locators") or [])
        details = ", ".join(f"{k}={v}" for k, v in (defn.get("constraints") or {}).items() if v is not False)
        details = details or ", ".join(defn.get("columns") or [])
        pom = ", ".join(f"{p['pom_class']}.{p['locator_key']}" for p in how.get("pom_refs") or [])
        cells = (c["name"], c["kind"], defn.get("type"), how.get("page_url"), locators, details, pom)
        lines.append("| " + " | ".join(_md_cell(v) or "-" for v in cells) + " |")
    return lines


def render_feature_markdown(
    graph: dict[str, Any],
    feat: dict[str, Any],
    comps: list[dict[str, Any]],
    last_test: dict[str, Any] | None,
    mermaid: str,
) -> str:
    tested = f"{last_test['outcome']} (run {last_test['run_id']}, {last_test['at']})" if last_test else "not yet run"
    lines = [
        f"# {graph['app_name']} / {feat['module']} / {feat['name']}",
        "",
        f"- Graph version: v{graph['version']}",
        f"- Path from Home: {feat.get('home_path_readable')}",
        f"- Last test: {tested}",
        "",
        "## Components",
    ]
    by_id = {c["id"]: c for c in comps}
    for title, members in _group_components(comps).items():
        lines += ["", f"### {title}", "", *_component_table([by_id[i] for i in members])]
    if shared := _shared_of(graph, feat):
        lines += ["", "## Shared components", "", *_component_table(shared)]
    if tests := graph.get("test_links", {}).get(feat["id"]):
        lines += ["", "## Linked tests", "", "| Test | Last result | Link |", "|------|-------------|------|"]
        lines += [f"| {_md_cell(t['test'])} | {t['status']} | {t['basis']} |" for t in tests]
    lines += ["", "## Graph", "", "```mermaid", mermaid.rstrip(), "```"]
    return "\n".join(lines) + "\n"


def render_feature_graph_markdown(graph: dict[str, Any]) -> str:
    s = graph["summary"]
    lines = [
        f"# Feature Taxonomy & Knowledge Graph — {graph['app_name']} (v{graph['version']})",
        "",
        f"- Updated: `{graph['updated_at']}`",
        f"- Home screen: **{graph.get('home_screen_name') or 'unknown'}** (`{graph.get('home_screen_id') or '-'}`)",
        f"- Modules: {s['modules']} | Features: {s['features']} "
        f"({s['features_reachable_from_home']} reachable from Home) | "
        f"Components: {s['components_active']} active, {s['components_stale']} stale",
        "",
        "## Taxonomy & Home → Feature Paths",
        "",
        "| Module | Feature | Reachable | Path from Home | Components | Tests | Status |",
        "|--------|---------|-----------|----------------|------------|-------|--------|",
    ]
    for f in sorted(graph["features"].values(), key=lambda x: (x["module"], x["name"])):
        lines.append(
            f"| {_md_cell(f['module'])} | {_md_cell(f['name'])} | {'yes' if f['reachable_from_home'] else 'no'} | "
            f"{_md_cell(f['home_path_readable'])} | {len(f.get('component_ids', []))} | "
            f"{_test_summary(graph.get('test_links', {}).get(f['id'], []))} | "
            f"{_md_cell(f['verification_status'])} |"
        )
    lines += [
        "",
        "## Component Definitions & How to Get Them",
        "",
        "| Component | Screen | Type | Selector | POM | Constraints | Status |",
        "|-----------|--------|------|----------|-----|-------------|--------|",
    ]
    for c in sorted(graph["components"].values(), key=lambda x: (x["screen_name"], x["name"])):
        defn = c.get("definition", {})
        how = c.get("how_to_get", {})
        pom = ", ".join(f"{p['pom_class']}.{p['locator_key']}" for p in how.get("pom_refs", [])) or "-"
        cons = ", ".join(f"{k}={v}" for k, v in (defn.get("constraints") or {}).items()) or "-"
        lines.append(
            f"| {_md_cell(c['name'])} | {_md_cell(c['screen_name'])} | {_md_cell(defn.get('type', '-'))} | "
            f"`{_md_cell(how.get('selector') or '-')}` | {_md_cell(pom)} | {_md_cell(cons)} | "
            f"{_md_cell(c.get('status', 'active'))} |"
        )
    lines += [
        "",
        "## Graph Diagram",
        "",
        "```mermaid",
        render_feature_graph_mermaid(graph).rstrip(),
        "```",
    ]
    return "\n".join(lines) + "\n"
