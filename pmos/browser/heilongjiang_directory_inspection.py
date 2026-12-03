"""Read a selected Heilongjiang directory under the caller's navigation gate."""
from .heilongjiang_navigation import navigation_plan, same_route
from ..faults import Fault


DIRECTORIES = frozenset({"HL236", "HL081", "HL082"})
COMPONENT = "operationOrganizationQuery"
SCRIPT = "heilongjiang_inspect_directory.js"


async def inspect_directory(page, province, spec, wait_stable):
    """Take two reads of one component. ``wait_stable`` drains the caller's gate."""
    plan = navigation_plan(spec) if spec.id in DIRECTORIES else None
    if not plan or not plan["disclosure"] or plan["binding"]["component"] != COMPONENT:
        raise ValueError("heilongjiang_directory_inspection_scope_invalid")
    binding = plan["binding"]
    expected = spec.request["frame"]

    def active_frame():
        matches = [frame for frame in page.frames
                   if not frame.is_detached() and same_route(frame.url, expected, province.origin)]
        if len(matches) != 1 or matches[0] is not page.main_frame:
            raise Fault("heilongjiang_directory_inspection_frame_unconfirmed", "local", unsent=True)
        return matches[0]

    frame = active_frame()
    script = (province.directory / "scripts" / SCRIPT).read_text(encoding="utf-8")
    handle = await frame.evaluate_handle(script, {"origin": province.origin, "documentPath": binding["documentPath"],
                                                  "route": binding["route"], "menuSha256": plan["menu_sha256"]})
    try:
        first = await handle.evaluate("probe => probe(false)")
        await wait_stable()
        if active_frame() is not frame:
            raise Fault("heilongjiang_directory_inspection_frame_changed", "local", unsent=True)
        settled = await handle.evaluate("probe => probe(true)") if first is not None else None
        if active_frame() is not frame:
            raise Fault("heilongjiang_directory_inspection_frame_changed", "local", unsent=True)
        same = None
        if settled is not None:
            left, right = first["fields"], settled["fields"]
            if left != right:
                same = False
            elif left and all(field["sha256"] is not None for field in left):
                same = True
        return {"first": first, "settled": settled, "same": same}
    finally:
        await handle.dispose()
