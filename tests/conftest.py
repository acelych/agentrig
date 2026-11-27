"""Test classification: one effective boundary per node, drivers only for e2e.

Modules declare a default with ``pytestmark`` and mixed modules override a
node with a function-level marker. This hook resolves that default to the
item's own markers, so collected nodes and ``-m`` selection never see two
boundaries at once.
"""

import pytest

BOUNDARIES = ("unit", "integration", "e2e")
DRIVERS = ("fake_model", "real_model")


def _names(markers):
    return [marker.name for marker in markers if marker.name in BOUNDARIES + DRIVERS]


def _unique(values):
    return list(dict.fromkeys(values))


def pytest_collection_modifyitems(config, items):
    problems = []
    classifications = {}
    parents = set()

    for item in items:
        own = _names(item.own_markers)
        own_boundaries = [name for name in own if name in BOUNDARIES]
        inherited_boundaries = _unique(
            name for name in _names(item.iter_markers()) if name in BOUNDARIES
        )
        drivers = _unique([name for name in _names(item.iter_markers()) if name in DRIVERS])

        if len(own_boundaries) > 1:
            problems.append(
                f"{item.nodeid}: multiple boundary markers {own_boundaries}"
            )
            continue
        if own_boundaries:
            boundary = own_boundaries[0]
        elif len(inherited_boundaries) == 1:
            boundary = inherited_boundaries[0]
        else:
            problems.append(
                f"{item.nodeid}: expected exactly one unit/integration/e2e "
                f"marker, found {inherited_boundaries or 'none'}"
            )
            continue

        if boundary == "e2e":
            if len(drivers) != 1:
                problems.append(
                    f"{item.nodeid}: e2e requires exactly one fake_model/real_model "
                    f"marker, found {drivers or 'none'}"
                )
                continue
        elif drivers:
            problems.append(
                f"{item.nodeid}: {boundary} must not carry driver labels {drivers}"
            )
            continue

        classifications[item] = (boundary, drivers)
        parents.add(item.parent)

    if problems:
        raise pytest.UsageError(
            "Invalid test classification:\n" + "\n".join(problems)
        )

    for parent in parents:
        parent.own_markers[:] = [
            marker for marker in parent.own_markers
            if marker.name not in BOUNDARIES + DRIVERS
        ]

    for item, (boundary, drivers) in classifications.items():
        present = {marker.name for marker in item.own_markers}
        for name in (boundary, *drivers):
            if name not in present:
                item.own_markers.append(getattr(pytest.mark, name).mark)
