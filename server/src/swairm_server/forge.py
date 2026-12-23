"""What SwAIrm asks of a forge (ADR 0003, docs/hosting/forge.md).

The interface knows one target, the integration branch: no method takes the name of a branch
to merge into, so a merge into the approved branch cannot be asked for. ``github``
implements it. An implementation holds the forge credential: nothing here returns it, apart
from ``remote``, for the server's own Git commands.
"""

from typing import Literal, Protocol

from swairm_server.repository import Remote

# The checks the forge ran on a commit: none, some not finished, all passed, one failed.
Checks = Literal["none", "pending", "passed", "failed"]
# conflict: it cannot be merged as it is. moved: the pull request is not the one the server
# made (another commit, another target, closed). refused: the forge says no, for now.
Merge = Literal["merged", "conflict", "moved", "refused"]


class ForgeError(Exception):
    """The forge did not answer as expected: try again later. Holds no credential."""


class Forge(Protocol):
    def remote(self, repository: str) -> Remote:
        """How Git reaches the repository, with a short-lived credential."""

    def open_pull(self, repository: str, branch: str, title: str, body: str) -> int:
        """The number of the open pull request from ``branch``, created if missing."""

    def close_pull(self, repository: str, number: int) -> None: ...

    def checks(self, repository: str, commit: str) -> Checks: ...

    def was_merged(self, repository: str, number: int, commit: str) -> bool:
        """Whether this very commit was merged already by this pull request."""

    def merge_pull(self, repository: str, number: int, commit: str, method: str) -> Merge:
        """Merge this very commit into the integration branch."""
