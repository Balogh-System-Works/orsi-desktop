"""Transient conflict detection for approved calls. Never grants access."""
from dataclasses import dataclass
from pathlib import Path

from app.capabilities.contracts import PermissionClass


@dataclass(frozen=True)
class Access:
    path: Path
    write: bool
    identity: tuple[int, int] | None

    @classmethod
    def file(cls, path, *, write):
        # Include the file ID so two existing hard links also contend.
        path = Path(path)
        if not path.is_absolute():
            raise ValueError("A tool resource must be absolute.")
        path = path.resolve(strict=False)
        try:
            info = path.stat()
        except FileNotFoundError:
            identity = None
        else:
            identity = (info.st_dev, info.st_ino) if info.st_ino else None
        return cls(path, write, identity)

    def conflicts(self, other):
        return (self.write or other.write) and (
            self.path.is_relative_to(other.path) or other.path.is_relative_to(self.path)
            or (self.identity is not None and self.identity == other.identity)
        )


@dataclass(frozen=True)
class Resources:
    files: tuple[Access, ...] = ()
    exclusive: bool = False
    shared_service: str | None = None
    service_write: bool = True

    def conflicts(self, other):
        if self.exclusive or other.exclusive:
            return True
        if self.shared_service is not None and self.shared_service == other.shared_service:
            if self.service_write or other.service_write:
                return True
        return any(left.conflicts(right) for left in self.files for right in other.files)


def resources_for(prepared):
    request = prepared.request
    name = request.capability
    write = request.permission != PermissionClass.READ
    try:
        # Commands and project checks may change their entire working tree.
        # This scheduling boundary cannot sandbox an arbitrary command.
        if name == "shell.run":
            args = prepared.validated_arguments()
            if args.action != "run":
                # Session controls must remain reachable during long commands.
                return Resources(shared_service=f"shell:{prepared.context.session_id}:{args.session_id}"
                                 if args.action != "list" else None, service_write=args.action == "stop")
        service = None
        files = []
        if name.startswith("deploy."):
            service = "deployment"
            if name == "deploy.preview":
                deployment = prepared.capability.service
                profile = deployment.profile(prepared.validated_arguments().profile)
                files.append(Access.file(deployment.source(profile), write=False))
        elif name == "application.launch":
            service = "desktop"
            target = prepared.capability.target_file(prepared.validated_arguments().file, prepared.context)
            if target:
                files.append(Access.file(target, write=False))
        elif name == "project.inspect" and prepared.validated_arguments().kind == "desktop":
            service = "desktop"
        if request.permission == PermissionClass.SYSTEM:
            return Resources(exclusive=True)
        if request.resource is None:
            return Resources(tuple(files), exclusive=write, shared_service=service, service_write=write)
        files.append(Access.file(request.resource, write=write))
        if name in {"filesystem.copy", "filesystem.move"}:
            source, destination = prepared.capability.transfer_paths(
                prepared.validated_arguments(), prepared.context)
            if Path(destination) != Path(request.resource):
                return Resources(exclusive=True)
            files.append(Access.file(source, write=name == "filesystem.move"))
        return Resources(tuple(files), shared_service=service)
    except (OSError, ValueError, RuntimeError):
        # An unresolved target must not be assumed independent.
        return Resources(exclusive=True)
