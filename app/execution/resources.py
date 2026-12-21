"""Only explicit mutations of the same target contend across Desktop threads."""
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISDIR

from app.capabilities.contracts import PermissionClass


@dataclass(frozen=True)
class Resources:
    paths: frozenset[Path] = frozenset()
    identities: frozenset[tuple[int, int]] = frozenset()
    deployment_files: frozenset[str] = frozenset()
    removing_directory: Path | None = None

    def conflicts(self, other):
        # Removing an empty folder also changes the destination of a new
        # entry directly inside it. Ordinary siblings never claim the parent.
        return (not self.paths.isdisjoint(other.paths)
                or not self.identities.isdisjoint(other.identities)
                or not self.deployment_files.isdisjoint(other.deployment_files)
                or (self.removing_directory is not None
                    and any(path.parent == self.removing_directory for path in other.paths))
                or (other.removing_directory is not None
                    and any(path.parent == other.removing_directory for path in self.paths)))


def _deployment_writes(prepared):
    # The permission resource is the local source folder. The actual writes
    # affect a profile state record and the remote files in the approved plan.
    tool = prepared.capability
    args = prepared.validated_arguments()
    keys = {f"state:{args.profile}"}
    try:
        plan, _ = tool.service.plan(args.profile, args.plan_id, tool.operation, prepared.context)
    except (OSError, ValueError, RuntimeError):
        # A stale plan will be refused by the normal deployment checks.
        return Resources(deployment_files=frozenset(keys))
    root = plan.target.rstrip("/")
    keys.update(f"remote:{root}/{path}".casefold() for path in (*plan.directories, *plan.changes()))
    return Resources(deployment_files=frozenset(keys))


def resources_for(prepared):
    request = prepared.request
    # Working directories, executable paths and inspection roots describe
    # context, not output files. Reads can observe a file while it is edited.
    if request.permission != PermissionClass.WRITE:
        return Resources()
    if request.capability in {"deploy.publish", "deploy.rollback"}:
        return _deployment_writes(prepared)
    if request.resource is None:
        return Resources()

    # Copy mutates only the destination. Move also removes the original.
    # Both transfer arguments are validated absolute paths.
    targets = [Path(request.resource)]
    if request.capability == "filesystem.move":
        targets.append(Path(prepared.validated_arguments().source_path))

    identities = set()
    removing_directory = None
    for target in targets:
        try:
            # The write policy already canonicalized these paths. Never
            # follow a replacement link just to obtain a scheduling key.
            info = target.stat(follow_symlinks=False)
            if info.st_ino:
                identities.add((info.st_dev, info.st_ino))
            if request.capability == "filesystem.trash" and S_ISDIR(info.st_mode):
                removing_directory = target
        except OSError:
            # New files have no ID yet. Retain the exact path and let the
            # capability recheck its approved preconditions before publication.
            continue
    return Resources(frozenset(targets), frozenset(identities), removing_directory=removing_directory)
