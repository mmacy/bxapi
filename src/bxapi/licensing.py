"""The `Link` header that points a response at the license of the game content in it.

The rules and game content that osrlib compiles from the Old-School Essentials System Reference
Document are Open Game Content under the Open Game License 1.0a (OGL). The OGL requires a notice
on Open Game Content and a copy of the license with every copy of it. A successful response whose
body contains that content includes a `Link` header with the `license` relation from RFC 8288,
which points at `GET /v1/rules/license`:

```text
GET /v1/rules/monsters/goblin

200 OK
Link: </v1/rules/license>; rel="license"
```

A route opts in with [`LINKS_LICENSE`][bxapi.licensing.LINKS_LICENSE] in its `dependencies`. The
rules router lists it once for all of its routes. A replayed `POST` response includes the header
too, because [`IdempotentRoute`][bxapi.idempotency.IdempotentRoute] calls
[`links_license`][bxapi.licensing.links_license] for the route.
"""

from fastapi import Depends, Response
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute

__all__ = ["LICENSE_LINK", "LICENSE_PATH", "LINKS_LICENSE", "link_license", "links_license"]

LICENSE_PATH = "/v1/rules/license"
"""The path of the operation that returns the Open Game License."""

LICENSE_LINK = f'<{LICENSE_PATH}>; rel="license"'
"""The value of the `Link` header on a response whose body contains Open Game Content."""


def link_license(response: Response) -> None:
    """Add the `Link` header that points at the license to a successful response.

    FastAPI copies the header to the response the endpoint returns. A request that fails gets a
    problem document without the header.

    Args:
        response: The response that FastAPI gives the dependency.
    """
    response.headers["Link"] = LICENSE_LINK


LINKS_LICENSE = Depends(link_license)
"""The dependency to list in a route's or router's `dependencies` when its responses contain Open Game Content."""


def _depends_on_link(dependant: Dependant) -> bool:
    return any(sub.call is link_license or _depends_on_link(sub) for sub in dependant.dependencies)


def links_license(route: APIRoute) -> bool:
    """Return whether a route's successful responses include the `Link` header to the license.

    Args:
        route: The route.

    Returns:
        `True` when the route or its router lists [`LINKS_LICENSE`][bxapi.licensing.LINKS_LICENSE].
    """
    return _depends_on_link(route.dependant)
