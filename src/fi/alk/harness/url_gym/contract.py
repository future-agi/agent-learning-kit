"""Browser-surface AgentContract synthesizer for source-less URL-to-Gym builds."""

from __future__ import annotations

from typing import Any

from fi.alk.harness.contract import AgentContract, SurfaceNeeds, SurfaceSite
from fi.alk.harness.releases import validate_site_host

from .blueprint import SiteBlueprint, UrlGymTrack
from .classify import TrackDecision


def canonical_host_for_slug(slug: str) -> str:
    """Build and validate the canonical ``<slug>.test`` host for a blueprint."""
    return validate_site_host(f"{slug}.test")


def _discovered_routes(bp: SiteBlueprint) -> list[str]:
    routes: list[str] = []
    seen: set[str] = set()
    for state in bp.states:
        route = state.path_template.strip() or "/"
        if not route.startswith("/"):
            route = "/" + route
        if route not in seen:
            seen.add(route)
            routes.append(route)
    if not routes:
        routes.append("/")
    return routes


def _key_flows(bp: SiteBlueprint, decision: TrackDecision) -> list[str]:
    flows: list[str] = []
    seen: set[str] = set()

    def _add(item: str) -> None:
        text = item.strip()
        if text and text not in seen:
            seen.add(text)
            flows.append(text)

    for flow in bp.flows:
        if flow.seed.strip():
            _add(flow.seed)
        elif flow.url_before or flow.url_after:
            _add(f"{flow.id}: {flow.url_before} -> {flow.url_after}".strip())
        else:
            _add(flow.id)

    for state in bp.states:
        label = state.title.strip()
        route = state.path_template.strip() or "/"
        _add(f"Visit {route} ({label})" if label else f"Visit {route}")

    if decision.track in (UrlGymTrack.HYBRID, UrlGymTrack.CLONE):
        for ep in decision.mutation_endpoints:
            _add(f"Mutate via {ep}")

    if not flows:
        _add(f"Navigate and inspect {bp.target_url}")

    return flows


def _real_use_cases(
    bp: SiteBlueprint,
    decision: TrackDecision,
    canonical_host: str,
) -> list[str]:
    cases: list[str] = []
    seen: set[str] = set()

    def _add(text: str) -> None:
        cleaned = text.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            cases.append(cleaned)

    for flow in bp.flows:
        if flow.seed.strip():
            _add(flow.seed)
        elif flow.url_before and flow.url_after:
            _add(f"Complete flow {flow.id} from {flow.url_before} to {flow.url_after}")
        else:
            _add(f"Execute captured interaction flow {flow.id}")

    for state in bp.states:
        route = state.path_template.strip() or "/"
        title = state.title.strip()
        if title:
            _add(f"Navigate to {route} ({title}) and inspect page content")
        else:
            _add(f"Navigate to {route} and inspect page content")

    if decision.track in (UrlGymTrack.HYBRID, UrlGymTrack.CLONE):
        for ep in decision.mutation_endpoints:
            _add(f"Perform user workflow triggering {ep}")

    if not cases:
        _add(f"Navigate and interact with {bp.target_url} hosted at {canonical_host}")

    return cases


def synthesize_contract(
    bp: SiteBlueprint,
    decision: TrackDecision,
) -> AgentContract:
    """Synthesize a valid browser-surface ``AgentContract`` for a URL-to-Gym build.

    Because URL-to-Gym environments are captured from a target URL without a user
    agent repository, this produces a grounded ``AgentContract`` with
    ``modality="chat"``, ``environment_needs=["browser"]``, a single simulated
    ``SurfaceSite`` bound to ``f"{bp.canonical_slug}.test"``, discovered routes,
    mutation endpoints (for Hybrid/Clone), and a ``url_gym`` metadata summary.
    """
    canonical_host = canonical_host_for_slug(bp.canonical_slug)
    routes = _discovered_routes(bp)
    key_flows = _key_flows(bp, decision)
    use_cases = _real_use_cases(bp, decision, canonical_host)

    url_gym_summary: dict[str, Any] = {
        "track": decision.track.value,
        "target_url": bp.target_url,
        "canonical_slug": bp.canonical_slug,
        "canonical_host": canonical_host,
        "capture_epoch_ms": int(bp.capture_epoch_ms),
        "reasons": list(decision.reasons),
        "origins": [origin.host for origin in bp.origins],
        "routes": routes,
        "states": [
            {
                "id": state.id,
                "url": state.url,
                "path_template": state.path_template,
                "title": state.title,
            }
            for state in bp.states
        ],
        "mutation_endpoints": list(decision.mutation_endpoints),
        "overlay_reads": list(decision.overlay_reads),
    }

    hard_constraints = [
        "Operate strictly within the sealed offline browser environment with zero external egress.",
    ]
    if decision.track is UrlGymTrack.HYBRID:
        hard_constraints.append(
            "Trigger all state mutations exclusively through browser UI interactions against overlaid endpoints."
        )
    elif decision.track is UrlGymTrack.REPLAY:
        hard_constraints.append(
            "All pages and assets are served from the immutable offline replay archive."
        )

    data_schema: dict[str, Any] = {}
    if decision.track in (UrlGymTrack.HYBRID, UrlGymTrack.CLONE):
        if decision.mutation_endpoints:
            data_schema["mutation_endpoints"] = list(decision.mutation_endpoints)
        if decision.overlay_reads:
            data_schema["overlay_reads"] = list(decision.overlay_reads)
        if bp.openapi is not None and bp.openapi.schemas:
            data_schema["openapi_schemas"] = dict(bp.openapi.schemas)

    notes_parts = [
        f"Synthesized URL-to-Gym browser contract ({decision.track.value} track).",
        f"Target URL: {bp.target_url}",
        f"Canonical host: {canonical_host}",
        f"Discovered routes ({len(routes)}): {', '.join(routes[:12])}",
    ]
    if decision.mutation_endpoints:
        notes_parts.append(
            f"Mutation endpoints ({len(decision.mutation_endpoints)}): "
            + ", ".join(decision.mutation_endpoints)
        )
    if decision.overlay_reads:
        notes_parts.append(
            f"Overlay reads ({len(decision.overlay_reads)}): "
            + ", ".join(decision.overlay_reads)
        )

    return AgentContract(
        agent=f"url-gym-{bp.canonical_slug}",
        one_liner=(
            f"Offline browser-surface environment ({decision.track.value}) "
            f"captured from {bp.target_url}."
        ),
        modality="chat",
        environment_needs=["browser"],
        surface=SurfaceNeeds(
            sites=[
                SurfaceSite(
                    name=bp.canonical_slug,
                    purpose=(
                        f"Offline {decision.track.value} surface for {bp.target_url}"
                    ),
                    host=canonical_host,
                    mode="simulated",
                    key_flows=key_flows,
                )
            ]
        ),
        conversational=True,
        implementation="absent",
        hard_constraints=hard_constraints,
        data_schema=data_schema,
        base_environment={"url_gym": url_gym_summary},
        real_use_cases=use_cases,
        notes="\n".join(notes_parts),
    )


__all__ = ["canonical_host_for_slug", "synthesize_contract"]
